"""
test_hvac_cps.py - Automatizált verifikációs tesztek (pytest).

Lefedett követelmények:
  R1  MQTT adatút: témaillesztés, kézbesítés, retained üzenet
  R2  fizikai modell: analitikus állandósult állapotok (hő- és CO2-mérleg)
  R3  jelátalakítók: fűtési holtidő, telítés, mérési zaj szórása
  R4  adat eredete: az üzenetek mértékegységet, bizonytalanságot, seq_id-t, időbélyeget hordoznak
  R5  időzítés: a szabályozási hurok fordulóidejének p99 értéke < 50 ms
  R6  fail-safe: 3 kimaradt parancs után COMM_FAILSAFE, u_h <= 0.4; helyreállás után REMOTE
  R7  zárt hurok: a prediktív szabályozó egy normál napon a komfortsávban tart
  R8  anomália: ablaknyitás-riasztás publikálása
"""
import json
import sys
import threading
import time
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src import config as cfg  # noqa: E402
from src.broker import Broker  # noqa: E402
from src.mqtt_lite import MQTTClient, topic_matches  # noqa: E402
from src.zone_sim import ZonePhysics  # noqa: E402
from experiments.runner import get_broker, run_one  # noqa: E402


@pytest.fixture(scope="module")
def broker():
    return get_broker()


# ---------------------------------------------------------------- R1
def test_topic_matching():
    assert topic_matches("building/+/telemetry/#", "building/zone01/telemetry/environment")
    assert topic_matches("building/#", "building/zone01/control/hvac_cmd")
    assert not topic_matches("building/+/control", "building/zone01/control/hvac_cmd")
    assert not topic_matches("sim/#", "building/zone01")


def test_pubsub_roundtrip_and_retained(broker):
    got, ev = [], threading.Event()
    sub = MQTTClient("t-sub", port=broker.port).connect()
    sub.subscribe("test/+/x", lambda t, p: (got.append(p), ev.set()))
    pub = MQTTClient("t-pub", port=broker.port).connect()
    pub.publish("test/a/x", b"hello", qos=1)
    assert ev.wait(2) and got == [b"hello"]
    pub.publish("test/ret", b"R", retain=True)
    time.sleep(0.05)
    late = []
    s2 = MQTTClient("t-late", port=broker.port).connect()
    s2.subscribe("test/ret", lambda t, p: late.append(p))
    time.sleep(0.1)
    assert late == [b"R"]
    for c in (sub, pub, s2):
        c.disconnect()


# ---------------------------------------------------------------- R2
def test_thermal_steady_state():
    p = cfg.ZoneParams()
    z = ZonePhysics(p, cfg.SensorParams(), seed=0, T0=10.0)
    for _ in range(60 * 48):                       # 48 óra, állandó 50% fűtés
        z.step(0.5, 0.0, 0.0, 0.0, 0, 0, 60)
    H = p.UA_W_per_K + p.rho_air * p.cp_air * p.V_inf_m3_s
    assert z.T == pytest.approx(0.5 * p.P_heat_max_W / H, abs=0.05)


def test_co2_steady_state():
    p = cfg.ZoneParams()
    z = ZonePhysics(p, cfg.SensorParams(), seed=0, T0=21.0)
    for _ in range(60 * 6):
        z.step(0.0, 0.6, 21.0, 0.0, 6, 0, 60)
    Q = p.V_inf_m3_s + 0.6 * p.V_vent_max_m3_s
    assert z.C == pytest.approx(p.C_out_ppm + p.g_person_m3_s * 6 * 1e6 / Q, rel=0.01)


# ---------------------------------------------------------------- R3
def test_heater_deadtime_and_saturation():
    z = ZonePhysics(cfg.ZoneParams(), cfg.SensorParams(), seed=0)
    z.step(5.0, -1.0, 0, 0, 0, 0, 60)               # telítés: 5 -> 1
    assert z.uh_applied == 0.0                      # 60 s után még nem hat (holtidő 120 s)
    z.step(1.0, 0, 0, 0, 0, 0, 60)
    assert z.uh_applied == 1.0                      # 120 s után hat, telített értéken


def test_sensor_noise_statistics():
    s = cfg.SensorParams()
    z = ZonePhysics(cfg.ZoneParams(), s, seed=3, T0=21.0, C0=800)
    T = np.array([z.measure()[0] for _ in range(4000)])
    assert T.std() == pytest.approx(s.T_noise_std, rel=0.1)
    assert abs(T.mean() - 21.0) < 0.02


# ---------------------------------------------------------------- R4, R5, R7
def test_message_schema_and_latency(broker):
    msgs = []
    mon = MQTTClient("t-schema", port=broker.port).connect()
    mon.subscribe(cfg.T_ENV, lambda t, p: msgs.append(json.loads(p)))
    r = run_one("predictive", seed=11, start_min=420, end_min=720)
    mon.disconnect()
    m = msgs[-1]
    for key in ("seq_id", "source_id", "sim_time_iso", "wall_timestamp_utc_ms", "sampling_period_sim_s"):
        assert key in m
    assert m["measurements"]["temperature"]["unit"] == "degC"
    assert m["measurements"]["co2"]["unit"] == "ppm"
    assert "uncertainty_std" in m["measurements"]["co2"]
    assert r["cmd_loss_pct"] == 0.0
    assert r["rtt_p99"] < 50.0                     # R5 időzítési követelmény


def test_closed_loop_comfort_predictive():
    r = run_one("predictive", seed=5)
    assert r["oos_T_min"] <= 15                     # foglalt időben legfeljebb 15 perc sávon kívül
    assert r["oos_C_min"] <= 5
    assert r["failsafe_min"] == 0


# ---------------------------------------------------------------- R6
def test_failsafe_entry_and_recovery():
    r = run_one("predictive", seed=2, start_min=540, end_min=660, outage_at_min=570, outage_min=20,
                cmd_timeout_s=0.05, keep_records=True)
    rec = r["records"]
    lost = [x for x in rec if not x["cmd_ok"]]
    assert len(lost) >= 3
    first_lost = lost[0]["min"]
    by_min = {x["min"]: x for x in rec}
    # az első kimaradás + 2 percben még REMOTE (utolsó parancs tartása), a 3.-nál COMM_FAILSAFE
    assert by_min[first_lost + 1]["node_mode"] == "REMOTE"
    assert by_min[first_lost + 2]["node_mode"] == "COMM_FAILSAFE"
    fs = [x for x in rec if x["node_mode"] == "COMM_FAILSAFE"]
    assert all(x["u_heat"] <= cfg.FailSafe().uh_max + 1e-9 for x in fs)
    assert rec[-1]["node_mode"] == "REMOTE"          # helyreállás a kapcsolat után


# ---------------------------------------------------------------- R8
def test_window_alert(broker):
    alerts = []
    mon = MQTTClient("t-alert", port=broker.port).connect()
    mon.subscribe(cfg.T_ALERT, lambda t, p: alerts.append(json.loads(p)))
    run_one("predictive", seed=1, scenario="disturbance", start_min=0, end_min=990)
    time.sleep(0.1)
    mon.disconnect()
    assert any(a["type"] == "WINDOW_OPEN_SUSPECTED" and "15:3" in a["sim_time_iso"] for a in alerts)
