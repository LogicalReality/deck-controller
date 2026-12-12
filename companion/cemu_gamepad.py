#!/usr/bin/env python3
"""Cross-platform PC companion for Deck Controller Wii U GamePad mode (Cemu).

Streams Cemu's secondary GamePad window over MJPEG (:17893), receives low-latency
UDP touch events (:17894) from the Steam Deck, and keeps the Deck service informed
via periodic heartbeats (:17892/gamepad/start & /gamepad/stop).
"""
from __future__ import annotations

import argparse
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

from backends import GamePadBackend, WindowTarget, create_backend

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


def load_saved_deck_ip() -> str | None:
    path = _config_path()
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        ip = str(data.get("deck_ip", "")).strip()
        return ip or None
    except (OSError, ValueError):
        return None


def save_deck_ip(ip: str) -> None:
    path = _config_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"deck_ip": ip}, f, indent=2)
    except OSError:
        pass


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

    # 1. Saved IP from previous session
    saved = load_saved_deck_ip()
    if saved and ping_deck(saved, timeout=0.8):
        print(f"[OK] Found Steam Deck via saved config: {saved}")
        return saved

    # 2. mDNS hostname resolved explicitly to IPv4
    try:
        mdns_ip = socket.gethostbyname("steamdeck.local")
        if mdns_ip and ping_deck(mdns_ip, timeout=0.9):
            print(f"[OK] Found Steam Deck via steamdeck.local: {mdns_ip}")
            save_deck_ip(mdns_ip)
            return mdns_ip
    except OSError:
        pass

    # 3. Parallel /24 LAN subnet scan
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


class FrameStore:
    """Thread-safe latest-frame broadcaster for MJPEG clients."""

    def __init__(self):
        self._cond = threading.Condition()
        self._frame: bytes | None = None
        self._seq = 0
        self._closed = False

    def update(self, jpeg_bytes: bytes) -> None:
        with self._cond:
            self._frame = jpeg_bytes
            self._seq += 1
            self._cond.notify_all()

    def clear(self) -> None:
        with self._cond:
            self._frame = None
            self._cond.notify_all()

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()

    def wait_next(self, last_seq: int, timeout: float = KEEPALIVE_INTERVAL_S) -> tuple[bytes | None, int, bool]:
        """Wait for a newer frame, or return the last cached JPEG on timeout as keepalive."""
        with self._cond:
            if not self._closed and self._seq == last_seq:
                self._cond.wait(timeout=timeout)
            return self._frame, self._seq, self._closed


def start_mjpeg_server(port: int, store: FrameStore) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def _send_cors(self):
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")

        def do_OPTIONS(self):
            self.send_response(204)
            self._send_cors()
            self.send_header("Content-Length", "0")
            self.end_headers()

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

            self.send_response(200)
            self._send_cors()
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Pragma", "no-cache")
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Connection", "close")
            self.end_headers()

            last_seq = 0
            while True:
                frame, seq, closed = store.wait_next(last_seq, timeout=KEEPALIVE_INTERVAL_S)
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

    ThreadingHTTPServer.allow_reuse_address = True
    ThreadingHTTPServer.daemon_threads = True
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True, name="mjpeg-http").start()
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
                # down: always accept and anchor sequence
                last_seq = seq
            else:
                # move / up: drop out-of-order stale packets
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
        description="Stream Cemu's Wii U GamePad window to Steam Deck with touch & DSU gyro."
    )
    parser.add_argument("--deck-ip", default=None, help="Steam Deck IPv4 address (auto-detected if omitted)")
    parser.add_argument("--port", type=int, default=DEFAULT_STREAM_PORT, help="Local MJPEG HTTP port (default: 17893)")
    parser.add_argument("--touch-port", type=int, default=DEFAULT_TOUCH_PORT, help="Local touch UDP port (default: 17894)")
    parser.add_argument("--fps", type=int, default=60, help="Target stream FPS (default: 60)")
    parser.add_argument("--quality", type=int, default=85, help="JPEG quality 10..100 (default: 85)")
    parser.add_argument("--width", type=int, default=1280, help="Stream width in pixels (default: 1280)")
    parser.add_argument("--height", type=int, default=720, help="Stream height in pixels (default: 720)")
    parser.add_argument("--window", default=None, help="Optional custom window title substring")
    parser.add_argument(
        "--fallback-cursor",
        action="store_true",
        help="Use SetCursorPos + mouse_event instead of background PostMessageW touch injection",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    backend = create_backend(fallback_cursor=args.fallback_cursor)
    deck_ip = discover_steam_deck(args.deck_ip)
    local_ip = get_local_ip_for_target(deck_ip)
    stream_url = f"http://{local_ip}:{args.port}/stream.mjpg"

    print("=" * 64)
    print("  Deck Controller — Cemu Wii U GamePad Companion")
    print("=" * 64)
    print(f"  Steam Deck IPv4 : {deck_ip}")
    print(f"  Cemu DSU Server : {deck_ip}:{DSU_PORT}  (configure in Cemu -> Options -> Input / DSU)")
    print(f"  Local Stream    : {stream_url}")
    print(f"  Stream Profile  : {args.width}x{args.height} @ {args.fps} FPS (JPEG Q{args.quality})")
    print(f"  Touch UDP Port  : {args.touch_port}/UDP")
    print(f"  Touch Mode      : {'fallback cursor' if args.fallback_cursor else 'background PostMessageW'}")
    print("=" * 64)

    stop_event = threading.Event()
    store = FrameStore()
    target_lock = threading.Lock()
    active_target: list[WindowTarget | None] = [None]

    def get_target() -> WindowTarget | None:
        with target_lock:
            return active_target[0]

    def set_target(t: WindowTarget | None) -> None:
        with target_lock:
            active_target[0] = t

    http_srv = start_mjpeg_server(args.port, store)
    touch_srv = TouchUdpListener(args.touch_port, backend, get_target, stop_event)
    touch_srv.start()

    def _handle_sig(*_):
        if not stop_event.is_set():
            print("\n[*] Shutting down Cemu GamePad companion...")
            stop_event.set()

    signal.signal(signal.SIGINT, _handle_sig)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_sig)

    def _heartbeat_loop():
        payload = {"stream_url": stream_url, "touch_port": args.touch_port}
        while not stop_event.wait(HEARTBEAT_INTERVAL_S):
            if get_target() is not None:
                post_deck_json(deck_ip, "/gamepad/start", payload)

    threading.Thread(target=_heartbeat_loop, daemon=True, name="deck-heartbeat").start()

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
            set_target(target)
            post_deck_json(deck_ip, "/gamepad/start", {"stream_url": stream_url, "touch_port": args.touch_port})

            try:
                backend.run_capture(
                    target,
                    on_frame=store.update,
                    stop_event=stop_event,
                    fps=args.fps,
                    quality=args.quality,
                    width=args.width,
                    height=args.height,
                )
            except Exception as exc:
                if not stop_event.is_set():
                    print(f"[!] Capture interrupted: {exc}")
            finally:
                set_target(None)
                store.clear()
                post_deck_json(deck_ip, "/gamepad/stop")
                if not stop_event.is_set():
                    print("[*] GamePad window closed; notified Steam Deck.")
                    stop_event.wait(1.0)
    finally:
        set_target(None)
        post_deck_json(deck_ip, "/gamepad/stop")
        store.close()
        touch_srv.stop()
        try:
            http_srv.shutdown()
            http_srv.server_close()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
