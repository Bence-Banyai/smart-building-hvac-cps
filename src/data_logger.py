"""
data_logger.py - Feliratkozó adatnaplózó (történeti adattár).

Minden 'building/#' és 'sim/#' üzenetet SQLite adatbázisba ír a fogadási fali
időbélyeggel együtt, így utólag a késleltetés és az állapot is visszakereshető.

  python -m src.data_logger --db results/live_log.sqlite
Lekérdezési példa:
  SELECT topic, COUNT(*) FROM messages GROUP BY topic;
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import threading
import time
from pathlib import Path

from . import config as cfg
from .mqtt_lite import MQTTClient


class DataLogger:
    def __init__(self, db_path: str, host=cfg.BROKER_HOST, port=cfg.BROKER_PORT):
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(db_path, check_same_thread=False)
        self.db.execute("""CREATE TABLE IF NOT EXISTS messages(
            id INTEGER PRIMARY KEY, topic TEXT, rx_wall_ms REAL, seq_id INTEGER,
            src_wall_ms REAL, latency_ms REAL, payload TEXT)""")
        self.db.execute("CREATE INDEX IF NOT EXISTS ix_topic ON messages(topic, seq_id)")
        self.lock = threading.Lock()
        self.client = MQTTClient(f"data-logger-{int(time.time())}", host, port)
        self.n = 0

    def _on_msg(self, topic, payload):
        rx = time.time() * 1000
        try:
            m = json.loads(payload)
        except ValueError:
            m = {}
        src = m.get("wall_timestamp_utc_ms")
        with self.lock:
            self.db.execute("INSERT INTO messages(topic, rx_wall_ms, seq_id, src_wall_ms, latency_ms, payload) "
                            "VALUES (?,?,?,?,?,?)",
                            (topic, rx, m.get("seq_id"), src, (rx - src) if src else None, payload.decode()))
            self.n += 1
            if self.n % 50 == 0:
                self.db.commit()

    def start(self):
        self.client.connect()
        self.client.subscribe("building/#", self._on_msg)
        self.client.subscribe("sim/#", self._on_msg)
        return self

    def close(self):
        with self.lock:
            self.db.commit()
        self.client.disconnect()


def main():
    ap = argparse.ArgumentParser(description="MQTT -> SQLite data logger")
    ap.add_argument("--db", default="results/live_log.sqlite")
    ap.add_argument("--host", default=cfg.BROKER_HOST)
    ap.add_argument("--port", type=int, default=cfg.BROKER_PORT)
    a = ap.parse_args()
    lg = DataLogger(a.db, a.host, a.port).start()
    print(f"[logger] writing building/# and sim/# to {a.db}")
    try:
        while True:
            time.sleep(5)
            with lg.lock:
                lg.db.commit()
    except KeyboardInterrupt:
        lg.close()


if __name__ == "__main__":
    main()
