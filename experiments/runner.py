"""
runner.py - Egy kísérleti futás végrehajtása a TELJES MQTT adatúton.

Minden futás: broker (közös) <- ZoneNode (publikál) -> ControllerNode (feliratkozik,
dönt, parancsot publikál) -> ZoneNode (beavatkozik). A mutatók a zóna naplójából
számolódnak, a késleltetés a valódi hálózati fali időből.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src import config as cfg  # noqa: E402
from src.broker import Broker  # noqa: E402
from src.controllers import ControllerNode  # noqa: E402
from src.kpi import compute_kpis  # noqa: E402
from src.mqtt_lite import MQTTClient  # noqa: E402
from src.zone_sim import ZoneNode  # noqa: E402

_BROKER = None


def get_broker() -> Broker:
    global _BROKER
    if _BROKER is None:
        _BROKER = Broker(port=0).start_in_thread()
    return _BROKER


def run_one(strategy: str, seed: int, scenario: str = "normal", w_E: float | None = None,
            co2_offset: float = 0.0, impairment: dict | None = None, realtime_period_s: float | None = None,
            start_min: int = 0, end_min: int = 1440, cmd_timeout_s: float = 0.5, outage_at_min: int | None = None,
            outage_min: int = 0, keep_records: bool = False, tag: str = "",
            pred_overrides: dict | None = None) -> dict:
    b = get_broker()
    b.set_impairment(None)
    sim = cfg.SimConfig()
    sim.sensor.C_offset_ppm = co2_offset
    uid = f"{strategy}-{seed}-{scenario}-{tag}-{time.monotonic_ns()}"
    pp = cfg.PredictiveParams(**(pred_overrides or {}))
    ctrl = ControllerNode(strategy, port=b.port, client_id=f"ctrl-{uid}", weights=w_E, pred_params=pp).connect()
    zone = ZoneNode(seed, scenario, port=b.port, sim=sim, client_id=f"zone-{uid}").connect()
    if impairment:
        b.set_impairment(impairment.get("rules"), 0.0, impairment.get("seed", seed))
    if outage_at_min is not None:
        # broker-kimaradás: a megadott szimulált percben indul, outage_min percig tart
        orig_pub = zone._pub
        state = {"armed": True}

        def pub_hook(topic, obj, retain=False):
            if state["armed"] and topic == cfg.T_ENV and obj["seq_id"] == outage_at_min:
                period = realtime_period_s or cmd_timeout_s
                b.set_impairment(None, outage_s=outage_min * period)
                state["armed"] = False
            orig_pub(topic, obj, retain)
        zone._pub = pub_hook
    t0 = time.perf_counter()
    rec = zone.run(start_min=start_min, end_min=end_min, realtime_period_s=realtime_period_s,
                   cmd_timeout_s=cmd_timeout_s, publish_truth=False)
    wall = time.perf_counter() - t0
    b.set_impairment(None)
    k = compute_kpis(rec)
    import numpy as np
    lat = np.array(ctrl.latency_ms) if ctrl.latency_ms else np.array([np.nan])
    k.update({"strategy": strategy, "seed": seed, "scenario": scenario, "w_E": w_E, "co2_offset": co2_offset,
              "wall_s": wall, "tele_lat_p50": float(np.nanpercentile(lat, 50)),
              "tele_lat_p99": float(np.nanpercentile(lat, 99)),
              "compute_ms_p99": float(np.percentile(ctrl.compute_ms, 99)) if ctrl.compute_ms else float("nan"),
              "tag": tag})
    if keep_records:
        k["records"] = rec
    zone.close()
    ctrl.close()
    return k


if __name__ == "__main__":
    for s in ("baseline", "predictive"):
        r = run_one(s, 1)
        print(json.dumps({k: (round(v, 2) if isinstance(v, float) else v) for k, v in r.items()}, ensure_ascii=False))
