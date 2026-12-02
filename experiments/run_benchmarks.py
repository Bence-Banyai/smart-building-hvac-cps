"""
run_benchmarks.py - A T1–T5 verifikációs kísérletek Monte Carlo futtatója.

Minden futás a teljes MQTT adatúton megy (broker -> szabályozó -> broker -> zóna).
Ugyanaz a seed ugyanazt az időjárást, foglaltságot és mérési zajt adja mindkét
stratégiának (páros összehasonlítás).

  T1  normál téli munkanap, baseline vs. prediktív             N=30
  T2  komfort–energia Pareto-söprés (7 súly)                    N=30
  T3  zavarások: váratlan értekezlet + ablaknyitás               N=30
  T4a téves foglaltság-előrejelzés (korai érkezés)              N=30
  T4b CO2-érzékelő +250 ppm offset                              N=30
  T5a broker-kimaradás 30 szimulált percre (fail-safe)          N=30
  T5b csomagvesztés és késleltetés valós idejű (600x) üzemben    N=5 / feltétel

Használat:  python experiments/run_benchmarks.py [--quick] [--only T1,T2,...]
Kimenet:    results/*.csv, results/traces/*.csv
"""
from __future__ import annotations

import argparse
import csv
import os
import sys
import time
from multiprocessing import Pool
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
OUT = ROOT / "results"
TR = OUT / "traces"

PARETO_W = [1, 3, 10, 30, 100, 300, 1000]


def _job(kw):
    from experiments.runner import run_one
    keep = kw.pop("_keep", False)
    r = run_one(**kw, keep_records=keep)
    if keep:
        rec = r.pop("records")
        TR.mkdir(parents=True, exist_ok=True)
        name = f"{kw.get('tag','run')}_{kw['strategy']}_s{kw['seed']}.csv"
        with open(TR / name, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(rec[0].keys()))
            w.writeheader()
            w.writerows(rec)
    return r


def save(rows, name):
    OUT.mkdir(exist_ok=True)
    keys = list(rows[0].keys())
    with open(OUT / name, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=keys)
        w.writeheader()
        w.writerows(rows)
    print(f"  -> {name} ({len(rows)} rows)", flush=True)


def run_set(jobs, name, procs):
    t0 = time.time()
    with Pool(procs) as pool:
        rows = pool.map(_job, jobs, chunksize=1)
    save(rows, name)
    print(f"  {name}: {time.time() - t0:.0f} s", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--quick", action="store_true", help="N=3 gyors ellenőrzés")
    ap.add_argument("--only", default="T1,T2,T3,T4,T5a,T5b")
    ap.add_argument("--procs", type=int, default=max(1, (os.cpu_count() or 2)))
    a = ap.parse_args()
    N = 3 if a.quick else 30
    seeds = range(1, N + 1)
    only = set(a.only.split(","))
    S = ("baseline", "predictive")

    if "T1" in only:
        print("T1 normal day", flush=True)
        jobs = [dict(strategy=s, seed=k, scenario="normal", tag="T1", _keep=(k == 1)) for s in S for k in seeds]
        run_set(jobs, "T1_normal.csv", a.procs)
    if "T2" in only:
        print("T2 Pareto sweep", flush=True)
        jobs = [dict(strategy="predictive", seed=k, w_E=float(w), tag=f"T2w{w}") for w in PARETO_W for k in seeds]
        run_set(jobs, "T2_pareto.csv", a.procs)
    if "T3" in only:
        print("T3 disturbances", flush=True)
        jobs = [dict(strategy=s, seed=k, scenario="disturbance", tag="T3", _keep=(k == 1)) for s in S for k in seeds]
        run_set(jobs, "T3_disturbance.csv", a.procs)
    if "T4" in only:
        print("T4a early arrival / T4b CO2 offset", flush=True)
        jobs = [dict(strategy=s, seed=k, scenario="early", tag="T4a", _keep=(k == 1)) for s in S for k in seeds]
        run_set(jobs, "T4a_early.csv", a.procs)
        jobs = [dict(strategy=s, seed=k, scenario="normal", co2_offset=250.0, tag="T4b") for s in S for k in seeds]
        run_set(jobs, "T4b_co2offset.csv", a.procs)
    if "T5a" in only:
        print("T5a broker outage (lockstep, 30 sim-min from 10:00)", flush=True)
        jobs = [dict(strategy=s, seed=k, outage_at_min=600, outage_min=30, cmd_timeout_s=0.05, tag="T5a",
                     _keep=(k == 1)) for s in S for k in seeds]
        run_set(jobs, "T5a_outage.csv", a.procs)
    if "T5b" in only:
        print("T5b network impairment, real-time 100 ms period (600x), 07:00-17:00", flush=True)
        n5 = 2 if a.quick else 5
        conds = [("loss", L, 0, 0) for L in (0.0, 0.05, 0.10, 0.25, 0.50)] + \
                [("delay", 0.0, D, D / 2) for D in (20, 50, 80, 120)]
        jobs = []
        for kind, loss, d, j in conds:
            rules = [{"filter": "building/+/telemetry/#", "loss": loss, "delay_ms": d / 2, "jitter_ms": j / 2},
                     {"filter": "building/+/control/#", "loss": loss, "delay_ms": d / 2, "jitter_ms": j / 2}]
            for k in range(1, n5 + 1):
                jobs.append(dict(strategy="predictive", seed=k, realtime_period_s=0.1, start_min=420, end_min=1020,
                                 impairment={"rules": rules, "seed": k}, tag=f"T5b_{kind}_{loss}_{d}"))
        # valós idejű mérés: egyetlen folyamat, hogy a terhelés ne torzítsa az időzítést
        run_set(jobs, "T5b_network.csv", 1)


if __name__ == "__main__":
    main()
