"""
zone_sim.py - A szimulált fizikai zóna (CPS fizikai + jelátalakító rétege) és
az MQTT-n publikáló terepi csomópont, helyi fail-safe watchdoggal.

Fizikai modell (egycsomópontos RC + CO2 tömegmérleg, explicit Euler, dt=10 s):
  C_th dT/dt = P_h*u_h(t-tau_h) - (UA + (1-eta)*rho*cp*V_v*u_v + rho*cp*(V_inf+V_win))*(T-T_out)
               + q_p*N + Q_sol
  V dC/dt    = g_p*N*1e6 - (V_inf + V_v*u_v + V_win)*(C - C_out)
Érzékelők: hőmérő (Gauss-zaj, 0.1 °C kvantálás), NDIR CO2 (elsőrendű késleltetés
tau=30 s, Gauss-zaj, offset-hiba), létszámszámláló (pontos).
Beavatkozók: fűtés u_h ∈ [0,1] 120 s holtidővel, ventilátor u_v ∈ [0,1] (P ~ u_v^3).

Az MQTT csomópont szerepei (külön source_id-vel):
  zone01_env_node_01   környezeti telemetria         -> building/zone01/telemetry/environment
  zone01_occ_counter   létszámszámláló               -> building/zone01/telemetry/occupancy
  weather_service_sim  időjárás-előrejelzés          -> building/zone01/weather/forecast (retained)
  calendar_service     teremfoglalási naptár         -> building/zone01/schedule/calendar (retained)
  zone01_actuator_01   beavatkozó + fail-safe        <- building/zone01/control/hvac_cmd
"""
from __future__ import annotations

import json
import threading
import time
from collections import deque
from dataclasses import asdict

import numpy as np

from . import config as cfg
from .mqtt_lite import MQTTClient
from .profiles import MIN_PER_DAY, make_day


def now_ms() -> float:
    return time.time() * 1000.0


def sim_iso(minute: int) -> str:
    return f"2026-01-15T{minute // 60:02d}:{minute % 60:02d}:00"


class ZonePhysics:
    """A zóna folytonos állapotú fizikai modellje (determinisztikus + mérési zaj)."""

    def __init__(self, p: cfg.ZoneParams, s: cfg.SensorParams, seed: int,
                 T0: float = 17.5, C0: float = 450.0):
        self.p, self.s = p, s
        self.rng = np.random.default_rng(seed + 10_000)
        self.T = T0
        self.C = C0
        self.C_sens = C0                           # az NDIR-kamra késleltetett koncentrációja
        n_delay = int(round(p.heat_deadtime_s / p.dt_s))
        self.uh_queue = deque([0.0] * n_delay, maxlen=n_delay)
        self.uh_applied = 0.0

    def step(self, uh: float, uv: float, T_out: float, Q_sol: float, N: int, window: int,
             dt_total: float):
        """dt_total másodpercnyi integrálás; visszaad: (E_heat [J], E_fan [J])."""
        p = self.p
        uh = min(max(uh, 0.0), 1.0)                # beavatkozó-telítés
        uv = min(max(uv, 0.0), 1.0)
        E_h = E_f = 0.0
        rcp = p.rho_air * p.cp_air
        V_win = p.V_window_m3_s if window else 0.0
        for _ in range(int(round(dt_total / p.dt_s))):
            self.uh_queue.append(uh)
            self.uh_applied = self.uh_queue[0]      # holtidő: tau_h-val korábbi parancs hat
            P_h = p.P_heat_max_W * self.uh_applied
            P_f = p.P_fan_max_W * uv ** 3
            H = (p.UA_W_per_K + (1 - p.eta_hrv) * rcp * p.V_vent_max_m3_s * uv
                 + rcp * (p.V_inf_m3_s + V_win))
            dT = (P_h - H * (self.T - T_out) + p.q_person_W * N + Q_sol) / p.C_th_J_per_K
            Q_air = p.V_inf_m3_s + p.V_vent_max_m3_s * uv + V_win
            dC = (p.g_person_m3_s * N * 1e6 - Q_air * (self.C - p.C_out_ppm)) / p.volume_m3
            self.T += dT * p.dt_s
            self.C += dC * p.dt_s
            a = p.dt_s / (self.s.C_tau_s + p.dt_s)
            self.C_sens += a * (self.C - self.C_sens)
            E_h += P_h * p.dt_s
            E_f += P_f * p.dt_s
        return E_h, E_f

    def measure(self):
        s = self.s
        T_m = self.T + self.rng.normal(0, s.T_noise_std)
        T_m = round(T_m / s.T_quant) * s.T_quant
        C_m = self.C_sens + self.rng.normal(0, s.C_noise_std) + s.C_offset_ppm
        C_m = max(0.0, round(C_m / s.C_quant) * s.C_quant)
        return round(T_m, 2), C_m


class ZoneNode:
    """A zóna MQTT-csomópontja: publikál, parancsot fogad, fail-safe watchdogot futtat."""

    def __init__(self, seed: int, scenario: str = "normal", host: str = cfg.BROKER_HOST,
                 port: int = cfg.BROKER_PORT, sim: cfg.SimConfig | None = None,
                 client_id: str | None = None):
        self.sim = sim or cfg.SimConfig()
        self.seed, self.scenario = seed, scenario
        self.day = make_day(seed, scenario)
        self.phys = ZonePhysics(self.sim.zone, self.sim.sensor, seed)
        self.client = MQTTClient(client_id or f"zone01-sim-{seed}", host, port)
        self._cmd_lock = threading.Lock()
        self._cmd_event = threading.Event()
        self._latest_cmd = None
        self._expect_seq = -1
        self.extra_people = np.zeros(MIN_PER_DAY, dtype=int)   # élő hibainjektálás (műszerfal)
        self.extra_window = np.zeros(MIN_PER_DAY, dtype=int)
        self.records: list[dict] = []
        self.mode = "REMOTE"
        self.stop_flag = threading.Event()
        self._minute = 0

    # ---------------------------------------------------------------- MQTT
    def _on_cmd(self, topic, payload):
        t_rx = now_ms()
        msg = json.loads(payload)
        with self._cmd_lock:
            if msg.get("seq_id") == self._expect_seq:
                msg["_rx_ms"] = t_rx
                self._latest_cmd = msg
                self._cmd_event.set()

    def _on_config(self, topic, payload):
        msg = json.loads(payload)
        inj = msg.get("inject")
        k = self._minute
        if inj == "window":
            d = int(msg.get("duration_min", 15))
            self.extra_window[k:k + d] = 1
        elif inj == "meeting":
            d = int(msg.get("duration_min", 45))
            self.extra_people[k:k + d] += int(msg.get("persons", 8))
        elif inj == "co2_offset":
            self.sim.sensor.C_offset_ppm = float(msg.get("ppm", 250))

    def connect(self):
        self.client.connect()
        self.client.subscribe(cfg.T_CMD, self._on_cmd, qos=1)
        self.client.subscribe(cfg.T_CONFIG, self._on_config, qos=1)
        return self

    def _pub(self, topic, obj, retain=False):
        self.client.publish(topic, json.dumps(obj, separators=(",", ":")), qos=1, retain=retain)

    def publish_calendar(self):
        self._pub(cfg.T_CAL, {"source_id": "calendar_service", "unit": "persons",
                              "resolution_min": 1, "planned_occupancy": self.day["N_cal"].tolist(),
                              "wall_timestamp_utc_ms": now_ms()}, retain=True)

    def publish_forecast(self, k: int):
        idx = np.clip(np.arange(k, k + 241, 15), 0, MIN_PER_DAY - 1)
        self._pub(cfg.T_WEATHER, {
            "source_id": "weather_service_sim", "issued_sim_min": k, "resolution_min": 15,
            "horizon_min": 240, "sim_time_iso": sim_iso(k),
            "temperature_out": {"values": np.round(self.day["T_out_fc"][idx], 2).tolist(),
                                "unit": "degC", "uncertainty_std": 0.7},
            "solar_gain": {"values": np.round(self.day["Q_sol"][idx] * 0.9, 0).tolist(),
                           "unit": "W", "uncertainty_rel": 0.3},
            "wall_timestamp_utc_ms": now_ms()}, retain=True)

    # ---------------------------------------------------------------- futtatás
    def run(self, start_min: int = 0, end_min: int = MIN_PER_DAY, realtime_period_s: float | None = None,
            cmd_timeout_s: float = 0.5, publish_truth: bool = True):
        """lockstep (realtime_period_s=None): minden percben megvárja a parancsot (max cmd_timeout_s).
        realtime: rögzített fali periódus (pl. 0.1 s = 600x gyorsítás); a periódus végéig
        be nem érkezett parancs elveszettnek / késettnek számít."""
        fs = self.sim.failsafe
        p = self.sim.zone
        missed = 0
        last_uh = last_uv = 0.0
        self.publish_calendar()
        t0_wall = time.monotonic()
        for k in range(start_min, end_min):
            if self.stop_flag.is_set():
                break
            self._minute = k
            N = int(self.day["N_occ"][k] + self.extra_people[k])
            win = int(self.day["window"][k] or self.extra_window[k])
            if k % 15 == 0 or k == start_min:
                self.publish_forecast(k)
            T_m, C_m = self.phys.measure()
            with self._cmd_lock:
                self._expect_seq = k
                self._latest_cmd = None
                self._cmd_event.clear()
            ts = now_ms()
            self._pub(cfg.T_OCC, {"seq_id": k, "source_id": "zone01_occ_counter", "sim_time_iso": sim_iso(k),
                                  "wall_timestamp_utc_ms": ts, "sampling_period_sim_s": 60,
                                  "occupancy": {"value": N, "unit": "persons", "uncertainty_std": 0.0}})
            self._pub(cfg.T_ENV, {
                "seq_id": k, "source_id": "zone01_env_node_01", "sim_time_iso": sim_iso(k),
                "sim_time_min": k, "wall_timestamp_utc_ms": ts, "sampling_period_sim_s": 60,
                "measurements": {
                    "temperature": {"value": T_m, "unit": "degC",
                                    "uncertainty_std": self.sim.sensor.T_noise_std},
                    "co2": {"value": C_m, "unit": "ppm", "uncertainty_std": self.sim.sensor.C_noise_std}},
                "sensor_status": "OK"})
            # ---- parancsra várakozás
            if realtime_period_s is None:
                got = self._cmd_event.wait(cmd_timeout_s)
            else:
                deadline = t0_wall + (k - start_min + 1) * realtime_period_s
                got = self._cmd_event.wait(max(0.0, deadline - time.monotonic()))
            with self._cmd_lock:
                cmd = self._latest_cmd if got else None
                self._expect_seq = -1
            rtt = None
            if cmd is not None:
                missed = 0
                self.mode = "REMOTE"
                uh, uv = float(cmd["u_heat"]), float(cmd["u_vent"])
                rtt = cmd["_rx_ms"] - ts
                ctrl_mode = cmd.get("mode", "")
            else:
                missed += 1
                if missed >= fs.missed_limit:
                    self.mode = "COMM_FAILSAFE"
                if self.mode == "COMM_FAILSAFE":     # helyi biztonsági szabályozás
                    if T_m < fs.T_on:
                        uh = fs.uh_max
                    elif T_m > fs.T_off:
                        uh = 0.0
                    else:
                        uh = min(last_uh, fs.uh_max)
                    uv = fs.uv
                else:                                 # utolsó érvényes parancs megtartása
                    uh, uv = last_uh, last_uv
                ctrl_mode = self.mode
            E_h, E_f = self.phys.step(uh, uv, self.day["T_out"][k], self.day["Q_sol"][k], N, win, p.Ts_s)
            rec = {"min": k, "T_true": self.phys.T, "C_true": self.phys.C, "T_meas": T_m, "C_meas": C_m,
                   "N": N, "N_cal": int(self.day["N_cal"][k]), "window": win, "T_out": float(self.day["T_out"][k]),
                   "u_heat": uh, "u_vent": uv, "uh_applied": self.phys.uh_applied,
                   "E_heat_J": E_h, "E_fan_J": E_f, "node_mode": self.mode, "ctrl_mode": ctrl_mode,
                   "cmd_ok": cmd is not None, "rtt_ms": rtt}
            self.records.append(rec)
            if publish_truth:
                self._pub(cfg.T_TRUTH, {**rec, "source_id": "zone01_sim_truth", "sim_time_iso": sim_iso(k)})
            self._pub(cfg.T_STATE, {"seq_id": k, "source_id": "zone01_actuator_01", "mode": self.mode,
                                    "u_heat_applied": round(self.phys.uh_applied, 3), "u_vent": round(uv, 3),
                                    "P_heat_W": round(p.P_heat_max_W * self.phys.uh_applied, 1),
                                    "P_fan_W": round(p.P_fan_max_W * uv ** 3, 1),
                                    "wall_timestamp_utc_ms": now_ms()})
            last_uh, last_uv = uh, uv
            if realtime_period_s is not None:
                rest = t0_wall + (k - start_min + 1) * realtime_period_s - time.monotonic()
                if rest > 0:
                    time.sleep(rest)
        return self.records

    def close(self):
        self.client.disconnect()


def main():
    import argparse
    ap = argparse.ArgumentParser(description="Simulated office zone (MQTT field node)")
    ap.add_argument("--host", default=cfg.BROKER_HOST)
    ap.add_argument("--port", type=int, default=cfg.BROKER_PORT)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--scenario", default="normal", choices=["normal", "disturbance", "early"])
    ap.add_argument("--period", type=float, default=0.1, help="wall seconds per simulated minute (0.1 = 600x)")
    ap.add_argument("--start", type=float, default=0.0, help="start hour")
    ap.add_argument("--loop", action="store_true", help="repeat the day forever (demo)")
    a = ap.parse_args()
    while True:
        node = ZoneNode(a.seed, a.scenario, a.host, a.port).connect()
        print(f"[zone] running day seed={a.seed} scenario={a.scenario} period={a.period}s")
        node.run(start_min=int(a.start * 60), realtime_period_s=a.period)
        node.close()
        if not a.loop:
            break
        a.seed += 1


if __name__ == "__main__":
    main()
