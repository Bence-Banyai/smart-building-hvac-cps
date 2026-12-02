"""
mqtt_lite.py - Minimális, szabványos MQTT 3.1.1 kliens (OASIS MQTT v3.1.1).

A kliens tetszőleges MQTT 3.1.1-kompatibilis brokerrel együttműködik
(pl. Eclipse Mosquitto, vagy a projekt saját broker.py modulja).
Külső függőség nélkül készült, hogy a rendszer csomagtelepítés nélkül is
reprodukálható legyen. Támogatott: CONNECT/CONNACK, PUBLISH QoS 0/1,
PUBACK, SUBSCRIBE/SUBACK, PINGREQ/PINGRESP, DISCONNECT, retained üzenetek,
'+' és '#' helyettesítő karakterek.
"""
from __future__ import annotations

import socket
import struct
import threading
import time
from typing import Callable, Optional

# --- csomagtípusok -----------------------------------------------------------
CONNECT, CONNACK, PUBLISH, PUBACK = 1, 2, 3, 4
SUBSCRIBE, SUBACK, UNSUBSCRIBE, UNSUBACK = 8, 9, 10, 11
PINGREQ, PINGRESP, DISCONNECT = 12, 13, 14


def encode_remaining_length(n: int) -> bytes:
    out = bytearray()
    while True:
        byte = n % 128
        n //= 128
        if n > 0:
            byte |= 0x80
        out.append(byte)
        if n == 0:
            return bytes(out)


def encode_str(s: str) -> bytes:
    b = s.encode("utf-8")
    return struct.pack("!H", len(b)) + b


def topic_matches(filt: str, topic: str) -> bool:
    """MQTT témaszűrő illesztése ('+' egy szint, '#' a maradék)."""
    f_parts = filt.split("/")
    t_parts = topic.split("/")
    for i, fp in enumerate(f_parts):
        if fp == "#":
            return True
        if i >= len(t_parts):
            return False
        if fp != "+" and fp != t_parts[i]:
            return False
    return len(f_parts) == len(t_parts)


def recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("socket closed")
        buf.extend(chunk)
    return bytes(buf)


def read_packet(sock: socket.socket):
    """Egy teljes MQTT csomag beolvasása: (típus, flagek, törzs)."""
    hdr = recv_exact(sock, 1)[0]
    mult, length = 1, 0
    while True:
        b = recv_exact(sock, 1)[0]
        length += (b & 0x7F) * mult
        if not b & 0x80:
            break
        mult *= 128
    body = recv_exact(sock, length) if length else b""
    return hdr >> 4, hdr & 0x0F, body


class MQTTClient:
    """Szálbiztos, blokkolásmentes callback-alapú MQTT 3.1.1 kliens."""

    def __init__(self, client_id: str, host: str = "127.0.0.1", port: int = 1883,
                 keepalive: int = 30):
        self.client_id = client_id
        self.host, self.port, self.keepalive = host, port, keepalive
        self.sock: Optional[socket.socket] = None
        self._send_lock = threading.Lock()
        self._pid = 0
        self._handlers: list[tuple[str, Callable[[str, bytes], None]]] = []
        self._connected = threading.Event()
        self._suback = threading.Event()
        self._running = False
        self.on_disconnect: Optional[Callable[[], None]] = None
        self.stats = {"tx": 0, "rx": 0, "puback": 0}

    # -- kapcsolat --------------------------------------------------------------
    def connect(self, timeout: float = 5.0):
        self.sock = socket.create_connection((self.host, self.port), timeout=timeout)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.sock.settimeout(None)
        var = encode_str("MQTT") + bytes([4, 0x02]) + struct.pack("!H", self.keepalive)
        payload = encode_str(self.client_id)
        body = var + payload
        self._send(bytes([CONNECT << 4]) + encode_remaining_length(len(body)) + body)
        self._running = True
        threading.Thread(target=self._reader, daemon=True, name=f"mqtt-rx-{self.client_id}").start()
        threading.Thread(target=self._pinger, daemon=True, name=f"mqtt-ping-{self.client_id}").start()
        if not self._connected.wait(timeout):
            raise TimeoutError("CONNACK not received")
        return self

    def disconnect(self):
        if self.sock and self._running:
            self._running = False
            try:
                self._send(bytes([DISCONNECT << 4, 0]))
                self.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            self.sock.close()

    # -- API ----------------------------------------------------------------------
    def subscribe(self, topic_filter: str, handler: Callable[[str, bytes], None], qos: int = 1,
                  timeout: float = 5.0):
        self._handlers.append((topic_filter, handler))
        pid = self._next_pid()
        body = struct.pack("!H", pid) + encode_str(topic_filter) + bytes([qos])
        self._suback.clear()
        self._send(bytes([(SUBSCRIBE << 4) | 0x02]) + encode_remaining_length(len(body)) + body)
        self._suback.wait(timeout)

    def publish(self, topic: str, payload: bytes | str, qos: int = 1, retain: bool = False):
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        flags = (qos << 1) | (1 if retain else 0)
        var = encode_str(topic)
        if qos > 0:
            var += struct.pack("!H", self._next_pid())
        body = var + payload
        self._send(bytes([(PUBLISH << 4) | flags]) + encode_remaining_length(len(body)) + body)
        self.stats["tx"] += 1

    # -- belső ----------------------------------------------------------------------
    def _next_pid(self) -> int:
        self._pid = self._pid % 65535 + 1
        return self._pid

    def _send(self, data: bytes):
        with self._send_lock:
            self.sock.sendall(data)

    def _pinger(self):
        while self._running:
            time.sleep(self.keepalive / 2)
            if self._running:
                try:
                    self._send(bytes([PINGREQ << 4, 0]))
                except OSError:
                    return

    def _reader(self):
        try:
            while self._running:
                ptype, flags, body = read_packet(self.sock)
                if ptype == CONNACK:
                    if body[1] != 0:
                        raise ConnectionError(f"CONNACK refused rc={body[1]}")
                    self._connected.set()
                elif ptype == SUBACK:
                    self._suback.set()
                elif ptype == PUBACK:
                    self.stats["puback"] += 1
                elif ptype == PUBLISH:
                    qos = (flags >> 1) & 0x03
                    tlen = struct.unpack("!H", body[:2])[0]
                    topic = body[2:2 + tlen].decode("utf-8")
                    idx = 2 + tlen
                    if qos > 0:
                        pid = body[idx:idx + 2]
                        idx += 2
                        self._send(bytes([PUBACK << 4, 2]) + pid)
                    payload = body[idx:]
                    self.stats["rx"] += 1
                    for filt, h in list(self._handlers):
                        if topic_matches(filt, topic):
                            try:
                                h(topic, payload)
                            except Exception as exc:  # a kezelő hibája ne állítsa le a klienst
                                print(f"[{self.client_id}] handler error on {topic}: {exc!r}")
        except (ConnectionError, OSError):
            pass
        finally:
            was_running = self._running
            self._running = False
            if was_running and self.on_disconnect:
                self.on_disconnect()
