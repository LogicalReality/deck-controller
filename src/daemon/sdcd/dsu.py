"""Cemuhook DSU (UDP) motion server for Steam Deck native IMU.

Implements the DSU protocol (v1001) over UDP on 0.0.0.0:26760 using only the
Python standard library so Cemu can read the Steam Deck's native gyroscope and
accelerometer directly without external dependencies.
"""
import errno
import json
import logging
import os
import random
import socket
import struct
import threading
import time
import zlib

from .deck import DeckInput
from .profiles.base import Battery

log = logging.getLogger("sdcd.dsu")

DSU_PORT = 26760
DSU_VERSION = 1001
DSU_MAGIC_CLIENT = b"DSUC"
DSU_MAGIC_SERVER = b"DSUS"

MSG_VERSION = 0x100000
MSG_PORTS_INFO = 0x100001
MSG_PAD_DATA = 0x100002

SLOT_STATE_DISCONNECTED = 0
SLOT_STATE_CONNECTED = 2
MODEL_NONE = 0
MODEL_FULL_GYRO = 2
CONN_NONE = 0
CONN_BLUETOOTH = 2

SUBSCRIBER_TIMEOUT_S = 5.0
MIN_SEND_INTERVAL_S = 0.0035  # allow native 250 Hz (4 ms) Steam Deck IMU reports
PEERS_PATH = "/run/sdcd-dsu-peers.json"
PEER_MAX_AGE_S = 21600.0  # 6 hours; /run clears automatically on reboot
RECONNECT_PROBE_S = 2.0   # brief wakeup window for clients like Cemu 2.6 without retry timers

# Steam Deck IMU raw scale factors
ACCEL_LSB_PER_G = 16384.0
GYRO_LSB_PER_DEG_S = 16.384
GYRO_DEADZONE = 8       # raw LSB (~0.49 deg/s) to eliminate micro-jitter at rest
ACCEL_SMOOTH_DELTA = 0x1FF

# Axis sign calibration multipliers (matching kmicki/SteamDeckGyroDSU):
#   accel -> (ax from d.ax, ay from d.az, az from d.ay)
#   gyro  -> (pitch from d.gx, yaw from d.gz, roll from d.gy)
ACCEL_SIGN = (-1.0, -1.0, 1.0)
GYRO_SIGN = (1.0, -1.0, 1.0)


def _detect_lan_ipv4s() -> list[str]:
    """Return candidate non-loopback IPv4 addresses on this host (stdlib only)."""
    found: list[str] = []

    def _add(ip: str | None):
        if ip and not ip.startswith("127.") and ip != "0.0.0.0" and ip not in found:
            found.append(ip)

    # 1. Kernel routing table probe (UDP connect sends no packets)
    for probe in ("8.8.8.8", "192.168.1.1", "10.0.0.1"):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect((probe, 80))
            _add(s.getsockname()[0])
        except OSError:
            pass
        finally:
            s.close()

    # 2. Direct interface IPv4 lookup via SIOCGIFADDR (works without default gateway)
    try:
        import fcntl

        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            for _, ifname in socket.if_nameindex():
                if ifname == "lo":
                    continue
                try:
                    req = struct.pack("256s", ifname[:15].encode("ascii", errors="ignore"))
                    res = fcntl.ioctl(s.fileno(), 0x8915, req)  # SIOCGIFADDR
                    _add(socket.inet_ntoa(res[20:24]))
                except OSError:
                    continue
        finally:
            s.close()
    except Exception:
        pass

    return found


def battery_to_dsu_code(battery: Battery) -> int:
    """Convert a Battery status into a Cemuhook DSU battery byte."""
    if battery.charging:
        return 0xEF if battery.percent >= 95 else 0xEE
    if battery.percent >= 90:
        return 0x05
    if battery.percent >= 60:
        return 0x04
    if battery.percent >= 30:
        return 0x03
    if battery.percent >= 10:
        return 0x02
    return 0x01


class DsuServer:
    """Minimal Cemuhook DSU v1001 UDP server exposing the Steam Deck IMU on slot 0."""

    def __init__(
        self,
        mac: bytes = b"\x00" * 6,
        battery: Battery | None = None,
        host: str = "0.0.0.0",
        port: int = DSU_PORT,
        peers_path: str | None = PEERS_PATH,
    ):
        self.host = host
        self.port = port
        self.bound_host = host
        self.peers_path = peers_path
        self.mac = mac[:6].ljust(6, b"\x00")
        self.server_id = random.randint(1, 0xFFFFFFFF)
        self._battery_code = battery_to_dsu_code(battery or Battery())
        self._sock: socket.socket | None = None
        self._stop_ev = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._subscribers: dict[tuple[str, int], float] = {}
        self._confirmed_peers: set[tuple[str, int]] = set()
        self._packet_num = 0
        self._last_send = 0.0
        self._accel_smooth: list[float] | None = None

    def set_battery(self, battery: Battery):
        self._battery_code = battery_to_dsu_code(battery)

    def _load_recent_peers(self) -> list[tuple[str, int]]:
        if not self.peers_path:
            return []
        try:
            with open(self.peers_path, "r", encoding="utf-8") as f:
                raw = json.load(f)
        except (OSError, ValueError):
            return []
        if not isinstance(raw, list):
            return []
        cutoff = time.time() - PEER_MAX_AGE_S
        peers: list[tuple[str, int]] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            ip = item.get("ip")
            port = item.get("port")
            ts = item.get("ts", 0)
            if (
                isinstance(ip, str)
                and isinstance(port, int)
                and 0 < port <= 65535
                and isinstance(ts, (int, float))
                and ts >= cutoff
                and (ip, port) not in peers
            ):
                peers.append((ip, port))
        return peers[:4]

    def _record_peer(self, addr: tuple[str, int]):
        if not self.peers_path:
            return
        now = time.time()
        peers = [p for p in self._load_recent_peers() if p != addr]
        entries = [{"ip": addr[0], "port": addr[1], "ts": now}] + [
            {"ip": p[0], "port": p[1], "ts": now} for p in peers[:3]
        ]
        tmp_path = f"{self.peers_path}.tmp"
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(entries, f)
            os.replace(tmp_path, self.peers_path)
        except OSError:
            pass

    def _wake_recent_peers(self):
        sock = self._sock
        if sock is None:
            return
        peers = self._load_recent_peers()
        if not peers:
            return
        probe_until = time.monotonic() + RECONNECT_PROBE_S
        info_pkt = self._build_packet(MSG_PORTS_INFO, self._slot_header(0) + b"\x00")
        with self._lock:
            for addr in peers:
                self._subscribers.setdefault(addr, probe_until)
        for addr in peers:
            try:
                sock.sendto(info_pkt, addr)
            except OSError:
                pass
        log.info(
            "Sent DSU wakeup probe to %d recent client(s): %s",
            len(peers),
            ", ".join(f"{ip}:{p}" for ip, p in peers),
        )

    def start(self):
        if self._sock is not None:
            return
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        bound_host = self.host
        try:
            sock.bind((self.host, self.port))
        except OSError as e:
            bound = False
            if e.errno == errno.EADDRINUSE and self.host in ("0.0.0.0", ""):
                # Coexist with local-only DSU daemons (e.g. SteamDeckGyroDSU on 127.0.0.1:26760)
                for lan_ip in _detect_lan_ipv4s():
                    try:
                        sock.bind((lan_ip, self.port))
                        bound_host = lan_ip
                        bound = True
                        log.info(
                            "DSU 0.0.0.0:%d busy (e.g. SteamDeckGyroDSU on 127.0.0.1); "
                            "bound LAN address %s:%d instead",
                            self.port,
                            lan_ip,
                            self.port,
                        )
                        break
                    except OSError:
                        continue
            if not bound:
                log.warning(
                    "DSU server failed to bind %s:%d: %s "
                    "(if SteamDeckGyroDSU is bound to 0.0.0.0, stop sdgyrodsu.service)",
                    self.host,
                    self.port,
                    e,
                )
                sock.close()
                return
        sock.settimeout(0.5)
        self.bound_host = bound_host
        self._sock = sock
        self._stop_ev.clear()
        self._thread = threading.Thread(target=self._recv_loop, daemon=True, name="dsu-server")
        self._thread.start()
        log.info("DSU motion server listening on %s:%d (MAC=%s)", bound_host, self.port, self.mac.hex(":"))
        self._wake_recent_peers()

    def stop(self):
        self._stop_ev.set()
        sock = self._sock
        self._sock = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        t = self._thread
        self._thread = None
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=1.5)
        with self._lock:
            self._subscribers.clear()
            self._confirmed_peers.clear()
        self._accel_smooth = None

    def _build_packet(self, msg_type: int, payload: bytes) -> bytes:
        body_len = 4 + len(payload)
        buf = bytearray(16 + body_len)
        struct.pack_into("<4sHHIII", buf, 0, DSU_MAGIC_SERVER, DSU_VERSION, body_len, 0, self.server_id, msg_type)
        buf[20:] = payload
        crc = zlib.crc32(buf) & 0xFFFFFFFF
        struct.pack_into("<I", buf, 8, crc)
        return bytes(buf)

    def _slot_header(self, slot: int) -> bytes:
        if slot == 0:
            return struct.pack(
                "<BBBB6sB",
                0,
                SLOT_STATE_CONNECTED,
                MODEL_FULL_GYRO,
                CONN_BLUETOOTH,
                self.mac,
                self._battery_code,
            )
        return struct.pack(
            "<BBBB6sB",
            slot & 0xFF,
            SLOT_STATE_DISCONNECTED,
            MODEL_NONE,
            CONN_NONE,
            b"\x00" * 6,
            0x00,
        )

    def _handle_packet(self, data: bytes, addr: tuple[str, int]):
        if len(data) < 20 or data[:4] != DSU_MAGIC_CLIENT:
            return
        _, _, length, crc, _ = struct.unpack_from("<4sHHII", data, 0)
        total = 16 + length
        if length < 4 or len(data) < total:
            return
        check = bytearray(data[:total])
        check[8:12] = b"\x00\x00\x00\x00"
        if (zlib.crc32(check) & 0xFFFFFFFF) != crc:
            return

        msg_type = struct.unpack_from("<I", data, 16)[0]
        sock = self._sock
        if sock is None:
            return

        if msg_type == MSG_VERSION:
            # 16 header + 4 msg_type + 2 version + 2 zero pad = 24 bytes (matches Cemu VersionResponse)
            pkt = self._build_packet(MSG_VERSION, struct.pack("<HH", DSU_VERSION, 0))
            try:
                sock.sendto(pkt, addr)
            except OSError:
                pass

        elif msg_type == MSG_PORTS_INFO:
            if len(data) < 24:
                return
            count = struct.unpack_from("<i", data, 20)[0]
            count = max(0, min(count, 4, len(data) - 24))
            for i in range(count):
                slot = data[24 + i]
                # 16 header + 4 msg_type + 11 slot header + 1 zero byte = 32 bytes total
                pkt = self._build_packet(MSG_PORTS_INFO, self._slot_header(slot) + b"\x00")
                try:
                    sock.sendto(pkt, addr)
                except OSError:
                    pass

        elif msg_type == MSG_PAD_DATA:
            if len(data) < 28:
                return
            flags = data[20]
            slot = data[21]
            mac = data[22:28]
            subscribe_all = flags == 0
            subscribe_slot = bool(flags & 1) and slot == 0
            subscribe_mac = bool(flags & 2) and mac == self.mac
            if subscribe_all or subscribe_slot or subscribe_mac:
                is_new = False
                with self._lock:
                    self._subscribers[addr] = time.monotonic() + SUBSCRIBER_TIMEOUT_S
                    if addr not in self._confirmed_peers:
                        self._confirmed_peers.add(addr)
                        is_new = True
                if is_new:
                    log.info("DSU subscriber connected: %s:%d", addr[0], addr[1])
                    self._record_peer(addr)

    def _recv_loop(self):
        while not self._stop_ev.is_set():
            sock = self._sock
            if sock is None:
                return
            try:
                data, addr = sock.recvfrom(1024)
            except socket.timeout:
                continue
            except OSError as e:
                if self._stop_ev.is_set() or e.errno in (errno.EBADF, errno.ENOTSOCK):
                    return
                continue
            self._handle_packet(data, addr)

    def _smooth_accel(self, raw_x: int, raw_y: int, raw_z: int) -> tuple[float, float, float]:
        if self._accel_smooth is None:
            self._accel_smooth = [float(raw_x), float(raw_y), float(raw_z)]
            return self._accel_smooth[0], self._accel_smooth[1], self._accel_smooth[2]
        out = self._accel_smooth
        for i, curr in enumerate((raw_x, raw_y, raw_z)):
            if abs(curr - out[i]) < ACCEL_SMOOTH_DELTA:
                out[i] = out[i] * 0.95 + float(curr) * 0.05
            else:
                out[i] = float(curr)
        return out[0], out[1], out[2]

    def _build_pad_data_packet(self, d: DeckInput, packet_num: int) -> bytes:
        # 80-byte payload after 20-byte header+msg_type -> 100 bytes total
        payload = bytearray(80)
        payload[0:11] = self._slot_header(0)
        payload[11] = 1  # connected
        struct.pack_into("<I", payload, 12, packet_num & 0xFFFFFFFF)
        # Neutral analog sticks at payload offsets 20..23 (packet offsets 40..43)
        payload[20] = 128
        payload[21] = 128
        payload[22] = 128
        payload[23] = 128

        ts_us = time.monotonic_ns() // 1000
        sax, say, saz = self._smooth_accel(d.ax, d.ay, d.az)
        ax = (sax / ACCEL_LSB_PER_G) * ACCEL_SIGN[0]
        ay = (saz / ACCEL_LSB_PER_G) * ACCEL_SIGN[1]
        az = (say / ACCEL_LSB_PER_G) * ACCEL_SIGN[2]

        gx = 0 if -GYRO_DEADZONE < d.gx < GYRO_DEADZONE else d.gx
        gy = 0 if -GYRO_DEADZONE < d.gy < GYRO_DEADZONE else d.gy
        gz = 0 if -GYRO_DEADZONE < d.gz < GYRO_DEADZONE else d.gz
        pitch = (gx / GYRO_LSB_PER_DEG_S) * GYRO_SIGN[0]
        yaw = (gz / GYRO_LSB_PER_DEG_S) * GYRO_SIGN[1]
        roll = (gy / GYRO_LSB_PER_DEG_S) * GYRO_SIGN[2]

        # Payload offset 48: u64 timestamp_us; offset 56: 3f accel; offset 68: 3f gyro
        struct.pack_into("<Q", payload, 48, ts_us)
        struct.pack_into("<3f", payload, 56, ax, ay, az)
        struct.pack_into("<3f", payload, 68, pitch, yaw, roll)
        return self._build_packet(MSG_PAD_DATA, bytes(payload))

    def update(self, state: DeckInput):
        """Broadcast IMU sample to active DSU subscribers (throttled to <= 250 Hz)."""
        sock = self._sock
        if sock is None:
            return
        now = time.monotonic()
        if now - self._last_send < MIN_SEND_INTERVAL_S:
            return
        with self._lock:
            if not self._subscribers:
                return
            expired = [addr for addr, exp in self._subscribers.items() if exp <= now]
            for addr in expired:
                del self._subscribers[addr]
                self._confirmed_peers.discard(addr)
            if not self._subscribers:
                return
            targets = list(self._subscribers.keys())
            pkt_num = self._packet_num
            self._packet_num = (self._packet_num + 1) & 0xFFFFFFFF
            self._last_send = now

        pkt = self._build_pad_data_packet(state, pkt_num)
        for addr in targets:
            try:
                sock.sendto(pkt, addr)
            except OSError:
                pass
