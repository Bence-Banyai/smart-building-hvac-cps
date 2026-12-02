"""
controllers.py - Szabályozási stratégiák és a feliratkozó szabályozó MQTT-csomópont.

Stratégia A (baseline): fix időprogramos kétpont-termosztát + kétpont CO2-kapcsoló.
Stratégia B (predictive): foglaltság- és időjárás-tudatos, könnyűsúlyú modell-prediktív
  szabályozó (receding horizon, 2 blokkos beavatkozó-paraméterezés, rácskeresés),
  optimális előfűtés-indítással, arányos igényvezérelt szellőzéssel (DCV) és
  ablaknyitás-detektálással.

A szabályozó csak a publikált (zajos) méréseket, a naptárt és az előrejelzést látja;
a szimulátor "ground truth" témájára nem iratkozik fel.
"""
from __future__ import annotations

import itertools
import json
import threading
import time
from collections import deque

import numpy as np

from . import config as cfg
from .mqtt_lite import MQTTClient


def now_ms() -> float:
    return time.time() * 1000.0


# ============================================================ Stratégia A
class BaselineStrategy:
    name = "baseline"

    def __init__(self, p: cfg.BaselineParams | None = None):
        self.p = p or cfg.BaselineParams()
        self.uh = 0.0
        self.uv = 0.0

    def decide(self, obs: dict) -> dict:
        p = self.p
        h = obs["minute"] / 60.0
        T, C = obs["T"], obs["C"]
        comfort_sched = p.comfort_start_h <= h < p.comfort_end_h
        lo, hi = (p.T_on, p.T_off) if comfort_sched else (p.setback_on, p.setback_off)
        if T < lo:
            self.uh = 1.0
        elif T > hi:
            self.uh = 0.0
        if C > p.co2_on:
            self.uv = 1.0
        elif C < p.co2_off:
            self.uv = 0.0
        return {"u_heat": self.uh, "u_vent": self.uv,
                "mode": "OCCUPIED_COMFORT" if comfort_sched else "UNOCCUPIED_SETBACK"}


# ============================================================ Stratégia B
class PredictiveStrategy:
    name = "predictive"

    def __init__(self, p: cfg.PredictiveParams | None = None, zone: cfg.ZoneParams | None = None,
                 model_mismatch: bool = True):
        self.p = p or cfg.PredictiveParams()
        z = zone or cfg.ZoneParams()
        # identifikált (nem tökéletes) modellparaméterek
        self.Cth = z.C_th_J_per_K * (0.93 if model_mismatch else 1.0)
        self.UA = z.UA_W_per_K * (1.09 if model_mismatch else 1.0)
        self.z = z
        self.T_hat = None
        self.hist = deque(maxlen=6)       # nyers T-mérések az ablakdetektáláshoz
        self.histC = deque(maxlen=6)      # nyers CO2-mérések
        self.C_hat = None
        self.uh_prev = 0.0
        self.uv_prev = 0.0
        self.uh_hist = deque([0.0, 0.0], maxlen=2)    # holtidő (2 perc) kompenzálása
        self.mode = "UNOCCUPIED_SETBACK"
        self.pause_left = 0
        self.alert = None
        self._sb_on = False
        self.hold_left = 0
        self.Qd = 0.0                                   # becsült modellezetlen hőáram [W] (offset-mentes MPC)
        self._T_pred1 = None
        blk = list(itertools.product(self.p.uh_grid, self.p.uv_grid))
        cand = np.array([(a[0], a[1], b[0], b[1]) for a in blk for b in blk])
        self.cand = cand                                 # (uh1, uv1, uh2, uv2)

    # -- belső modell előrejelzése az összes jelöltre (vektorosan)
    def _predict(self, T0, C0, Tout, Qsol, Nfc, occ):
        p, z = self.p, self.z
        H = p.horizon_min
        rcp = z.rho_air * z.cp_air
        c = self.cand
        nC = len(c)
        T = np.full(nC, T0)
        C = np.full(nC, C0)
        vT = np.zeros(nC)
        vC = np.zeros(nC)
        E = np.zeros(nC)
        for j in range(H):
            blk2 = j >= 10
            uh = c[:, 2] if blk2 else c[:, 0]
            uv = c[:, 3] if blk2 else c[:, 1]
            # holtidő: az első 2 percben a korábban kiadott parancsok hatnak
            uh_eff = np.full(nC, self.uh_hist[j]) if j < 2 else (c[:, 2] if j - 2 >= 10 else c[:, 0])
            Hl = self.UA + (1 - z.eta_hrv) * rcp * z.V_vent_max_m3_s * uv + rcp * z.V_inf_m3_s
            T = T + 60.0 / self.Cth * (z.P_heat_max_W * uh_eff - Hl * (T - Tout[j])
                                       + z.q_person_W * Nfc[j] + Qsol[j] + self.Qd)
            Qa = z.V_inf_m3_s + z.V_vent_max_m3_s * uv
            C = C + 60.0 / z.volume_m3 * (z.g_person_m3_s * Nfc[j] * 1e6 - Qa * (C - z.C_out_ppm))
            E += (z.P_heat_max_W * uh + z.P_fan_max_W * uv ** 3) * 60.0 / 3.6e6
            if occ[j]:
                vT += (np.maximum(0, p.T_ref_low - T) + np.maximum(0, T - p.T_ref_high)) ** 2
                vC += (np.maximum(0, C - p.co2_ref) / 100.0) ** 2
            else:
                vT += 0.2 * np.maximum(0, p.setback_T - T) ** 2
        return E, vT, vC

    def _minutes_to_heat(self, T0, Tout, target):
        """Előfűtés becsült ideje teljes teljesítménnyel [perc]."""
        z = self.z
        T, m = T0, 0
        while T < target and m < 300:
            T += 60.0 / self.Cth * (z.P_heat_max_W - (self.UA + z.rho_air * z.cp_air * z.V_inf_m3_s) * (T - Tout))
            m += 1
        return m + 2                                     # + fűtési holtidő

    def decide(self, obs: dict) -> dict:
        p = self.p
        k = obs["minute"]
        T_m, C_m, N = obs["T"], obs["C"], obs["N"]
        self.T_hat = T_m if self.T_hat is None else p.ewma_alpha * T_m + (1 - p.ewma_alpha) * self.T_hat
        self.hist.append(T_m)
        self.histC.append(C_m)
        # --- zavarásbecslés: az egylépéses előrejelzés hibájából (integráló megfigyelő)
        if self._T_pred1 is not None:
            e = self.T_hat - self._T_pred1
            self.Qd = float(np.clip(self.Qd + 0.02 * e * self.Cth / 60.0, -1500.0, 1500.0))
        self.C_hat = C_m if self.C_hat is None else p.ewma_alpha * C_m + (1 - p.ewma_alpha) * self.C_hat
        cal = obs["calendar"]
        H = p.horizon_min
        idx = np.clip(np.arange(k, k + H), 0, len(cal) - 1)
        cal_h = np.asarray(cal)[idx]
        Nfc = np.maximum(cal_h, np.where(np.arange(H) < 30, N, 0))
        occ = (Nfc > 0) | (np.arange(H) == 0) & (N > 0)
        Tout = obs["Tout_fc"](idx)
        Qsol = obs["Qsol_fc"](idx)
        self.alert = None

        # --- ablaknyitás-detektálás: T és CO2 együttes meredeksége az utolsó 5 percben
        #     (ablak: hőveszteség ÉS gyors CO2-kiöblítés; egyedül egyik sem elég a zaj miatt)
        if (len(self.hist) == self.hist.maxlen and self.pause_left == 0
                and self.mode in ("OCCUPIED_COMFORT", "PREHEATING")):
            x = np.arange(len(self.hist))
            sT = np.polyfit(x, np.array(self.hist), 1)[0]
            sC = np.polyfit(x, np.array(self.histC), 1)[0]
            if sT < 1.5 * p.window_slope_K_per_min or (sT < 0.5 * p.window_slope_K_per_min
                                                        and sC < p.window_co2_slope_ppm_per_min):
                self.pause_left = p.window_pause_min
                self.alert = {"type": "WINDOW_OPEN_SUSPECTED", "slope_K_per_min": round(float(sT), 3),
                              "co2_slope_ppm_per_min": round(float(sC), 1)}
        if self.pause_left > 0:
            self.pause_left -= 1
            self.mode = "WINDOW_OPEN_PAUSE"
            uh, uv = 0.0, 0.0
            if self.pause_left == 0:
                self.hist.clear()
                self.histC.clear()
        elif not occ.any() or (N == 0 and cal_h[0] == 0):
            # --- nem foglalt: optimális indítás vagy visszahűtés
            future = np.nonzero(np.asarray(cal)[k:min(len(cal), k + 300)] > 0)[0]
            need = self._minutes_to_heat(self.T_hat, float(Tout[0]), p.T_ref_low) * p.preheat_margin
            if len(future) and future[0] - 15 <= need:      # 15 perc érkezési tartalék
                self.mode = "PREHEATING"
                uh, uv = (1.0 if self.T_hat < p.T_ref_low + 0.3 else 0.0), 0.0
            else:
                self.mode = "UNOCCUPIED_SETBACK"
                if self.T_hat < p.setback_T - 0.5:
                    self._sb_on = True
                elif self.T_hat > p.setback_T + 0.5:
                    self._sb_on = False
                uh = 1.0 if self._sb_on else 0.0
                uv = 0.0
        else:
            # --- foglalt: prediktív optimalizálás
            urgent = self.T_hat < p.T_ref_low - 0.2 or self.C_hat > p.co2_ref + 100
            if self.mode == "OCCUPIED_COMFORT" and self.hold_left > 0 and not urgent:
                self.hold_left -= 1                     # felügyeleti MPC: 5 percenkénti újratervezés
                uh, uv = self.uh_prev, self.uv_prev
                return self._finish(uh, uv, N, Tout, Qsol)
            self.mode = "OCCUPIED_COMFORT"
            self.hold_left = p.replan_min - 1
            E, vT, vC = self._predict(self.T_hat, self.C_hat, Tout, Qsol, Nfc, occ)
            dU = np.abs(self.cand[:, 0] - self.uh_prev) + np.abs(self.cand[:, 1] - self.uv_prev)
            J = p.w_E * E + p.w_T * vT + p.w_C * vC + p.w_S * dU
            best = int(np.argmin(J))
            uh, uv = float(self.cand[best, 0]), float(self.cand[best, 1])
        return self._finish(uh, uv, N, Tout, Qsol)

    def _finish(self, uh, uv, N, Tout, Qsol):
        self.uh_prev, self.uv_prev = uh, uv
        self.uh_hist.append(uh)
        # egylépéses előrejelzés a következő perc becsléséhez
        z = self.z
        Hl = self.UA + z.rho_air * z.cp_air * ((1 - z.eta_hrv) * z.V_vent_max_m3_s * uv + z.V_inf_m3_s)
        self._T_pred1 = self.T_hat + 60.0 / self.Cth * (z.P_heat_max_W * self.uh_hist[0] + z.q_person_W * N
                                                        + float(Qsol[0]) + self.Qd - Hl * (self.T_hat - float(Tout[0])))
        return {"u_heat": uh, "u_vent": uv, "mode": self.mode}


# ============================================================ MQTT csomópont
class ControllerNode:
    """Feliratkozó szabályozó: telemetria -> állapotértelmezés -> döntés -> hvac_cmd."""

    def __init__(self, strategy="predictive", host=cfg.BROKER_HOST, port=cfg.BROKER_PORT,
                 client_id=None, weights: float | None = None, pred_params: cfg.PredictiveParams | None = None):
        self.host, self.port = host, port
        self.client = MQTTClient(client_id or f"hvac-controller-{strategy}", host, port)
        self.pred_params = pred_params
        self._weights = weights
        self.set_strategy(strategy)
        self.N = 0
        self.calendar = [0] * 1440
        self.forecast = None
        self.latency_ms: list[float] = []        # telemetria egyirányú késleltetése
        self.compute_ms: list[float] = []        # döntési idő
        self.lock = threading.Lock()

    def set_strategy(self, name: str):
        if name == "baseline":
            self.strategy = BaselineStrategy()
        else:
            pp = self.pred_params or cfg.PredictiveParams()
            if self._weights is not None:
                pp.w_E = self._weights
            self.strategy = PredictiveStrategy(pp)

    def _fc(self, key):
        def f(idx):
            if self.forecast is None:
                return np.zeros(len(idx))
            base = self.forecast["issued_sim_min"]
            vals = np.array(self.forecast[key]["values"])
            x = base + 15 * np.arange(len(vals))
            return np.interp(idx, x, vals)
        return f

    def _on_occ(self, t, payload):
        self.N = json.loads(payload)["occupancy"]["value"]

    def _on_cal(self, t, payload):
        self.calendar = json.loads(payload)["planned_occupancy"]

    def _on_fc(self, t, payload):
        self.forecast = json.loads(payload)

    def _on_config(self, t, payload):
        msg = json.loads(payload)
        with self.lock:
            if "strategy" in msg:
                self.set_strategy(msg["strategy"])
            if "weights" in msg and isinstance(self.strategy, PredictiveStrategy):
                self.strategy.p.w_E = cfg.PROFILES_WEIGHTS.get(msg["weights"], 1.0)

    def _on_env(self, t, payload):
        t_rx = now_ms()
        msg = json.loads(payload)
        self.latency_ms.append(t_rx - msg["wall_timestamp_utc_ms"])
        obs = {"minute": msg["sim_time_min"], "T": msg["measurements"]["temperature"]["value"],
               "C": msg["measurements"]["co2"]["value"], "N": self.N, "calendar": self.calendar,
               "Tout_fc": self._fc("temperature_out"), "Qsol_fc": self._fc("solar_gain")}
        c0 = time.perf_counter()
        with self.lock:
            d = self.strategy.decide(obs)
            alert = getattr(self.strategy, "alert", None)
        self.compute_ms.append((time.perf_counter() - c0) * 1000)
        cmd = {"seq_id": msg["seq_id"], "source_id": self.client.client_id, "strategy": self.strategy.name,
               "u_heat": round(d["u_heat"], 3), "u_vent": round(d["u_vent"], 3), "mode": d["mode"],
               "unit": "fraction_0_1", "telemetry_wall_ms": msg["wall_timestamp_utc_ms"],
               "wall_timestamp_utc_ms": now_ms()}
        self.client.publish(cfg.T_CMD, json.dumps(cmd, separators=(",", ":")), qos=1)
        if alert:
            self.client.publish(cfg.T_ALERT, json.dumps({**alert, "seq_id": msg["seq_id"],
                                "sim_time_iso": msg["sim_time_iso"], "source_id": self.client.client_id}),
                                qos=1, retain=True)

    def connect(self):
        self.client.connect()
        self.client.subscribe(cfg.T_CAL, self._on_cal)
        self.client.subscribe(cfg.T_WEATHER, self._on_fc)
        self.client.subscribe(cfg.T_OCC, self._on_occ)
        self.client.subscribe(cfg.T_CONFIG, self._on_config)
        self.client.subscribe(cfg.T_ENV, self._on_env)
        return self

    def close(self):
        self.client.disconnect()


def main():
    import argparse
    ap = argparse.ArgumentParser(description="HVAC controller (MQTT subscriber)")
    ap.add_argument("--strategy", default="predictive", choices=["baseline", "predictive"])
    ap.add_argument("--host", default=cfg.BROKER_HOST)
    ap.add_argument("--port", type=int, default=cfg.BROKER_PORT)
    a = ap.parse_args()
    node = ControllerNode(a.strategy, a.host, a.port).connect()
    print(f"[controller] strategy={a.strategy} subscribed to {cfg.T_ENV}")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        node.close()


if __name__ == "__main__":
    main()
