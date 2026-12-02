"""
config.py - Fizikai épületparaméterek, érzékelő- és beavatkozómodellek,
komfortküszöbök, MQTT-témakörök és szabályozási súlyok.

Minden szám mellett szerepel a mértékegység. A paraméterek egy tipikus,
közepes hőszigetelésű, egyzónás irodahelyiség (50 m², 3 m belmagasság)
mérnöki becslései; a forrásokat és feltételezéseket a jelentés 3. fejezete
tárgyalja.
"""
from dataclasses import dataclass, field

# ---------------------------------------------------------------- MQTT
BROKER_HOST = "127.0.0.1"
BROKER_PORT = 1883
ZONE = "zone01"
T_ENV = f"building/{ZONE}/telemetry/environment"
T_OCC = f"building/{ZONE}/telemetry/occupancy"
T_WEATHER = f"building/{ZONE}/weather/forecast"
T_CAL = f"building/{ZONE}/schedule/calendar"
T_CMD = f"building/{ZONE}/control/hvac_cmd"
T_STATE = f"building/{ZONE}/status/actuator"
T_ALERT = f"building/{ZONE}/alerts/anomaly"
T_CONFIG = f"building/{ZONE}/operator/config"
T_TRUTH = f"sim/{ZONE}/groundtruth"          # csak kiértékeléshez, a szabályozó NEM iratkozik fel
T_RUNCTL = f"sim/{ZONE}/runcontrol"


@dataclass
class ZoneParams:
    # geometria
    floor_area_m2: float = 50.0
    volume_m3: float = 150.0
    # termikus modell (egycsomópontos RC-modell)
    C_th_J_per_K: float = 1.5e6        # effektív hőkapacitás (levegő + berendezés + belső felületek)
    UA_W_per_K: float = 55.0           # burok hőátbocsátás (falak, ablak)
    P_heat_max_W: float = 4000.0       # fűtőteljesítmény
    heat_deadtime_s: float = 120.0     # fűtőtest felfutási holtidő
    # légtechnika
    V_vent_max_m3_s: float = 0.10      # max. gépi légcsere (360 m³/h, 2.4 1/h)
    V_inf_m3_s: float = 0.0083         # természetes infiltráció (0.2 1/h)
    eta_hrv: float = 0.30              # hővisszanyerés hatásfoka
    P_fan_max_W: float = 180.0         # ventilátor teljesítmény 100%-on (affinitás: ~u^3)
    V_window_m3_s: float = 0.25        # nyitott ablak légcseréje
    # levegő
    rho_air: float = 1.2               # kg/m³
    cp_air: float = 1005.0             # J/(kg K)
    # benntartózkodók
    q_person_W: float = 90.0           # érzékelhető hőleadás / fő (irodai munka)
    g_person_m3_s: float = 5.0e-6      # CO2-kibocsátás / fő (≈0.005 L/s)
    C_out_ppm: float = 420.0           # külső CO2
    # numerika
    dt_s: float = 10.0                 # belső integrációs lépés
    Ts_s: float = 60.0                 # szimulált mintavételi periódus


@dataclass
class SensorParams:
    T_noise_std: float = 0.20          # °C, digitális hőmérő
    T_quant: float = 0.1               # °C
    C_noise_std: float = 25.0          # ppm, NDIR CO2-érzékelő
    C_quant: float = 1.0               # ppm
    C_tau_s: float = 30.0              # s, érzékelő időállandó (diffúziós kamra)
    C_offset_ppm: float = 0.0          # kalibrációs hiba (hibainjektáláshoz)


@dataclass
class Comfort:
    T_low: float = 20.5                # °C, foglalt időszak (EN 16798-1 II. kat. tél)
    T_high: float = 22.5
    CO2_max: float = 1000.0            # ppm
    T_frost: float = 16.0              # °C, állagvédelem nem foglalt időben


@dataclass
class BaselineParams:
    comfort_start_h: float = 7.0       # fix időprogram: 07:00-tól komfort
    comfort_end_h: float = 18.0
    T_on: float = 20.8
    T_off: float = 21.8
    setback_on: float = 16.5
    setback_off: float = 17.5
    co2_on: float = 950.0
    co2_off: float = 750.0


@dataclass
class PredictiveParams:
    horizon_min: int = 60
    replan_min: int = 5               # újratervezési periódus foglalt időben [perc]
    uh_grid: tuple = (0.0, 0.2, 0.4, 0.6, 0.8, 1.0)
    uv_grid: tuple = (0.0, 0.15, 0.3, 0.45, 0.6, 0.75, 0.9, 1.0)
    T_ref_low: float = 20.8            # belső (szigorított) komfortsáv a zaj miatt
    T_ref_high: float = 22.0
    co2_ref: float = 900.0
    w_E: float = 10.0                  # energia súlya [1/kWh]
    w_T: float = 4.0                   # hőmérsékleti sértés súlya [1/(K² min)]
    w_C: float = 2.0                   # CO2 sértés súlya [1/((100 ppm)² min)]
    w_S: float = 1.0                  # beavatkozó-változás súlya
    setback_T: float = 16.5
    preheat_margin: float = 1.15
    ewma_alpha: float = 0.25
    window_slope_K_per_min: float = -0.15   # T-meredekség küszöb (önmagában: 1,5x; CO2-vel: 0,5x)
    window_co2_slope_ppm_per_min: float = -25.0
    window_pause_min: int = 10


PROFILES_WEIGHTS = {  # komfort-energia súlyprofilok (műszerfalról választható)
    "eco": 150.0, "balanced": 10.0, "comfort": 2.0,
}


@dataclass
class FailSafe:
    missed_limit: int = 3              # ennyi kimaradt parancs után COMM_FAILSAFE
    uh_max: float = 0.4
    T_on: float = 19.0
    T_off: float = 20.0
    uv: float = 0.3


@dataclass
class SimConfig:
    zone: ZoneParams = field(default_factory=ZoneParams)
    sensor: SensorParams = field(default_factory=SensorParams)
    comfort: Comfort = field(default_factory=Comfort)
    failsafe: FailSafe = field(default_factory=FailSafe)
