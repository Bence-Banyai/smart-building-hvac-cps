# Okosépület fűtés- és szellőzésszabályozás – komfort vs. energia (Ipar 4.0 CPS)

Egy szimulált irodai zóna (50 m², 150 m³) csatolt hőmérséklet- és CO₂-modellje, MQTT publish/subscribe
adatúttal, két szabályozási stratégiával (A: hiszterézises baseline, B: foglaltság- és időjárás-tudatos
prediktív MPC + igényvezérelt szellőzés), hibainjektálással és statisztikai verifikációval.
Hajdu Csaba témaajánlatai közül a **22. téma** (Épületek), kiegészítve a 07. téma hálózatminőség-vizsgálatával.

## Gyors indítás

```bash
python -m pip install -r requirements.txt      # numpy, scipy, pandas, matplotlib, pytest
python run_demo.py                             # broker + zóna + szabályozó + naplózó + műszerfal
# böngésző: http://localhost:8050
```

Mosquitto-val (a saját broker helyett):

```bash
docker compose up -d
python run_demo.py --external-broker
```

## Kísérletek reprodukálása

```bash
python -m pytest -q tests                       # 10 automatizált verifikációs teszt
python experiments/run_benchmarks.py            # T1–T5 (N=30), ~15 perc + T5b valós idejű ~45 perc
python experiments/run_benchmarks.py --quick    # gyors ellenőrzés (N=3)
python experiments/analyze_results.py           # statisztika (results/summary.json) + ábrák (docs/figures)
```

Minden kísérlet a teljes MQTT adatúton fut (zóna → broker → szabályozó → broker → zóna).
Azonos seed = azonos időjárás, foglaltság és mérési zaj mindkét stratégiánál (páros összehasonlítás).

## Szerkezet

| Fájl | Szerep |
|---|---|
| `src/mqtt_lite.py` | szabványos MQTT 3.1.1 kliens (QoS 0/1, retained, wildcard) – függőség nélkül |
| `src/broker.py` | MQTT 3.1.1 broker hálózati hibainjektálással (`$broker/impairment`) |
| `src/zone_sim.py` | fizikai zóna (RC hőmodell + CO₂-mérleg), érzékelők, beavatkozók, fail-safe watchdog |
| `src/profiles.py` | napi időjárás-, napsugárzás- és foglaltsági profilok (seed-determinisztikus) |
| `src/controllers.py` | A és B stratégia, feliratkozó szabályozó csomópont |
| `src/kpi.py` | előre rögzített mutatók (energia, komfortpercek, kapcsolásszám, késleltetés) |
| `src/data_logger.py` | MQTT → SQLite naplózó |
| `src/dashboard.py` | élő webes műszerfal, stratégiaváltás, hibainjektáló gombok |
| `experiments/` | Monte Carlo futtató, statisztikai kiértékelés |
| `tests/` | pytest verifikáció (R1–R8 követelmények) |
| `docs/diagrams/` | architektúra, DFD, SysML BDD/IBD, UML szekvencia- és állapotgép (Graphviz forrás + SVG) |

## MQTT témák

| Téma | Publikáló → feliratkozó | Tartalom |
|---|---|---|
| `building/zone01/telemetry/environment` | zóna → szabályozó, naplózó | T [degC], CO₂ [ppm], σ, seq_id, sim/fali időbélyeg |
| `building/zone01/telemetry/occupancy` | létszámszámláló → szabályozó | N [fő] |
| `building/zone01/weather/forecast` (retained) | időjárás-szolgáltatás → szabályozó | T_out, napsugárzás 4 h előre |
| `building/zone01/schedule/calendar` (retained) | naptár → szabályozó | tervezett létszám percenként |
| `building/zone01/control/hvac_cmd` | szabályozó → zóna | u_h, u_v ∈ [0,1], üzemmód, seq_id |
| `building/zone01/status/actuator` | zóna → műszerfal | alkalmazott beavatkozás, REMOTE/COMM_FAILSAFE |
| `building/zone01/alerts/anomaly` (retained) | szabályozó → műszerfal | ablaknyitás-gyanú |
| `building/zone01/operator/config` | műszerfal → szabályozó, zóna | stratégia, súlyprofil, hibainjektálás |
| `sim/zone01/groundtruth` | szimulátor → kiértékelés | valós állapot (a szabályozó NEM látja) |

## Licenc
MIT
