"""
run_demo.py - A teljes rendszer indítása egy paranccsal (élő bemutatóhoz).

Elindítja külön folyamatokban: broker (ha nincs --external-broker), zóna-szimulátor
(600x gyorsítás, végtelen napismétlés), szabályozó, adatnaplózó, műszerfal.

  python run_demo.py                      # saját broker a 1883-as porton
  python run_demo.py --external-broker    # pl. docker compose up -d mosquitto után
Műszerfal: http://localhost:8050   Leállítás: Ctrl+C
"""
import argparse
import subprocess
import sys
import time

ap = argparse.ArgumentParser()
ap.add_argument("--external-broker", action="store_true")
ap.add_argument("--port", type=int, default=1883)
ap.add_argument("--period", type=float, default=0.1, help="wall seconds per simulated minute")
ap.add_argument("--strategy", default="predictive", choices=["baseline", "predictive"])
ap.add_argument("--start", type=float, default=5.0, help="start hour of the simulated day")
ap.add_argument("--seed", type=int, default=1)
a = ap.parse_args()

py = sys.executable
P = ["--port", str(a.port)]
procs = []
if not a.external_broker:
    procs.append(subprocess.Popen([py, "-m", "src.broker", "--port", str(a.port)]))
    time.sleep(0.8)
procs.append(subprocess.Popen([py, "-m", "src.dashboard", *P]))
procs.append(subprocess.Popen([py, "-m", "src.data_logger", *P]))
procs.append(subprocess.Popen([py, "-m", "src.controllers", "--strategy", a.strategy, *P]))
time.sleep(1.0)
procs.append(subprocess.Popen([py, "-m", "src.zone_sim", *P, "--period", str(a.period), "--start", str(a.start),
                               "--seed", str(a.seed), "--loop"]))
print("Dashboard: http://localhost:8050  (Ctrl+C to stop)")
try:
    while True:
        time.sleep(1)
except KeyboardInterrupt:
    for p in procs:
        p.terminate()
