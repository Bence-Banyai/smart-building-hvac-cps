"""
broker.py - Könnyűsúlyú MQTT 3.1.1 közvetítő (broker) hálózati hibainjektálással.

A broker a projekt "közvetítő infrastruktúra" eleme. Eclipse Mosquitto helyett
is használható (a protokoll azonos), előnye, hogy beépített, reprodukálható
hálózatminőség-rontást tud injektálni a továbbított üzenetekre:
  * csomagvesztés (valószínűség témakörönként),
  * többletkésleltetés és ingadozás (jitter, normális eloszlás),
  * teljes broker-kimaradás adott időtartamra.

Vezérlés: JSON üzenet a  $broker/impairment  témára, pl.
  {"rules":[{"filter":"building/+/control/#","loss":0.1,"delay_ms":20,"jitter_ms":10}],
   "outage_s": 0, "seed": 1}
Az ilyen üzeneteket a broker nem továbbítja.

Indítás:  python -m src.broker --port 1883
"""
from __future__ import annotations

import argparse
import asyncio
import json
import random
import struct
import threading
import time
from dataclasses import dataclass, field

try:
    from .mqtt_lite import (CONNACK, CONNECT, DISCONNECT, PINGREQ, PINGRESP, PUBACK, PUBLISH,
                            SUBACK, SUBSCRIBE, UNSUBACK, UNSUBSCRIBE, encode_remaining_length,
                            encode_str, topic_matches)
except ImportError:  # közvetlen futtatás
    from mqtt_lite import (CONNACK, CONNECT, DISCONNECT, PINGREQ, PINGRESP, PUBACK, PUBLISH,
                           SUBACK, SUBSCRIBE, UNSUBACK, UNSUBSCRIBE, encode_remaining_length,
                           encode_str, topic_matches)

IMPAIR_TOPIC = "$broker/impairment"


@dataclass
class Session:
    client_id: str
    writer: asyncio.StreamWriter
    subs: dict = field(default_factory=dict)  # filter -> qos
    pid: int = 0

    def next_pid(self) -> int:
        self.pid = self.pid % 65535 + 1
        return self.pid


@dataclass
class ImpairRule:
    filter: str
    loss: float = 0.0
    delay_ms: float = 0.0
    jitter_ms: float = 0.0


class Broker:
    def __init__(self, host: str = "127.0.0.1", port: int = 1883, verbose: bool = False):
        self.host, self.port, self.verbose = host, port, verbose
        self.sessions: dict[str, Session] = {}
        self.retained: dict[str, bytes] = {}
        self.rules: list[ImpairRule] = []
        self.outage_until = 0.0
        self.rng = random.Random(0)
        self.stats = {"in": 0, "out": 0, "dropped": 0, "delayed": 0}
        self.loop: asyncio.AbstractEventLoop | None = None
        self._server = None
        self._ready = threading.Event()

    # -- hibainjektálás -------------------------------------------------------------
    def set_impairment(self, rules=None, outage_s: float = 0.0, seed: int | None = None):
        self.rules = [ImpairRule(**r) for r in (rules or [])]
        self.outage_until = time.monotonic() + outage_s if outage_s > 0 else 0.0
        if seed is not None:
            self.rng.seed(seed)

    def _impair(self, topic: str):
        """(eldobás?, késleltetés[s]) a témára érvényes első szabály szerint."""
        if self.outage_until and time.monotonic() < self.outage_until:
            return True, 0.0
        for r in self.rules:
            if topic_matches(r.filter, topic):
                if r.loss and self.rng.random() < r.loss:
                    return True, 0.0
                d = r.delay_ms + (self.rng.gauss(0, r.jitter_ms) if r.jitter_ms else 0.0)
                return False, max(0.0, d) / 1000.0
        return False, 0.0

    # -- továbbítás --------------------------------------------------------------------
    def _deliver(self, sess: Session, topic: str, payload: bytes, qos: int, retain: bool = False):
        flags = (qos << 1) | (1 if retain else 0)
        var = encode_str(topic)
        if qos:
            var += struct.pack("!H", sess.next_pid())
        body = var + payload
        try:
            sess.writer.write(bytes([(PUBLISH << 4) | flags]) + encode_remaining_length(len(body)) + body)
            self.stats["out"] += 1
        except Exception:
            pass

    def route(self, topic: str, payload: bytes, retain: bool):
        if retain:
            if payload:
                self.retained[topic] = payload
            else:
                self.retained.pop(topic, None)
        for sess in list(self.sessions.values()):
            for filt, sqos in sess.subs.items():
                if topic_matches(filt, topic):
                    drop, delay = self._impair(topic)
                    if drop:
                        self.stats["dropped"] += 1
                    elif delay > 0:
                        self.stats["delayed"] += 1
                        self.loop.call_later(delay, self._deliver, sess, topic, payload, min(1, sqos))
                    else:
                        self._deliver(sess, topic, payload, min(1, sqos))
                    break

    # -- kapcsolatkezelés -----------------------------------------------------------
    async def _read_packet(self, reader: asyncio.StreamReader):
        hdr = (await reader.readexactly(1))[0]
        mult, length = 1, 0
        while True:
            b = (await reader.readexactly(1))[0]
            length += (b & 0x7F) * mult
            if not b & 0x80:
                break
            mult *= 128
        body = await reader.readexactly(length) if length else b""
        return hdr >> 4, hdr & 0x0F, body

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        sock = writer.get_extra_info("socket")
        if sock is not None:
            import socket as _s
            sock.setsockopt(_s.IPPROTO_TCP, _s.TCP_NODELAY, 1)
        sess = None
        try:
            ptype, _, body = await self._read_packet(reader)
            if ptype != CONNECT:
                writer.close()
                return
            plen = struct.unpack("!H", body[:2])[0]
            idx = 2 + plen + 1 + 1 + 2  # protokollnév, szint, flagek, keepalive
            cid_len = struct.unpack("!H", body[idx:idx + 2])[0]
            cid = body[idx + 2: idx + 2 + cid_len].decode() or f"anon-{id(writer)}"
            old = self.sessions.get(cid)
            if old:
                old.writer.close()
            sess = Session(cid, writer)
            self.sessions[cid] = sess
            writer.write(bytes([CONNACK << 4, 2, 0, 0]))
            if self.verbose:
                print(f"[broker] connect {cid}")
            while True:
                ptype, flags, body = await self._read_packet(reader)
                if ptype == PUBLISH:
                    qos = (flags >> 1) & 3
                    retain = bool(flags & 1)
                    tlen = struct.unpack("!H", body[:2])[0]
                    topic = body[2:2 + tlen].decode()
                    idx = 2 + tlen
                    if qos:
                        pid = body[idx:idx + 2]
                        idx += 2
                        writer.write(bytes([PUBACK << 4, 2]) + pid)
                    payload = body[idx:]
                    self.stats["in"] += 1
                    if topic == IMPAIR_TOPIC:
                        cfg = json.loads(payload or b"{}")
                        self.set_impairment(cfg.get("rules"), cfg.get("outage_s", 0.0), cfg.get("seed"))
                        continue
                    self.route(topic, payload, retain)
                elif ptype == SUBSCRIBE:
                    pid = body[:2]
                    idx, granted = 2, []
                    new_filters = []
                    while idx < len(body):
                        flen = struct.unpack("!H", body[idx:idx + 2])[0]
                        filt = body[idx + 2: idx + 2 + flen].decode()
                        q = body[idx + 2 + flen] & 3
                        idx += 3 + flen
                        sess.subs[filt] = q
                        granted.append(min(q, 1))
                        new_filters.append(filt)
                    writer.write(bytes([SUBACK << 4]) + encode_remaining_length(2 + len(granted)) + pid + bytes(granted))
                    for t, p in list(self.retained.items()):
                        if any(topic_matches(f, t) for f in new_filters):
                            self._deliver(sess, t, p, 1, retain=True)
                elif ptype == UNSUBSCRIBE:
                    pid = body[:2]
                    idx = 2
                    while idx < len(body):
                        flen = struct.unpack("!H", body[idx:idx + 2])[0]
                        sess.subs.pop(body[idx + 2: idx + 2 + flen].decode(), None)
                        idx += 2 + flen
                    writer.write(bytes([UNSUBACK << 4, 2]) + pid)
                elif ptype == PINGREQ:
                    writer.write(bytes([PINGRESP << 4, 0]))
                elif ptype == DISCONNECT:
                    break
                # PUBACK a kliensektől: QoS 1 nyugta, nincs teendő
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        finally:
            if sess and self.sessions.get(sess.client_id) is sess:
                del self.sessions[sess.client_id]
            try:
                writer.close()
            except Exception:
                pass

    async def serve(self):
        self.loop = asyncio.get_running_loop()
        self._server = await asyncio.start_server(self.handle, self.host, self.port)
        self.port = self._server.sockets[0].getsockname()[1]
        self._ready.set()
        async with self._server:
            await self._server.serve_forever()

    def start_in_thread(self) -> "Broker":
        """Háttérszálban indítja a brokert (kísérletekhez, tesztekhez). port=0: szabad port."""
        threading.Thread(target=lambda: asyncio.run(self.serve()), daemon=True, name="broker").start()
        self._ready.wait(5)
        return self


def main():
    ap = argparse.ArgumentParser(description="Lightweight MQTT 3.1.1 broker with impairment injection")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=1883)
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()
    b = Broker(a.host, a.port, a.verbose)
    print(f"[broker] MQTT 3.1.1 listening on {a.host}:{a.port}")
    try:
        asyncio.run(b.serve())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
