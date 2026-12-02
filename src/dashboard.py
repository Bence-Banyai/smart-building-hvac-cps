"""
dashboard.py - Élő operátori műszerfal (feliratkozó + megjelenítés + operátori beavatkozás).

Külső függőség nélküli webes felület (Python http.server + böngészőben rajzolt
grafikonok). Feliratkozik a zóna telemetriájára, a parancsokra, a riasztásokra és
a szimulátor kiértékelő (ground truth) témájára; a gombok az operator/config
témára, illetve a broker $broker/impairment témájára publikálnak.

  python -m src.dashboard --http 8050     ->  http://localhost:8050
"""
from __future__ import annotations

import argparse
import json
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np

from . import config as cfg
from .mqtt_lite import MQTTClient

STATE = {"truth": deque(maxlen=1440), "alerts": deque(maxlen=20), "lat": deque(maxlen=600),
         "strategy": "?", "weights": "balanced", "last_cmd": {}, "kpi": {}}
LOCK = threading.Lock()
CLIENT: MQTTClient | None = None


def _kpis():
    tr = list(STATE["truth"])
    if not tr:
        return {}
    c = cfg.Comfort()
    occ = [x for x in tr if x["N"] > 0]
    sw = sum(1 for a, b in zip(tr, tr[1:]) if abs(a["u_heat"] - b["u_heat"]) > 0.05)
    lat = np.array(STATE["lat"]) if STATE["lat"] else np.array([np.nan])
    return {"E_kWh": round(sum(x["E_heat_J"] + x["E_fan_J"] for x in tr) / 3.6e6, 2),
            "oosT": sum(1 for x in occ if not c.T_low <= x["T_true"] <= c.T_high),
            "oosC": sum(1 for x in occ if x["C_true"] > c.CO2_max), "sw": sw,
            "lat_p50": round(float(np.nanpercentile(lat, 50)), 2), "lat_p99": round(float(np.nanpercentile(lat, 99)), 2)}


def on_truth(t, p):
    m = json.loads(p)
    with LOCK:
        if STATE["truth"] and m["min"] < STATE["truth"][-1]["min"]:
            STATE["truth"].clear()          # új nap indult
        STATE["truth"].append(m)


def on_cmd(t, p):
    m = json.loads(p)
    with LOCK:
        STATE["last_cmd"] = m
        STATE["strategy"] = m.get("strategy", "?")
        STATE["lat"].append(time.time() * 1000 - m["telemetry_wall_ms"])


def on_alert(t, p):
    with LOCK:
        STATE["alerts"].appendleft(json.loads(p))


PAGE = r"""<!doctype html><html lang="hu"><head><meta charset="utf-8"><title>HVAC CPS – zone01</title>
<style>
body{font-family:system-ui,Segoe UI,Arial;margin:0;background:#f4f5f7;color:#1d2330}
header{background:#1d2330;color:#fff;padding:10px 18px;display:flex;justify-content:space-between;align-items:center}
.wrap{display:grid;grid-template-columns:1fr 300px;gap:12px;padding:12px}
.card{background:#fff;border-radius:8px;padding:10px 12px;box-shadow:0 1px 2px #0002}
canvas{width:100%;height:190px}
.kpis{display:grid;grid-template-columns:1fr 1fr;gap:8px}
.k{background:#f4f5f7;border-radius:6px;padding:6px 8px}.k b{font-size:20px;display:block}
button{margin:3px 2px;padding:6px 9px;border:1px solid #889;border-radius:5px;background:#fff;cursor:pointer}
button:hover{background:#e8ecf5}.mode{font-weight:700;font-size:16px}
small{color:#556}
</style></head><body>
<header><div><b>Okosépület HVAC CPS</b> · zone01 · MQTT élő műszerfal</div><div id="clock"></div></header>
<div class="wrap"><div>
<div class="card"><small>Belső hőmérséklet [°C] — folytonos: valós (szimulált), pontok: mért; sáv: komfort 20,5–22,5 °C</small><canvas id="cT"></canvas></div>
<div class="card"><small>CO₂-koncentráció [ppm] — határ: 1000 ppm; szaggatott: létszám [fő]</small><canvas id="cC"></canvas></div>
<div class="card"><small>Beavatkozók [0–1] — folytonos: fűtés u<sub>h</sub>, szaggatott: szellőzés u<sub>v</sub></small><canvas id="cU"></canvas></div>
</div><div>
<div class="card"><div>Stratégia: <span class="mode" id="strat">–</span></div><div>Üzemmód: <span class="mode" id="mode">–</span></div>
<div>Csomópont: <span id="node">–</span></div></div>
<div class="card kpis">
<div class="k"><small>Energia ma</small><b id="kE">–</b>kWh</div><div class="k"><small>T sávon kívül</small><b id="kT">–</b>perc</div>
<div class="k"><small>CO₂ &gt; 1000</small><b id="kC">–</b>perc</div><div class="k"><small>Fűtés-kapcsolás</small><b id="kS">–</b>db</div>
<div class="k"><small>Hurok p50</small><b id="kL">–</b>ms</div><div class="k"><small>Hurok p99</small><b id="kL9">–</b>ms</div></div>
<div class="card"><b>Stratégia</b><br><button onclick="cfg({strategy:'baseline'})">A: hiszterézises</button><button onclick="cfg({strategy:'predictive'})">B: prediktív</button><br>
<b>Súlyprofil (B)</b><br><button onclick="cfg({weights:'comfort'})">Komfort</button><button onclick="cfg({weights:'balanced'})">Kiegyensúlyozott</button><button onclick="cfg({weights:'eco'})">Eco</button></div>
<div class="card"><b>Hibainjektálás</b><br><button onclick="cfg({inject:'window',duration_min:15})">Ablak nyitása 15'</button>
<button onclick="cfg({inject:'meeting',persons:8,duration_min:45})">Váratlan értekezlet +8</button>
<button onclick="cfg({inject:'co2_offset',ppm:250})">CO₂-szenzor +250 ppm</button>
<button onclick="post('/impair',{outage_s:4})">Broker-kimaradás 4 s</button>
<button onclick="post('/impair',{rules:[{filter:'building/#',loss:0.25}]})">25% csomagvesztés</button>
<button onclick="post('/impair',{})">Hálózat helyreállítása</button></div>
<div class="card"><b>Riasztások</b><div id="al"><small>nincs</small></div></div>
</div></div>
<script>
function post(u,b){fetch(u,{method:'POST',body:JSON.stringify(b)})}
function cfg(b){post('/config',b)}
function plot(id,series,ymin,ymax,band,hline){const c=document.getElementById(id),d=devicePixelRatio||1;
 c.width=c.clientWidth*d;c.height=c.clientHeight*d;const g=c.getContext('2d');g.scale(d,d);const W=c.clientWidth,H=c.clientHeight,L=38,B=18;
 const X=m=>L+(W-L-26)*m/1440,Y=v=>4+(H-B-4)*(1-(v-ymin)/(ymax-ymin));g.font='11px system-ui';g.fillStyle='#556';
 for(let h=0;h<=24;h+=3){g.fillText(String(h).padStart(2,'0')+':00',X(h*60)-14,H-4);g.strokeStyle='#eee';g.beginPath();g.moveTo(X(h*60),4);g.lineTo(X(h*60),H-B);g.stroke()}
 for(let i=0;i<=4;i++){const v=ymin+(ymax-ymin)*i/4;g.fillText(v.toFixed(v<10?1:0),2,Y(v)+4)}
 if(band){g.fillStyle='#dfe9df';g.fillRect(L,Y(band[1]),W-L-26,Y(band[0])-Y(band[1]))}
 if(hline){g.strokeStyle='#a33';g.setLineDash([2,3]);g.beginPath();g.moveTo(L,Y(hline));g.lineTo(W-26,Y(hline));g.stroke();g.setLineDash([])}
 for(const s of series){g.strokeStyle=s.c;g.fillStyle=s.c;g.lineWidth=s.w||1.6;g.setLineDash(s.dash||[]);
  if(s.dots){for(const p of s.d)g.fillRect(X(p[0])-1,Y(p[1])-1,2,2)}else{g.beginPath();s.d.forEach((p,i)=>i?g.lineTo(X(p[0]),Y(p[1])):g.moveTo(X(p[0]),Y(p[1])));g.stroke()}}
 g.setLineDash([])}
async function tick(){const r=await fetch('/data');const s=await r.json();const t=s.truth;
 if(t.length){const last=t[t.length-1];document.getElementById('clock').textContent='szimulált idő '+String(Math.floor(last.min/60)).padStart(2,'0')+':'+String(last.min%60).padStart(2,'0');
 plot('cT',[{d:t.map(x=>[x.min,x.T_meas]),c:'#8899bb',dots:1},{d:t.map(x=>[x.min,x.T_true]),c:'#1d2330',w:2}],15,24,[20.5,22.5]);
 plot('cC',[{d:t.map(x=>[x.min,x.C_true]),c:'#1d2330',w:2},{d:t.map(x=>[x.min,400+x.N*80]),c:'#777',dash:[5,4]}],400,1600,null,1000);
 plot('cU',[{d:t.map(x=>[x.min,x.u_heat]),c:'#b0402a',w:2},{d:t.map(x=>[x.min,x.u_vent]),c:'#2a5db0',dash:[6,4],w:2}],0,1.05);
 document.getElementById('mode').textContent=last.ctrl_mode;document.getElementById('node').textContent=last.node_mode;}
 document.getElementById('strat').textContent=s.strategy;const k=s.kpi;
 if(k.E_kWh!==undefined){kE.textContent=k.E_kWh;kT.textContent=k.oosT;kC.textContent=k.oosC;kS.textContent=k.sw;kL.textContent=k.lat_p50;kL9.textContent=k.lat_p99}
 al.innerHTML=s.alerts.length?s.alerts.map(a=>'<div><small>'+a.sim_time_iso.slice(11,16)+'</small> '+a.type+'</div>').join(''):'<small>nincs</small>'}
setInterval(tick,400);tick();
</script></body></html>"""


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        b = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        if self.path.startswith("/data"):
            with LOCK:
                d = {"truth": list(STATE["truth"]), "alerts": list(STATE["alerts"]),
                     "strategy": STATE["strategy"], "kpi": _kpis()}
            self._send(200, json.dumps(d))
        else:
            self._send(200, PAGE, "text/html")

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)) or 0) or b"{}"
        if self.path == "/config":
            CLIENT.publish(cfg.T_CONFIG, body, qos=1)
        elif self.path == "/impair":
            CLIENT.publish("$broker/impairment", body, qos=1)
        self._send(200, "{}")


def main():
    global CLIENT
    ap = argparse.ArgumentParser(description="Live HVAC dashboard")
    ap.add_argument("--host", default=cfg.BROKER_HOST)
    ap.add_argument("--port", type=int, default=cfg.BROKER_PORT)
    ap.add_argument("--http", type=int, default=8050)
    a = ap.parse_args()
    CLIENT = MQTTClient(f"dashboard-{int(time.time())}", a.host, a.port).connect()
    CLIENT.subscribe(cfg.T_TRUTH, on_truth)
    CLIENT.subscribe(cfg.T_CMD, on_cmd)
    CLIENT.subscribe(cfg.T_ALERT, on_alert)
    print(f"[dashboard] http://localhost:{a.http}")
    ThreadingHTTPServer(("0.0.0.0", a.http), H).serve_forever()


if __name__ == "__main__":
    main()
