"""
kpi.py - A témabejelentőben előre rögzített mutatók számítása a naplóból.

Mutatók (a "ground truth" állapotból, nem a zajos mérésből):
  E_tot_kWh      napi fűtési + ventilátor energia [kWh/nap]
  E_heat_kWh, E_fan_kWh
  oos_T_min      foglalt percek, amikor T ∉ [20.5, 22.5] °C [perc/nap]
  oos_C_min      foglalt percek, amikor CO2 > 1000 ppm [perc/nap]
  Ksh_T          komfortsértés mértéke (fokperc) [K·perc]
  sw_heat, sw_vent  beavatkozó-állapotváltások száma (|Δu| > 0.05) [db/nap]
  travel         beavatkozói út Σ|Δu_h| + Σ|Δu_v| [-]
  failsafe_min   COMM_FAILSAFE üzemben töltött percek
  cmd_loss_pct   meg nem érkezett/késett parancsok aránya [%]
  rtt_p50/p95/p99/max  szabályozási hurok fordulóideje [ms]
"""
from __future__ import annotations

import numpy as np

from .config import Comfort


def compute_kpis(records: list[dict], comfort: Comfort | None = None, window=None) -> dict:
    c = comfort or Comfort()
    r = records if window is None else [x for x in records if window[0] <= x["min"] < window[1]]
    T = np.array([x["T_true"] for x in r])
    C = np.array([x["C_true"] for x in r])
    N = np.array([x["N"] for x in r])
    uh = np.array([x["u_heat"] for x in r])
    uv = np.array([x["u_vent"] for x in r])
    occ = N > 0
    outT = occ & ((T < c.T_low) | (T > c.T_high))
    degmin = np.where(occ, np.maximum(0, c.T_low - T) + np.maximum(0, T - c.T_high), 0).sum()
    E_h = sum(x["E_heat_J"] for x in r) / 3.6e6
    E_f = sum(x["E_fan_J"] for x in r) / 3.6e6
    duh, duv = np.abs(np.diff(uh)), np.abs(np.diff(uv))
    rtt = np.array([x["rtt_ms"] for x in r if x["rtt_ms"] is not None])
    q = (lambda p: float(np.percentile(rtt, p))) if len(rtt) else (lambda p: float("nan"))
    return {
        "E_tot_kWh": E_h + E_f, "E_heat_kWh": E_h, "E_fan_kWh": E_f,
        "oos_T_min": int(outT.sum()), "oos_C_min": int((occ & (C > c.CO2_max)).sum()),
        "degmin_T": float(degmin), "T_min_occ": float(T[occ].min()) if occ.any() else float("nan"),
        "C_max_occ": float(C[occ].max()) if occ.any() else float("nan"),
        "sw_heat": int((duh > 0.05).sum()), "sw_vent": int((duv > 0.05).sum()),
        "travel": float(duh.sum() + duv.sum()),
        "failsafe_min": int(sum(1 for x in r if x["node_mode"] == "COMM_FAILSAFE")),
        "cmd_loss_pct": 100.0 * sum(1 for x in r if not x["cmd_ok"]) / max(1, len(r)),
        "rtt_p50": q(50), "rtt_p95": q(95), "rtt_p99": q(99), "rtt_max": float(rtt.max()) if len(rtt) else float("nan"),
        "occ_min": int(occ.sum()),
    }
