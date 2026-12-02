"""
profiles.py - Napi terhelési profilok generálása (1 perces felbontás, 1440 minta).

Kimenetek (mind numpy tömb, hossz = 1440):
  T_out        valós külső hőmérséklet [°C]
  T_out_fc     időjárás-előrejelzés [°C] (torzítással és zajjal)
  Q_sol        napsugárzási hőnyereség a zónában [W]
  N_occ        tényleges létszám [fő]
  N_cal        naptár szerinti (tervezett) létszám [fő]
  window       ablak nyitva (0/1)

Forgatókönyvek (scenario):
  "normal"      T1/T2: normál téli munkanap
  "disturbance" T3: váratlan értekezlet (11:00, +8 fő, 45 perc) és ablaknyitás (15:30, 15 perc)
  "early"       T4a: a dolgozók 1.5 órával a naptár előtt érkeznek
A véletlen elemek a seed-ből determinisztikusan állnak elő (reprodukálhatóság).
"""
from __future__ import annotations

import numpy as np

MIN_PER_DAY = 1440


def _calendar() -> np.ndarray:
    t = np.arange(MIN_PER_DAY) / 60.0
    n = np.zeros(MIN_PER_DAY)
    n[(t >= 8) & (t < 17)] = 6
    n[(t >= 12) & (t < 13)] = 3
    n[(t >= 14) & (t < 15)] = 9          # tervezett értekezlet 3 vendéggel
    return n


def make_day(seed: int, scenario: str = "normal") -> dict:
    rng = np.random.default_rng(seed)
    t = np.arange(MIN_PER_DAY) / 60.0

    # --- külső hőmérséklet: napi ciklus + napi eltolás + AR(1) zaj ---------------
    offset = rng.normal(0.0, 1.0)
    base = 1.5 + offset + 3.5 * np.cos(2 * np.pi * (t - 15.0) / 24.0)
    ar = np.zeros(MIN_PER_DAY)
    e = rng.normal(0, 0.03, MIN_PER_DAY)
    for k in range(1, MIN_PER_DAY):
        ar[k] = 0.995 * ar[k - 1] + e[k]
    T_out = base + ar
    # előrejelzés: szisztematikus torzítás + lassú hiba
    fc_bias = rng.normal(0.0, 0.7)
    T_out_fc = base + fc_bias

    # --- napsugárzás (déli ablak, felhőzet) -------------------------------------
    cloud = rng.uniform(0.3, 1.0)
    sol = np.clip(np.sin(np.pi * (t - 7.5) / 9.0), 0, None)
    sol[(t < 7.5) | (t > 16.5)] = 0
    Q_sol = 800.0 * cloud * sol

    # --- foglaltság --------------------------------------------------------------
    N_cal = _calendar()
    shift_h = -1.5 if scenario == "early" else 0.0
    n = np.zeros(MIN_PER_DAY)
    for _ in range(6):                     # 6 állandó dolgozó
        arr = np.clip(rng.normal(8.0 + shift_h, 0.25), 7.0 + shift_h, 9.0 + shift_h)
        dep = np.clip(rng.normal(17.0, 0.33), 16.0, 18.0)
        present = (t >= arr) & (t < dep)
        if rng.random() < 0.6:             # ebédszünet a házon kívül
            l0 = rng.uniform(11.75, 12.5)
            present &= ~((t >= l0) & (t < l0 + rng.uniform(0.5, 0.9)))
        n += present
    m0 = 14.0 + rng.normal(0, 5 / 60)      # értekezlet vendégei
    m1 = m0 + 1.0 + rng.normal(0, 5 / 60)
    n += 3 * ((t >= m0) & (t < m1))
    window = np.zeros(MIN_PER_DAY)
    if scenario == "disturbance":
        n += 8 * ((t >= 11.0) & (t < 11.75))
        window[(t >= 15.5) & (t < 15.75)] = 1
    return {"T_out": T_out, "T_out_fc": T_out_fc, "Q_sol": Q_sol,
            "N_occ": n.astype(int), "N_cal": N_cal.astype(int), "window": window.astype(int)}
