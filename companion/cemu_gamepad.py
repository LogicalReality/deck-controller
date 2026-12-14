#!/usr/bin/env python3
"""Cross-platform PC companion for Deck Controller Wii U GamePad mode (Cemu).

Streams Cemu's secondary GamePad window over H.264 fMP4 (/stream.mp4) or MJPEG
(/stream.mjpg) on :17893, receives low-latency UDP touch events (:17894) from
the Steam Deck, and keeps the Deck service informed via periodic heartbeats.
"""
from __future__ import annotations

import argparse
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import os
import signal
import socket
import struct
import sys
import threading
import time
import urllib.error
import urllib.request

_COMPANION_DIR = os.path.dirname(os.path.abspath(__file__))
if _COMPANION_DIR not in sys.path:
    sys.path.insert(0, _COMPANION_DIR)

from audio_streamer import (
    DEFAULT_AUDIO_PORT,
    DEFAULT_SAMPLE_RATE,
    GamePadAudioStreamer,
    find_audio_device,
    list_input_devices,
    sounddevice_available,
)
from backends import GamePadBackend, WindowTarget, create_backend
from deck_sync import sync_deck_and_check_bt
from video_encoder import H264ProbeResult, probe_h264_encoder

DECK_HTTP_PORT = 17892
DSU_PORT = 26760
DEFAULT_STREAM_PORT = 17893
DEFAULT_TOUCH_PORT = 17894
HEARTBEAT_INTERVAL_S = 3.0
KEEPALIVE_INTERVAL_S = 1.0

TOUCH_ACTIONS = {0: "down", 1: "move", 2: "up"}


def _config_path() -> str:
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
        return os.path.join(base, "DeckController", "companion.json")
    return os.path.join(os.path.expanduser("~"), ".config", "deck-controller", "companion.json")


def _load_config() -> dict:
    path = _config_path()
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_config(updates: dict) -> None:
    path = _config_path()
    cfg = _load_config()
    cfg.update(updates)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
    except OSError:
        pass


def load_saved_deck_ip() -> str | None:
    ip = str(_load_config().get("deck_ip", "")).strip()
    return ip or None


def save_deck_ip(ip: str) -> None:
    _save_config({"deck_ip": ip})


def ping_deck(ip: str, timeout: float = 0.6) -> bool:
    url = f"http://{ip}:{DECK_HTTP_PORT}/ping"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.status == 200 and resp.read(16).strip() == b"ok"
    except Exception:
        return False


def _local_ipv4_candidates() -> list[str]:
    ips: set[str] = set()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            ips.add(s.getsockname()[0])
        finally:
            s.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            addr = info[4][0]
            if not addr.startswith("127.") and not addr.startswith("169.254."):
                ips.add(addr)
    except OSError:
        pass
    return sorted(ips)


def get_local_ip_for_target(target_ip: str) -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((target_ip, DECK_HTTP_PORT))
        return s.getsockname()[0]
    except OSError:
        candidates = _local_ipv4_candidates()
        return candidates[0] if candidates else "127.0.0.1"
    finally:
        s.close()


def discover_steam_deck(explicit_ip: str | None = None) -> str:
    """Locate the Steam Deck IPv4 running deck-controller on :17892."""
    if explicit_ip:
        try:
            resolved = socket.gethostbyname(explicit_ip.strip())
        except OSError:
            resolved = explicit_ip.strip()
        if not ping_deck(resolved, timeout=1.5):
            print(f"[!] Warning: Steam Deck at {resolved}:{DECK_HTTP_PORT} did not answer /ping yet; continuing.")
        save_deck_ip(resolved)
        return resolved

    saved = load_saved_deck_ip()
    if saved and ping_deck(saved, timeout=0.8):
        print(f"[OK] Found Steam Deck via saved config: {saved}")
        return saved

    try:
        mdns_ip = socket.gethostbyname("steamdeck.local")
        if mdns_ip and ping_deck(mdns_ip, timeout=0.9):
            print(f"[OK] Found Steam Deck via steamdeck.local: {mdns_ip}")
            save_deck_ip(mdns_ip)
            return mdns_ip
    except OSError:
        pass

    print("[*] Scanning local LAN for Steam Deck (:17892/ping)...")
    subnets: list[ipaddress.IPv4Network] = []
    seen_nets: set[str] = set()
    for local_ip in _local_ipv4_candidates():
        try:
            net = ipaddress.IPv4Network(f"{local_ip}/24", strict=False)
            key = str(net)
            if key not in seen_nets:
                seen_nets.add(key)
                subnets.append(net)
        except ValueError:
            continue

    hosts = [str(h) for net in subnets for h in net.hosts()]
    local_set = set(_local_ipv4_candidates())
    hosts = [h for h in hosts if h not in local_set]

    if hosts:
        with ThreadPoolExecutor(max_workers=64) as pool:
            futs = {pool.submit(ping_deck, ip, 0.4): ip for ip in hosts}
            for fut in as_completed(futs):
                ip = futs[fut]
                try:
                    if fut.result():
                        print(f"[OK] Found Steam Deck via LAN scan: {ip}")
                        save_deck_ip(ip)
                        return ip
                except Exception:
                    continue

    raise RuntimeError(
        "Could not auto-detect Steam Deck on :17892. "
        "Ensure deck-controller.service is running on your Deck or pass --deck-ip <IP>."
    )


def post_deck_json(deck_ip: str, path: str, payload: dict | None = None, timeout: float = 2.0) -> bool:
    url = f"http://{deck_ip}:{DECK_HTTP_PORT}{path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else b""
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= resp.status < 300
    except Exception:
        return False


# ---------------- Interactive Arrow-Key Codec Selector ----------------

def _enable_windows_ansi() -> bool:
    if sys.platform != "win32":
        return True
    try:
        import ctypes

        k32 = ctypes.windll.kernel32
        handle = k32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = ctypes.c_uint32(0)
        if k32.GetConsoleMode(handle, ctypes.byref(mode)):
            k32.SetConsoleMode(handle, mode.value | 0x0004)
            return True
    except Exception:
        pass
    return False


def _read_nav_key() -> str:
    """Read a single navigation keypress: 'up', 'down', 'enter', '1', '2'."""
    if sys.platform == "win32":
        import msvcrt

        while True:
            ch = msvcrt.getwch()
            if ch == "\x03":
                raise KeyboardInterrupt
            if ch in ("\r", "\n"):
                return "enter"
            if ch in ("\x00", "\xe0"):
                ch2 = msvcrt.getwch()
                if ch2 == "H":
                    return "up"
                if ch2 == "P":
                    return "down"
            elif ch in ("w", "W", "k", "K"):
                return "up"
            elif ch in ("s", "S", "j", "J"):
                return "down"
            elif ch in ("1", "2"):
                return ch
    else:
        import termios
        import tty

        fd = sys.stdin.fileno()
        old = termios.tcgetattr(fd)
        try:
            tty.setraw(fd)
            while True:
                ch = sys.stdin.read(1)
                if ch == "\x03":
                    raise KeyboardInterrupt
                if ch in ("\r", "\n"):
                    return "enter"
                if ch == "\x1b":
                    seq = sys.stdin.read(2)
                    if seq == "[A":
                        return "up"
                    if seq == "[B":
                        return "down"
                elif ch in ("w", "W", "k", "K"):
                    return "up"
                elif ch in ("s", "S", "j", "J"):
                    return "down"
                elif ch in ("1", "2"):
                    return ch
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)


def choose_codec_interactive(
    probe: H264ProbeResult,
    width: int,
    height: int,
    fps: int,
    quality: int,
    bitrate_kbps: int,
) -> tuple[str, str | None]:
    """Prompt the user with an arrow-key menu to pick H.264 or MJPEG."""
    res_txt = f"{width}x{height} @ {fps} FPS"
    mbps = bitrate_kbps / 1000.0

    if probe.available and probe.is_hardware:
        options = [
            {
                "codec": "h264",
                "encoder": probe.encoder_name,
                "enabled": True,
                "title": f"H.264 por GPU - {probe.label} [{probe.encoder_name}] (Recomendado)",
                "desc1": f"{res_txt} | ~{mbps:.0f} Mbps Wi-Fi | Usa el chip de video de tu GPU (menor carga de CPU).",
                "desc2": "WebCodecs baja latencia + decodificacion GPU en Steam Deck (mas fluido, menos calor y bateria).",
            },
            {
                "codec": "mjpeg",
                "encoder": None,
                "enabled": True,
                "title": "MJPEG 720p (Clasico / Alta compatibilidad)",
                "desc1": f"{res_txt} (JPEG Q{quality}) | ~30-45 Mbps Wi-Fi | Comprime JPEG en CPU.",
                "desc2": "No usa el codificador H.264 de la GPU; util si notas algun problema con H.264.",
            },
        ]
    elif probe.available:
        options = [
            {
                "codec": "mjpeg",
                "encoder": None,
                "enabled": True,
                "title": "MJPEG 720p (Recomendado - sin GPU H.264 detectada)",
                "desc1": f"{res_txt} (JPEG Q{quality}) | ~30-45 Mbps Wi-Fi | Baja latencia sin saturar la CPU.",
                "desc2": "Ideal cuando tu equipo no expone codificacion H.264 por hardware.",
            },
            {
                "codec": "h264",
                "encoder": probe.encoder_name,
                "enabled": True,
                "title": f"H.264 por CPU [{probe.encoder_name}]",
                "desc1": f"{res_txt} | ~{mbps:.0f} Mbps Wi-Fi | Mucho menos trafico Wi-Fi y decodificacion GPU en Deck.",
                "desc2": "Usa mas CPU en tu PC al no contar con codificador H.264 por hardware.",
            },
        ]
    else:
        options = [
            {
                "codec": "mjpeg",
                "encoder": None,
                "enabled": True,
                "title": "MJPEG 720p (Recomendado)",
                "desc1": f"{res_txt} (JPEG Q{quality}) | ~30-45 Mbps Wi-Fi | Listo para usar sin PyAV.",
                "desc2": "Para habilitar H.264 por GPU, ejecuta de nuevo companion\\install-windows.ps1 (instala 'av').",
            },
            {
                "codec": "h264",
                "encoder": None,
                "enabled": False,
                "title": "H.264 (No disponible - falta instalar PyAV 'av')",
                "desc1": "Re-ejecuta companion\\install-windows.ps1 para instalar PyAV y habilitar H.264 por GPU.",
                "desc2": "Si eliges esta opcion ahora, se usara MJPEG automaticamente.",
            },
        ]

    use_ansi = _enable_windows_ansi()
    selected = 0

    def _render(first: bool) -> int:
        lines: list[str] = []
        lines.append("=" * 72)
        lines.append("  Deck Controller - Modo de video para Wii U GamePad (Cemu)")
        lines.append("=" * 72)
        lines.append("  Desplazate con las flechas [Arriba/Abajo] y presiona [Enter]:")
        lines.append("")
        for idx, opt in enumerate(options):
            is_sel = idx == selected
            prefix = " > " if is_sel else "   "
            if use_ansi:
                color = "\x1b[1;36m" if is_sel else "\x1b[0;37m"
                dim = "\x1b[0;36m" if is_sel else "\x1b[2;37m"
                rst = "\x1b[0m"
                lines.append(f"{color}{prefix}[{idx + 1}] {opt['title']}{rst}")
                lines.append(f"{dim}       {opt['desc1']}{rst}")
                lines.append(f"{dim}       {opt['desc2']}{rst}")
            else:
                lines.append(f"{prefix}[{idx + 1}] {opt['title']}")
                lines.append(f"       {opt['desc1']}")
                lines.append(f"       {opt['desc2']}")
            lines.append("")
        lines.append("=" * 72)

        if not first and use_ansi:
            sys.stdout.write(f"\x1b[{len(lines)}A")
        for line in lines:
            if use_ansi:
                sys.stdout.write(f"\x1b[2K{line}\n")
            else:
                sys.stdout.write(line + "\n")
        sys.stdout.flush()
        return len(lines)

    _render(first=True)
    while True:
        key = _read_nav_key()
        if key == "up":
            selected = (selected - 1) % len(options)
            _render(first=False)
        elif key == "down":
            selected = (selected + 1) % len(options)
            _render(first=False)
        elif key == "1":
            selected = 0
            _render(first=False)
        elif key == "2":
            selected = 1
            _render(first=False)
        elif key == "enter":
            choice = options[selected]
            if not choice["enabled"]:
                print("\n[!] PyAV ('av') no esta instalado todavia; continuando con MJPEG 720p.")
                return "mjpeg", None
            print("")
            return choice["codec"], choice["encoder"]


# ---------------- Stream Stores & HTTP Server ----------------

class FrameStore:
    """Thread-safe latest-frame broadcaster for MJPEG clients."""

    def __init__(self):
        self._cond = threading.Condition()
        self._frame: bytes | None = None
        self._seq = 0
        self._gen = 0
        self._clients = 0
        self._wake_cb = None
        self._closed = False

    def set_wake_callback(self, cb) -> None:
        with self._cond:
            self._wake_cb = cb
            active = self._clients > 0
        if active and cb is not None:
            try:
                cb()
            except Exception:
                pass

    def enter_client(self) -> int:
        with self._cond:
            self._clients += 1
            gen = self._gen
            cb = self._wake_cb
        if cb is not None:
            try:
                cb()
            except Exception:
                pass
        return gen

    def leave_client(self) -> None:
        with self._cond:
            self._clients = max(0, self._clients - 1)

    def has_clients(self) -> bool:
        return self._clients > 0

    def update(self, jpeg_bytes: bytes) -> None:
        with self._cond:
            self._frame = jpeg_bytes
            self._seq += 1
            self._cond.notify_all()

    def clear(self) -> None:
        with self._cond:
            self._gen += 1
            self._frame = None
            self._cond.notify_all()

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()

    def wait_next(
        self,
        last_seq: int,
        timeout: float = KEEPALIVE_INTERVAL_S,
        gen: int | None = None,
    ) -> tuple[bytes | None, int, bool]:
        """Wait for a newer frame, or return the last cached JPEG on timeout as keepalive."""
        with self._cond:
            if not self._closed and (gen is None or self._gen == gen) and self._seq == last_seq:
                self._cond.wait(timeout=timeout)
            stale = self._closed or (gen is not None and self._gen != gen)
            return self._frame, self._seq, stale


class H264StreamStore:
    """Thread-safe ring buffer for both raw Annex-B (/stream.h264 WebCodecs) and fMP4 (/stream.mp4 MSE)."""

    def __init__(self, maxlen: int = 120):
        self._cond = threading.Condition()
        self._init_segment: bytes = b""
        self._codec_mime: str = "avc1.42E01F"
        self._width: int = 1280
        self._height: int = 720
        self._ring: deque[tuple[int, bool, bytes]] = deque(maxlen=maxlen)
        self._seq = 0
        self._raw_ring: deque[tuple[int, bool, int, bytes]] = deque(maxlen=maxlen)
        self._raw_seq = 0
        self._raw_ready = False
        self._gen = 0
        self._clients = 0
        self._mse_clients = 0
        self._wake_cb = None
        self._closed = False
        self.keyframe_event = threading.Event()

    def set_wake_callback(self, cb) -> None:
        with self._cond:
            self._wake_cb = cb
            active = self._clients > 0
        if active and cb is not None:
            self.keyframe_event.set()
            try:
                cb()
            except Exception:
                pass

    def enter_client(self, mse: bool = False) -> int:
        with self._cond:
            self._clients += 1
            if mse:
                self._mse_clients += 1
            gen = self._gen
            cb = self._wake_cb
        self.keyframe_event.set()
        if cb is not None:
            try:
                cb()
            except Exception:
                pass
        return gen

    def leave_client(self, mse: bool = False) -> None:
        with self._cond:
            self._clients = max(0, self._clients - 1)
            if mse:
                self._mse_clients = max(0, self._mse_clients - 1)

    def has_clients(self) -> bool:
        return self._clients > 0

    def has_mse_clients(self) -> bool:
        return self._mse_clients > 0

    def set_init(self, init_segment: bytes, codec_mime: str) -> None:
        with self._cond:
            self._init_segment = init_segment
            if codec_mime:
                self._codec_mime = codec_mime
            self._cond.notify_all()

    def append_fragment(self, is_keyframe: bool, chunk: bytes) -> None:
        with self._cond:
            self._seq += 1
            self._ring.append((self._seq, bool(is_keyframe), chunk))
            self._cond.notify_all()

    def append_raw_unit(
        self,
        is_keyframe: bool,
        ts_us: int,
        au_bytes: bytes,
        codec_mime: str,
        width: int,
        height: int,
    ) -> None:
        with self._cond:
            if codec_mime:
                self._codec_mime = codec_mime
            if width > 0 and height > 0:
                self._width = int(width)
                self._height = int(height)
            self._raw_ready = True
            self._raw_seq += 1
            self._raw_ring.append((self._raw_seq, bool(is_keyframe), int(ts_us), au_bytes))
            self._cond.notify_all()

    def request_keyframe(self) -> None:
        self.keyframe_event.set()
        cb = self._wake_cb
        if cb is not None:
            try:
                cb()
            except Exception:
                pass

    def clear(self) -> None:
        with self._cond:
            self._gen += 1
            self._init_segment = b""
            self._ring.clear()
            self._raw_ring.clear()
            self._raw_ready = False
            self._cond.notify_all()

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()

    def wait_init(self, timeout: float = 5.0, gen: int | None = None) -> tuple[bytes, str, bool]:
        deadline = time.monotonic() + timeout
        with self._cond:
            while not self._closed and (gen is None or self._gen == gen) and not self._init_segment:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                self._cond.wait(timeout=min(0.25, rem))
            stale = self._closed or (gen is not None and self._gen != gen)
            return self._init_segment, self._codec_mime, stale

    def wait_raw_ready(self, timeout: float = 5.0, gen: int | None = None) -> tuple[str, int, int, bool]:
        deadline = time.monotonic() + timeout
        with self._cond:
            while not self._closed and (gen is None or self._gen == gen) and not self._raw_ready:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                self._cond.wait(timeout=min(0.25, rem))
            stale = self._closed or (gen is not None and self._gen != gen)
            if stale or not self._raw_ready:
                return "", 0, 0, stale
            return self._codec_mime, self._width, self._height, False

    def wait_raw_units(
        self,
        last_seq: int,
        need_keyframe: bool,
        timeout: float = 1.5,
        gen: int | None = None,
    ) -> tuple[list[tuple[int, bool, int, bytes]], bool, bool]:
        """Return (raw_units[(seq, is_kf, ts_us, au)], resynced_needs_kf, closed)."""
        with self._cond:
            if not self._closed and (gen is None or self._gen == gen):
                ready = [item for item in self._raw_ring if item[0] > last_seq]
                if need_keyframe:
                    ready = [item for item in ready if item[1]]
                if not ready:
                    self._cond.wait(timeout=timeout)
            if self._closed or (gen is not None and self._gen != gen):
                return [], need_keyframe, True

            items = list(self._raw_ring)
            if not items:
                return [], need_keyframe, False

            if need_keyframe:
                kf_idx = -1
                for i, (seq, is_kf, _, _) in enumerate(items):
                    if is_kf and seq > last_seq:
                        kf_idx = i
                if kf_idx == -1:
                    return [], True, False
                return items[kf_idx:], False, False

            oldest_seq = items[0][0]
            if last_seq < oldest_seq - 1:
                kf_idx = -1
                for i, (_, is_kf, _, _) in enumerate(items):
                    if is_kf:
                        kf_idx = i
                if kf_idx != -1:
                    return items[kf_idx:], False, False
                self.keyframe_event.set()
                return [], True, False

            out = [item for item in items if item[0] > last_seq]
            return out, False, False

    def wait_fragments(
        self,
        last_seq: int,
        need_keyframe: bool,
        timeout: float = 1.5,
        gen: int | None = None,
    ) -> tuple[list[tuple[int, bool, bytes]], bool, bool]:
        """Return (fragments, resynced_needs_kf, closed) for a streaming HTTP client."""
        with self._cond:
            if not self._closed and (gen is None or self._gen == gen):
                # Check if matching fragments are already queued
                ready = [item for item in self._ring if item[0] > last_seq]
                if need_keyframe:
                    ready = [item for item in ready if item[1]]
                if not ready:
                    self._cond.wait(timeout=timeout)
            if self._closed or (gen is not None and self._gen != gen):
                return [], need_keyframe, True

            items = list(self._ring)
            if not items:
                return [], need_keyframe, False

            if need_keyframe:
                # Start from the latest available keyframe (with seq > last_seq if last_seq > 0)
                kf_idx = -1
                for i, (seq, is_kf, _) in enumerate(items):
                    if is_kf and seq > last_seq:
                        kf_idx = i
                if kf_idx == -1:
                    return [], True, False
                return items[kf_idx:], False, False

            # Normal streaming: check if client fell out of ring buffer
            oldest_seq = items[0][0]
            if last_seq < oldest_seq - 1:
                # Resync cleanly on latest keyframe in ring
                kf_idx = -1
                for i, (_, is_kf, _) in enumerate(items):
                    if is_kf:
                        kf_idx = i
                if kf_idx != -1:
                    return items[kf_idx:], False, False
                self.keyframe_event.set()
                return [], True, False

            out = [item for item in items if item[0] > last_seq]
            return out, False, False


def start_mjpeg_server(
    port: int,
    store: FrameStore,
    h264_store: H264StreamStore | None = None,
) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def _send_cors(self):
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header(
                "Access-Control-Expose-Headers",
                "X-Video-Codec, X-Video-Width, X-Video-Height",
            )

        def do_OPTIONS(self):
            self.send_response(204)
            self._send_cors()
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_POST(self):
            path = self.path.split("?", 1)[0]
            try:
                clen = int(self.headers.get("Content-Length", "0"))
                if 0 < clen <= 4096:
                    self.rfile.read(clen)
            except Exception:
                pass
            if path == "/keyframe":
                if h264_store is not None:
                    h264_store.request_keyframe()
                body = b"ok"
                self.send_response(200)
                self._send_cors()
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self._send_cors()
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _serve_raw_h264_stream(self):
            if h264_store is None:
                self.send_response(404)
                self._send_cors()
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

            try:
                self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 131072)
            except OSError:
                pass

            gen = h264_store.enter_client()
            try:
                codec_mime, width, height, closed = h264_store.wait_raw_ready(timeout=5.0, gen=gen)
                if closed or not codec_mime:
                    self.send_response(503)
                    self._send_cors()
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return

                self.send_response(200)
                self._send_cors()
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
                self.send_header("Pragma", "no-cache")
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("X-Video-Codec", codec_mime)
                self.send_header("X-Video-Width", str(width))
                self.send_header("X-Video-Height", str(height))
                self.send_header("Connection", "close")
                self.end_headers()

                h264_store.request_keyframe()
                last_seq = 0
                need_kf = True
                while True:
                    units, need_kf, closed = h264_store.wait_raw_units(
                        last_seq, need_kf, timeout=1.5, gen=gen
                    )
                    if closed:
                        break
                    if not units:
                        continue
                    try:
                        if len(units) == 1:
                            seq, is_kf, ts_us, au = units[0]
                            self.wfile.write(struct.pack(">BQI", 1 if is_kf else 0, ts_us, len(au)) + au)
                            last_seq = seq
                        else:
                            parts = []
                            for seq, is_kf, ts_us, au in units:
                                parts.append(struct.pack(">BQI", 1 if is_kf else 0, ts_us, len(au)))
                                parts.append(au)
                                last_seq = seq
                            self.wfile.write(b"".join(parts))
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                        break
            finally:
                h264_store.leave_client()

        def _serve_h264_stream(self):
            if h264_store is None:
                self.send_response(404)
                self._send_cors()
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

            try:
                self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 131072)
            except OSError:
                pass

            gen = h264_store.enter_client(mse=True)
            try:
                init_seg, codec_mime, closed = h264_store.wait_init(timeout=5.0, gen=gen)
                if closed or not init_seg:
                    self.send_response(503)
                    self._send_cors()
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return

                self.send_response(200)
                self._send_cors()
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
                self.send_header("Pragma", "no-cache")
                self.send_header("Content-Type", "video/mp4")
                self.send_header("X-Video-Codec", codec_mime)
                self.send_header("Connection", "close")
                self.end_headers()

                try:
                    self.wfile.write(init_seg)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    return

                h264_store.request_keyframe()
                last_seq = 0
                need_kf = True
                while True:
                    frags, need_kf, closed = h264_store.wait_fragments(
                        last_seq, need_kf, timeout=1.5, gen=gen
                    )
                    if closed:
                        break
                    if not frags:
                        continue
                    try:
                        for seq, _, chunk in frags:
                            self.wfile.write(chunk)
                            last_seq = seq
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                        break
            finally:
                h264_store.leave_client(mse=True)

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path == "/ping":
                body = b"ok"
                self.send_response(200)
                self._send_cors()
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)
                return

            if path == "/stream.h264":
                self._serve_raw_h264_stream()
                return

            if path == "/stream.mp4":
                self._serve_h264_stream()
                return

            if path != "/stream.mjpg":
                self.send_response(404)
                self._send_cors()
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

            try:
                self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 131072)
            except OSError:
                pass

            gen = store.enter_client()
            try:
                self.send_response(200)
                self._send_cors()
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
                self.send_header("Pragma", "no-cache")
                self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                self.send_header("Connection", "close")
                self.end_headers()

                last_seq = 0
                while True:
                    frame, seq, closed = store.wait_next(last_seq, timeout=KEEPALIVE_INTERVAL_S, gen=gen)
                    if closed:
                        break
                    if frame is None:
                        continue
                    last_seq = seq
                    packet = (
                        b"--frame\r\n"
                        b"Content-Type: image/jpeg\r\n"
                        + f"Content-Length: {len(frame)}\r\n\r\n".encode("ascii")
                        + frame
                        + b"\r\n"
                    )
                    try:
                        self.wfile.write(packet)
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                        break
            finally:
                store.leave_client()

    ThreadingHTTPServer.allow_reuse_address = True
    ThreadingHTTPServer.daemon_threads = True
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True, name="stream-http").start()
    return server


class TouchUdpListener:
    """Receives compact UDP touch packets (<BIff) from the Steam Deck and injects them."""

    def __init__(
        self,
        port: int,
        backend: GamePadBackend,
        get_target: callable,
        stop_event: threading.Event,
    ):
        self.port = port
        self.backend = backend
        self.get_target = get_target
        self.stop_event = stop_event
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("0.0.0.0", self.port))
        sock.settimeout(0.5)
        self._sock = sock
        self._thread = threading.Thread(target=self._loop, daemon=True, name="touch-udp")
        self._thread.start()

    def stop(self) -> None:
        sock = self._sock
        self._sock = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def _loop(self) -> None:
        last_seq = 0
        while not self.stop_event.is_set():
            sock = self._sock
            if sock is None:
                return
            try:
                data, _ = sock.recvfrom(256)
            except socket.timeout:
                continue
            except OSError:
                return
            if len(data) < 13:
                continue
            action_code, seq, nx, ny = struct.unpack_from("<BIff", data, 0)
            action = TOUCH_ACTIONS.get(action_code)
            if action is None:
                continue

            if action_code == 0:
                last_seq = seq
            else:
                if seq < last_seq:
                    continue
                if action_code == 2:
                    last_seq = 0
                else:
                    last_seq = seq

            target = self.get_target()
            if target is not None:
                try:
                    self.backend.inject_touch(target, action, nx, ny)
                except Exception as exc:
                    print(f"[!] Touch injection error: {exc}")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Stream Cemu's Wii U GamePad window to Steam Deck with touch, audio & DSU gyro."
    )
    parser.add_argument("--deck-ip", default=None, help="Steam Deck IPv4 address (auto-detected if omitted)")
    parser.add_argument("--port", type=int, default=DEFAULT_STREAM_PORT, help="Local stream HTTP port (default: 17893)")
    parser.add_argument("--touch-port", type=int, default=DEFAULT_TOUCH_PORT, help="Local touch UDP port (default: 17894)")
    parser.add_argument(
        "--audio-port",
        type=int,
        default=DEFAULT_AUDIO_PORT,
        help="Steam Deck UDP audio receiver port (default: 17895)",
    )
    parser.add_argument(
        "--audio-device",
        default=None,
        help="Input audio device name substring or index (default: auto-detect VB-Cable CABLE Output)",
    )
    parser.add_argument(
        "--no-audio",
        action="store_true",
        help="Disable Wii U GamePad audio streaming to the Steam Deck",
    )
    parser.add_argument(
        "--list-audio-devices",
        action="store_true",
        help="List available audio input devices and exit",
    )
    parser.add_argument(
        "--codec",
        choices=["auto", "h264", "mjpeg"],
        default=None,
        help="Video codec: auto, h264, or mjpeg (omit for interactive arrow-key selector)",
    )
    parser.add_argument("--fps", type=int, default=60, help="Target stream FPS (default: 60)")
    parser.add_argument("--quality", type=int, default=85, help="MJPEG quality 10..100 (default: 85)")
    parser.add_argument("--bitrate", type=int, default=6000, help="H.264 bitrate in kbps (default: 6000)")
    parser.add_argument("--width", type=int, default=1280, help="Stream width in pixels (default: 1280)")
    parser.add_argument("--height", type=int, default=720, help="Stream height in pixels (default: 720)")
    parser.add_argument("--window", default=None, help="Optional custom window title substring")
    parser.add_argument(
        "--fallback-cursor",
        action="store_true",
        help="Use SetCursorPos + mouse_event instead of background PostMessageW touch injection",
    )
    parser.add_argument(
        "--no-auto-connect",
        action="store_true",
        help="Do not automatically ask the Steam Deck to connect to this PC on startup",
    )
    parser.add_argument(
        "--no-bt-check",
        action="store_true",
        help="Skip Windows Bluetooth HID health diagnostics on startup",
    )
    return parser.parse_args(argv)


def resolve_codec(args: argparse.Namespace) -> tuple[str, str | None]:
    """Resolve codec via CLI flag or interactive arrow-key prompt."""
    if args.codec == "mjpeg":
        return "mjpeg", None

    probe = probe_h264_encoder()
    if args.codec == "h264":
        if probe.available:
            return "h264", probe.encoder_name
        print("[!] H.264 requested but PyAV/H.264 encoder is unavailable; falling back to MJPEG.")
        return "mjpeg", None

    if args.codec == "auto" or not sys.stdin.isatty():
        if probe.available and probe.is_hardware:
            return "h264", probe.encoder_name
        return "mjpeg", None

    return choose_codec_interactive(
        probe,
        width=args.width,
        height=args.height,
        fps=args.fps,
        quality=args.quality,
        bitrate_kbps=args.bitrate,
    )


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    if args.list_audio_devices:
        if not sounddevice_available():
            print("[!] sounddevice is not installed. Run: pip install -r companion/requirements-windows.txt")
            return 1
        devs = list_input_devices()
        if not devs:
            print("[*] No audio input devices found.")
            return 0
        print("Available audio input devices:")
        for dev in devs:
            print(f"  [{dev.index:2d}] {dev.name}  ({dev.hostapi}, {dev.channels}ch, {dev.default_samplerate} Hz)")
        auto = find_audio_device(None)
        if auto:
            print(f"\nAuto-detected virtual cable: [{auto.index}] {auto.name} ({auto.hostapi})")
        else:
            print("\nNo VB-Cable virtual input detected (expected 'CABLE Output (VB-Audio Virtual Cable)').")
        return 0

    try:
        selected_codec, encoder_name = resolve_codec(args)
    except KeyboardInterrupt:
        print("\n[*] Cancelled.")
        return 0

    backend = create_backend(fallback_cursor=args.fallback_cursor)
    deck_ip = discover_steam_deck(args.deck_ip)
    sync_res = sync_deck_and_check_bt(
        deck_ip=deck_ip,
        companion_dir=_COMPANION_DIR,
        auto_connect=not args.no_auto_connect,
        check_bt=not args.no_bt_check,
        interactive=sys.stdin.isatty(),
    )
    if sync_res.abort_requested:
        return 0

    local_ip = get_local_ip_for_target(deck_ip)
    stream_path = "/stream.mp4" if selected_codec == "h264" else "/stream.mjpg"
    stream_url = f"http://{local_ip}:{args.port}{stream_path}"

    audio_streamer: GamePadAudioStreamer | None = None
    audio_status = "disabled (--no-audio)"
    if not args.no_audio:
        if not sounddevice_available():
            audio_status = "unavailable (install sounddevice via requirements-windows.txt)"
        else:
            audio_dev = find_audio_device(args.audio_device)
            if audio_dev is not None:
                audio_streamer = GamePadAudioStreamer(
                    deck_ip=deck_ip,
                    device=audio_dev,
                    audio_port=args.audio_port,
                    sample_rate=DEFAULT_SAMPLE_RATE,
                )
                audio_status = (
                    f"{audio_dev.name} ({audio_dev.hostapi}) -> {deck_ip}:{args.audio_port}/UDP"
                )
            elif args.audio_device:
                audio_status = f"not found ('{args.audio_device}'); run --list-audio-devices"
            else:
                audio_status = "off (VB-Cable not detected; set Cemu -> Audio -> GamePad -> CABLE Input)"

    profile_str = (
        f"{args.width}x{args.height} @ {args.fps} FPS (H.264 {args.bitrate} kbps, {encoder_name or 'auto'})"
        if selected_codec == "h264"
        else f"{args.width}x{args.height} @ {args.fps} FPS (MJPEG Q{args.quality})"
    )

    print("=" * 68)
    print("  Deck Controller - Cemu Wii U GamePad Companion")
    print("=" * 68)
    print(f"  Steam Deck IPv4 : {deck_ip}")
    if sync_res.state is not None:
        print(f"  Controller Mode : {sync_res.preset_name}")
    if sync_res.native_gyro:
        print("  Motion / Gyro   : Gyro + acelerometro nativo Bluetooth activo (sin DSU)")
    elif sync_res.use_dsu:
        print(f"  Cemu DSU Server : {deck_ip}:{DSU_PORT}  (Cemu -> Options -> Input / DSU)")
    else:
        print("  Motion / Gyro   : Desactivado (modo Xbox Solo mando sin DSU)")
    if sync_res.bt_health is not None:
        print(f"  Windows BT HID  : {sync_res.bt_health.summary}")
    if selected_codec == "h264":
        print(f"  Local Stream    : http://{local_ip}:{args.port}/stream.h264 (WebCodecs) | /stream.mp4 (fallback)")
    else:
        print(f"  Local Stream    : {stream_url}")
    print(f"  Stream Profile  : {profile_str}")
    print(f"  GamePad Audio   : {audio_status}")
    print(f"  Touch UDP Port  : {args.touch_port}/UDP")
    print(f"  Touch Mode      : {'fallback cursor' if args.fallback_cursor else 'background PostMessageW'}")
    print("=" * 68)

    stop_event = threading.Event()
    cleanup_done = threading.Event()
    store = FrameStore()
    h264_store = H264StreamStore()
    target_lock = threading.Lock()
    deck_notify_lock = threading.Lock()
    active_target: list[WindowTarget | None] = [None]
    deck_notified_active = [False]

    def get_target() -> WindowTarget | None:
        with target_lock:
            return active_target[0]

    def set_target(t: WindowTarget | None) -> None:
        with target_lock:
            active_target[0] = t

    start_payload: dict = {
        "stream_url": stream_url,
        "touch_port": args.touch_port,
        "codec": selected_codec,
        "audio": False,
        "audio_rate": DEFAULT_SAMPLE_RATE,
        "audio_channels": 2,
    }

    def notify_deck_start() -> None:
        with deck_notify_lock:
            if stop_event.is_set() or get_target() is None:
                return
            if post_deck_json(deck_ip, "/gamepad/start", start_payload):
                deck_notified_active[0] = True

    def notify_deck_stop(timeout: float = 1.5, force: bool = False) -> None:
        set_target(None)
        if audio_streamer is not None:
            audio_streamer.stop()
        with deck_notify_lock:
            if deck_notified_active[0] or force:
                deck_notified_active[0] = False
                post_deck_json(deck_ip, "/gamepad/stop", timeout=timeout)

    http_srv = start_mjpeg_server(args.port, store, h264_store=h264_store)
    touch_srv = TouchUdpListener(args.touch_port, backend, get_target, stop_event)
    touch_srv.start()

    def _handle_sig(*_):
        if not stop_event.is_set():
            print("\n[*] Shutting down Cemu GamePad companion...")
            stop_event.set()

    signal.signal(signal.SIGINT, _handle_sig)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_sig)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, _handle_sig)

    win_ctrl_handler_ref = None
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            _CTRL_HANDLER_T = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)

            def _win_ctrl_handler(ctrl_type: int) -> bool:
                # CTRL_CLOSE_EVENT=2, CTRL_LOGOFF_EVENT=5, CTRL_SHUTDOWN_EVENT=6
                if ctrl_type in (2, 5, 6):
                    stop_event.set()
                    if not cleanup_done.wait(2.5):
                        notify_deck_stop(timeout=1.0, force=True)
                    return True
                return False

            win_ctrl_handler_ref = _CTRL_HANDLER_T(_win_ctrl_handler)
            ctypes.windll.kernel32.SetConsoleCtrlHandler(win_ctrl_handler_ref, True)
        except Exception:
            win_ctrl_handler_ref = None

    def _heartbeat_loop():
        while not stop_event.wait(HEARTBEAT_INTERVAL_S):
            if get_target() is not None:
                notify_deck_start()

    threading.Thread(target=_heartbeat_loop, daemon=True, name="deck-heartbeat").start()

    active_store = h264_store if selected_codec == "h264" else store

    try:
        waiting_logged = False
        while not stop_event.is_set():
            target = backend.find_window(args.window)
            if target is None:
                if not waiting_logged:
                    label = args.window or "Cemu GamePad"
                    print(f"[*] Waiting for '{label}' window (open Options -> Separate GamePad View in Cemu)...")
                    waiting_logged = True
                stop_event.wait(1.0)
                continue

            waiting_logged = False
            print(f"[OK] Capturing window: '{target.title}' (hwnd={target.handle})")
            audio_ok = False
            if audio_streamer is not None:
                audio_ok = audio_streamer.start()
                if audio_ok:
                    print(
                        f"[OK] Streaming GamePad audio: '{audio_streamer.device.name}' "
                        f"({audio_streamer.sample_rate} Hz, {audio_streamer.channels}ch -> {deck_ip}:{args.audio_port}/UDP)"
                    )
            with deck_notify_lock:
                start_payload["audio"] = audio_ok
                if audio_ok and audio_streamer is not None:
                    start_payload["audio_rate"] = audio_streamer.sample_rate
                    start_payload["audio_channels"] = audio_streamer.channels
            set_target(target)
            notify_deck_start()

            def _on_frame(payload):
                if selected_codec == "h264":
                    is_kf, chunk = payload
                    h264_store.append_fragment(is_kf, chunk)
                else:
                    store.update(payload)

            try:
                backend.run_capture(
                    target,
                    on_frame=_on_frame,
                    stop_event=stop_event,
                    fps=args.fps,
                    quality=args.quality,
                    width=args.width,
                    height=args.height,
                    codec=selected_codec,
                    bitrate_kbps=args.bitrate,
                    encoder_name=encoder_name,
                    on_init_segment=h264_store.set_init if selected_codec == "h264" else None,
                    keyframe_event=h264_store.keyframe_event if selected_codec == "h264" else None,
                    on_raw_h264=h264_store.append_raw_unit if selected_codec == "h264" else None,
                    has_clients=active_store.has_clients,
                    on_wake_ready=active_store.set_wake_callback,
                    has_mse_clients=h264_store.has_mse_clients if selected_codec == "h264" else None,
                )
            except Exception as exc:
                if not stop_event.is_set():
                    print(f"[!] Capture interrupted: {exc}")
            finally:
                notify_deck_stop()
                store.clear()
                h264_store.clear()
                if not stop_event.is_set():
                    print("[*] GamePad window closed; notified Steam Deck.")
                    stop_event.wait(1.0)
    finally:
        notify_deck_stop(timeout=1.5)
        store.close()
        h264_store.close()
        touch_srv.stop()
        try:
            http_srv.shutdown()
            http_srv.server_close()
        except Exception:
            pass
        cleanup_done.set()
        if win_ctrl_handler_ref is not None:
            try:
                import ctypes
                ctypes.windll.kernel32.SetConsoleCtrlHandler(win_ctrl_handler_ref, False)
            except Exception:
                pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
