#!/usr/bin/env python3
"""Xbox Link Native Gaming Mode Service (Zero Decky Loader).

Runs quietly as a systemd --user service on SteamOS:
  1. Hosts local HTTP API & Windows Hero Cover receiver on :17892 (with CORS).
  2. Supervises the root sdcd Bluetooth Xbox/Trackpad + low-latency power-save daemon.
  3. Automatically injects a minimalist Glassmorphism Neon 'Xbox Link' switch into
     Steam Gaming Mode's Quick Access Menu (⋯) and Settings (Bluetooth/Controller),
     plus the fullscreen dimmed AOD overlay (Game Hero Cover + reactive neon battery ring)
     directly into Steam's native CEF UI — no Decky Loader, no launching a 'game'!
"""
import base64
from collections import deque
import glob
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import os
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request

_UI_DIR = os.path.dirname(os.path.abspath(__file__))
if _UI_DIR not in sys.path:
    sys.path.insert(0, _UI_DIR)
from i18n import CEF_I18N, detect_steam_lang

DAEMON_CMD = ["/usr/bin/sudo", "-n", "/usr/bin/python3", "-I", "/var/lib/deck-controller/run_daemon.py"]
CONFIG_DIR = os.path.expanduser("~/.config/deck-controller")
CONFIG_FILE = os.path.join(CONFIG_DIR, "ui_config.json")
LOG_FILE = os.path.join(CONFIG_DIR, "service.log")
COVER_PATH = "/tmp/deck-controller-cover.img"
COVER_META_PATH = "/tmp/deck-controller-cover.json"
DROPIN_FILE = "/run/systemd/system/bluetooth.service.d/sd-controller.conf"
SDGYRODSU_UNIT = "sdgyrodsu.service"
SDGYRODSU_FLAG = os.path.join(
    os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}",
    "sd-controller-resume-sdgyrodsu",
)
MAC_RE = re.compile(r"^[0-9A-F]{2}(:[0-9A-F]{2}){5}$")
HTTP_PORT = 17892
# Routes allowed from non-loopback LAN clients:
# - Windows Cover Sync (windows/DeckControllerCoverSync.pyw): /ping, /game, /clear
# - PC Wii U GamePad Companion & Auto-Connect (companion/cemu_gamepad.py, deck_sync.py):
#   /state, /connect (restricted to already-paired MACs), /gamepad/start, /gamepad/stop
# All sensitive/Deck-only routes (/pair, /forget, /start, /stop, /option, /modal/*, etc.)
# answer only to loopback (127.0.0.1 / ::1) and return HTTP 403 to external machines.
NETWORK_ROUTES = {
    ("GET", "/ping"),
    ("GET", "/state"),
    ("POST", "/game"),
    ("DELETE", "/game"),
    ("POST", "/clear"),
    ("POST", "/connect"),
    ("POST", "/gamepad/start"),
    ("POST", "/gamepad/stop"),
}
GAMEPAD_AUDIO_PORT = 17895
GAMEPAD_AUDIO_MAGIC = b"DCAU"
GAMEPAD_AUDIO_HDR_FMT = "<4sIHBB"
GAMEPAD_AUDIO_HDR_SIZE = struct.calcsize(GAMEPAD_AUDIO_HDR_FMT)
CEF_JSON_URL = "http://127.0.0.1:8080/json"

WPCTL_GUARD_SECONDS = 45
WPCTL_STUCK_AFTER = 5.0

DEFAULT_PROFILE = "xbox_elite"
PROFILE_CATALOG: list[dict] = [
    {"id": "xbox_elite", "tier": "primary", "bt_name": "Steam Deck (Xbox Elite 2)", "native_gyro": False},
    {"id": "dualsense_edge", "tier": "primary", "bt_name": "Steam Deck (DualSense Edge)", "native_gyro": True},
    {"id": "dualsense", "tier": "optional", "bt_name": "Steam Deck (DualSense)", "native_gyro": True},
    {"id": "steam_controller", "tier": "optional", "bt_name": "Steam Deck (Steam Controller)", "native_gyro": True},
    {"id": "switch_pro", "tier": "optional", "bt_name": "Pro Controller", "native_gyro": True},
]
PROFILE_MAP: dict[str, dict] = {p["id"]: p for p in PROFILE_CATALOG}

PAIR_PRESETS: list[dict] = [
    {"id": "xbox_elite_mouse", "profile": "xbox_elite", "xbox_mouse": True, "tier": "primary",
     "bt_name": "Steam Deck (Xbox Elite 2)", "native_gyro": False},
    {"id": "xbox_elite_pure", "profile": "xbox_elite", "xbox_mouse": False, "tier": "primary",
     "bt_name": "Steam Deck (Xbox Elite 2)", "native_gyro": False},
    {"id": "dualsense_edge", "profile": "dualsense_edge", "xbox_mouse": True, "tier": "primary",
     "bt_name": "Steam Deck (DualSense Edge)", "native_gyro": True},
    {"id": "dualsense", "profile": "dualsense", "xbox_mouse": True, "tier": "optional",
     "bt_name": "Steam Deck (DualSense)", "native_gyro": True},
    {"id": "steam_controller", "profile": "steam_controller", "xbox_mouse": True, "tier": "optional",
     "bt_name": "Steam Deck (Steam Controller)", "native_gyro": True},
    {"id": "switch_pro", "profile": "switch_pro", "xbox_mouse": True, "tier": "optional",
     "bt_name": "Pro Controller", "native_gyro": True},
]
PAIR_PRESET_MAP: dict[str, dict] = {p["id"]: p for p in PAIR_PRESETS}


def preset_id_for(profile_id: str, xbox_mouse: bool = True) -> str:
    pid = profile_id if profile_id in PROFILE_MAP else DEFAULT_PROFILE
    if pid == "xbox_elite":
        return "xbox_elite_mouse" if xbox_mouse else "xbox_elite_pure"
    return pid


def log(msg: str):
    ts = time.strftime("%H:%M:%S")
    line = f"[{ts}] {msg}"
    print(line, flush=True)
    try:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def kill_stuck_wpctl():
    try:
        clk = os.sysconf("SC_CLK_TCK")
        with open("/proc/uptime") as f:
            uptime = float(f.read().split()[0])
    except OSError:
        return
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            with open(f"/proc/{pid}/comm") as f:
                if f.read().strip() != "wpctl":
                    continue
            with open(f"/proc/{pid}/stat") as f:
                started = int(f.read().rsplit(")", 1)[1].split()[19]) / clk
        except (OSError, ValueError, IndexError):
            continue
        if uptime - started > WPCTL_STUCK_AFTER:
            try:
                os.kill(int(pid), signal.SIGTERM)
            except OSError:
                pass


def spawn_wpctl_guard():
    def _run():
        for _ in range(WPCTL_GUARD_SECONDS):
            kill_stuck_wpctl()
            time.sleep(1)
    threading.Thread(target=_run, daemon=True, name="wpctl-guard").start()


def read_battery() -> tuple[int, bool]:
    try:
        with open("/sys/class/power_supply/BAT1/capacity") as f:
            cap = int(f.read().strip())
        with open("/sys/class/power_supply/BAT1/status") as f:
            st = f.read().strip()
        return cap, st == "Charging"
    except (OSError, ValueError):
        return 100, False


_bt_mac_cache: str = ""


def read_bt_mac() -> str:
    global _bt_mac_cache
    if _bt_mac_cache:
        return _bt_mac_cache
    for path in sorted(glob.glob("/sys/class/bluetooth/hci*/address")):
        try:
            with open(path, encoding="utf-8") as f:
                mac = f.read().strip().upper()
            if MAC_RE.match(mac):
                _bt_mac_cache = mac
                return mac
        except OSError:
            continue
    return ""


def extract_accent_hex(img_path: str) -> str:
    """Extract a vibrant neon hex accent color from the game hero cover via GdkPixbuf."""
    try:
        import gi
        gi.require_version("GdkPixbuf", "2.0")
        from gi.repository import GdkPixbuf
        pb = GdkPixbuf.Pixbuf.new_from_file_at_scale(img_path, 96, 60, False)
        n_ch = pb.get_n_channels()
        rs = pb.get_rowstride()
        px = pb.get_pixels()
        w, h = pb.get_width(), pb.get_height()
        r_sum = g_sum = b_sum = w_sum = 0.0
        for y in range(h):
            row = y * rs
            for x in range(w):
                i = row + x * n_ch
                r, g, b = px[i], px[i + 1], px[i + 2]
                mx, mn = max(r, g, b), min(r, g, b)
                sat = (mx - mn) / 255.0
                if mx > 55 and sat > 0.22:
                    wt = sat * (mx / 255.0)
                    r_sum += r * wt
                    g_sum += g * wt
                    b_sum += b * wt
                    w_sum += wt
        if w_sum > 0.1:
            ar = min(1.0, (r_sum / w_sum) / 255.0 * 1.15)
            ag = min(1.0, (g_sum / w_sum) / 255.0 * 1.15)
            ab = min(1.0, (b_sum / w_sum) / 255.0 * 1.15)
            m = max(ar, ag, ab, 0.01)
            if m < 0.80:
                k = 0.88 / m
                ar, ag, ab = min(1.0, ar * k), min(1.0, ag * k), min(1.0, ab * k)
            return f"#{int(ar * 255):02x}{int(ag * 255):02x}{int(ab * 255):02x}"
    except Exception:
        pass
    return "#10e88a"


class BacklightManager:
    def __init__(self):
        paths = sorted(glob.glob("/sys/class/backlight/*/brightness"))
        self.path = paths[0] if paths else None
        self.max_brightness = 65535
        if self.path:
            mp = os.path.join(os.path.dirname(self.path), "max_brightness")
            try:
                with open(mp) as f:
                    self.max_brightness = max(1, int(f.read().strip()))
            except (OSError, ValueError):
                pass
        self.saved: int | None = None
        self.dimmed = False

    def _read(self) -> int | None:
        if not self.path:
            return None
        try:
            with open(self.path) as f:
                return int(f.read().strip())
        except (OSError, ValueError):
            return None

    def _write(self, val: int):
        if not self.path:
            return
        try:
            with open(self.path, "w") as f:
                f.write(str(max(0, int(val))))
        except OSError:
            pass

    def dim(self, full_off: bool = False):
        if not self.path:
            return
        if not self.dimmed:
            cur = self._read()
            if cur is not None and cur > 0:
                self.saved = cur
        if full_off:
            self._write(0)
        else:
            aod = max(1, int(self.max_brightness * 0.012))
            if self.saved is not None:
                aod = min(aod, max(1, self.saved // 2))
            self._write(aod)
        self.dimmed = True

    def restore(self):
        if not self.path or not self.dimmed:
            return
        val = self.saved if (self.saved is not None and self.saved > 0) else 20000
        self._write(val)
        self.dimmed = False


class GamepadAudioReceiver:
    """Low-latency UDP PCM audio receiver that plays Wii U GamePad audio via PipeWire (pw-cat/pacat).

    Wire format: <4sIHBB (12 bytes: 'DCAU', seq u32, rate u16, channels u8, flags u8=0) + raw s16le PCM.
    Uses a tiny bounded queue (~50 ms max) so latency never drifts on Wi-Fi hiccups, and only holds
    an active PipeWire stream while packets are arriving.
    """

    def __init__(self, port: int = GAMEPAD_AUDIO_PORT, player_cmd_factory=None):
        self.port = int(port)
        self._player_cmd_factory = player_cmd_factory or self._find_player_cmd
        self._ctrl_lock = threading.Lock()
        self._q_cond = threading.Condition()
        self._queue: deque[tuple[int, int, bytes]] = deque(maxlen=8)
        self._stop_ev = threading.Event()
        self._sock: socket.socket | None = None
        self._proc: subprocess.Popen | None = None
        self._recv_thread: threading.Thread | None = None
        self._play_thread: threading.Thread | None = None
        self._allowed_host = ""
        self._rate = 48000
        self._channels = 2
        self._warned_no_player = False

    @property
    def running(self) -> bool:
        return self._sock is not None and not self._stop_ev.is_set()

    @staticmethod
    def _find_player_cmd(rate: int, channels: int) -> list[str] | None:
        pw_cat = shutil.which("pw-cat")
        if pw_cat:
            return [
                pw_cat,
                "--playback",
                "--raw",
                "--rate", str(rate),
                "--channels", str(channels),
                "--format", "s16",
                "--latency", "20ms",
                "--media-type", "Audio",
                "--media-category", "Playback",
                "--media-role", "Game",
                "-",
            ]
        pacat = shutil.which("pacat")
        if pacat:
            return [
                pacat,
                "--playback",
                "--raw",
                f"--rate={rate}",
                f"--channels={channels}",
                "--format=s16le",
                "--latency-msec=20",
                "--client-name=Deck Controller GamePad",
            ]
        return None

    def start(self, allowed_host: str = "", rate: int = 48000, channels: int = 2) -> bool:
        norm_host = (allowed_host or "").strip()
        norm_rate = max(8000, min(48000, int(rate or 48000)))
        norm_ch = 1 if int(channels or 2) == 1 else 2
        with self._ctrl_lock:
            if (
                self._sock is not None
                and not self._stop_ev.is_set()
                and self._allowed_host == norm_host
                and self._rate == norm_rate
                and self._channels == norm_ch
            ):
                return True
        if self.running:
            self.stop()

        with self._ctrl_lock:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 65536)
            except OSError:
                pass
            try:
                sock.bind(("0.0.0.0", self.port))
            except OSError as exc:
                log(f"GamePad audio receiver failed to bind UDP :{self.port}: {exc}")
                sock.close()
                return False
            sock.settimeout(0.3)
            self._sock = sock
            self._allowed_host = norm_host
            self._rate = norm_rate
            self._channels = norm_ch
            self._warned_no_player = False
            self._stop_ev.clear()
            with self._q_cond:
                self._queue.clear()
            self._recv_thread = threading.Thread(target=self._recv_loop, daemon=True, name="gp-audio-rx")
            self._play_thread = threading.Thread(target=self._play_loop, daemon=True, name="gp-audio-play")
            self._recv_thread.start()
            self._play_thread.start()
            log(
                f"GamePad audio receiver listening on UDP :{self.port} "
                f"({norm_rate} Hz, {norm_ch}ch, host={norm_host or 'any'})"
            )
            return True

    def _close_player(self):
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=0.2)
            return
        except subprocess.TimeoutExpired:
            pass
        try:
            proc.terminate()
            proc.wait(timeout=1.0)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def stop(self):
        with self._ctrl_lock:
            self._stop_ev.set()
            sock = self._sock
            self._sock = None
            rt = self._recv_thread
            pt = self._play_thread
            self._recv_thread = None
            self._play_thread = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        with self._q_cond:
            self._queue.clear()
            self._q_cond.notify_all()
        cur = threading.current_thread()
        if rt is not None and rt.is_alive() and rt is not cur:
            rt.join(timeout=1.0)
        if pt is not None and pt.is_alive() and pt is not cur:
            pt.join(timeout=1.5)
        self._close_player()

    def _recv_loop(self):
        last_seq: int | None = None
        while not self._stop_ev.is_set():
            sock = self._sock
            if sock is None:
                return
            try:
                data, addr = sock.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                return
            if self._allowed_host and addr[0] != self._allowed_host:
                continue
            if len(data) <= GAMEPAD_AUDIO_HDR_SIZE:
                continue
            magic, seq, rate, channels, flags = struct.unpack_from(GAMEPAD_AUDIO_HDR_FMT, data, 0)
            if magic != GAMEPAD_AUDIO_MAGIC or flags != 0:
                continue
            if rate < 8000 or rate > 48000 or channels not in (1, 2):
                continue
            pcm = data[GAMEPAD_AUDIO_HDR_SIZE:]
            frame_bytes = channels * 2
            if not pcm or (len(pcm) % frame_bytes) != 0:
                continue
            if last_seq is not None:
                delta = (seq - last_seq) & 0xFFFFFFFF
                if delta == 0 or delta > 0x80000000:
                    # Out-of-order / duplicate packet (unless sender restarted from seq 0)
                    if last_seq - seq < 2000:
                        continue
            last_seq = seq
            with self._q_cond:
                self._queue.append((rate, channels, pcm))
                self._q_cond.notify()

    def _spawn_player(self, rate: int, channels: int) -> subprocess.Popen | None:
        cmd = self._player_cmd_factory(rate, channels)
        if not cmd:
            if not self._warned_no_player:
                self._warned_no_player = True
                log("GamePad audio disabled: neither pw-cat nor pacat found on PATH.")
            return None
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                bufsize=0,
            )
            log(f"GamePad audio playback started ({os.path.basename(cmd[0])}, {rate} Hz, {channels}ch)")
            return proc
        except OSError as exc:
            log(f"GamePad audio player failed to start ({cmd[0]}): {exc}")
            return None

    def _play_loop(self):
        cur_fmt: tuple[int, int] | None = None
        last_pkt_at = 0.0
        while not self._stop_ev.is_set():
            item = None
            with self._q_cond:
                if not self._queue:
                    self._q_cond.wait(timeout=0.5)
                if self._queue:
                    item = self._queue.popleft()
            if self._stop_ev.is_set():
                break
            if item is None:
                if self._proc is not None and last_pkt_at > 0.0 and (time.monotonic() - last_pkt_at) > 5.0:
                    self._close_player()
                    cur_fmt = None
                continue

            rate, channels, pcm = item
            last_pkt_at = time.monotonic()
            fmt = (rate, channels)
            if self._proc is None or self._proc.poll() is not None or cur_fmt != fmt:
                self._close_player()
                self._proc = self._spawn_player(rate, channels)
                cur_fmt = fmt if self._proc is not None else None
            proc = self._proc
            if proc is None or proc.stdin is None:
                continue
            try:
                proc.stdin.write(pcm)
            except (BrokenPipeError, OSError):
                self._close_player()
                cur_fmt = None
        self._close_player()


def read_volume() -> tuple[int, bool] | None:
    """Read default PipeWire/PulseAudio sink volume percent (0..150) and mute state."""
    if shutil.which("pactl"):
        try:
            rv = subprocess.run(
                ["pactl", "get-sink-volume", "@DEFAULT_SINK@"],
                capture_output=True, text=True, timeout=1.5,
            )
            if rv.returncode == 0:
                m = re.search(r"(\d+)%", rv.stdout)
                if m:
                    pct = max(0, min(150, int(m.group(1))))
                    muted = False
                    rm = subprocess.run(
                        ["pactl", "get-sink-mute", "@DEFAULT_SINK@"],
                        capture_output=True, text=True, timeout=1.5,
                    )
                    if rm.returncode == 0:
                        muted = "yes" in rm.stdout.lower()
                    return pct, muted
        except Exception:
            pass
    if shutil.which("wpctl"):
        try:
            r = subprocess.run(
                ["wpctl", "get-volume", "@DEFAULT_AUDIO_SINK@"],
                capture_output=True, text=True, timeout=1.5,
            )
            if r.returncode == 0:
                m = re.search(r"Volume:\s*([0-9]+(?:\.[0-9]+)?)", r.stdout)
                if m:
                    pct = max(0, min(150, int(round(float(m.group(1)) * 100.0))))
                    muted = "MUTED" in r.stdout.upper()
                    return pct, muted
        except Exception:
            pass
    return None


class VolumeWatcher:
    """Watches SteamOS default sink volume changes only while GamePad streaming is active."""

    def __init__(self, on_change):
        self._on_change = on_change
        self._lock = threading.Lock()
        self._stop_ev = threading.Event()
        self._thread: threading.Thread | None = None
        self._sub_proc: subprocess.Popen | None = None
        self._last: tuple[int, bool] | None = None

    def start(self):
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_ev.clear()
            self._last = read_volume()
            self._thread = threading.Thread(
                target=self._run, daemon=True, name="volume-osd-watch"
            )
            self._thread.start()

    def stop(self):
        with self._lock:
            self._stop_ev.set()
            proc = self._sub_proc
            self._sub_proc = None
            th = self._thread
            self._thread = None
        if proc is not None:
            try:
                proc.terminate()
            except OSError:
                pass
        if th is not None and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=1.5)

    def _check_and_emit(self):
        cur = read_volume()
        if cur is None:
            return
        if self._last is None:
            self._last = cur
            return
        if cur != self._last:
            self._last = cur
            try:
                self._on_change(cur[0], cur[1])
            except Exception:
                pass

    def _run(self):
        if shutil.which("pactl"):
            while not self._stop_ev.is_set():
                proc = None
                try:
                    proc = subprocess.Popen(
                        ["pactl", "subscribe"],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL,
                        text=True,
                        bufsize=1,
                    )
                    with self._lock:
                        if self._stop_ev.is_set():
                            proc.terminate()
                            return
                        self._sub_proc = proc
                    assert proc.stdout is not None
                    for line in proc.stdout:
                        if self._stop_ev.is_set():
                            break
                        if " on sink " in line or " on server " in line:
                            self._check_and_emit()
                except Exception:
                    pass
                finally:
                    with self._lock:
                        if self._sub_proc is proc:
                            self._sub_proc = None
                    if proc is not None:
                        try:
                            proc.terminate()
                            proc.wait(timeout=1.0)
                        except Exception:
                            try:
                                proc.kill()
                            except OSError:
                                pass
                if not self._stop_ev.is_set():
                    self._stop_ev.wait(1.0)
            return

        # Fallback polling only when pactl is unavailable
        while not self._stop_ev.wait(0.35):
            self._check_and_emit()


class XboxLinkManager:
    def __init__(self):
        self.lock = threading.Lock()
        self.lifecycle_lock = threading.RLock()
        self.cfg = self._load_cfg()
        self.backlight = BacklightManager()
        self.proc: subprocess.Popen | None = None
        self.inhibit_proc: subprocess.Popen | None = None
        self.enabled = False
        self.state = "off"       # off | starting | choose_host | pairing | reconnecting | connected | idle | error
        self.host = ""
        self.target = ""
        self.modal_open = False
        self.all_hosts: list[dict] = self._load_all_hosts()
        self.hosts: list[dict] = self._filter_hosts(self.all_hosts)
        self.screen_off = False
        self.stream_view = "stream"
        self.error = ""
        self.game_title = ""
        self.game_cover_ver = 0
        self.game_accent = "#10e88a"
        self.has_cover = False
        self._load_cached_cover()
        self.dim_timer: threading.Timer | None = None
        self.on_change_cb = None
        self.gamepad_active = False
        self.gamepad_stream_url = ""
        self.gamepad_touch_host = ""
        self.gamepad_touch_port = 17894
        self.gamepad_audio_requested = False
        self.gamepad_audio_rate = 48000
        self.gamepad_audio_channels = 2
        self.audio_rx = GamepadAudioReceiver()
        self.gamepad_stream_ver = 0
        self.gamepad_touch_seq = 0
        self.gamepad_last_seen = 0.0
        self.brightness_pct = -1
        self.brightness_ver = 0
        self.volume_pct = -1
        self.volume_muted = False
        self.volume_ver = 0
        self.vol_watcher = VolumeWatcher(self._on_volume_change)
        self._touch_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._running_profile = DEFAULT_PROFILE
        self._running_xbox_mouse = True
        self._resume_sdgyrodsu = False
        self._resume_sdgyrodsu_if_needed()

    def _load_cached_cover(self):
        if not os.path.exists(COVER_PATH):
            return
        try:
            meta = {}
            if os.path.exists(COVER_META_PATH):
                with open(COVER_META_PATH, encoding="utf-8") as f:
                    meta = json.load(f)
            self.game_title = str(meta.get("title", ""))[:60]
            self.game_accent = str(meta.get("accent", "")) or extract_accent_hex(COVER_PATH)
            self.has_cover = True
            self.game_cover_ver = 1
        except Exception:
            pass

    def _load_cfg(self) -> dict:
        defaults = {
            "profile": DEFAULT_PROFILE,
            "xbox_mouse": True,
            "auto_screen_off": True,
            "aod_battery": True,
            "aod_game_cover": True,
        }
        try:
            with open(CONFIG_FILE) as f:
                saved = json.load(f)
            cfg = {**defaults, **{k: v for k, v in saved.items() if k in defaults}}
            if cfg.get("profile") not in PROFILE_MAP:
                cfg["profile"] = DEFAULT_PROFILE
            return cfg
        except (OSError, ValueError):
            return defaults

    def _save_cfg(self):
        os.makedirs(CONFIG_DIR, exist_ok=True)
        with open(CONFIG_FILE, "w") as f:
            json.dump(self.cfg, f)

    def _current_profile_id(self) -> str:
        pid = str(self.cfg.get("profile", DEFAULT_PROFILE))
        return pid if pid in PROFILE_MAP else DEFAULT_PROFILE

    def _load_all_hosts(self) -> list[dict]:
        try:
            with open(os.path.join(CONFIG_DIR, "hosts.json")) as f:
                items = json.load(f)
            out: list[dict] = []
            for h in items:
                if not isinstance(h, dict) or not h.get("address"):
                    continue
                prof = str(h.get("profile") or DEFAULT_PROFILE)
                if prof not in PROFILE_MAP:
                    prof = DEFAULT_PROFILE
                entry: dict = {
                    "address": str(h.get("address", "")).strip().upper(),
                    "name": str(h.get("name", "") or h.get("address", "")),
                    "profile": prof,
                }
                if prof == "xbox_elite":
                    entry["xbox_mouse"] = bool(h.get("xbox_mouse", True))
                out.append(entry)
            return out
        except (OSError, ValueError):
            return []

    def _filter_hosts(self, all_hosts: list[dict], profile_id: str | None = None) -> list[dict]:
        pid = profile_id or self._current_profile_id()
        return [h for h in all_hosts if h.get("profile", DEFAULT_PROFILE) == pid]

    def _annotated_all_hosts(self, all_hosts: list[dict], profile_id: str) -> list[dict]:
        out: list[dict] = []
        for h in all_hosts:
            hp = h.get("profile", DEFAULT_PROFILE)
            pinfo = PROFILE_MAP.get(hp, PROFILE_MAP[DEFAULT_PROFILE])
            xm = bool(h.get("xbox_mouse", True)) if hp == "xbox_elite" else True
            item = {
                "address": h.get("address", ""),
                "name": h.get("name", "") or h.get("address", ""),
                "profile": hp,
                "preset": preset_id_for(hp, xm),
                "bt_name": pinfo["bt_name"],
                "native_gyro": pinfo["native_gyro"],
                "compatible": hp == profile_id,
            }
            if hp == "xbox_elite":
                item["xbox_mouse"] = xm
            out.append(item)
        return out

    def _load_hosts(self) -> list[dict]:
        self.all_hosts = self._load_all_hosts()
        return self._filter_hosts(self.all_hosts)

    def _notify(self):
        cb = self.on_change_cb
        if cb:
            try:
                cb()
            except Exception:
                pass

    def snapshot(self) -> dict:
        pct, chg = read_battery()
        bt_mac = read_bt_mac()
        with self.lock:
            pid = self._current_profile_id()
            pinfo = PROFILE_MAP[pid]
            xm = bool(self.cfg.get("xbox_mouse", True))
            if not self.enabled:
                self.hosts = self._load_hosts()
            else:
                self.all_hosts = self._load_all_hosts()
            all_hosts_view = self._annotated_all_hosts(self.all_hosts, pid)
            return {
                "enabled": self.enabled,
                "state": self.state,
                "host": self.host,
                "target": self.target,
                "bt_mac": bt_mac,
                "modal_open": self.modal_open,
                "profile": pid,
                "preset": preset_id_for(pid, xm),
                "profile_bt_name": pinfo["bt_name"],
                "profile_native_gyro": pinfo["native_gyro"],
                "profiles": PROFILE_CATALOG,
                "pair_presets": PAIR_PRESETS,
                "xbox_mouse": xm,
                "hosts": self.hosts,
                "all_hosts": all_hosts_view,
                "screen_off": self.screen_off,
                "stream_view": self.stream_view,
                "error": self.error,
                "battery": pct,
                "charging": chg,
                "auto_screen_off": bool(self.cfg.get("auto_screen_off", True)),
                "aod_battery": bool(self.cfg.get("aod_battery", True)),
                "aod_game_cover": bool(self.cfg.get("aod_game_cover", True)),
                "has_cover": self.has_cover,
                "game_title": self.game_title,
                "game_cover_ver": self.game_cover_ver,
                "game_accent": self.game_accent,
                "gamepad_active": self.gamepad_active,
                "gamepad_codec": "h264",
                "gamepad_audio": self.audio_rx.running,
                "gamepad_audio_port": GAMEPAD_AUDIO_PORT,
                "gamepad_stream_ver": self.gamepad_stream_ver,
                "brightness_pct": self.brightness_pct,
                "brightness_ver": self.brightness_ver,
                "volume_pct": self.volume_pct,
                "volume_muted": self.volume_muted,
                "volume_ver": self.volume_ver,
                "lang": detect_steam_lang(),
            }

    def open_modal(self):
        with self.lock:
            if not self.enabled:
                self.hosts = self._load_hosts()
            else:
                self.all_hosts = self._load_all_hosts()
            self.modal_open = True
        self._notify()

    def close_modal(self):
        with self.lock:
            self.modal_open = False
        self._notify()

    def _cancel_dim_timer(self):
        if self.dim_timer is not None:
            self.dim_timer.cancel()
            self.dim_timer = None

    def _apply_screen_off(self, turn_off: bool):
        self._cancel_dim_timer()
        self.screen_off = turn_off
        if turn_off:
            if self.gamepad_active:
                self.backlight.restore()
            else:
                full_off = not bool(self.cfg.get("aod_battery", True))
                self.backlight.dim(full_off=full_off)
        else:
            self.backlight.restore()
        self._notify()

    def _start_inhibit(self):
        if self.inhibit_proc and self.inhibit_proc.poll() is None:
            return
        try:
            # Block idle auto-sleep only; sdcd holds a logind sleep delay lock so manual
            # Power/Sleep cleanly exits controller mode instead of hanging Steam's sleep animation.
            self.inhibit_proc = subprocess.Popen(
                ["systemd-inhibit", "--what=idle", "--who=Deck controller",
                 "--why=Steam Deck Bluetooth Xbox controller", "sleep", "infinity"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except OSError:
            pass

    def _stop_inhibit(self):
        if self.inhibit_proc:
            try:
                self.inhibit_proc.terminate()
                self.inhibit_proc.wait(timeout=2)
            except Exception:
                try:
                    self.inhibit_proc.kill()
                except Exception:
                    pass
            self.inhibit_proc = None

    def _pause_sdgyrodsu(self):
        """Pause SteamDeckGyroDSU while sdcd owns the Deck HID controller to prevent 100% CPU busy-loop."""
        try:
            r = subprocess.run(
                ["systemctl", "--user", "is-active", "--quiet", SDGYRODSU_UNIT],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3,
            )
            if r.returncode != 0:
                return
        except Exception:
            return
        self._resume_sdgyrodsu = True
        try:
            os.makedirs(os.path.dirname(SDGYRODSU_FLAG), exist_ok=True)
            with open(SDGYRODSU_FLAG, "w", encoding="utf-8") as f:
                f.write("1\n")
        except OSError:
            pass
        try:
            subprocess.run(
                ["systemctl", "--user", "stop", SDGYRODSU_UNIT],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
            )
            log(f"Paused {SDGYRODSU_UNIT} while Controller mode is active.")
        except Exception:
            pass

    def _resume_sdgyrodsu_if_needed(self):
        """Restart SteamDeckGyroDSU after exiting Controller mode if it was active beforehand."""
        need = self._resume_sdgyrodsu or os.path.exists(SDGYRODSU_FLAG)
        if not need:
            return
        self._resume_sdgyrodsu = False
        try:
            if os.path.exists(SDGYRODSU_FLAG):
                os.remove(SDGYRODSU_FLAG)
        except OSError:
            pass
        try:
            subprocess.run(
                ["systemctl", "--user", "start", SDGYRODSU_UNIT],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
            )
            log(f"Resumed {SDGYRODSU_UNIT} after exiting Controller mode.")
        except Exception:
            pass

    def start(self, pair: bool = False, target_address: str | None = None):
        with self.lifecycle_lock:
            single_addr: str | None = None
            open_picker = False
            with self.lock:
                if self.enabled and self.proc and self.proc.poll() is None:
                    if pair:
                        self.target = ""
                        self.modal_open = True
                        self._send_locked({"cmd": "pair"})
                    elif target_address:
                        self.target = target_address
                        self.modal_open = False
                        self._send_locked({"cmd": "connect", "address": target_address})
                    self._notify()
                    return

                # Device-first flow when user toggles Controller Mode ON directly:
                # - 0 paired devices -> open modal so user chooses a controller preset to pair
                # - 1 paired device  -> auto-connect with that device's exact saved preset
                # - 2+ paired devices -> open unified device picker immediately (no wasted bluetoothd restart)
                if not pair and not target_address:
                    all_hosts = self._load_all_hosts()
                    cur_pid = self._current_profile_id()
                    if len(all_hosts) == 1:
                        single_addr = all_hosts[0]["address"]
                    else:
                        self.all_hosts = all_hosts
                        self.hosts = self._filter_hosts(all_hosts, cur_pid)
                        self.modal_open = True
                        open_picker = True
            if open_picker:
                self._notify()
                return
            if single_addr:
                self.connect_host(single_addr)
                return

            with self.lock:
                self.enabled = True
                self.state = "starting"
                self.target = target_address or ""
                if target_address:
                    self.modal_open = False
                elif pair:
                    self.modal_open = True
                self.error = ""
                self.screen_off = False
                self.stream_view = "stream"
                profile_id = self._current_profile_id()
                xbox_mouse = bool(self.cfg.get("xbox_mouse", True))
                self._running_profile = profile_id
                self._running_xbox_mouse = xbox_mouse
            self._notify()
            self._start_inhibit()
            self._pause_sdgyrodsu()
            cmd = list(DAEMON_CMD) + ["--profile", profile_id]
            if profile_id == "xbox_elite" and not xbox_mouse:
                cmd.append("--no-xbox-mouse")
            if not self.cfg.get("auto_screen_off", True):
                cmd.append("--no-screen-off")
            log(f"Starting sdcd Steam Deck Controller daemon (profile={profile_id}, xbox_mouse={xbox_mouse}, pair={pair}, target={target_address or 'auto'})")
            proc = subprocess.Popen(
                cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, bufsize=1,
            )
            diag = {"sudo_denied": False, "stderr_done": threading.Event()}
            with self.lock:
                self.proc = proc
            spawn_wpctl_guard()
            threading.Thread(
                target=self._read_stdout, args=(proc, pair, target_address, diag), daemon=True
            ).start()
            threading.Thread(target=self._read_stderr, args=(proc, diag), daemon=True).start()

    def start_pair(self, profile_id: str | None = None, xbox_mouse: bool | None = None):
        with self.lifecycle_lock:
            need_restart = False
            with self.lock:
                cur_pid = self._current_profile_id()
                cur_xm = bool(self.cfg.get("xbox_mouse", True))
                target_pid = profile_id if profile_id in PROFILE_MAP else cur_pid
                if target_pid == "xbox_elite":
                    target_xm = cur_xm if xbox_mouse is None else bool(xbox_mouse)
                else:
                    target_xm = True
                if target_pid != cur_pid or (target_pid == "xbox_elite" and target_xm != cur_xm):
                    self.cfg["profile"] = target_pid
                    if target_pid == "xbox_elite":
                        self.cfg["xbox_mouse"] = target_xm
                    self._save_cfg()
                    self.hosts = self._load_hosts()
                    log(f"Pairing preset selected: profile={target_pid}, xbox_mouse={target_xm}")
                if self.enabled and (
                    self._running_profile != target_pid
                    or (target_pid == "xbox_elite" and self._running_xbox_mouse != target_xm)
                ):
                    need_restart = True
                self.modal_open = True
            self._notify()
            if need_restart:
                self.stop()
            self.start(pair=True)

    def connect_host(self, address: str):
        addr = (address or "").strip().upper()
        if not addr:
            return
        with self.lifecycle_lock:
            all_hosts = self._load_all_hosts()
            host = next((h for h in all_hosts if h["address"].upper() == addr), None)
            need_restart = False
            with self.lock:
                cur_pid = self._current_profile_id()
                cur_xm = bool(self.cfg.get("xbox_mouse", True))
                target_pid = cur_pid
                target_xm = cur_xm
                if host is not None and host.get("profile") in PROFILE_MAP:
                    target_pid = host["profile"]
                    if target_pid == "xbox_elite":
                        target_xm = bool(host.get("xbox_mouse", True))
                if target_pid != cur_pid or (target_pid == "xbox_elite" and target_xm != cur_xm):
                    self.cfg["profile"] = target_pid
                    if target_pid == "xbox_elite":
                        self.cfg["xbox_mouse"] = target_xm
                    self._save_cfg()
                    self.hosts = self._filter_hosts(all_hosts, target_pid)
                    log(f"Auto-switched profile for {host['name'] if host else addr}: {cur_pid} -> {target_pid} (xbox_mouse={target_xm})")
                if self.enabled and (
                    self._running_profile != target_pid
                    or (target_pid == "xbox_elite" and self._running_xbox_mouse != target_xm)
                ):
                    need_restart = True
                self.modal_open = False
            self._notify()
            if need_restart:
                self.stop()
            self.start(pair=False, target_address=addr)

    def stop(self):
        with self.lifecycle_lock:
            with self.lock:
                self._cancel_dim_timer()
                proc = self.proc
                self.proc = None
                self.enabled = False
                self.state = "off"
                self.host = ""
                self.target = ""
                self.modal_open = False
                self.screen_off = False
                self.stream_view = "stream"
                self.error = ""
            self.audio_rx.stop()
            self.vol_watcher.stop()
            self.backlight.restore()
            self._notify()
            need_restore = True
            if proc and proc.poll() is None:
                try:
                    if proc.stdin:
                        proc.stdin.write(json.dumps({"cmd": "stop"}) + "\n")
                        proc.stdin.flush()
                except OSError:
                    pass
                try:
                    rc = proc.wait(timeout=10)
                    if rc == 0 and not os.path.exists(DROPIN_FILE):
                        need_restore = False
                except subprocess.TimeoutExpired:
                    proc.terminate()
                    try:
                        proc.wait(timeout=4)
                    except subprocess.TimeoutExpired:
                        proc.kill()
            elif proc is not None and proc.poll() == 0 and not os.path.exists(DROPIN_FILE):
                need_restore = False
            if need_restore:
                try:
                    subprocess.run(list(DAEMON_CMD) + ["--restore"],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
                    spawn_wpctl_guard()
                except Exception:
                    pass
            self._stop_inhibit()
            self._resume_sdgyrodsu_if_needed()
            with self.lock:
                self.hosts = self._load_hosts()
            self._notify()
            log("Stopped sdcd and restored Steam Deck to normal.")

    def _send_locked(self, msg: dict):
        proc = self.proc
        if proc and proc.poll() is None and proc.stdin:
            try:
                proc.stdin.write(json.dumps(msg) + "\n")
                proc.stdin.flush()
            except OSError:
                pass

    def send_cmd(self, msg: dict):
        with self.lock:
            self._send_locked(msg)

    def wake_temporarily(self, seconds: float = 7.0):
        with self.lock:
            if not self.enabled or not self.screen_off:
                return
            if self.gamepad_active:
                self.stream_view = "off"
            self._apply_screen_off(False)
            if self.state == "connected":
                if self.gamepad_active:
                    self._send_locked({"cmd": "screen", "view": "off"})
                else:
                    self._send_locked({"cmd": "screen"})
                if self.cfg.get("auto_screen_off", True):
                    def _redim():
                        with self.lock:
                            if self.enabled and self.state == "connected" and not self.screen_off:
                                if self.gamepad_active:
                                    self._send_locked({"cmd": "screen", "view": "stream"})
                                else:
                                    self._send_locked({"cmd": "screen"})
                    self.dim_timer = threading.Timer(seconds, _redim)
                    self.dim_timer.daemon = True
                    self.dim_timer.start()

    def toggle_screen(self):
        with self.lock:
            if not self.enabled:
                return
            if self.state == "connected":
                self._send_locked({"cmd": "screen"})
            else:
                self._apply_screen_off(not self.screen_off)

    def set_option(self, key: str, val: bool):
        if key not in ("auto_screen_off", "aod_battery", "aod_game_cover", "xbox_mouse"):
            return
        if key == "xbox_mouse":
            bval = bool(val)
            with self.lifecycle_lock:
                restart_pair: bool | None = None
                with self.lock:
                    self.cfg["xbox_mouse"] = bval
                    self._save_cfg()
                    if self.enabled and self._running_profile == "xbox_elite":
                        if self.state == "connected":
                            # Live toggle: immediately enable/disable mouse reports without dropping connection
                            self._send_locked({"cmd": "options", "xbox_mouse": bval})
                        elif self._running_xbox_mouse != bval:
                            # Idle/pairing: restart sdcd so the SDP descriptor advertised to new hosts updates
                            restart_pair = (self.state == "pairing")
                self._notify()
                if restart_pair is not None:
                    self.stop()
                    self.start(pair=restart_pair)
            return

        with self.lock:
            self.cfg[key] = bool(val)
            self._save_cfg()
            if key == "auto_screen_off" and self.enabled:
                self._send_locked({"cmd": "options", "screen_off": bool(val)})
            if key == "aod_battery" and self.screen_off and not self.gamepad_active:
                self.backlight.dim(full_off=not bool(val))
        self._notify()

    def _on_volume_change(self, pct: int, muted: bool):
        with self.lock:
            self.volume_pct = max(0, min(150, int(pct)))
            self.volume_muted = bool(muted)
            self.volume_ver += 1
        self._notify()

    def _sync_audio_rx(self):
        with self.lock:
            want_audio = (
                self.enabled
                and self.state == "connected"
                and self.gamepad_active
                and self.gamepad_audio_requested
            )
            want_vol_osd = self.enabled and self.gamepad_active
            host = self.gamepad_touch_host
            rate = self.gamepad_audio_rate
            channels = self.gamepad_audio_channels
        if want_audio:
            self.audio_rx.start(allowed_host=host, rate=rate, channels=channels)
        else:
            self.audio_rx.stop()
        if want_vol_osd:
            self.vol_watcher.start()
        else:
            self.vol_watcher.stop()

    def set_gamepad_stream(
        self,
        stream_url: str,
        touch_host: str,
        touch_port: int = 17894,
        audio: bool = False,
        audio_rate: int = 48000,
        audio_channels: int = 2,
    ):
        changed = False
        norm_audio = bool(audio)
        norm_rate = max(8000, min(48000, int(audio_rate or 48000)))
        norm_ch = 1 if int(audio_channels or 2) == 1 else 2
        with self.lock:
            self.gamepad_last_seen = time.monotonic()
            was_active = self.gamepad_active
            url_changed = stream_url != self.gamepad_stream_url
            audio_changed = (
                norm_audio != self.gamepad_audio_requested
                or norm_rate != self.gamepad_audio_rate
                or norm_ch != self.gamepad_audio_channels
            )
            self.gamepad_active = True
            self.gamepad_stream_url = stream_url
            self.gamepad_touch_host = touch_host
            self.gamepad_touch_port = int(touch_port)
            self.gamepad_audio_requested = norm_audio
            self.gamepad_audio_rate = norm_rate
            self.gamepad_audio_channels = norm_ch
            if not was_active or url_changed:
                changed = True
                self.gamepad_stream_ver += 1
                self.stream_view = "stream"
                self.backlight.restore()
                if self.enabled:
                    self._send_locked({"cmd": "streaming", "active": True})
                if self.state == "connected" and not self.screen_off:
                    if self.dim_timer is not None:
                        self._apply_screen_off(True)
                    else:
                        self._send_locked({"cmd": "screen", "view": "stream"})
        self._sync_audio_rx()
        if changed or audio_changed:
            self._notify()
            audio_info = f", audio=UDP:{GAMEPAD_AUDIO_PORT} {norm_rate}Hz/{norm_ch}ch" if norm_audio else ""
            log(f"GamePad stream active (h264): {stream_url} (touch -> {touch_host}:{touch_port}{audio_info})")

    def clear_gamepad_stream(self):
        changed = False
        with self.lock:
            if self.gamepad_active or self.gamepad_stream_url or self.gamepad_audio_requested:
                changed = True
                self.gamepad_active = False
                self.stream_view = "stream"
                self.gamepad_stream_url = ""
                self.gamepad_touch_host = ""
                self.gamepad_audio_requested = False
                self.gamepad_last_seen = 0.0
                if self.enabled:
                    self._send_locked({"cmd": "streaming", "active": False})
                if self.state == "connected" and self.screen_off:
                    full_off = not bool(self.cfg.get("aod_battery", True))
                    self.backlight.dim(full_off=full_off)
        self.audio_rx.stop()
        self.vol_watcher.stop()
        if changed:
            self._notify()
            log("GamePad stream cleared.")

    def check_gamepad_timeout(self, timeout_s: float = 10.0):
        with self.lock:
            expired = (
                self.gamepad_active
                and self.gamepad_last_seen > 0.0
                and (time.monotonic() - self.gamepad_last_seen) > timeout_s
            )
        if expired:
            log(f"GamePad stream heartbeat timed out (>{timeout_s:.1f}s); clearing stream.")
            self.clear_gamepad_stream()

    def send_gamepad_touch(self, action: str, x: float, y: float) -> bool:
        code = {"down": 0, "move": 1, "up": 2}.get(action)
        if code is None:
            return False
        nx = max(0.0, min(1.0, float(x)))
        ny = max(0.0, min(1.0, float(y)))
        with self.lock:
            if not self.gamepad_active or not self.gamepad_touch_host:
                return False
            self.gamepad_touch_seq = (self.gamepad_touch_seq + 1) & 0xFFFFFFFF
            seq = self.gamepad_touch_seq
            host = self.gamepad_touch_host
            port = self.gamepad_touch_port
        pkt = struct.pack("<BIff", code, seq, nx, ny)
        try:
            self._touch_sock.sendto(pkt, (host, port))
            return True
        except OSError:
            return False

    def request_gamepad_keyframe(self) -> bool:
        with self.lock:
            active = self.gamepad_active
            stream_url = self.gamepad_stream_url
        if not active or not stream_url:
            return False
        parsed = urllib.parse.urlparse(stream_url)
        if parsed.scheme != "http" or not parsed.hostname:
            return False
        conn = None
        try:
            conn = http.client.HTTPConnection(parsed.hostname, parsed.port or 80, timeout=1.0)
            conn.request("POST", "/keyframe")
            resp = conn.getresponse()
            resp.read()
            return 200 <= resp.status < 300
        except Exception:
            return False
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def set_profile(
        self,
        profile_id: str,
        repair_addresses: list[str] | None = None,
        start_pairing: bool = False,
    ) -> bool:
        pid = str(profile_id or "").strip()
        if pid not in PROFILE_MAP:
            return False
        with self.lifecycle_lock:
            with self.lock:
                prev_pid = self._current_profile_id()
                was_enabled = self.enabled
                self.cfg["profile"] = pid
                self._save_cfg()
                self.hosts = self._load_hosts()
            if prev_pid != pid:
                log(f"Controller profile switched: {prev_pid} -> {pid}")
            if was_enabled and (prev_pid != pid or start_pairing):
                self.stop()
            for raw_addr in (repair_addresses or []):
                addr = str(raw_addr or "").strip().upper()
                if MAC_RE.match(addr):
                    self.forget_host(addr)
            with self.lock:
                self.hosts = self._load_hosts()
                if start_pairing:
                    self.modal_open = True
            self._notify()
            if start_pairing:
                self.start(pair=True)
            elif was_enabled and prev_pid != pid:
                self.start(pair=False)
        return True

    def repair_host(self, address: str) -> bool:
        addr = (address or "").strip().upper()
        if not MAC_RE.match(addr):
            return False
        with self.lifecycle_lock:
            with self.lock:
                was_enabled = self.enabled
            if was_enabled:
                self.stop()
            self.forget_host(addr)
            with self.lock:
                self.modal_open = True
            self._notify()
            self.start(pair=True)
        return True

    def forget_host(self, address: str):
        addr = (address or "").strip().upper()
        if not MAC_RE.match(addr):
            return
        with self.lock:
            all_remaining = [h for h in self._load_all_hosts() if str(h.get("address", "")).upper() != addr]
            self.all_hosts = all_remaining
            self.hosts = self._filter_hosts(all_remaining)
            if self.target.upper() == addr:
                self.target = ""
            # Persist removal from hosts.json immediately while preserving hosts of other profiles
            hp = os.path.join(CONFIG_DIR, "hosts.json")
            try:
                os.makedirs(CONFIG_DIR, exist_ok=True)
                tmp = hp + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(all_remaining, f, indent=2)
                os.replace(tmp, hp)
            except OSError:
                pass
            if self.enabled and self.proc and self.proc.poll() is None:
                self._send_locked({"cmd": "forget", "address": addr})
        self._notify()
        # Global SteamOS / BlueZ forget (D-Bus RemoveDevice + /var/lib/bluetooth storage & cache wipe)
        ok = False
        try:
            res = subprocess.run(
                list(DAEMON_CMD) + ["--forget", addr],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10,
            )
            ok = res.returncode == 0
        except Exception:
            pass
        if not ok:
            try:
                subprocess.run(
                    ["bluetoothctl", "remove", addr],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=6,
                )
            except Exception:
                pass
        with self.lock:
            all_remaining = [h for h in self._load_all_hosts() if str(h.get("address", "")).upper() != addr]
            self.all_hosts = all_remaining
            self.hosts = self._filter_hosts(all_remaining)
        self._notify()
        log(f"Globally forgot Bluetooth device {addr}.")

    def forget_all(self):
        with self.lock:
            addrs = [str(h.get("address", "")).strip() for h in list(self.hosts) if h.get("address")]
        for addr in addrs:
            self.forget_host(addr)
        with self.lock:
            self._send_locked({"cmd": "pair"})

    def set_cover(self, title: str, raw: bytes | None):
        if not raw:
            for fp in (COVER_PATH, COVER_META_PATH):
                try:
                    if os.path.exists(fp):
                        os.remove(fp)
                except OSError:
                    pass
            with self.lock:
                self.has_cover = False
                self.game_title = ""
                self.game_accent = "#10e88a"
                self.game_cover_ver += 1
            self._notify()
            log("Game cover cleared.")
            return
        tmp = COVER_PATH + ".tmp"
        with open(tmp, "wb") as f:
            f.write(raw)
        os.replace(tmp, COVER_PATH)
        accent = extract_accent_hex(COVER_PATH)
        try:
            with open(COVER_META_PATH, "w", encoding="utf-8") as f:
                json.dump({"title": title, "accent": accent}, f)
        except OSError:
            pass
        with self.lock:
            self.has_cover = True
            self.game_title = title
            self.game_accent = accent
            self.game_cover_ver += 1
        self._notify()
        log(f"Game cover updated: '{title}' accent={accent} ({len(raw)}B)")

    def _read_stdout(self, proc: subprocess.Popen, pair_on_ready: bool, target_on_ready: str | None = None,
                     diag: dict | None = None):
        assert proc.stdout is not None
        action_sent = False
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            kind = ev.get("type")
            if kind == "state":
                with self.lock:
                    if self.proc is not proc or not self.enabled:
                        return
                    prev = self.state
                    self.state = ev.get("state", "idle")
                    self.host = ev.get("host", "")
                    self.target = ev.get("target") or ""
                    self.hosts = ev.get("hosts", self.hosts)
                    self.all_hosts = self._load_all_hosts()
                    self.error = ""
                    if pair_on_ready and not action_sent and self.state in ("idle", "reconnecting", "choose_host"):
                        self._send_locked({"cmd": "pair"})
                        action_sent = True
                    elif target_on_ready and not action_sent and self.state in ("idle", "reconnecting", "choose_host", "pairing"):
                        self.target = target_on_ready
                        self._send_locked({"cmd": "connect", "address": target_on_ready})
                        action_sent = True
                    elif self.state == "pairing" and pair_on_ready:
                        action_sent = True

                    # Auto-open native device picker when >1 paired hosts exist and user hasn't picked one
                    if self.state == "choose_host" and prev != "choose_host" and not target_on_ready and not pair_on_ready:
                        self.modal_open = True
                    elif self.state == "connected":
                        self.modal_open = False

                    if self.state == "connected":
                        want_off = bool(ev.get("screen_off", False))
                        sv = ev.get("stream_view")
                        if sv in ("stream", "ring", "off"):
                            self.stream_view = sv
                        if prev != "connected" and self.gamepad_active:
                            self._send_locked({"cmd": "streaming", "active": True})
                        if want_off and not self.screen_off:
                            if prev != "connected" and not self.gamepad_active:
                                # Short 1.5s grace delay so user sees "Connected" then smoothly dims!
                                self._cancel_dim_timer()
                                def _do_dim():
                                    with self.lock:
                                        if self.enabled and self.state == "connected":
                                            self._apply_screen_off(True)
                                self.dim_timer = threading.Timer(1.5, _do_dim)
                                self.dim_timer.daemon = True
                                self.dim_timer.start()
                            else:
                                self._apply_screen_off(True)
                        elif not want_off and prev != "connected" and self.gamepad_active:
                            self._send_locked({"cmd": "screen", "view": "stream"})
                        elif not want_off and self.screen_off:
                            self._apply_screen_off(False)
                    else:
                        self.stream_view = "stream"
                        if self.screen_off:
                            self._apply_screen_off(False)
                self._sync_audio_rx()
                self._notify()
            elif kind == "brightness":
                try:
                    pct = max(0, min(100, int(ev.get("percent", 50))))
                except (TypeError, ValueError):
                    pct = 50
                cur_hw = self.backlight._read()
                if cur_hw is not None and cur_hw > 0:
                    self.backlight.saved = cur_hw
                with self.lock:
                    self.brightness_pct = pct
                    self.brightness_ver += 1
                self._notify()
            elif kind == "error":
                with self.lock:
                    self.error = ev.get("message", "Error")
                self._notify()
            elif kind == "stopping":
                reason = ev.get("reason", "")
                if reason in ("stopped from the Deck", "system sleep"):
                    with self.lock:
                        if self.proc is proc:
                            self._cancel_dim_timer()
                            self.enabled = False
                            self.state = "off"
                            self.host = ""
                            self.target = ""
                            self.modal_open = False
                            self.screen_off = False
                            self.stream_view = "stream"
                            self.error = ""
                            if reason == "system sleep":
                                self.gamepad_active = False
                                self.gamepad_stream_url = ""
                                self.gamepad_touch_host = ""
                                self.gamepad_audio_requested = False
                                self.gamepad_last_seen = 0.0
                    self.audio_rx.stop()
                    self.vol_watcher.stop()
                    self.backlight.restore()
                    self._notify()
                    threading.Thread(target=self.stop, daemon=True).start()
                    return
            elif kind == "stopped":
                reason = ev.get("reason", "")
                if reason in ("stopped from the Deck", "system sleep"):
                    with self.lock:
                        if self.proc is proc:
                            self._cancel_dim_timer()
                            self.enabled = False
                            self.state = "off"
                            self.host = ""
                            self.target = ""
                            self.modal_open = False
                            self.screen_off = False
                            self.stream_view = "stream"
                            self.error = ""
                            if reason == "system sleep":
                                self.gamepad_active = False
                                self.gamepad_stream_url = ""
                                self.gamepad_touch_host = ""
                                self.gamepad_last_seen = 0.0
                    self.backlight.restore()
                    self._notify()
                    threading.Thread(target=self.stop, daemon=True).start()
                    return
                elif reason.startswith("error"):
                    with self.lock:
                        self.error = reason
                        self.state = "error"
                    self.backlight.restore()
                    self._notify()
        rc = proc.wait()
        sudo_denied = False
        if diag is not None:
            diag["stderr_done"].wait(timeout=2)
            sudo_denied = bool(diag["sudo_denied"])
        cleared = False
        with self.lock:
            if self.proc is proc:
                self.proc = None
                cleared = True
                if self.enabled and rc != 0 and sudo_denied:
                    # Passwordless sudoers rule is missing (e.g. wiped by a SteamOS update):
                    # keep Controller mode in error='perms' so the UI tells the user to re-run install.sh.
                    self.state = "error"
                    self.error = "perms"
                elif self.enabled and self.state != "error":
                    self.enabled = False
                    self.state = "off"
                self.screen_off = False
                self.stream_view = "stream"
        if sudo_denied:
            log("sdcd could not start: passwordless sudo rule missing. Re-run install.sh.")
        if cleared:
            self._stop_inhibit()
            self._resume_sdgyrodsu_if_needed()
        self.backlight.restore()
        self._notify()

    def _read_stderr(self, proc: subprocess.Popen, diag: dict | None = None):
        assert proc.stderr is not None
        try:
            for line in proc.stderr:
                if diag is not None and line.startswith("sudo:") and "password" in line:
                    diag["sudo_denied"] = True
                log("sdcd: " + line.rstrip())
        finally:
            if diag is not None:
                diag["stderr_done"].set()


# ---------------- Minimal Pure-Stdlib CEF CDP Client ----------------

def cdp_eval(ws_url: str, expression: str):
    rest = ws_url.split("://", 1)[1]
    hostport, path = rest.split("/", 1)
    host, port = hostport.split(":")
    s = socket.create_connection((host, int(port)), timeout=3)
    try:
        key = base64.b64encode(os.urandom(16)).decode()
        s.sendall((
            f"GET /{path} HTTP/1.1\r\n"
            f"Host: {hostport}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode())
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = s.recv(4096)
            if not chunk:
                return None
            resp += chunk
        payload = json.dumps({
            "id": 1,
            "method": "Runtime.evaluate",
            "params": {"expression": expression, "returnByValue": True},
        }).encode()
        mask = os.urandom(4)
        hdr = bytearray([0x81])
        n = len(payload)
        if n < 126:
            hdr.append(0x80 | n)
        elif n < 65536:
            hdr.append(0x80 | 126)
            hdr.extend(struct.pack("!H", n))
        else:
            hdr.append(0x80 | 127)
            hdr.extend(struct.pack("!Q", n))
        hdr.extend(mask)
        s.sendall(bytes(hdr) + bytes(b ^ mask[i & 3] for i, b in enumerate(payload)))

        def exact(k):
            out = bytearray()
            while len(out) < k:
                c = s.recv(k - len(out))
                if not c:
                    raise EOFError()
                out.extend(c)
            return bytes(out)

        for _ in range(12):
            h = exact(2)
            ln = h[1] & 0x7F
            if ln == 126:
                ln = struct.unpack("!H", exact(2))[0]
            elif ln == 127:
                ln = struct.unpack("!Q", exact(8))[0]
            data = exact(ln)
            if (h[0] & 0x0F) == 1:
                msg = json.loads(data.decode("utf-8", errors="replace"))
                if msg.get("id") == 1:
                    return msg.get("result", {}).get("result", {}).get("value")
    finally:
        s.close()
    return None


# ---------------- Injected Native Gaming Mode UI (QuickAccess + Settings + AOD) ----------------

I18N_JS = (
    "\n  const I18N = "
    + json.dumps(CEF_I18N, ensure_ascii=False, separators=(",", ":"))
    + r""";
  const _LATAM_RE = /^(419|mx|ar|co|cl|pe|ve|ec|gt|cu|bo|do|hn|py|sv|ni|cr|pa|uy|pr|us)$/;
  const _STEAM_EXACT = {
    english:"en", spanish:"es", latam:"es-419", french:"fr", german:"de", italian:"it",
    portuguese:"pt", brazilian:"pt-BR", schinese:"zh-CN", tchinese:"zh-TW",
    japanese:"ja", koreana:"ko", korean:"ko", russian:"ru", ukrainian:"uk", polish:"pl",
    dutch:"nl", swedish:"sv", norwegian:"no", danish:"da", finnish:"fi", czech:"cs",
    hungarian:"hu", romanian:"ro", bulgarian:"bg", greek:"el", turkish:"tr", thai:"th",
    vietnamese:"vi", indonesian:"id", malay:"ms", arabic:"ar"
  };
  const _PREFIX_MAP = {
    en:"en", fr:"fr", de:"de", it:"it", ja:"ja", ko:"ko", ru:"ru", uk:"uk", pl:"pl",
    nl:"nl", sv:"sv", no:"no", nb:"no", nn:"no", da:"da", fi:"fi", cs:"cs", hu:"hu",
    ro:"ro", bg:"bg", el:"el", tr:"tr", th:"th", vi:"vi", id:"id", ms:"ms", ar:"ar"
  };
  function normLang(raw) {
    const s = String(raw || "").trim().toLowerCase().split(".")[0].split("@")[0].replace(/_/g, "-");
    if (!s) return "en";
    if (_STEAM_EXACT[s]) return _STEAM_EXACT[s];
    const parts = s.split("-").filter(Boolean);
    const base = parts[0] || "";
    const rest = parts.slice(1);
    if (base === "zh" || s.includes("chinese")) {
      if (rest.some(p => p === "tw" || p === "hk" || p === "mo" || p === "hant") || s.includes("tchinese")) return "zh-TW";
      return "zh-CN";
    }
    if (base === "pt" || s.includes("portug") || s.includes("brazil")) {
      if (rest.includes("br") || s.includes("brazil")) return "pt-BR";
      return "pt";
    }
    if (base === "es" || s.includes("spanish") || s.includes("latam")) {
      if (s.includes("latam") || rest.some(p => _LATAM_RE.test(p))) return "es-419";
      return "es";
    }
    if (_PREFIX_MAP[base]) return _PREFIX_MAP[base];
    for (const [k, v] of Object.entries(_STEAM_EXACT)) {
      if (s.includes(k)) return v;
    }
    return "en";
  }
  function getLm() {
    try {
      if (window.LocalizationManager) return window.LocalizationManager;
      if (window.opener && window.opener.LocalizationManager) return window.opener.LocalizationManager;
    } catch (e) {}
    return null;
  }
  function getLang(st) {
    try {
      const lm = getLm();
      const loc = lm && lm.m_rgLocalesToUse && lm.m_rgLocalesToUse[0];
      if (loc) return normLang(loc);
    } catch (e) {}
    if (st && st.lang) return normLang(st.lang);
    try {
      const ql = new URLSearchParams(location.search).get("LANGUAGE");
      if (ql) return normLang(ql);
    } catch (e) {}
    try {
      if (document.documentElement && document.documentElement.lang) {
        return normLang(document.documentElement.lang);
      }
    } catch (e) {}
    return normLang(navigator.language);
  }
  function getStrings(st) {
    const loc = I18N[getLang(st)];
    return loc ? Object.assign({}, I18N.en, loc) : I18N.en;
  }
  function getProfileMeta(s, pid) {
    const id = pid || "xbox_elite";
    const enMap = (I18N.en && I18N.en.profileMeta) || {};
    const locMap = (s && s.profileMeta) || {};
    return Object.assign({}, enMap[id] || enMap.xbox_elite || { name: id, short: "" }, locMap[id] || {});
  }
  function presetIdFor(profile, xboxMouse) {
    const pid = profile || "xbox_elite";
    if (pid === "xbox_elite") return xboxMouse === false ? "xbox_elite_pure" : "xbox_elite_mouse";
    return pid;
  }
  function getPresetMeta(s, presetId) {
    const id = presetId || "xbox_elite_mouse";
    const enMap = (I18N.en && I18N.en.presetMeta) || {};
    const locMap = (s && s.presetMeta) || {};
    const base = enMap[id] || enMap.xbox_elite_mouse || getProfileMeta(s, id);
    return Object.assign({}, base, locMap[id] || {});
  }
  function fmtStr(tpl, vars) {
    let out = String(tpl || "");
    if (vars) {
      for (const [k, v] of Object.entries(vars)) {
        out = out.split("{" + k + "}").join(String(v == null ? "" : v));
      }
    }
    return out;
  }
  function errText(st, s) {
    if (st && st.error === "perms") return (s && s.errPerms) || I18N.en.errPerms;
    return (st && st.error) || (s && s.error) || "Error";
  }
"""
)

QUICKACCESS_JS = r"""
(() => {
  if (window.__XBOX_LINK_QA_V15__) return "already";
  if (window.__xlQaCleanup) { try { window.__xlQaCleanup(); } catch (e) {} }
  window.__XBOX_LINK_QA_V15__ = true;
  const API = "http://127.0.0.1:17892";
""" + I18N_JS + r"""
  for (const sid of ["xbox-link-qa-style", "xbox-link-qa-style-v2", "xbox-link-qa-style-v3", "xbox-link-qa-style-v4"]) {
    const s = document.getElementById(sid);
    if (s) s.remove();
  }
  const style = document.createElement("style");
  style.id = "xbox-link-qa-style-v4";
  style.textContent = `
    #xl-qa-card, #xl-qa-card-v2, #xl-qa-card-v3, #xl-qa-blackout { display: none !important; }
    #xl-qa-sec-v4 {
      display: flex;
      flex-direction: column;
      padding: 0 16px;
      margin: 0 0 14px 0;
      font-family: "Motiva Sans", system-ui, sans-serif;
      box-sizing: border-box;
      flex-shrink: 0;
      user-select: none;
    }
    #xl-qa-hdr-v4 {
      font-size: 16px;
      font-weight: 600;
      letter-spacing: 0.5px;
      text-transform: uppercase;
      color: rgba(255, 255, 255, 0.7);
      padding: 0 0 8px 0;
      line-height: 1.25;
    }
    .xl-qa-row-v4 {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      margin: 0 -16px;
      padding: 10px 16px;
      border-radius: 2px;
      background: transparent;
      color: rgb(220, 222, 223);
      cursor: pointer;
      outline: none;
      box-sizing: border-box;
      transition: background 0.08s ease, color 0.08s ease;
    }
    .xl-qa-row-v4.xl-focused, .xl-qa-row-v4.gpfocus {
      background: rgb(255, 255, 255);
      color: #0e141b;
    }
    .xl-qa-label-wrap {
      display: flex;
      align-items: center;
      gap: 10px;
      min-width: 0;
      flex: 1;
    }
    .xl-qa-ico {
      width: 20px;
      height: 20px;
      display: flex;
      align-items: center;
      justify-content: center;
      flex-shrink: 0;
      color: inherit;
    }
    .xl-qa-txt-col {
      display: flex;
      flex-direction: column;
      min-width: 0;
      flex: 1;
    }
    .xl-qa-lbl {
      font-size: 16px;
      font-weight: 400;
      line-height: 1.25;
      color: inherit;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }
    .xl-qa-sub {
      font-size: 12px;
      line-height: 1.25;
      color: rgba(220, 222, 223, 0.58);
      margin-top: 2px;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
      display: none;
    }
    .xl-qa-sub.show { display: block; }
    .xl-qa-sub-in { display: inline; }
    .xl-qa-row-v4.xl-focused .xl-qa-sub, .xl-qa-row-v4.gpfocus .xl-qa-sub {
      color: rgba(14, 20, 27, 0.72);
    }
    .xl-qa-row-v4.xl-focused .xl-qa-sub.xl-scroll, .xl-qa-row-v4.gpfocus .xl-qa-sub.xl-scroll {
      text-overflow: clip;
    }
    .xl-qa-row-v4.xl-focused .xl-qa-sub.xl-scroll .xl-qa-sub-in,
    .xl-qa-row-v4.gpfocus .xl-qa-sub.xl-scroll .xl-qa-sub-in {
      display: inline-block;
      will-change: transform;
      animation: xlQaMarquee var(--xl-dur, 6s) linear infinite;
    }
    @keyframes xlQaMarquee {
      0%, 16% { transform: translateX(0); }
      58%, 74% { transform: translateX(var(--xl-shift, 0px)); }
      100% { transform: translateX(0); }
    }
    /* Exact native SteamOS toggle pill (38x22, #1a9fff ON, 22px white thumb) */
    .xl-sw {
      width: 38px;
      height: 22px;
      border-radius: 9001px;
      background: rgba(255, 255, 255, 0.15);
      position: relative;
      flex-shrink: 0;
      margin-right: 4px;
      transition: background 0.16s ease;
    }
    .xl-qa-row-v4.xl-focused .xl-sw, .xl-qa-row-v4.gpfocus .xl-sw {
      background: rgba(14, 20, 27, 0.28);
    }
    .xl-sw.on, .xl-qa-row-v4.xl-focused .xl-sw.on, .xl-qa-row-v4.gpfocus .xl-sw.on {
      background: rgb(26, 159, 255);
    }
    .xl-sw-thumb {
      width: 22px;
      height: 22px;
      border-radius: 9001px;
      background: rgb(255, 255, 255);
      box-shadow: 0 1px 3px rgba(0, 0, 0, 0.35);
      position: absolute;
      top: 0;
      left: 0;
      transition: transform 0.16s cubic-bezier(0.22, 1, 0.36, 1);
    }
    .xl-sw.on .xl-sw-thumb {
      transform: translateX(16px);
    }
    /* Native SteamOS right-aligned inline button */
    .xl-action-pill {
      padding: 4px 12px;
      border-radius: 2px;
      background: rgba(255, 255, 255, 0.12);
      color: rgb(220, 222, 223);
      font-size: 14px;
      font-weight: 500;
      flex-shrink: 0;
      transition: background 0.08s ease, color 0.08s ease;
    }
    .xl-qa-row-v4.xl-focused .xl-action-pill, .xl-qa-row-v4.gpfocus .xl-action-pill {
      background: #0e141b;
      color: #ffffff;
    }
  `;
  document.head.appendChild(style);

  function findNavNode(el) {
    if (!el) return null;
    const fk = Object.keys(el).find(k => k.startsWith("__reactFiber"));
    let f = fk ? el[fk] : null;
    for (let i = 0; i < 24 && f; i++) {
      let st = f.memoizedState;
      for (let j = 0; j < 12 && st; j++) {
        const v = st.memoizedState;
        if (v && typeof v === "object") {
          if (v.current && v.current.m_Tree && v.current.m_element) return v.current;
          if (v.m_Tree && v.m_element) return v;
        }
        st = st.next;
      }
      if (f.memoizedProps && f.memoizedProps.node && f.memoizedProps.node.m_Tree) {
        return f.memoizedProps.node;
      }
      f = f.return;
    }
    return null;
  }

  function makeFire(el, fn) {
    return () => {
      const now = Date.now();
      if (el.__xlLastAct && now - el.__xlLastAct < 220) return;
      el.__xlLastAct = now;
      fn();
    };
  }

  function bindActivate(el, fn) {
    const fire = makeFire(el, fn);
    el.__xlFire = fire;
    el.addEventListener("vgp_onok", (e) => {
      e.stopPropagation();
      e.preventDefault();
      fire();
    });
    el.addEventListener("click", (e) => {
      e.stopPropagation();
      fire();
    });
  }

  function updateSubMarquee(row) {
    if (!row) return;
    const sub = row.querySelector(".xl-qa-sub");
    const inner = sub ? sub.querySelector(".xl-qa-sub-in") : null;
    if (!sub || !inner || !sub.classList.contains("show")) {
      if (sub) sub.classList.remove("xl-scroll");
      return;
    }
    const cw = sub.clientWidth;
    if (cw <= 0) {
      sub.classList.remove("xl-scroll");
      return;
    }
    const rectW = inner.getBoundingClientRect ? inner.getBoundingClientRect().width : 0;
    const sw = rectW > 0 ? rectW : sub.scrollWidth;
    const overflow = Math.ceil(sw - cw);
    if (overflow > 2) {
      const sign = sec.dir === "rtl" ? 1 : -1;
      const nextShift = (sign * (overflow + 8)) + "px";
      const nextDur = Math.max(4.5, Math.min(14, (overflow / 38) * 2.4 + 2.2)).toFixed(2) + "s";
      if (inner.style.getPropertyValue("--xl-shift") !== nextShift) {
        inner.style.setProperty("--xl-shift", nextShift);
      }
      if (inner.style.getPropertyValue("--xl-dur") !== nextDur) {
        inner.style.setProperty("--xl-dur", nextDur);
      }
      sub.classList.add("xl-scroll");
    } else {
      sub.classList.remove("xl-scroll");
      inner.style.removeProperty("--xl-shift");
      inner.style.removeProperty("--xl-dur");
    }
  }

  function regNav(tree, parent, el, opts) {
    const node = tree.CreateNode(parent, parent ? parent.m_FocusRing : null);
    const props = Object.assign({}, opts || {});
    if (el.__xlFire && !props.onOKButton) {
      props.onOKButton = () => { el.__xlFire(); return true; };
    }
    node.SetProperties(props);
    if (opts && opts.focusable) {
      el.tabIndex = 0;
      el.classList.add("Focusable");
    }
    const unreg = tree.RegisterNavigationItem(node, el);
    let unsub = null;
    if (opts && opts.focusable && node.SubscribableHasFocus) {
      unsub = node.SubscribableHasFocus.Subscribe((focused) => {
        el.classList.toggle("gpfocus", !!focused);
        el.classList.toggle("xl-focused", !!focused);
        if (focused) {
          try { el.scrollIntoView({ block: "nearest", behavior: "smooth" }); } catch (e) {}
          updateSubMarquee(el);
          requestAnimationFrame(() => updateSubMarquee(el));
        }
      });
    }
    return {
      node,
      cleanup: () => {
        try { if (unsub && unsub.Unsubscribe) unsub.Unsubscribe(); else if (typeof unsub === "function") unsub(); } catch (e) {}
        try { if (unreg) unreg(); } catch (e) {}
      }
    };
  }

  function closeQuickAccessMenu() {
    try {
      const op = window.opener;
      if (op && op.SteamUIStore && typeof op.SteamUIStore.CloseSideMenus === "function") {
        op.SteamUIStore.CloseSideMenus();
        return;
      }
      if (op && op.MainWindowInstance && op.MainWindowInstance.Navigator && op.MainWindowInstance.Navigator.CloseSideMenus) {
        op.MainWindowInstance.Navigator.CloseSideMenus();
      }
    } catch (e) {}
  }

  const sec = document.createElement("div");
  sec.id = "xl-qa-sec-v4";
  sec.className = "Panel";
  sec.innerHTML = `
    <div id="xl-qa-hdr-v4">Deck controller</div>
    <div class="xl-qa-row-v4 Focusable" id="xl-qa-main-v4" tabindex="0">
      <div class="xl-qa-label-wrap">
        <div class="xl-qa-ico">
          <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <rect x="2" y="6" width="20" height="12" rx="6"></rect>
            <path d="M6 12h4M8 10v4"></path>
            <circle cx="15.5" cy="11" r="1" fill="currentColor" stroke="none"></circle>
            <circle cx="17.5" cy="13" r="1" fill="currentColor" stroke="none"></circle>
          </svg>
        </div>
        <div class="xl-qa-txt-col">
          <div class="xl-qa-lbl" id="xl-qa-main-lbl">Controller mode</div>
          <div class="xl-qa-sub" id="xl-qa-main-sub"><span class="xl-qa-sub-in"></span></div>
        </div>
      </div>
      <div class="xl-sw" id="xl-qa-main-sw"><div class="xl-sw-thumb"></div></div>
    </div>
    <div id="xl-qa-hosts-v8" style="display:none;flex-direction:column;"></div>
    <div class="xl-qa-row-v4 Focusable" id="xl-qa-cover-v4" tabindex="0">
      <div class="xl-qa-label-wrap">
        <div class="xl-qa-ico">
          <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round">
            <rect x="3" y="4" width="18" height="16" rx="2.5"></rect>
            <circle cx="8.5" cy="9.5" r="1.4" fill="currentColor" stroke="none"></circle>
            <path d="M21 15.5l-5-4.5-6.5 6.5"></path>
            <path d="M12.5 14.5L9.5 12 3 18"></path>
          </svg>
        </div>
        <div class="xl-qa-txt-col"><div class="xl-qa-lbl" id="xl-qa-cover-lbl">Dimmed game cover</div></div>
      </div>
      <div class="xl-sw" id="xl-qa-cover-sw"><div class="xl-sw-thumb"></div></div>
    </div>
    <div class="xl-qa-row-v4 Focusable" id="xl-qa-aod-v4" tabindex="0">
      <div class="xl-qa-label-wrap">
        <div class="xl-qa-ico">
          <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round">
            <rect x="2" y="7" width="17" height="10" rx="2.2"></rect>
            <path d="M22 10.5v3" stroke-width="2.2"></path>
            <rect x="5" y="10" width="8.5" height="4" rx="0.8" fill="currentColor" stroke="none"></rect>
          </svg>
        </div>
        <div class="xl-qa-txt-col"><div class="xl-qa-lbl" id="xl-qa-aod-lbl">Dimmed battery display</div></div>
      </div>
      <div class="xl-sw" id="xl-qa-aod-sw"><div class="xl-sw-thumb"></div></div>
    </div>
    <div class="xl-qa-row-v4 Focusable" id="xl-qa-pair-v4" tabindex="0">
      <div class="xl-qa-label-wrap">
        <div class="xl-qa-ico">
          <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <path d="M6.5 7.5l11 9-5.5 4.5V3l5.5 4.5-11 9"></path>
          </svg>
        </div>
        <div class="xl-qa-txt-col"><div class="xl-qa-lbl" id="xl-qa-pair-lbl">Pair new device</div></div>
      </div>
      <div class="xl-action-pill" id="xl-qa-pair-btn">Pair</div>
    </div>
  `;

  function post(path, body) {
    return fetch(API + path, {
      method: "POST",
      headers: body ? { "Content-Type": "application/json" } : {},
      body: body ? JSON.stringify(body) : undefined,
    }).catch(() => {});
  }

  let curState = {};
  const mainRow = sec.querySelector("#xl-qa-main-v4");
  const hostsBox = sec.querySelector("#xl-qa-hosts-v8");
  const coverRow = sec.querySelector("#xl-qa-cover-v4");
  const aodRow = sec.querySelector("#xl-qa-aod-v4");
  const pairRow = sec.querySelector("#xl-qa-pair-v4");

  bindActivate(mainRow, () => post(curState.enabled ? "/stop" : "/start"));
  bindActivate(coverRow, () => post("/option", { key: "aod_game_cover", value: !curState.aod_game_cover }));
  bindActivate(aodRow, () => post("/option", { key: "aod_battery", value: !curState.aod_battery }));
  bindActivate(pairRow, () => {
    closeQuickAccessMenu();
    post("/modal/open");
  });

  let mountedParentNode = null;
  let mountedQaLang = null;
  let mountedHostSig = "";
  let hostRows = [];
  let navCleanups = [];

  function unmountNav() {
    while (navCleanups.length) {
      const fn = navCleanups.pop();
      try { fn(); } catch (e) {}
    }
    mountedParentNode = null;
    mountedQaLang = null;
    mountedHostSig = "";
  }

  function qaHostList(st) {
    if (!st || !st.enabled) return [];
    const all = Array.isArray(st.all_hosts) && st.all_hosts.length
      ? st.all_hosts
      : (Array.isArray(st.hosts) ? st.hosts : []);
    return all.length > 1 ? all : [];
  }

  function rebuildQaHostRows(hosts, s) {
    hostsBox.innerHTML = "";
    hostsBox.style.display = hosts.length ? "flex" : "none";
    hostRows = [];
    for (const h of hosts) {
      const row = document.createElement("div");
      row.className = "xl-qa-row-v4 Focusable";
      row.tabIndex = 0;
      row.dataset.addr = h.address || "";
      row.dataset.prof = h.profile || "xbox_elite";
      const hPreset = h.preset || presetIdFor(h.profile, h.xbox_mouse);
      const hMeta = getPresetMeta(s, hPreset);
      row.innerHTML = `
        <div class="xl-qa-label-wrap">
          <div class="xl-qa-ico">
            <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round">
              <rect x="2" y="3" width="20" height="14" rx="2"></rect>
              <path d="M8 21h8M12 17v4"></path>
            </svg>
          </div>
          <div class="xl-qa-txt-col"><div class="xl-qa-lbl"></div><div class="xl-qa-sub show"><span class="xl-qa-sub-in"></span></div></div>
        </div>
        <div class="xl-action-pill"></div>
      `;
      row.querySelector(".xl-qa-lbl").textContent = h.name || h.address || "Bluetooth";
      row.querySelector(".xl-qa-sub-in").textContent = hMeta.name || h.profile || "";
      row.querySelector(".xl-action-pill").textContent = s.connectBtn;
      bindActivate(row, () => post("/connect", { address: h.address }));
      hostsBox.appendChild(row);
      hostRows.push(row);
    }
  }

  function mountIntoQuickAccess() {
    const settingsTab = document.querySelector(".tab_Settings");
    if (!settingsTab) {
      if (mountedParentNode) unmountNav();
      return;
    }
    if (sec.parentElement !== settingsTab) {
      settingsTab.insertBefore(sec, settingsTab.firstChild);
    }
    const tsNode = findNavNode(settingsTab);
    if (!tsNode || !tsNode.m_Tree) return;
    const curLang = getLang(curState);
    const hosts = qaHostList(curState);
    const hostSig = hosts.map(h => (h.address || "") + ":" + (h.name || "") + ":" + (h.preset || presetIdFor(h.profile, h.xbox_mouse))).join("|");
    if (mountedParentNode === tsNode && mountedQaLang === curLang && mountedHostSig === hostSig) return;

    const s = getStrings(curState);
    if (mountedHostSig !== hostSig || mountedQaLang !== curLang) {
      rebuildQaHostRows(hosts, s);
    }

    unmountNav();
    try {
      const tree = tsNode.m_Tree;
      const regs = [];
      regs.push(regNav(tree, tsNode, mainRow, {
        focusable: true, noFocusRing: true, navKey: "xl_qa_main",
        scrollIntoViewWhenChildFocused: true,
        actionDescriptionMap: { 1: s.actToggle },
      }));
      for (let i = 0; i < hostRows.length; i++) {
        regs.push(regNav(tree, tsNode, hostRows[i], {
          focusable: true, noFocusRing: true, navKey: "xl_qa_host_" + i,
          scrollIntoViewWhenChildFocused: true,
          actionDescriptionMap: { 1: s.actConnect },
        }));
      }
      regs.push(regNav(tree, tsNode, coverRow, {
        focusable: true, noFocusRing: true, navKey: "xl_qa_cover",
        scrollIntoViewWhenChildFocused: true,
        actionDescriptionMap: { 1: s.actToggle },
      }));
      regs.push(regNav(tree, tsNode, aodRow, {
        focusable: true, noFocusRing: true, navKey: "xl_qa_aod",
        scrollIntoViewWhenChildFocused: true,
        actionDescriptionMap: { 1: s.actToggle },
      }));
      regs.push(regNav(tree, tsNode, pairRow, {
        focusable: true, noFocusRing: true, navKey: "xl_qa_pair",
        scrollIntoViewWhenChildFocused: true,
        actionDescriptionMap: { 1: s.actSelect || s.actPair },
      }));
      navCleanups = regs.reverse().map(r => r.cleanup);
      mountedParentNode = tsNode;
      mountedQaLang = curLang;
      mountedHostSig = hostSig;
      if (tsNode.EnsureChildrenSorted) tsNode.EnsureChildrenSorted(true);
    } catch (err) {
      unmountNav();
    }
  }

  let prevModalOpen = false;
  window.__xlUpdateQA = function(st) {
    curState = st || {};
    if (curState.modal_open && !prevModalOpen) {
      closeQuickAccessMenu();
    }
    prevModalOpen = !!curState.modal_open;
    mountIntoQuickAccess();
    const s = getStrings(curState);
    const on = !!st.enabled;
    sec.dir = s.rtl ? "rtl" : "ltr";

    sec.querySelector("#xl-qa-hdr-v4").textContent = s.section;
    sec.querySelector("#xl-qa-main-lbl").textContent = s.main;
    sec.querySelector("#xl-qa-cover-lbl").textContent = s.cover;
    sec.querySelector("#xl-qa-aod-lbl").textContent = s.aod;
    sec.querySelector("#xl-qa-pair-lbl").textContent = s.devicesRow || s.pair;
    sec.querySelector("#xl-qa-pair-btn").textContent = s.openBtn || s.pairBtn;

    sec.querySelector("#xl-qa-main-sw").classList.toggle("on", on);
    sec.querySelector("#xl-qa-cover-sw").classList.toggle("on", !!st.aod_game_cover);
    sec.querySelector("#xl-qa-aod-sw").classList.toggle("on", !!st.aod_battery);

    for (const row of hostRows) {
      const addr = (row.dataset.addr || "").toUpperCase();
      const tgt = (st.target || "").toUpperCase();
      const pill = row.querySelector(".xl-action-pill");
      if (on && st.state === "connected" && addr && addr === tgt) pill.textContent = s.connected;
      else if (on && (st.state === "reconnecting" || st.state === "starting") && addr && addr === tgt) pill.textContent = s.connecting;
      else pill.textContent = s.connectBtn;
    }

    const activePreset = st.preset || presetIdFor(st.profile, st.xbox_mouse);
    const pmeta = getPresetMeta(s, activePreset);
    const profName = pmeta.name || "Xbox Elite 2 + Mouse";
    const allHosts = Array.isArray(st.all_hosts) ? st.all_hosts : [];
    const sub = sec.querySelector("#xl-qa-main-sub");
    const subIn = sub.querySelector(".xl-qa-sub-in");
    let subText = "";
    let showSub = false;
    if (!on) {
      if (allHosts.length === 1) {
        const h0 = allHosts[0];
        const h0Name = h0.name || h0.address || "Bluetooth";
        const h0Meta = getPresetMeta(s, h0.preset || presetIdFor(h0.profile, h0.xbox_mouse));
        subText = h0Name + " · " + (h0Meta.name || profName);
        showSub = true;
      } else if (allHosts.length > 1) {
        subText = fmtStr(s.pairedCountFmt || "{n} paired devices", { n: allHosts.length });
        showSub = true;
      }
    } else {
      if (st.state === "connected") subText = s.connected + " · " + (st.host || "Bluetooth") + " · " + profName;
      else if (st.state === "choose_host") subText = s.chooseHost;
      else if (st.state === "pairing") subText = s.pairing + " · " + profName;
      else if (st.state === "reconnecting") subText = s.connecting + " · " + profName;
      else if (st.state === "error") subText = errText(st, s);
      else subText = s.starting + " · " + profName;
      showSub = true;
    }
    if (subIn && subIn.textContent !== subText) subIn.textContent = subText;
    sub.classList.toggle("show", showSub);
    requestAnimationFrame(() => {
      updateSubMarquee(mainRow);
      for (const r of hostRows) updateSubMarquee(r);
    });

    if (on && st.screen_off) {
      document.documentElement.style.opacity = "0";
      document.documentElement.style.pointerEvents = "none";
    } else {
      document.documentElement.style.opacity = "";
      document.documentElement.style.pointerEvents = "";
    }
  };

  const mo = new MutationObserver(() => mountIntoQuickAccess());
  mo.observe(document.body, { childList: true, subtree: true });
  window.__xlQaCleanup = () => {
    mo.disconnect();
    unmountNav();
    sec.remove();
    style.remove();
    delete window.__XBOX_LINK_QA_V15__;
  };
  mountIntoQuickAccess();
  fetch(API + "/state").then(r => r.json()).then(st => window.__xlUpdateQA(st)).catch(() => {});
  return "installed_qa_v15";
})()
"""

BIGPICTURE_JS = r"""
(() => {
  if (window.__XBOX_LINK_BP_V33__) return "already";
  if (window.__xlBpCleanup) { try { window.__xlBpCleanup(); } catch (e) {} }
  window.__XBOX_LINK_BP_V33__ = true;
  const API = "http://127.0.0.1:17892";
""" + I18N_JS + r"""
  for (const sid of ["xbox-link-bp-style", "xbox-link-bp-style-v2", "xbox-link-bp-style-v3", "xbox-link-bp-style-v4"]) {
    const s = document.getElementById(sid);
    if (s) s.remove();
  }
  for (const oldId of [
    "xl-aod-overlay", "xl-awake-pill", "xl-settings-card",
    "xl-aod-overlay-v2", "xl-awake-pill-v2", "xl-settings-card-v2",
    "xl-aod-overlay-v3", "xl-awake-pill-v3", "xl-bt-card-v3",
    "xl-awake-pill-v4", "xl-gp-overlay-v16", "xl-gp-osd-v17"
  ]) {
    const el = document.getElementById(oldId);
    if (el) el.remove();
  }

  const style = document.createElement("style");
  style.id = "xbox-link-bp-style-v4";
  style.textContent = `
    #xl-aod-overlay, #xl-awake-pill, #xl-settings-card,
    #xl-aod-overlay-v2, #xl-awake-pill-v2, #xl-settings-card-v2,
    #xl-aod-overlay-v3, #xl-awake-pill-v3, #xl-bt-card-v3,
    #xl-awake-pill-v4 { display: none !important; }
    #xl-gp-overlay-v16 {
      position: fixed;
      inset: 0;
      z-index: 2147483647;
      background: #000;
      touch-action: none;
      cursor: none;
      display: none;
      align-items: center;
      justify-content: center;
      overflow: hidden;
      user-select: none;
    }
    #xl-gp-overlay-v16.visible { display: flex; }
    #xl-gp-h264-v18, #xl-gp-canvas-v21 {
      width: 100%;
      height: 100%;
      object-fit: contain;
      background: #000;
      pointer-events: none;
      user-select: none;
      -webkit-user-drag: none;
    }
    #xl-gp-osd-v17 {
      position: fixed;
      top: 22px;
      left: 50%;
      transform: translateX(-50%);
      display: flex;
      align-items: center;
      gap: 10px;
      padding: 8px 16px;
      border-radius: 999px;
      background: rgba(16, 20, 26, 0.84);
      backdrop-filter: blur(10px);
      border: 1px solid rgba(255, 255, 255, 0.14);
      box-shadow: 0 8px 24px rgba(0, 0, 0, 0.55);
      color: #eef4fa;
      font-family: "Motiva Sans", system-ui, sans-serif;
      font-size: 13px;
      font-weight: 600;
      pointer-events: none;
      opacity: 0;
      transition: opacity 0.18s ease;
      z-index: 2147483647;
    }
    #xl-gp-osd-v17.visible { opacity: 1; }
    #xl-gp-osd-track-v17 {
      width: 140px;
      height: 6px;
      border-radius: 999px;
      background: rgba(255, 255, 255, 0.18);
      overflow: hidden;
    }
    #xl-gp-osd-fill-v17 {
      height: 100%;
      width: 50%;
      border-radius: 999px;
      background: #1a9fff;
    }
    #xl-gp-osd-txt-v17 {
      min-width: 34px;
      text-align: right;
      font-variant-numeric: tabular-nums;
    }
    #xl-aod-overlay-v4 {
      position: fixed;
      inset: 0;
      z-index: 2147483647;
      background: #000000;
      display: none;
      align-items: center;
      justify-content: center;
      overflow: hidden;
      user-select: none;
      font-family: "Motiva Sans", system-ui, sans-serif;
    }
    #xl-aod-overlay-v4.visible { display: flex; }
    #xl-aod-cover-v4 {
      position: absolute;
      inset: 0;
      width: 100%;
      height: 100%;
      object-fit: cover;
      opacity: 0.36;
      display: none;
      pointer-events: none;
    }
    #xl-aod-vignette-v4 {
      position: absolute;
      inset: 0;
      background: radial-gradient(circle at 50% 50%, rgba(0,0,0,0.34) 15%, rgba(0,0,0,0.68) 65%, rgba(0,0,0,0.92) 100%);
      display: none;
      pointer-events: none;
    }
    #xl-aod-orb-v4 {
      position: absolute;
      width: 340px;
      height: 340px;
      border-radius: 50%;
      filter: blur(55px);
      opacity: 0.14;
      pointer-events: none;
    }
    #xl-aod-ring-wrap-v4 {
      position: relative;
      width: 240px;
      height: 240px;
      display: flex;
      align-items: center;
      justify-content: center;
      z-index: 2;
      pointer-events: none;
    }
    #xl-aod-pct-wrap-v4 {
      position: absolute;
      display: flex;
      flex-direction: column;
      align-items: center;
      justify-content: center;
    }
    #xl-aod-num-row-v4 {
      display: flex;
      align-items: baseline;
      gap: 4px;
    }
    #xl-aod-num-v4 {
      font-size: 64px;
      font-weight: 300;
      color: rgba(235, 246, 255, 0.50);
      line-height: 1;
    }
    #xl-aod-sym-v4 {
      font-size: 24px;
      font-weight: 400;
      opacity: 0.56;
    }
    #xl-aod-bolt-v4 {
      margin-top: 8px;
      display: none;
    }
    #xl-aod-title-v4 {
      position: absolute;
      bottom: 42px;
      left: 0;
      right: 0;
      text-align: center;
      font-size: 11px;
      font-weight: 700;
      letter-spacing: 2px;
      text-transform: uppercase;
      color: rgba(230, 242, 255, 0.38);
      z-index: 2;
      pointer-events: none;
    }
    #xl-aod-hint-v4 {
      position: absolute;
      bottom: 16px;
      left: 0;
      right: 0;
      display: flex;
      align-items: center;
      justify-content: center;
      gap: 6px;
      font-size: 11.5px;
      font-weight: 500;
      letter-spacing: 0.2px;
      color: rgba(220, 236, 250, 0.34);
      z-index: 2;
      pointer-events: none;
    }

    /* Clean SteamOS-native floating pill when connected & screen awake */
    #xl-awake-pill-v4 {
      position: fixed;
      bottom: 22px;
      left: 50%;
      transform: translateX(-50%);
      z-index: 2147483640;
      display: none;
      align-items: center;
      gap: 10px;
      padding: 8px 14px;
      border-radius: 999px;
      background: rgba(20, 25, 32, 0.92);
      backdrop-filter: blur(12px);
      border: 1px solid rgba(255, 255, 255, 0.14);
      box-shadow: 0 8px 28px rgba(0, 0, 0, 0.48);
      font-family: "Motiva Sans", system-ui, sans-serif;
      color: rgb(220, 222, 223);
      font-size: 12.5px;
      user-select: none;
      white-space: nowrap;
    }
    #xl-awake-pill-v4.visible { display: flex; }
    .xl-pill-dot-v4 {
      width: 8px;
      height: 8px;
      border-radius: 50%;
      background: rgb(26, 159, 255);
      box-shadow: 0 0 8px rgba(26, 159, 255, 0.8);
    }
    .xl-mini-btn-v4 {
      padding: 4px 10px;
      border-radius: 2px;
      background: rgba(255, 255, 255, 0.10);
      color: #ffffff;
      font-size: 11.5px;
      font-weight: 600;
      cursor: pointer;
    }
    .xl-mini-btn-v4.danger {
      background: rgba(220, 62, 74, 0.24);
      color: #ffc4c8;
    }

    /* Native Settings -> Bluetooth Rows (ZERO box/card — identical to SteamOS Settings rows!) */
    #xl-bt-sec-v4 {
      display: flex;
      flex-direction: column;
      margin: 0 0 14px 0;
      padding: 0;
      font-family: "Motiva Sans", system-ui, sans-serif;
      user-select: none;
    }
    #xl-bt-hdr-v4 {
      font-size: 13px;
      font-weight: 700;
      letter-spacing: 0.6px;
      text-transform: uppercase;
      color: rgba(220, 222, 223, 0.58);
      padding: 6px 12px 6px 12px;
    }
    .xl-bt-row-v4 {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 16px;
      padding: 12px 12px;
      border-radius: 2px;
      background: transparent;
      color: rgb(220, 222, 223);
      border-bottom: 1px solid rgba(255, 255, 255, 0.06);
      cursor: pointer;
      outline: none;
      box-sizing: border-box;
      transition: background 0.08s ease, color 0.08s ease;
    }
    .xl-bt-row-v4.xl-focused, .xl-bt-row-v4.gpfocus {
      background: rgb(255, 255, 255);
      color: #0e141b;
      border-bottom-color: transparent;
    }
    .xl-bt-left {
      display: flex;
      align-items: center;
      gap: 12px;
      min-width: 0;
      flex: 1;
    }
    .xl-bt-ico {
      width: 22px;
      height: 22px;
      display: flex;
      align-items: center;
      justify-content: center;
      flex-shrink: 0;
      color: inherit;
    }
    .xl-bt-txt {
      display: flex;
      flex-direction: column;
      min-width: 0;
      flex: 1;
    }
    .xl-bt-lbl {
      font-size: 16px;
      font-weight: 400;
      line-height: 1.25;
      color: inherit;
    }
    .xl-bt-desc {
      font-size: 12.5px;
      line-height: 1.3;
      color: rgba(220, 222, 223, 0.56);
      margin-top: 2px;
    }
    .xl-bt-row-v4.xl-focused .xl-bt-desc, .xl-bt-row-v4.gpfocus .xl-bt-desc {
      color: rgba(14, 20, 27, 0.70);
    }
    .xl-bt-sw {
      width: 38px;
      height: 22px;
      border-radius: 9001px;
      background: rgba(255, 255, 255, 0.15);
      position: relative;
      flex-shrink: 0;
      margin-right: 4px;
      transition: background 0.16s ease;
    }
    .xl-bt-row-v4.xl-focused .xl-bt-sw, .xl-bt-row-v4.gpfocus .xl-bt-sw {
      background: rgba(14, 20, 27, 0.28);
    }
    .xl-bt-sw.on, .xl-bt-row-v4.xl-focused .xl-bt-sw.on, .xl-bt-row-v4.gpfocus .xl-bt-sw.on {
      background: rgb(26, 159, 255);
    }
    .xl-bt-sw-thumb {
      width: 22px;
      height: 22px;
      border-radius: 9001px;
      background: rgb(255, 255, 255);
      box-shadow: 0 1px 3px rgba(0, 0, 0, 0.35);
      position: absolute;
      top: 0;
      left: 0;
      transition: transform 0.16s cubic-bezier(0.22, 1, 0.36, 1);
    }
    .xl-bt-sw.on .xl-bt-sw-thumb {
      transform: translateX(16px);
    }
    .xl-bt-action-pill {
      padding: 6px 16px;
      border-radius: 2px;
      background: rgba(255, 255, 255, 0.12);
      color: rgb(220, 222, 223);
      font-size: 14px;
      font-weight: 500;
      flex-shrink: 0;
    }
    .xl-bt-row-v4.xl-focused .xl-bt-action-pill, .xl-bt-row-v4.gpfocus .xl-bt-action-pill {
      background: #0e141b;
      color: #ffffff;
    }

    /* Native SteamOS Connect / Pair Modal */
    #xl-modal-v10 {
      position: fixed;
      inset: 0;
      z-index: 2147483645;
      background: rgba(6, 9, 14, 0.76);
      backdrop-filter: blur(8px);
      display: none;
      align-items: center;
      justify-content: center;
      font-family: "Motiva Sans", system-ui, sans-serif;
      user-select: none;
    }
    #xl-modal-v10.visible { display: flex; }
    #xl-modal-box-v10 {
      width: 540px;
      max-width: 90vw;
      max-height: 82vh;
      overflow-y: auto;
      background: #1b2029;
      border: 1px solid rgba(255, 255, 255, 0.12);
      border-radius: 6px;
      box-shadow: 0 24px 64px rgba(0, 0, 0, 0.72);
      padding: 24px 0 16px 0;
      color: #e6eaef;
      box-sizing: border-box;
    }
    #xl-modal-hdr-v10 {
      padding: 0 24px 14px 24px;
      border-bottom: 1px solid rgba(255, 255, 255, 0.08);
    }
    #xl-modal-title-v10 {
      font-size: 22px;
      font-weight: 700;
      color: #ffffff;
      line-height: 1.2;
    }
    #xl-modal-sub-v10 {
      font-size: 13.5px;
      color: rgba(220, 226, 234, 0.68);
      margin-top: 4px;
    }
    .xl-modal-sec-lbl {
      font-size: 12px;
      font-weight: 700;
      letter-spacing: 0.7px;
      text-transform: uppercase;
      color: rgba(220, 226, 234, 0.55);
      padding: 14px 24px 6px 24px;
    }
    .xl-modal-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 14px;
      padding: 13px 24px;
      color: rgb(225, 228, 232);
      cursor: pointer;
      outline: none;
      transition: background 0.08s ease, color 0.08s ease;
    }
    .xl-modal-row.xl-focused, .xl-modal-row.gpfocus {
      background: #ffffff;
      color: #0e141b;
    }
    .xl-modal-row-left {
      display: flex;
      align-items: center;
      gap: 12px;
      min-width: 0;
      flex: 1;
    }
    .xl-modal-row-ico {
      width: 22px;
      height: 22px;
      display: flex;
      align-items: center;
      justify-content: center;
      flex-shrink: 0;
      color: inherit;
    }
    .xl-modal-row-lbl {
      font-size: 16px;
      font-weight: 500;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }
    .xl-modal-actions {
      display: flex;
      align-items: center;
      gap: 8px;
      flex-shrink: 0;
    }
    .xl-modal-pill {
      padding: 5px 14px;
      border-radius: 2px;
      background: rgba(255, 255, 255, 0.12);
      color: #e6eaef;
      font-size: 13.5px;
      font-weight: 500;
      flex-shrink: 0;
      transition: background 0.08s ease, color 0.08s ease, box-shadow 0.08s ease;
    }
    .xl-modal-pill.active {
      background: rgba(26, 159, 255, 0.24);
      color: #66c2ff;
    }
    .xl-modal-pill.ok {
      background: rgba(16, 232, 138, 0.20);
      color: #4af0a8;
    }
    .xl-modal-pill.forget {
      background: rgba(235, 72, 88, 0.14);
      color: #ff8e99;
    }
    .xl-modal-row.xl-focused .xl-modal-pill, .xl-modal-row.gpfocus .xl-modal-pill {
      background: #0e141b;
      color: #ffffff;
    }
    .xl-modal-row.xl-focused .xl-modal-pill.forget, .xl-modal-row.gpfocus .xl-modal-pill.forget {
      background: rgba(217, 45, 62, 0.12);
      color: #b42332;
    }
    .xl-modal-row.xl-focused.xl-sub-connect .xl-modal-pill.xl-modal-connect {
      background: #0e141b;
      color: #ffffff;
      box-shadow: 0 0 0 2px #1a9fff;
    }
    .xl-modal-row.xl-focused.xl-sub-forget .xl-modal-pill.xl-modal-connect {
      background: rgba(14, 20, 27, 0.12);
      color: #3a4452;
      box-shadow: none;
    }
    .xl-modal-row.xl-focused.xl-sub-forget .xl-modal-pill.forget {
      background: #d92d3e;
      color: #ffffff;
      box-shadow: 0 0 0 2px rgba(217, 45, 62, 0.45);
    }
    #xl-modal-pair-banner-v10 {
      margin: 10px 24px 6px 24px;
      padding: 12px 14px;
      border-radius: 4px;
      background: rgba(26, 159, 255, 0.14);
      border: 1px solid rgba(26, 159, 255, 0.34);
      color: #cfeaff;
      font-size: 13.5px;
      display: none;
      align-items: center;
      gap: 10px;
    }
    #xl-modal-pair-banner-v10.visible { display: flex; }
    .xl-pulse-dot {
      width: 9px;
      height: 9px;
      border-radius: 50%;
      background: #1a9fff;
      box-shadow: 0 0 10px #1a9fff;
      flex-shrink: 0;
      animation: xlPulse 1.2s ease-in-out infinite;
    }
    @keyframes xlPulse {
      0%, 100% { opacity: 1; transform: scale(1); }
      50% { opacity: 0.35; transform: scale(0.78); }
    }
    #xl-modal-foot-v10 {
      margin-top: 10px;
      padding-top: 8px;
      border-top: 1px solid rgba(255, 255, 255, 0.08);
    }
    .xl-bt-dropdown-pill {
      display: inline-flex;
      align-items: center;
      gap: 8px;
      padding: 6px 14px;
      border-radius: 2px;
      background: rgba(255, 255, 255, 0.12);
      color: rgb(220, 222, 223);
      font-size: 14px;
      font-weight: 500;
      flex-shrink: 0;
    }
    .xl-bt-row-v4.xl-focused .xl-bt-dropdown-pill, .xl-bt-row-v4.gpfocus .xl-bt-dropdown-pill {
      background: #0e141b;
      color: #ffffff;
    }
    .xl-bt-caret {
      font-size: 11px;
      opacity: 0.78;
    }
    .xl-modal-row-txt {
      display: flex;
      flex-direction: column;
      min-width: 0;
      flex: 1;
    }
    .xl-modal-row-sub {
      font-size: 12px;
      line-height: 1.3;
      color: rgba(220, 226, 234, 0.62);
      margin-top: 2px;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }
    .xl-modal-row.xl-focused .xl-modal-row-sub, .xl-modal-row.gpfocus .xl-modal-row-sub {
      color: rgba(14, 20, 27, 0.72);
    }
    .xl-modal-row.dimmed .xl-modal-row-lbl {
      opacity: 0.74;
    }
    .xl-modal-row.xl-focused.dimmed .xl-modal-row-lbl, .xl-modal-row.gpfocus.dimmed .xl-modal-row-lbl {
      opacity: 1;
    }
    .xl-modal-pill.warn {
      background: rgba(245, 158, 11, 0.22);
      color: #fcd34d;
    }
    .xl-modal-row.xl-focused .xl-modal-pill.warn, .xl-modal-row.gpfocus .xl-modal-pill.warn {
      background: #b45309;
      color: #ffffff;
    }
    .xl-modal-warn-box {
      margin: 12px 24px 8px 24px;
      padding: 12px 14px;
      border-radius: 4px;
      background: rgba(245, 158, 11, 0.13);
      border: 1px solid rgba(245, 158, 11, 0.36);
      color: #fde68a;
      font-size: 13px;
      line-height: 1.45;
    }
    .xl-modal-warn-step {
      margin-top: 5px;
      color: #fffbeb;
      font-weight: 500;
    }
    #xl-modal-box-v10.wide {
      width: 650px;
    }
    .xl-info-card {
      display: flex;
      flex-direction: column;
      gap: 6px;
      padding: 13px 24px;
      border-bottom: 1px solid rgba(255, 255, 255, 0.06);
      color: rgb(225, 228, 232);
      cursor: pointer;
      outline: none;
      transition: background 0.08s ease, color 0.08s ease;
    }
    .xl-info-card.xl-focused, .xl-info-card.gpfocus {
      background: #ffffff;
      color: #0e141b;
    }
    .xl-info-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
    }
    .xl-info-name {
      font-size: 16px;
      font-weight: 700;
    }
    .xl-info-grid {
      display: flex;
      flex-direction: column;
      gap: 3px;
      font-size: 12.5px;
      line-height: 1.35;
      color: rgba(220, 226, 234, 0.78);
    }
    .xl-info-card.xl-focused .xl-info-grid, .xl-info-card.gpfocus .xl-info-grid {
      color: rgba(14, 20, 27, 0.84);
    }
    .xl-info-k {
      font-weight: 600;
      color: rgba(255, 255, 255, 0.92);
    }
    .xl-info-card.xl-focused .xl-info-k, .xl-info-card.gpfocus .xl-info-k {
      color: #0e141b;
    }
    .xl-info-card.xl-focused .xl-modal-pill, .xl-info-card.gpfocus .xl-modal-pill {
      background: #0e141b;
      color: #ffffff;
    }
  `;
  document.head.appendChild(style);

  function findNavNode(el) {
    if (!el) return null;
    const fk = Object.keys(el).find(k => k.startsWith("__reactFiber"));
    let f = fk ? el[fk] : null;
    for (let i = 0; i < 24 && f; i++) {
      let st = f.memoizedState;
      for (let j = 0; j < 12 && st; j++) {
        const v = st.memoizedState;
        if (v && typeof v === "object") {
          if (v.current && v.current.m_Tree && v.current.m_element) return v.current;
          if (v.m_Tree && v.m_element) return v;
        }
        st = st.next;
      }
      if (f.memoizedProps && f.memoizedProps.node && f.memoizedProps.node.m_Tree) {
        return f.memoizedProps.node;
      }
      f = f.return;
    }
    return null;
  }

  function makeFire(el, fn) {
    return () => {
      const now = Date.now();
      if (el.__xlLastAct && now - el.__xlLastAct < 220) return;
      el.__xlLastAct = now;
      fn();
    };
  }

  function bindActivate(el, fn) {
    const fire = makeFire(el, fn);
    el.__xlFire = fire;
    el.addEventListener("vgp_onok", (e) => {
      e.stopPropagation();
      e.preventDefault();
      fire();
    });
    el.addEventListener("click", (e) => {
      e.stopPropagation();
      fire();
    });
  }

  function regNav(tree, parent, el, opts) {
    const node = tree.CreateNode(parent, parent ? parent.m_FocusRing : null);
    const props = Object.assign({}, opts || {});
    if (el.__xlFire && !props.onOKButton) {
      props.onOKButton = () => { el.__xlFire(); return true; };
    }
    node.SetProperties(props);
    if (opts && opts.focusable) {
      el.tabIndex = 0;
      el.classList.add("Focusable");
    }
    const unreg = tree.RegisterNavigationItem(node, el);
    let unsub = null;
    if (opts && opts.focusable && node.SubscribableHasFocus) {
      unsub = node.SubscribableHasFocus.Subscribe((focused) => {
        el.classList.toggle("gpfocus", !!focused);
        el.classList.toggle("xl-focused", !!focused);
        if (focused) {
          try { el.scrollIntoView({ block: "nearest", behavior: "smooth" }); } catch (e) {}
        }
      });
    }
    return {
      node,
      cleanup: () => {
        try { if (unsub && unsub.Unsubscribe) unsub.Unsubscribe(); else if (typeof unsub === "function") unsub(); } catch (e) {}
        try { if (unreg) unreg(); } catch (e) {}
      }
    };
  }

  function post(path, body) {
    return fetch(API + path, {
      method: "POST",
      headers: body ? { "Content-Type": "application/json" } : {},
      body: body ? JSON.stringify(body) : undefined,
    }).catch(() => {});
  }

  // Fullscreen Dimmed AOD Overlay
  const overlay = document.createElement("div");
  overlay.id = "xl-aod-overlay-v4";
  const R = 104;
  const CIRC = 2 * Math.PI * R;
  overlay.innerHTML = `
    <img id="xl-aod-cover-v4" alt="" />
    <div id="xl-aod-vignette-v4"></div>
    <div id="xl-aod-orb-v4"></div>
    <div id="xl-aod-ring-wrap-v4">
      <svg width="240" height="240" viewBox="0 0 240 240">
        <circle cx="120" cy="120" r="${R}" fill="none" stroke="rgba(255,255,255,0.08)" stroke-width="5" />
        <circle id="xl-aod-glow-v4" cx="120" cy="120" r="${R}" fill="none" stroke="#10e88a" stroke-opacity="0.16"
                stroke-width="14" stroke-linecap="round" stroke-dasharray="${CIRC}" stroke-dashoffset="0"
                transform="rotate(-90 120 120)" />
        <circle id="xl-aod-arc-v4" cx="120" cy="120" r="${R}" fill="none" stroke="#10e88a" stroke-opacity="0.56"
                stroke-width="4.5" stroke-linecap="round" stroke-dasharray="${CIRC}" stroke-dashoffset="0"
                transform="rotate(-90 120 120)" />
      </svg>
      <div id="xl-aod-pct-wrap-v4">
        <div id="xl-aod-num-row-v4">
          <span id="xl-aod-num-v4">100</span>
          <span id="xl-aod-sym-v4">%</span>
        </div>
        <svg id="xl-aod-bolt-v4" width="14" height="20" viewBox="0 0 16 24" fill="#10e88a" fill-opacity="0.62">
          <polygon points="9,0 0,13 7,13 5,24 16,10 9,10"></polygon>
        </svg>
      </div>
    </div>
    <div id="xl-aod-title-v4"></div>
    <div id="xl-aod-hint-v4">
      <span id="xl-aod-hint-pre">Hold</span>
      <svg width="26" height="14" viewBox="0 0 28 16" fill="none" style="flex-shrink:0;">
        <rect x="0.75" y="0.75" width="26.5" height="14.5" rx="7.25" fill="rgba(255,255,255,0.08)" stroke="currentColor" stroke-width="1.2" />
        <circle cx="8" cy="8" r="1.7" fill="currentColor" />
        <circle cx="14" cy="8" r="1.7" fill="currentColor" />
        <circle cx="20" cy="8" r="1.7" fill="currentColor" />
      </svg>
      <span id="xl-aod-hint-post">2s to exit controller mode</span>
    </div>
  `;
  overlay.addEventListener("pointerdown", () => post("/wake"));
  document.body.appendChild(overlay);

  // Fullscreen Wii U GamePad Stream & Touch Overlay
  const gpOverlay = document.createElement("div");
  gpOverlay.id = "xl-gp-overlay-v16";
  gpOverlay.innerHTML = `
    <canvas id="xl-gp-canvas-v21" style="width:100%;height:100%;object-fit:contain;display:none;"></canvas>
    <video id="xl-gp-h264-v18" autoplay muted playsinline style="width:100%;height:100%;object-fit:contain;display:none;"></video>
  `;
  const gpOsd = document.createElement("div");
  gpOsd.id = "xl-gp-osd-v17";
  gpOsd.innerHTML = `
    <svg id="xl-gp-osd-ico-bri" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
      <circle cx="12" cy="12" r="4"></circle>
      <path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"></path>
    </svg>
    <svg id="xl-gp-osd-ico-vol" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="display:none;">
      <polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"></polygon>
      <path d="M15.54 8.46a5 5 0 0 1 0 7.07"></path>
      <path d="M19.07 4.93a10 10 0 0 1 0 14.14"></path>
    </svg>
    <svg id="xl-gp-osd-ico-mute" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="display:none;">
      <polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"></polygon>
      <line x1="22" y1="9" x2="16" y2="15"></line>
      <line x1="16" y1="9" x2="22" y2="15"></line>
    </svg>
    <div id="xl-gp-osd-track-v17"><div id="xl-gp-osd-fill-v17"></div></div>
    <span id="xl-gp-osd-txt-v17">50%</span>
  `;
  const gpCanvas = gpOverlay.querySelector("#xl-gp-canvas-v21");
  const gpVideo = gpOverlay.querySelector("#xl-gp-h264-v18");
  const gpOsdIcoBri = gpOsd.querySelector("#xl-gp-osd-ico-bri");
  const gpOsdIcoVol = gpOsd.querySelector("#xl-gp-osd-ico-vol");
  const gpOsdIcoMute = gpOsd.querySelector("#xl-gp-osd-ico-mute");
  const gpOsdFill = gpOsd.querySelector("#xl-gp-osd-fill-v17");
  const gpOsdTxt = gpOsd.querySelector("#xl-gp-osd-txt-v17");
  let gpVisible = false;
  let gpLoadedVer = -1;
  let gpH264Mode = "none";
  let gpWebCodecsFailed = false;
  let gpRetryTimer = null;
  let gpOsdTimer = null;
  let gpLastBriVer = -1;
  let gpLastVolVer = -1;
  let gpActivePointerId = null;
  let gpLastMoveTs = 0;
  let gpMoveInFlight = false;
  let gpLastCoords = null;
  let gpMseAbort = null;
  let gpMseObjUrl = null;
  let gpDecoder = null;
  let gpMseRunId = 0;
  window.__xlGpStats = { mode: "none", codec: "", frames: 0, queue: 0 };

  function showGpOsd(kind, pct, muted) {
    const isVol = kind === "vol";
    const maxPct = isVol ? 150 : 100;
    const p = Math.max(0, Math.min(maxPct, Math.round(Number(pct) || 0)));
    const isMuted = isVol && (!!muted || p === 0);
    gpOsdIcoBri.style.display = isVol ? "none" : "";
    gpOsdIcoVol.style.display = (isVol && !isMuted) ? "" : "none";
    gpOsdIcoMute.style.display = isMuted ? "" : "none";
    gpOsdFill.style.width = Math.min(100, p) + "%";
    gpOsdFill.style.background = isMuted ? "rgba(255, 255, 255, 0.34)" : "#1a9fff";
    gpOsdTxt.textContent = p + "%";
    gpOsd.classList.add("visible");
    if (gpOsdTimer) clearTimeout(gpOsdTimer);
    gpOsdTimer = setTimeout(() => {
      gpOsdTimer = null;
      gpOsd.classList.remove("visible");
    }, 1500);
  }

  function stopGpH264() {
    gpMseRunId++;
    gpH264Mode = "none";
    if (gpMseAbort) {
      try { gpMseAbort.abort(); } catch (e) {}
      gpMseAbort = null;
    }
    if (gpDecoder) {
      try { if (gpDecoder.state !== "closed") gpDecoder.close(); } catch (e) {}
      gpDecoder = null;
    }
    gpVideo.onerror = null;
    try { gpVideo.pause(); } catch (e) {}
    try { gpVideo.playbackRate = 1.0; } catch (e) {}
    gpVideo.removeAttribute("src");
    try { gpVideo.load(); } catch (e) {}
    if (gpMseObjUrl) {
      try { URL.revokeObjectURL(gpMseObjUrl); } catch (e) {}
      gpMseObjUrl = null;
    }
  }

  function scheduleGpRetry() {
    if (!gpVisible) return;
    if (gpRetryTimer) clearTimeout(gpRetryTimer);
    gpRetryTimer = setTimeout(() => {
      gpRetryTimer = null;
      if (!gpVisible) return;
      loadGpStream(Number(curState.gamepad_stream_ver || 0));
    }, 1000);
  }

  let gpRenderer = null;

  function getGpCanvasRenderer() {
    if (gpRenderer) {
      if (gpRenderer.kind !== "2d" && gpRenderer.gl && gpRenderer.gl.isContextLost && gpRenderer.gl.isContextLost()) {
        gpRenderer = null;
      } else {
        return gpRenderer;
      }
    }
    const glOpts = {
      alpha: false,
      antialias: false,
      depth: false,
      stencil: false,
      desynchronized: true,
      powerPreference: "low-power",
      preserveDrawingBuffer: false,
    };
    let gl = null;
    let kind = "webgl2";
    try { gl = gpCanvas.getContext("webgl2", glOpts); } catch (e) {}
    if (!gl) {
      kind = "webgl";
      try { gl = gpCanvas.getContext("webgl", glOpts); } catch (e) {}
    }
    if (gl) {
      try {
        const vsSrc = "attribute vec2 aPos; varying vec2 vUv; void main(){ vUv = vec2(aPos.x * 0.5 + 0.5, 0.5 - aPos.y * 0.5); gl_Position = vec4(aPos, 0.0, 1.0); }";
        const fsSrc = "precision mediump float; uniform sampler2D uTex; varying vec2 vUv; void main(){ gl_FragColor = texture2D(uTex, vUv); }";
        const compile = (type, src) => {
          const sh = gl.createShader(type);
          gl.shaderSource(sh, src);
          gl.compileShader(sh);
          if (!gl.getShaderParameter(sh, gl.COMPILE_STATUS)) throw new Error("shader");
          return sh;
        };
        const prog = gl.createProgram();
        gl.attachShader(prog, compile(gl.VERTEX_SHADER, vsSrc));
        gl.attachShader(prog, compile(gl.FRAGMENT_SHADER, fsSrc));
        gl.linkProgram(prog);
        if (!gl.getProgramParameter(prog, gl.LINK_STATUS)) throw new Error("link");
        gl.useProgram(prog);
        const vbo = gl.createBuffer();
        gl.bindBuffer(gl.ARRAY_BUFFER, vbo);
        gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 1, -1, -1, 1, 1, 1]), gl.STATIC_DRAW);
        const loc = gl.getAttribLocation(prog, "aPos");
        gl.enableVertexAttribArray(loc);
        gl.vertexAttribPointer(loc, 2, gl.FLOAT, false, 0, 0);
        const tex = gl.createTexture();
        gl.activeTexture(gl.TEXTURE0);
        gl.bindTexture(gl.TEXTURE_2D, tex);
        gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
        gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
        gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
        gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
        gl.uniform1i(gl.getUniformLocation(prog, "uTex"), 0);
        gpRenderer = {
          kind,
          gl,
          draw(frame, fw, fh) {
            gl.viewport(0, 0, fw, fh);
            gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, frame);
            gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);
          },
        };
        return gpRenderer;
      } catch (e) {}
    }
    const ctx2d = gpCanvas.getContext("2d", { alpha: false, desynchronized: true });
    if (!ctx2d) return null;
    gpRenderer = {
      kind: "2d",
      gl: null,
      draw(frame, fw, fh) {
        ctx2d.drawImage(frame, 0, 0, fw, fh);
      },
    };
    return gpRenderer;
  }

  function startGpWebCodecs(ver) {
    if (
      gpWebCodecsFailed ||
      typeof window.VideoDecoder !== "function" ||
      typeof window.EncodedVideoChunk !== "function"
    ) {
      startGpH264Mse(ver);
      return;
    }
    stopGpH264();
    const runId = gpMseRunId;
    const ctrl = new AbortController();
    gpMseAbort = ctrl;
    const url = API + "/gamepad/stream.h264?v=" + encodeURIComponent(String(ver)) + "&t=" + Date.now();

    function fallbackToMse() {
      if (runId !== gpMseRunId || !gpVisible) return;
      gpWebCodecsFailed = true;
      startGpH264Mse(ver);
    }

    fetch(url, { signal: ctrl.signal }).then(async (resp) => {
      if (runId !== gpMseRunId || !gpVisible) return;
      if (resp.status === 404 || !resp.body) {
        fallbackToMse();
        return;
      }
      if (!resp.ok) {
        throw new Error("raw_h264_http_" + resp.status);
      }

      const codecStr = resp.headers.get("X-Video-Codec") || "avc1.42E01F";
      const initW = Math.max(320, parseInt(resp.headers.get("X-Video-Width") || "1280", 10) || 1280);
      const initH = Math.max(180, parseInt(resp.headers.get("X-Video-Height") || "720", 10) || 720);

      let chosenCfg = null;
      for (const hwPref of ["prefer-hardware", "no-preference"]) {
        const cfg = {
          codec: codecStr,
          codedWidth: initW,
          codedHeight: initH,
          hardwareAcceleration: hwPref,
          optimizeForLatency: true,
        };
        try {
          const sup = await VideoDecoder.isConfigSupported(cfg);
          if (sup && sup.supported) {
            chosenCfg = cfg;
            break;
          }
        } catch (e) {}
      }
      if (runId !== gpMseRunId || !gpVisible) return;
      if (!chosenCfg) {
        try { ctrl.abort(); } catch (e) {}
        fallbackToMse();
        return;
      }

      gpVideo.style.display = "none";
      gpCanvas.style.display = "block";
      if (gpCanvas.width !== initW || gpCanvas.height !== initH) {
        gpCanvas.width = initW;
        gpCanvas.height = initH;
      }
      gpH264Mode = "webcodecs";
      const renderer = getGpCanvasRenderer();
      if (!renderer) {
        fallbackToMse();
        return;
      }

      let decodedFrames = 0;
      window.__xlGpStats = { mode: "webcodecs", renderer: renderer.kind, codec: codecStr, frames: 0, queue: 0 };

      let decoder;
      try {
        decoder = new VideoDecoder({
          output(frame) {
            try {
              if (runId !== gpMseRunId || !gpVisible) return;
              const fw = frame.displayWidth || frame.codedWidth || initW;
              const fh = frame.displayHeight || frame.codedHeight || initH;
              if (gpCanvas.width !== fw || gpCanvas.height !== fh) {
                gpCanvas.width = fw;
                gpCanvas.height = fh;
              }
              renderer.draw(frame, fw, fh);
              decodedFrames++;
              window.__xlGpStats.frames = decodedFrames;
            } finally {
              try { frame.close(); } catch (e) {}
            }
          },
          error() {
            if (runId !== gpMseRunId || !gpVisible) return;
            if (decodedFrames === 0) {
              fallbackToMse();
            } else {
              stopGpH264();
              scheduleGpRetry();
            }
          },
        });
        decoder.configure(chosenCfg);
        gpDecoder = decoder;
      } catch (e) {
        fallbackToMse();
        return;
      }

      let acc = new Uint8Array(65536);
      let accLen = 0;
      let gotKey = false;
      let lastKfReqTs = 0;
      const reader = resp.body.getReader();

      function requestOnDemandKf() {
        const nowMs = performance.now();
        if (nowMs - lastKfReqTs < 500) return;
        lastKfReqTs = nowMs;
        fetch(API + "/gamepad/keyframe", { method: "POST" }).catch(() => {});
      }

      function ensureCap(needed) {
        if (needed <= acc.byteLength) return;
        let cap = acc.byteLength;
        while (cap < needed) cap *= 2;
        const grown = new Uint8Array(cap);
        grown.set(acc.subarray(0, accLen), 0);
        acc = grown;
      }

      (function readLoop() {
        reader.read().then(({ value, done }) => {
          if (runId !== gpMseRunId || !gpVisible) {
            try { reader.cancel(); } catch (e) {}
            return;
          }
          if (done) {
            stopGpH264();
            scheduleGpRetry();
            return;
          }
          if (value && value.byteLength > 0) {
            ensureCap(accLen + value.byteLength);
            acc.set(value, accLen);
            accLen += value.byteLength;

            let off = 0;
            const view = new DataView(acc.buffer, acc.byteOffset, accLen);
            while (accLen - off >= 13) {
              const flags = view.getUint8(off);
              const tsHi = view.getUint32(off + 1, false);
              const tsLo = view.getUint32(off + 5, false);
              const plen = view.getUint32(off + 9, false);
              if (plen === 0 || plen > 4 * 1024 * 1024) {
                try { reader.cancel(); } catch (e) {}
                stopGpH264();
                scheduleGpRetry();
                return;
              }
              if (accLen - off < 13 + plen) break;

              const isKey = (flags & 1) !== 0;
              const tsUs = tsHi * 4294967296 + tsLo;
              const payload = acc.subarray(off + 13, off + 13 + plen);
              off += 13 + plen;

              if (!decoder || decoder.state !== "configured") break;
              window.__xlGpStats.queue = decoder.decodeQueueSize;
              if (decoder.decodeQueueSize > 6 && !isKey) {
                gotKey = false;
                requestOnDemandKf();
                continue;
              }
              if (!gotKey) {
                if (!isKey) {
                  requestOnDemandKf();
                  continue;
                }
                gotKey = true;
              }
              try {
                decoder.decode(new EncodedVideoChunk({
                  type: isKey ? "key" : "delta",
                  timestamp: tsUs,
                  data: payload,
                }));
              } catch (e) {
                gotKey = false;
                requestOnDemandKf();
                if (decodedFrames === 0) {
                  try { reader.cancel(); } catch (e2) {}
                  fallbackToMse();
                  return;
                }
              }
            }
            if (off > 0) {
              if (off < accLen) {
                acc.copyWithin(0, off, accLen);
              }
              accLen -= off;
            }
          }
          readLoop();
        }).catch(() => {
          if (runId === gpMseRunId && gpVisible) {
            stopGpH264();
            scheduleGpRetry();
          }
        });
      })();
    }).catch(() => {
      if (runId === gpMseRunId && gpVisible) {
        stopGpH264();
        scheduleGpRetry();
      }
    });
  }

  function startGpH264Mse(ver) {
    stopGpH264();
    const runId = gpMseRunId;
    const ctrl = new AbortController();
    gpMseAbort = ctrl;
    gpCanvas.style.display = "none";
    gpVideo.style.display = "block";
    gpH264Mode = "mse";
    const url = API + "/gamepad/stream.mp4?v=" + encodeURIComponent(String(ver)) + "&t=" + Date.now();

    fetch(url, { signal: ctrl.signal }).then((resp) => {
      if (runId !== gpMseRunId || !gpVisible) return;
      if (!resp.ok || !resp.body || !window.MediaSource) {
        throw new Error("mse_unavailable");
      }
      const codecStr = resp.headers.get("X-Video-Codec") || "avc1.42E01F";
      window.__xlGpStats = { mode: "mse", codec: codecStr, frames: 0, queue: 0 };
      const mime = 'video/mp4; codecs="' + codecStr + '"';
      if (!MediaSource.isTypeSupported(mime)) {
        throw new Error("codec_unsupported");
      }
      const ms = new MediaSource();
      const objUrl = URL.createObjectURL(ms);
      gpMseObjUrl = objUrl;
      gpVideo.playbackRate = 1.0;
      gpVideo.onerror = () => {
        if (runId === gpMseRunId && gpVisible) {
          stopGpH264();
          scheduleGpRetry();
        }
      };
      gpVideo.src = objUrl;

      ms.addEventListener("sourceopen", () => {
        if (runId !== gpMseRunId || !gpVisible) return;
        let sb;
        try {
          sb = ms.addSourceBuffer(mime);
          sb.mode = "segments";
        } catch (e) {
          scheduleGpRetry();
          return;
        }
        const queue = [];
        let queuedBytes = 0;
        let reading = true;
        let appending = false;
        let initialSeekDone = false;
        let lastSeekTs = 0;

        function takeMergedChunk() {
          if (queue.length === 1) {
            const single = queue.pop();
            queuedBytes = 0;
            return single;
          }
          const merged = new Uint8Array(queuedBytes);
          let off = 0;
          for (let i = 0; i < queue.length; i++) {
            merged.set(queue[i], off);
            off += queue[i].byteLength;
          }
          queue.length = 0;
          queuedBytes = 0;
          return merged;
        }

        function pump() {
          if (runId !== gpMseRunId || !gpVisible || appending || sb.updating || !queue.length) return;
          const next = takeMergedChunk();
          appending = true;
          try {
            sb.appendBuffer(next);
          } catch (err) {
            appending = false;
            if (err && err.name === "QuotaExceededError") {
              try {
                if (gpVideo.buffered.length > 0) {
                  const s0 = gpVideo.buffered.start(0);
                  const e0 = gpVideo.buffered.end(gpVideo.buffered.length - 1);
                  if (e0 - s0 > 1.0 && !sb.updating) {
                    queue.unshift(next);
                    queuedBytes += next.byteLength;
                    sb.remove(s0, Math.max(s0, e0 - 0.5));
                    return;
                  }
                }
              } catch (e2) {}
            }
            stopGpH264();
            scheduleGpRetry();
          }
        }

        sb.addEventListener("updateend", () => {
          appending = false;
          if (runId !== gpMseRunId || !gpVisible) return;
          try {
            const blen = gpVideo.buffered.length;
            if (blen > 0) {
              const s0 = gpVideo.buffered.start(0);
              const sLast = gpVideo.buffered.start(blen - 1);
              const eLast = gpVideo.buffered.end(blen - 1);
              const nowMs = performance.now();

              if (!initialSeekDone) {
                initialSeekDone = true;
                if (gpVideo.currentTime < sLast) {
                  gpVideo.currentTime = sLast;
                  lastSeekTs = nowMs;
                }
                if (gpVideo.paused) gpVideo.play().catch(() => {});
              } else {
                if (gpVideo.paused && gpVideo.readyState >= 2) {
                  gpVideo.play().catch(() => {});
                }
                if (!gpVideo.seeking) {
                  const lag = eLast - gpVideo.currentTime;
                  if (gpVideo.currentTime < sLast - 0.05 && (nowMs - lastSeekTs) > 400) {
                    gpVideo.currentTime = sLast;
                    gpVideo.playbackRate = 1.0;
                    lastSeekTs = nowMs;
                  } else if (lag > 0.35 && (nowMs - lastSeekTs) > 1000) {
                    gpVideo.currentTime = Math.max(sLast, eLast - 0.06);
                    gpVideo.playbackRate = 1.0;
                    lastSeekTs = nowMs;
                  } else if (lag > 0.12) {
                    if (gpVideo.playbackRate !== 1.15) gpVideo.playbackRate = 1.15;
                  } else if (lag > 0.05) {
                    if (gpVideo.playbackRate !== 1.06) gpVideo.playbackRate = 1.06;
                  } else if (lag <= 0.03) {
                    if (gpVideo.playbackRate !== 1.0) gpVideo.playbackRate = 1.0;
                  }
                }
              }

              if ((eLast - s0 > 8.0 || (eLast - s0 > 4.0 && !queue.length)) && !sb.updating) {
                const removeEnd = Math.min(gpVideo.currentTime - 0.5, eLast - 1.5);
                if (removeEnd > s0 + 0.5) {
                  sb.remove(s0, removeEnd);
                  return;
                }
              }
            }
          } catch (e) {}
          if (queue.length) pump();
        });

        const reader = resp.body.getReader();
        (function readLoop() {
          reader.read().then(({ value, done }) => {
            if (runId !== gpMseRunId || !gpVisible) {
              try { reader.cancel(); } catch (e) {}
              return;
            }
            if (done) {
              reading = false;
              stopGpH264();
              scheduleGpRetry();
              return;
            }
            if (value && value.byteLength > 0) {
              if (queuedBytes + value.byteLength > 2 * 1024 * 1024) {
                reading = false;
                try { reader.cancel(); } catch (e) {}
                stopGpH264();
                scheduleGpRetry();
                return;
              }
              queue.push(value);
              queuedBytes += value.byteLength;
              pump();
            }
            if (reading) readLoop();
          }).catch(() => {
            if (runId === gpMseRunId && gpVisible) {
              stopGpH264();
              scheduleGpRetry();
            }
          });
        })();
      }, { once: true });
    }).catch(() => {
      if (runId === gpMseRunId && gpVisible) {
        stopGpH264();
        scheduleGpRetry();
      }
    });
  }

  function loadGpStream(ver) {
    if (gpRetryTimer) {
      clearTimeout(gpRetryTimer);
      gpRetryTimer = null;
    }
    if (gpLoadedVer !== ver) gpWebCodecsFailed = false;
    gpLoadedVer = ver;
    startGpWebCodecs(ver);
  }

  function computeGpNormCoords(e) {
    const mediaEl = (gpH264Mode === "webcodecs") ? gpCanvas : gpVideo;
    const rect = mediaEl.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return null;
    const nw = (gpH264Mode === "webcodecs") ? (gpCanvas.width || 1280) : (gpVideo.videoWidth || 1280);
    const nh = (gpH264Mode === "webcodecs") ? (gpCanvas.height || 720) : (gpVideo.videoHeight || 720);
    if (nw <= 0 || nh <= 0) return null;
    const elemAspect = rect.width / rect.height;
    const imgAspect = nw / nh;
    let drawW, drawH, offsetX, offsetY;
    if (elemAspect > imgAspect) {
      drawH = rect.height;
      drawW = drawH * imgAspect;
      offsetX = (rect.width - drawW) * 0.5;
      offsetY = 0;
    } else {
      drawW = rect.width;
      drawH = drawW / imgAspect;
      offsetX = 0;
      offsetY = (rect.height - drawH) * 0.5;
    }
    const nx = (e.clientX - rect.left - offsetX) / drawW;
    const ny = (e.clientY - rect.top - offsetY) / drawH;
    if (nx < 0 || nx > 1 || ny < 0 || ny > 1) return null;
    return { x: nx, y: ny };
  }

  function sendGpTouch(action, pt) {
    return fetch(API + "/gamepad/touch", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action, x: pt.x, y: pt.y }),
    }).catch(() => {});
  }

  gpOverlay.addEventListener("pointerdown", (e) => {
    e.preventDefault();
    e.stopPropagation();
    if (gpActivePointerId !== null) return;
    const pt = computeGpNormCoords(e);
    if (!pt) return;
    gpActivePointerId = e.pointerId;
    gpLastCoords = pt;
    gpLastMoveTs = performance.now();
    try { gpOverlay.setPointerCapture(e.pointerId); } catch (err) {}
    sendGpTouch("down", pt);
  });

  gpOverlay.addEventListener("pointermove", (e) => {
    if (gpActivePointerId !== e.pointerId) return;
    e.preventDefault();
    e.stopPropagation();
    const now = performance.now();
    if (gpMoveInFlight || (now - gpLastMoveTs) < 16) return;
    const pt = computeGpNormCoords(e);
    if (!pt) return;
    gpLastCoords = pt;
    gpLastMoveTs = now;
    gpMoveInFlight = true;
    sendGpTouch("move", pt).finally(() => {
      gpMoveInFlight = false;
    });
  });

  function handleGpPointerUp(e) {
    if (gpActivePointerId !== e.pointerId) return;
    e.preventDefault();
    e.stopPropagation();
    gpActivePointerId = null;
    try { gpOverlay.releasePointerCapture(e.pointerId); } catch (err) {}
    const pt = computeGpNormCoords(e) || gpLastCoords;
    gpLastCoords = null;
    if (pt) sendGpTouch("up", pt);
  }

  gpOverlay.addEventListener("pointerup", handleGpPointerUp);
  gpOverlay.addEventListener("pointercancel", handleGpPointerUp);
  document.body.appendChild(gpOverlay);
  document.body.appendChild(gpOsd);

  // Native SteamOS Unified Modal (Connect/Pair, Profile Selector, Profile Guide, Re-pair Prompt)
  const modalBackdrop = document.createElement("div");
  modalBackdrop.id = "xl-modal-v10";
  modalBackdrop.innerHTML = `
    <div id="xl-modal-box-v10" class="Panel">
      <div id="xl-modal-hdr-v10">
        <div id="xl-modal-title-v10">Deck controller</div>
        <div id="xl-modal-sub-v10">Connect or pair a device</div>
      </div>
      <div id="xl-modal-body-v10"></div>
      <div id="xl-modal-pair-banner-v10">
        <span class="xl-pulse-dot"></span>
        <span id="xl-modal-pair-banner-txt"></span>
      </div>
      <div id="xl-modal-foot-v10">
        <div class="xl-modal-row Focusable" id="xl-modal-close-row-v10" tabindex="0">
          <div class="xl-modal-row-left">
            <div class="xl-modal-row-ico">
              <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                <path d="M18 6L6 18M6 6l12 12"></path>
              </svg>
            </div>
            <div class="xl-modal-row-lbl" id="xl-modal-close-lbl">Close</div>
          </div>
        </div>
      </div>
    </div>
  `;

  const modalBox = modalBackdrop.querySelector("#xl-modal-box-v10");
  const modalBody = modalBackdrop.querySelector("#xl-modal-body-v10");
  const modalCloseRow = modalBackdrop.querySelector("#xl-modal-close-row-v10");
  const modalPairBanner = modalBackdrop.querySelector("#xl-modal-pair-banner-v10");
  const modalPairBannerTxt = modalBackdrop.querySelector("#xl-modal-pair-banner-txt");

  let modalCatchAll = null;
  let modalOpenNow = false;
  let modalRenderSig = "";
  let modalHostRows = [];
  let modalAllRows = [];
  let modalFocusIdx = 0;
  let modalSubAction = 0; // 0 = Connect, 1 = Forget (on host rows)
  let localModalMode = ""; // "" | "pair_pick" | "info"
  let infoReturnTo = "";

  function closeActiveModal() {
    if (localModalMode === "info" && infoReturnTo) {
      localModalMode = infoReturnTo;
      infoReturnTo = "";
      syncModal(curState, getStrings(curState));
      return;
    }
    if (localModalMode) {
      localModalMode = "";
      infoReturnTo = "";
      syncModal(curState, getStrings(curState));
      return;
    }
    post("/modal/close");
  }

  function openLocalModal(mode, returnTo) {
    localModalMode = mode || "";
    infoReturnTo = returnTo || "";
    syncModal(curState, getStrings(curState));
  }

  function startPresetPairing(preset) {
    if (!preset) return;
    localModalMode = "";
    infoReturnTo = "";
    post("/pair", {
      profile: preset.profile || "xbox_elite",
      xbox_mouse: preset.xbox_mouse !== false,
    });
    syncModal(curState, getStrings(curState));
  }

  modalBackdrop.addEventListener("click", (e) => {
    if (e.target === modalBackdrop) closeActiveModal();
  });
  modalBackdrop.addEventListener("vgp_oncancel", (e) => {
    e.stopPropagation();
    e.preventDefault();
    closeActiveModal();
  });
  document.body.appendChild(modalBackdrop);
  bindActivate(modalCloseRow, () => closeActiveModal());

  function getFnc() {
    try {
      return (window.opener && window.opener.FocusNavController) || window.FocusNavController || null;
    } catch (e) {
      return null;
    }
  }

  function detectDirButtons(fnc) {
    let up = 9, down = 10, left = 11, right = 12;
    try {
      const trees = fnc && fnc.m_ActiveContext && fnc.m_ActiveContext.m_rgGamepadNavigationTrees;
      const root = trees && trees.find(t => t && (t.m_Root || t.Root));
      const rn = root && (root.m_Root || root.Root);
      if (rn && typeof rn.ComputeRelativeDirection === "function") {
        for (let b = 0; b < 32; b++) {
          const dc = rn.ComputeRelativeDirection(b, 1);
          // Steam RelativeDirection: 1 = FORWARD (DOWN/RIGHT), 2 = BACKWARD (UP/LEFT)
          if (dc === 2) up = b;
          else if (dc === 1) down = b;
          const dr = rn.ComputeRelativeDirection(b, 2);
          if (dr === 2) left = b;
          else if (dr === 1) right = b;
        }
      }
    } catch (e) {}
    return { up, down, left, right };
  }

  let gpSavedSideMenu = 0;
  let gpSavedQaTab = undefined;

  function getMenuStoreBP() {
    try {
      const op = window.opener;
      const store = op && op.SteamUIStore;
      const win = (store && typeof store.GetFocusedWindowInstance === "function" && store.GetFocusedWindowInstance())
        || (store && store.ActiveWindowInstance)
        || (store && store.WindowStore && store.WindowStore.GamepadUIMainWindowInstance)
        || (op && op.MainWindowInstance);
      return (win && win.MenuStore) || null;
    } catch (e) {
      return null;
    }
  }

  function readOpenSideMenuBP() {
    try {
      const ms = getMenuStoreBP();
      if (!ms) return { menu: 0, tab: undefined };
      let menu = 0;
      if (typeof ms.GetOpenSideMenu === "function") menu = Number(ms.GetOpenSideMenu() || 0);
      else if (typeof ms.m_eOpenSideMenu === "number") menu = ms.m_eOpenSideMenu;
      else if (typeof ms.IsSideMenuVisible === "function") {
        if (ms.IsSideMenuVisible(2)) menu = 2;
        else if (ms.IsSideMenuVisible(1)) menu = 1;
      }
      let tab = undefined;
      if (menu === 2) {
        if (typeof ms.GetQuickAccessTab === "function") tab = ms.GetQuickAccessTab();
        else if (typeof ms.m_QuickAccessTab === "number") tab = ms.m_QuickAccessTab;
      }
      return { menu, tab };
    } catch (e) {
      return { menu: 0, tab: undefined };
    }
  }

  function closeSideMenusBP() {
    try {
      const ms = getMenuStoreBP();
      if (ms && typeof ms.CloseSideMenus === "function") {
        ms.CloseSideMenus();
        return;
      }
      const op = window.opener;
      if (op && op.SteamUIStore && typeof op.SteamUIStore.CloseSideMenus === "function") {
        op.SteamUIStore.CloseSideMenus();
      }
    } catch (e) {}
  }

  function restoreSideMenuBP(menu, tab) {
    if (!menu) return;
    try {
      const ms = getMenuStoreBP();
      if (!ms) return;
      if (menu === 2) {
        if (typeof ms.OpenQuickAccessMenu === "function") {
          if (tab !== undefined) ms.OpenQuickAccessMenu(tab);
          else ms.OpenQuickAccessMenu();
        } else if (typeof ms.OpenSideMenu === "function") {
          ms.OpenSideMenu(2);
        }
      } else if (menu === 1) {
        if (typeof ms.OpenMainMenu === "function") ms.OpenMainMenu();
        else if (typeof ms.OpenSideMenu === "function") ms.OpenSideMenu(1);
      } else if (typeof ms.OpenSideMenu === "function") {
        ms.OpenSideMenu(menu);
      }
    } catch (e) {}
  }

  function setModalFocus(idx, sub) {
    if (!modalAllRows.length) return;
    modalFocusIdx = ((idx % modalAllRows.length) + modalAllRows.length) % modalAllRows.length;
    const isHostRow = modalFocusIdx < modalHostRows.length;
    modalSubAction = isHostRow ? (sub === 1 ? 1 : 0) : 0;
    for (let i = 0; i < modalAllRows.length; i++) {
      const active = i === modalFocusIdx;
      modalAllRows[i].classList.toggle("xl-focused", active);
      modalAllRows[i].classList.toggle("gpfocus", active);
      modalAllRows[i].classList.toggle("xl-sub-connect", active && isHostRow && modalSubAction === 0);
      modalAllRows[i].classList.toggle("xl-sub-forget", active && isHostRow && modalSubAction === 1);
      if (active) {
        try { modalAllRows[i].scrollIntoView({ block: "nearest", behavior: "smooth" }); } catch (e) {}
      }
    }
  }

  function fireFocusedModalRow() {
    const cur = modalAllRows[modalFocusIdx];
    if (!cur) return;
    if (modalFocusIdx < modalHostRows.length && modalSubAction === 1 && cur.__xlFireForget) {
      cur.__xlFireForget();
    } else if (cur.__xlFire) {
      cur.__xlFire();
    }
  }

  function detachModalInput() {
    if (modalCatchAll) {
      try { modalCatchAll.Unregister(); } catch (e) {}
      modalCatchAll = null;
    }
  }

  function attachModalInput() {
    detachModalInput();
    const fnc = getFnc();
    if (!fnc || typeof fnc.SetCatchAllGamepadInput !== "function") return;
    const dirs = detectDirButtons(fnc);
    modalCatchAll = fnc.SetCatchAllGamepadInput((btn, isDown) => {
      if (!modalOpenNow) return false;
      // Allow Steam (27) & QAM (28) to pass through while closing the modal cleanly
      if (btn === 27 || btn === 28) {
        if (isDown) {
          localModalMode = "";
          infoReturnTo = "";
          post("/modal/close");
          syncModal(curState, getStrings(curState));
        }
        return false;
      }
      if (!isDown) return true;
      if (btn === dirs.up) {
        setModalFocus(modalFocusIdx - 1, 0);
        return true;
      }
      if (btn === dirs.down) {
        setModalFocus(modalFocusIdx + 1, 0);
        return true;
      }
      if (btn === dirs.left && modalFocusIdx < modalHostRows.length) {
        setModalFocus(modalFocusIdx, 0);
        return true;
      }
      if (btn === dirs.right && modalFocusIdx < modalHostRows.length) {
        setModalFocus(modalFocusIdx, 1);
        return true;
      }
      if (btn === 1) {
        fireFocusedModalRow();
        return true;
      }
      if (btn === 2) {
        closeActiveModal();
        return true;
      }
      return true;
    });
  }

  function getPresets(st) {
    if (st && Array.isArray(st.pair_presets) && st.pair_presets.length) return st.pair_presets;
    return [
      { id: "xbox_elite_mouse", profile: "xbox_elite", xbox_mouse: true, tier: "primary", bt_name: "Steam Deck (Xbox Elite 2)", native_gyro: false },
      { id: "xbox_elite_pure", profile: "xbox_elite", xbox_mouse: false, tier: "primary", bt_name: "Steam Deck (Xbox Elite 2)", native_gyro: false },
      { id: "dualsense_edge", profile: "dualsense_edge", xbox_mouse: true, tier: "primary", bt_name: "Steam Deck (DualSense Edge)", native_gyro: true },
      { id: "dualsense", profile: "dualsense", xbox_mouse: true, tier: "optional", bt_name: "Steam Deck (DualSense)", native_gyro: true },
      { id: "steam_controller", profile: "steam_controller", xbox_mouse: true, tier: "optional", bt_name: "Steam Deck (Steam Controller)", native_gyro: true },
      { id: "switch_pro", profile: "switch_pro", xbox_mouse: true, tier: "optional", bt_name: "Pro Controller", native_gyro: true },
    ];
  }

  function syncModal(st, s) {
    const blocked = !!(st.enabled && st.screen_off);
    const mode = blocked ? "" : (localModalMode || (st.modal_open ? "connect" : ""));
    if (!mode) {
      if (modalOpenNow) {
        modalOpenNow = false;
        modalRenderSig = "";
        modalBackdrop.classList.remove("visible");
        detachModalInput();
      }
      return;
    }

    const curLang = getLang(st);
    const activePreset = st.preset || presetIdFor(st.profile, st.xbox_mouse);
    const presets = getPresets(st);
    const allHosts = Array.isArray(st.all_hosts) ? st.all_hosts : (Array.isArray(st.hosts) ? st.hosts : []);
    const btName = st.profile_bt_name || "Steam Deck (Xbox Elite 2)";
    const activeMeta = getPresetMeta(s, activePreset);
    const hostSig = allHosts.map(h => (h.address || "") + ":" + (h.name || "") + ":" + (h.preset || presetIdFor(h.profile, h.xbox_mouse))).join("|");
    const renderSig = [mode, curLang, hostSig].join("||");

    modalBox.dir = s.rtl ? "rtl" : "ltr";
    modalBox.classList.toggle("wide", mode === "info" || mode === "pair_pick");
    modalBackdrop.classList.add("visible");

    const titleEl = modalBackdrop.querySelector("#xl-modal-title-v10");
    const subEl = modalBackdrop.querySelector("#xl-modal-sub-v10");
    const closeLbl = modalBackdrop.querySelector("#xl-modal-close-lbl");

    if (mode === "connect") {
      titleEl.textContent = s.section;
      subEl.textContent = st.state === "choose_host" ? s.chooseHost : s.modalSub;
      closeLbl.textContent = s.closeBtn;
      if (st.enabled && st.state === "pairing") {
        modalPairBannerTxt.textContent = fmtStr(s.readyPairFmt || s.readyPair, { bt: btName, preset: activeMeta.name || btName });
        modalPairBanner.classList.add("visible");
      } else if (st.enabled && st.state === "error") {
        modalPairBannerTxt.textContent = errText(st, s);
        modalPairBanner.classList.add("visible");
      } else {
        modalPairBanner.classList.remove("visible");
      }
    } else if (mode === "pair_pick") {
      titleEl.textContent = s.pair;
      subEl.textContent = s.pairPickSub || s.profileModalSub;
      closeLbl.textContent = s.backBtn || s.closeBtn;
      modalPairBanner.classList.remove("visible");
    } else if (mode === "info") {
      titleEl.textContent = s.infoModalTitle;
      subEl.textContent = s.infoModalSub;
      closeLbl.textContent = s.backBtn || s.closeBtn;
      modalPairBanner.classList.remove("visible");
    }

    const needRebuild = !modalOpenNow || modalRenderSig !== renderSig;
    if (needRebuild) {
      const prevMode = modalRenderSig.split("||")[0];
      const sameView = modalOpenNow && prevMode === mode;
      closeSideMenusBP();

      modalBody.innerHTML = "";
      modalHostRows = [];
      const rows = [];

      if (mode === "connect") {
        if (allHosts.length) {
          const secLbl = document.createElement("div");
          secLbl.className = "xl-modal-sec-lbl";
          secLbl.textContent = s.pairedDevices;
          modalBody.appendChild(secLbl);

          for (const h of allHosts) {
            const hPreset = h.preset || presetIdFor(h.profile, h.xbox_mouse);
            const hMeta = getPresetMeta(s, hPreset);
            const row = document.createElement("div");
            row.className = "xl-modal-row Focusable";
            row.tabIndex = 0;
            row.dataset.addr = h.address || "";
            row.innerHTML = `
              <div class="xl-modal-row-left">
                <div class="xl-modal-row-ico">
                  <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round">
                    <rect x="2" y="3" width="20" height="14" rx="2"></rect>
                    <path d="M8 21h8M12 17v4"></path>
                  </svg>
                </div>
                <div class="xl-modal-row-txt">
                  <div class="xl-modal-row-lbl"></div>
                  <div class="xl-modal-row-sub"></div>
                </div>
              </div>
              <div class="xl-modal-actions">
                <div class="xl-modal-pill xl-modal-connect"></div>
                <div class="xl-modal-pill forget xl-modal-forget"></div>
              </div>
            `;
            const connectPill = row.querySelector(".xl-modal-connect");
            const forgetPill = row.querySelector(".xl-modal-forget");
            row.querySelector(".xl-modal-row-lbl").textContent = h.name || h.address || "Bluetooth";
            row.querySelector(".xl-modal-row-sub").textContent = fmtStr(s.pairedAs, { profile: hMeta.name || h.profile || "" });
            connectPill.textContent = s.connectBtn;
            forgetPill.textContent = s.forgetBtn || "Forget";
            bindActivate(row, () => post("/connect", { address: h.address }));
            let lastForgetAt = 0;
            const fireForget = () => {
              const now = Date.now();
              if (now - lastForgetAt < 350) return;
              lastForgetAt = now;
              post("/forget", { address: h.address });
            };
            row.__xlFireForget = fireForget;
            forgetPill.addEventListener("click", (e) => {
              e.stopPropagation();
              e.preventDefault();
              fireForget();
            });
            const rowIdx = modalHostRows.length;
            connectPill.onpointerenter = () => setModalFocus(rowIdx, 0);
            forgetPill.onpointerenter = () => setModalFocus(rowIdx, 1);
            modalBody.appendChild(row);
            modalHostRows.push(row);
            rows.push(row);
          }
        }

        const newLbl = document.createElement("div");
        newLbl.className = "xl-modal-sec-lbl";
        newLbl.textContent = s.pair;
        modalBody.appendChild(newLbl);

        const pairRow = document.createElement("div");
        pairRow.className = "xl-modal-row Focusable";
        pairRow.id = "xl-modal-pair-row-v10";
        pairRow.tabIndex = 0;
        pairRow.innerHTML = `
          <div class="xl-modal-row-left">
            <div class="xl-modal-row-ico">
              <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                <path d="M6.5 7.5l11 9-5.5 4.5V3l5.5 4.5-11 9"></path>
              </svg>
            </div>
            <div class="xl-modal-row-txt">
              <div class="xl-modal-row-lbl"></div>
              <div class="xl-modal-row-sub"></div>
            </div>
          </div>
          <div class="xl-modal-pill" id="xl-modal-pair-pill"></div>
        `;
        pairRow.querySelector(".xl-modal-row-lbl").textContent = s.pair;
        pairRow.querySelector(".xl-modal-row-sub").textContent = s.pairPickHint || s.pairDesc;
        bindActivate(pairRow, () => openLocalModal("pair_pick", ""));
        modalBody.appendChild(pairRow);
        rows.push(pairRow);

      } else if (mode === "pair_pick") {
        for (const [tier, heading] of [["primary", s.profilePrimary], ["optional", s.profileOptional]]) {
          const group = presets.filter(p => p.tier === tier);
          if (!group.length) continue;
          const lbl = document.createElement("div");
          lbl.className = "xl-modal-sec-lbl";
          lbl.textContent = heading;
          modalBody.appendChild(lbl);

          for (const p of group) {
            const pmeta = getPresetMeta(s, p.id);
            const row = document.createElement("div");
            row.className = "xl-modal-row Focusable";
            row.tabIndex = 0;
            row.innerHTML = `
              <div class="xl-modal-row-left">
                <div class="xl-modal-row-ico">
                  <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                    <rect x="2" y="6" width="20" height="12" rx="6"></rect>
                    <path d="M6 12h4M8 10v4"></path>
                    <circle cx="15.5" cy="11" r="1" fill="currentColor" stroke="none"></circle>
                    <circle cx="17.5" cy="13" r="1" fill="currentColor" stroke="none"></circle>
                  </svg>
                </div>
                <div class="xl-modal-row-txt">
                  <div class="xl-modal-row-lbl"></div>
                  <div class="xl-modal-row-sub" style="white-space:normal;"></div>
                </div>
              </div>
              <div class="xl-modal-pill"></div>
            `;
            row.querySelector(".xl-modal-row-lbl").textContent = pmeta.name || p.id;
            row.querySelector(".xl-modal-row-sub").textContent = pmeta.short || p.bt_name;
            row.querySelector(".xl-modal-pill").textContent = s.pairBtn;
            bindActivate(row, () => startPresetPairing(p));
            modalBody.appendChild(row);
            rows.push(row);
          }
        }

        const guideRow = document.createElement("div");
        guideRow.className = "xl-modal-row Focusable";
        guideRow.tabIndex = 0;
        guideRow.style.marginTop = "6px";
        guideRow.style.borderTop = "1px solid rgba(255,255,255,0.06)";
        guideRow.innerHTML = `
          <div class="xl-modal-row-left">
            <div class="xl-modal-row-ico">
              <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                <circle cx="12" cy="12" r="10"></circle>
                <line x1="12" y1="16" x2="12" y2="12"></line>
                <line x1="12" y1="8" x2="12.01" y2="8"></line>
              </svg>
            </div>
            <div class="xl-modal-row-lbl"></div>
          </div>
          <div class="xl-modal-pill active"></div>
        `;
        guideRow.querySelector(".xl-modal-row-lbl").textContent = s.profileGuideRow;
        guideRow.querySelector(".xl-modal-pill").textContent = s.profileInfoBtn;
        bindActivate(guideRow, () => openLocalModal("info", "pair_pick"));
        modalBody.appendChild(guideRow);
        rows.push(guideRow);

      } else if (mode === "info") {
        for (const [tier, heading] of [["primary", s.profilePrimary], ["optional", s.profileOptional]]) {
          const group = presets.filter(p => p.tier === tier);
          if (!group.length) continue;
          const lbl = document.createElement("div");
          lbl.className = "xl-modal-sec-lbl";
          lbl.textContent = heading;
          modalBody.appendChild(lbl);

          for (const p of group) {
            const pmeta = getPresetMeta(s, p.id);
            const card = document.createElement("div");
            card.className = "xl-info-card Focusable";
            card.tabIndex = 0;
            card.innerHTML = `
              <div class="xl-info-head">
                <div class="xl-info-name"></div>
                <div class="xl-modal-pill"></div>
              </div>
              <div class="xl-info-grid">
                <div><span class="xl-info-k"></span> <span class="xl-info-v-gyro"></span></div>
                <div><span class="xl-info-k"></span> <span class="xl-info-v-back"></span></div>
                <div><span class="xl-info-k"></span> <span class="xl-info-v-pads"></span></div>
                <div><span class="xl-info-k"></span> <span class="xl-info-v-batt"></span></div>
                <div><span class="xl-info-k"></span> <span class="xl-info-v-best"></span></div>
              </div>
            `;
            card.querySelector(".xl-info-name").textContent = pmeta.name || p.id;
            card.querySelector(".xl-modal-pill").textContent = s.pairBtn;
            const ks = card.querySelectorAll(".xl-info-k");
            ks[0].textContent = s.infoGyroLbl + ":";
            ks[1].textContent = s.infoBackLbl + ":";
            ks[2].textContent = s.infoPadsLbl + ":";
            ks[3].textContent = s.infoBattLbl + ":";
            ks[4].textContent = s.infoBestLbl + ":";
            card.querySelector(".xl-info-v-gyro").textContent = pmeta.gyro || "";
            card.querySelector(".xl-info-v-back").textContent = pmeta.back || "";
            card.querySelector(".xl-info-v-pads").textContent = pmeta.pads || "";
            card.querySelector(".xl-info-v-batt").textContent = pmeta.batt || "";
            card.querySelector(".xl-info-v-best").textContent = pmeta.best || "";
            bindActivate(card, () => startPresetPairing(p));
            modalBody.appendChild(card);
            rows.push(card);
          }
        }
      }

      modalAllRows = [...rows, modalCloseRow];
      for (let i = 0; i < modalAllRows.length; i++) {
        const idx = i;
        modalAllRows[i].onpointerenter = () => setModalFocus(idx, 0);
      }
      modalOpenNow = true;
      modalRenderSig = renderSig;
      setModalFocus(sameView ? Math.min(modalFocusIdx, modalAllRows.length - 1) : 0, 0);
      attachModalInput();
    } else if (!modalCatchAll) {
      attachModalInput();
    }

    if (mode === "connect") {
      const pairPill = modalBody.querySelector("#xl-modal-pair-pill");
      if (pairPill) {
        if (st.enabled && st.state === "pairing") {
          pairPill.textContent = s.pairing;
          pairPill.className = "xl-modal-pill active";
        } else {
          pairPill.textContent = s.pairBtn;
          pairPill.className = "xl-modal-pill";
        }
      }
      const tgt = (st.target || "").toUpperCase();
      for (const row of modalHostRows) {
        const addr = (row.dataset.addr || "").toUpperCase();
        const pill = row.querySelector(".xl-modal-connect");
        if (st.enabled && st.state === "connected" && addr && addr === tgt) {
          pill.textContent = s.connected;
          pill.className = "xl-modal-pill xl-modal-connect ok";
        } else if (st.enabled && (st.state === "reconnecting" || st.state === "starting") && addr && addr === tgt) {
          pill.textContent = s.connecting;
          pill.className = "xl-modal-pill xl-modal-connect active";
        } else {
          pill.textContent = s.connectBtn;
          pill.className = "xl-modal-pill xl-modal-connect";
        }
        const fPill = row.querySelector(".xl-modal-forget");
        if (fPill) fPill.textContent = s.forgetBtn || "Forget";
      }
    }
  }

  function onModalKeyDown(e) {
    if (!modalOpenNow) return;
    if (e.key === "Escape") {
      e.stopPropagation(); e.preventDefault(); closeActiveModal();
    } else if (e.key === "ArrowUp") {
      e.stopPropagation(); e.preventDefault(); setModalFocus(modalFocusIdx - 1, 0);
    } else if (e.key === "ArrowDown") {
      e.stopPropagation(); e.preventDefault(); setModalFocus(modalFocusIdx + 1, 0);
    } else if (e.key === "ArrowLeft" && modalFocusIdx < modalHostRows.length) {
      e.stopPropagation(); e.preventDefault(); setModalFocus(modalFocusIdx, 0);
    } else if (e.key === "ArrowRight" && modalFocusIdx < modalHostRows.length) {
      e.stopPropagation(); e.preventDefault(); setModalFocus(modalFocusIdx, 1);
    } else if (e.key === "Enter") {
      e.stopPropagation(); e.preventDefault();
      fireFocusedModalRow();
    }
  }
  window.addEventListener("keydown", onModalKeyDown, true);

  // Native Settings -> Bluetooth Section (4 clean SteamOS rows, zero outer card)
  const btSec = document.createElement("div");
  btSec.id = "xl-bt-sec-v4";
  btSec.className = "Panel";
  btSec.innerHTML = `
    <div id="xl-bt-hdr-v4">Deck controller</div>
    <div class="xl-bt-row-v4 Focusable" id="xl-bt-main-v4" tabindex="0">
      <div class="xl-bt-left">
        <div class="xl-bt-ico">
          <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <rect x="2" y="6" width="20" height="12" rx="6"></rect>
            <path d="M6 12h4M8 10v4"></path>
            <circle cx="15.5" cy="11" r="1" fill="currentColor" stroke="none"></circle>
            <circle cx="17.5" cy="13" r="1" fill="currentColor" stroke="none"></circle>
          </svg>
        </div>
        <div class="xl-bt-txt">
          <div class="xl-bt-lbl" id="xl-bt-main-lbl">Controller mode</div>
          <div class="xl-bt-desc" id="xl-bt-main-desc"></div>
        </div>
      </div>
      <div class="xl-bt-sw" id="xl-bt-main-sw"><div class="xl-bt-sw-thumb"></div></div>
    </div>
    <div class="xl-bt-row-v4 Focusable" id="xl-bt-pair-v4" tabindex="0">
      <div class="xl-bt-left">
        <div class="xl-bt-ico">
          <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <path d="M6.5 7.5l11 9-5.5 4.5V3l5.5 4.5-11 9"></path>
          </svg>
        </div>
        <div class="xl-bt-txt">
          <div class="xl-bt-lbl" id="xl-bt-pair-lbl">Devices &amp; pairing</div>
          <div class="xl-bt-desc" id="xl-bt-pair-desc"></div>
        </div>
      </div>
      <div class="xl-bt-action-pill" id="xl-bt-pair-btn">Open</div>
    </div>
    <div class="xl-bt-row-v4 Focusable" id="xl-bt-cover-v4" tabindex="0">
      <div class="xl-bt-left">
        <div class="xl-bt-ico">
          <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round">
            <rect x="3" y="4" width="18" height="16" rx="2.5"></rect>
            <circle cx="8.5" cy="9.5" r="1.4" fill="currentColor" stroke="none"></circle>
            <path d="M21 15.5l-5-4.5-6.5 6.5"></path>
            <path d="M12.5 14.5L9.5 12 3 18"></path>
          </svg>
        </div>
        <div class="xl-bt-txt">
          <div class="xl-bt-lbl" id="xl-bt-cover-lbl">Dimmed game cover</div>
          <div class="xl-bt-desc" id="xl-bt-cover-desc"></div>
        </div>
      </div>
      <div class="xl-bt-sw" id="xl-bt-cover-sw"><div class="xl-bt-sw-thumb"></div></div>
    </div>
    <div class="xl-bt-row-v4 Focusable" id="xl-bt-aod-v4" tabindex="0">
      <div class="xl-bt-left">
        <div class="xl-bt-ico">
          <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round">
            <rect x="2" y="7" width="17" height="10" rx="2.2"></rect>
            <path d="M22 10.5v3" stroke-width="2.2"></path>
            <rect x="5" y="10" width="8.5" height="4" rx="0.8" fill="currentColor" stroke="none"></rect>
          </svg>
        </div>
        <div class="xl-bt-txt">
          <div class="xl-bt-lbl" id="xl-bt-aod-lbl">Dimmed battery display</div>
          <div class="xl-bt-desc" id="xl-bt-aod-desc"></div>
        </div>
      </div>
      <div class="xl-bt-sw" id="xl-bt-aod-sw"><div class="xl-bt-sw-thumb"></div></div>
    </div>
  `;

  let curState = {};
  let loadedCoverVer = -1;
  const btMainRow = btSec.querySelector("#xl-bt-main-v4");
  const btPairRow = btSec.querySelector("#xl-bt-pair-v4");
  const btCoverRow = btSec.querySelector("#xl-bt-cover-v4");
  const btAodRow = btSec.querySelector("#xl-bt-aod-v4");

  bindActivate(btMainRow, () => post(curState.enabled ? "/stop" : "/start"));
  bindActivate(btPairRow, () => post("/modal/open"));
  bindActivate(btCoverRow, () => post("/option", { key: "aod_game_cover", value: !curState.aod_game_cover }));
  bindActivate(btAodRow, () => post("/option", { key: "aod_battery", value: !curState.aod_battery }));

  let btMountedParentNode = null;
  let btMountedLang = null;
  let btNavCleanups = [];

  function unmountBtNav() {
    while (btNavCleanups.length) {
      const fn = btNavCleanups.pop();
      try { fn(); } catch (e) {}
    }
    btMountedParentNode = null;
    btMountedLang = null;
  }

  function getBtShowAllLabels() {
    const labels = new Set(["show all devices", "mostrar todos los dispositivos"]);
    try {
      const lm = getLm();
      if (lm && lm.LocalizeString) {
        for (const tok of [
          "#QuickAccess_Tab_Bluetooth_ShowAllDevices",
          "#Settings_Bluetooth_ShowAllDevices",
          "#Settings_Bluetooth_PairedDevices",
          "#Settings_Bluetooth_AvailableDevices",
          "#Settings_Bluetooth_Enable",
        ]) {
          const s = lm.LocalizeString(tok);
          if (s && !s.startsWith("#")) labels.add(s.trim().toLowerCase());
        }
      }
    } catch (e) {}
    return labels;
  }

  function tryMountBluetoothSettings() {
    if (btMountedParentNode && (!btSec.isConnected || !btMountedParentNode.m_element || !btMountedParentNode.m_element.isConnected)) {
      unmountBtNav();
    }

    const targets = getBtShowAllLabels();
    let showAllEl = null;
    const nodes = document.querySelectorAll("div, span, label");
    for (let i = 0; i < nodes.length; i++) {
      const el = nodes[i];
      if (el.children.length > 0) continue;
      const t = (el.textContent || "").trim().toLowerCase();
      if (!t || !targets.has(t)) continue;
      const r = el.getBoundingClientRect();
      if (r.width > 30 && r.height > 8 && r.x > 260) {
        showAllEl = el;
        break;
      }
    }
    if (!showAllEl) {
      if (btMountedParentNode) unmountBtNav();
      return;
    }

    let cur = showAllEl;
    let leafNode = null;
    while (cur && cur !== document.body) {
      const n = findNavNode(cur);
      if (n && n.m_Tree) { leafNode = n; break; }
      cur = cur.parentElement;
    }
    if (!leafNode) return;

    let containerNode = leafNode.m_Parent;
    while (containerNode && containerNode.m_Parent) {
      const cel = containerNode.m_element;
      if (cel && cel.isConnected && containerNode.m_rgChildren && containerNode.m_rgChildren.length >= 2) {
        break;
      }
      containerNode = containerNode.m_Parent;
    }
    if (!containerNode || !containerNode.m_element || !containerNode.m_Tree) return;

    const hostEl = containerNode.m_element;
    if (btSec.parentElement !== hostEl) {
      hostEl.insertBefore(btSec, hostEl.firstChild);
    }
    const curLang = getLang(curState);
    if (btMountedParentNode === containerNode && btMountedLang === curLang) return;

    unmountBtNav();
    try {
      const s = getStrings(curState);
      const tree = containerNode.m_Tree;
      const regs = [];
      regs.push(regNav(tree, containerNode, btMainRow, {
        focusable: true, noFocusRing: true, navKey: "xl_bt_main",
        scrollIntoViewWhenChildFocused: true,
        actionDescriptionMap: { 1: s.actToggle },
      }));
      regs.push(regNav(tree, containerNode, btPairRow, {
        focusable: true, noFocusRing: true, navKey: "xl_bt_pair",
        scrollIntoViewWhenChildFocused: true,
        actionDescriptionMap: { 1: s.actSelect || s.actPair },
      }));
      regs.push(regNav(tree, containerNode, btCoverRow, {
        focusable: true, noFocusRing: true, navKey: "xl_bt_cover",
        scrollIntoViewWhenChildFocused: true,
        actionDescriptionMap: { 1: s.actToggle },
      }));
      regs.push(regNav(tree, containerNode, btAodRow, {
        focusable: true, noFocusRing: true, navKey: "xl_bt_aod",
        scrollIntoViewWhenChildFocused: true,
        actionDescriptionMap: { 1: s.actToggle },
      }));
      btNavCleanups = regs.reverse().map(r => r.cleanup);
      btMountedParentNode = containerNode;
      btMountedLang = curLang;
      if (containerNode.EnsureChildrenSorted) containerNode.EnsureChildrenSorted(true);
    } catch (err) {
      unmountBtNav();
    }
  }

  window.__xlUpdateBP = function(st) {
    curState = st || {};
    const s = getStrings(curState);
    const on = !!st.enabled;
    const dimmed = on && !!st.screen_off;
    const activePreset = st.preset || presetIdFor(st.profile, st.xbox_mouse);
    const pmeta = getPresetMeta(s, activePreset);
    const btName = st.profile_bt_name || "Steam Deck (Xbox Elite 2)";
    const allHosts = Array.isArray(st.all_hosts) ? st.all_hosts : [];
    btSec.dir = s.rtl ? "rtl" : "ltr";

    // 1. Update Settings -> Bluetooth native rows (4 clean rows)
    btSec.querySelector("#xl-bt-hdr-v4").textContent = s.section;
    btSec.querySelector("#xl-bt-main-lbl").textContent = s.main;
    btSec.querySelector("#xl-bt-pair-lbl").textContent = s.devicesRow || s.pair;
    btSec.querySelector("#xl-bt-pair-btn").textContent = s.openBtn || s.pairBtn;
    const pairDesc = btSec.querySelector("#xl-bt-pair-desc");
    if (allHosts.length > 0) {
      const names = allHosts.slice(0, 3).map(h => h.name || h.address).join(", ");
      const extra = allHosts.length > 3 ? " +" + (allHosts.length - 3) : "";
      pairDesc.textContent = fmtStr(s.devicesPairedDesc || "{n} paired: {names}", { n: allHosts.length, names: names + extra });
    } else {
      pairDesc.textContent = s.devicesEmptyDesc || s.modalSub;
    }
    btSec.querySelector("#xl-bt-cover-lbl").textContent = s.cover;
    btSec.querySelector("#xl-bt-cover-desc").textContent = s.coverDesc;
    btSec.querySelector("#xl-bt-aod-lbl").textContent = s.aod;
    btSec.querySelector("#xl-bt-aod-desc").textContent = s.aodDesc;

    btSec.querySelector("#xl-bt-main-sw").classList.toggle("on", on);
    btSec.querySelector("#xl-bt-cover-sw").classList.toggle("on", !!st.aod_game_cover);
    btSec.querySelector("#xl-bt-aod-sw").classList.toggle("on", !!st.aod_battery);

    const mainDesc = btSec.querySelector("#xl-bt-main-desc");
    if (!on) mainDesc.textContent = s.mainDesc;
    else if (st.state === "connected") mainDesc.textContent = s.connected + " · " + (st.host || "Bluetooth") + " · " + (pmeta.name || "");
    else if (st.state === "choose_host") mainDesc.textContent = s.chooseHost;
    else if (st.state === "pairing") mainDesc.textContent = fmtStr(s.readyPairFmt || s.readyPair, { bt: btName, preset: pmeta.name || btName });
    else if (st.state === "error") mainDesc.textContent = errText(st, s);
    else mainDesc.textContent = s.connecting;
    tryMountBluetoothSettings();
    syncModal(st, s);

    // 2. Update Fullscreen Wii U GamePad Overlay & Dimmed AOD Overlay
    const briVer = Number(st.brightness_ver || 0);
    const volVer = Number(st.volume_ver || 0);
    if (gpLastBriVer === -1) gpLastBriVer = briVer;
    if (gpLastVolVer === -1) gpLastVolVer = volVer;
    const gpStreaming = on && !!st.gamepad_active;
    const gpRingMode = gpStreaming && !!st.screen_off && !st.modal_open && st.stream_view === "ring";
    const showGamepad = gpStreaming && !!st.screen_off && !st.modal_open && !gpRingMode;
    if (gpStreaming) {
      if (briVer > 0 && briVer !== gpLastBriVer) {
        gpLastBriVer = briVer;
        showGpOsd("bri", st.brightness_pct, false);
      }
      if (volVer > 0 && volVer !== gpLastVolVer) {
        gpLastVolVer = volVer;
        showGpOsd("vol", st.volume_pct, !!st.volume_muted);
      }
    } else {
      gpLastBriVer = briVer;
      gpLastVolVer = volVer;
      if (gpOsdTimer) {
        clearTimeout(gpOsdTimer);
        gpOsdTimer = null;
      }
      gpOsd.classList.remove("visible");
    }
    if (showGamepad) {
      if (!gpVisible) {
        const openSide = readOpenSideMenuBP();
        if (openSide.menu > 0) {
          gpSavedSideMenu = openSide.menu;
          gpSavedQaTab = openSide.tab;
        }
        closeSideMenusBP();
      }
      gpOverlay.classList.add("visible");
      const ver = Number(st.gamepad_stream_ver || 0);
      if (!gpVisible || gpLoadedVer !== ver) {
        gpVisible = true;
        loadGpStream(ver);
      }
    } else {
      if (gpActivePointerId !== null) {
        gpActivePointerId = null;
        const pt = gpLastCoords;
        gpLastCoords = null;
        if (pt) sendGpTouch("up", pt);
      }
      if (gpVisible || gpLoadedVer !== -1 || gpMseAbort || gpDecoder) {
        gpVisible = false;
        gpLoadedVer = -1;
        gpWebCodecsFailed = false;
        if (gpRetryTimer) {
          clearTimeout(gpRetryTimer);
          gpRetryTimer = null;
        }
        stopGpH264();
        gpCanvas.style.display = "none";
        gpVideo.style.display = "none";
        gpOverlay.classList.remove("visible");
      }
      if (!on) {
        gpSavedSideMenu = 0;
        gpSavedQaTab = undefined;
      } else if (!st.screen_off && !st.modal_open && gpSavedSideMenu > 0) {
        const savedMenu = gpSavedSideMenu;
        const savedTab = gpSavedQaTab;
        gpSavedSideMenu = 0;
        gpSavedQaTab = undefined;
        restoreSideMenuBP(savedMenu, savedTab);
      }
    }

    const showAod = dimmed && !showGamepad;
    overlay.classList.toggle("visible", showAod);
    if (!showAod) return;

    const showBattery = !!st.aod_battery || gpRingMode;
    const ringWrap = overlay.querySelector("#xl-aod-ring-wrap-v4");
    const orb = overlay.querySelector("#xl-aod-orb-v4");
    const coverEl = overlay.querySelector("#xl-aod-cover-v4");
    const vigEl = overlay.querySelector("#xl-aod-vignette-v4");
    const titleEl = overlay.querySelector("#xl-aod-title-v4");
    const hintEl = overlay.querySelector("#xl-aod-hint-v4");

    if (!showBattery) {
      ringWrap.style.display = "none";
      orb.style.display = "none";
      coverEl.style.display = "none";
      vigEl.style.display = "none";
      titleEl.textContent = "";
      hintEl.style.display = "none";
      return;
    }

    ringWrap.style.display = "flex";
    orb.style.display = "block";
    hintEl.style.display = "flex";
    hintEl.dir = s.rtl ? "rtl" : "ltr";
    const preEl = overlay.querySelector("#xl-aod-hint-pre");
    preEl.textContent = s.exitPre || "";
    preEl.style.display = s.exitPre ? "inline" : "none";
    overlay.querySelector("#xl-aod-hint-post").textContent = s.exitPost || "";

    const useCover = !!st.aod_game_cover && !!st.has_cover;
    if (useCover) {
      if (loadedCoverVer !== st.game_cover_ver) {
        loadedCoverVer = st.game_cover_ver;
        coverEl.src = API + "/cover.jpg?v=" + st.game_cover_ver;
      }
      coverEl.style.display = "block";
      vigEl.style.display = "block";
      titleEl.textContent = st.game_title || "";
    } else {
      coverEl.style.display = "none";
      vigEl.style.display = "none";
      titleEl.textContent = "";
    }

    const pct = Math.max(0, Math.min(100, Number(st.battery || 0)));
    const chg = !!st.charging;
    let color = "#10e88a";
    if (pct <= 15 && !chg) color = "#ff4d5a";
    else if (pct <= 25 && !chg) color = "#f59e0b";
    else if (useCover && st.game_accent) color = st.game_accent;
    else if (chg) color = "#10ebb8";

    orb.style.background = color;
    const offset = CIRC * (1 - pct / 100);
    const arc = overlay.querySelector("#xl-aod-arc-v4");
    const glow = overlay.querySelector("#xl-aod-glow-v4");
    arc.setAttribute("stroke", color);
    arc.setAttribute("stroke-dashoffset", String(offset));
    glow.setAttribute("stroke", color);
    glow.setAttribute("stroke-dashoffset", String(offset));

    overlay.querySelector("#xl-aod-num-v4").textContent = String(pct);
    const sym = overlay.querySelector("#xl-aod-sym-v4");
    sym.style.color = color;
    const bolt = overlay.querySelector("#xl-aod-bolt-v4");
    bolt.setAttribute("fill", color);
    bolt.style.display = chg ? "block" : "none";
  };

  let btMountQueued = false;
  const mo = new MutationObserver(() => {
    if (btMountQueued) return;
    btMountQueued = true;
    requestAnimationFrame(() => {
      btMountQueued = false;
      tryMountBluetoothSettings();
    });
  });
  mo.observe(document.body, { childList: true, subtree: true });
  window.__xlBpCleanup = () => {
    mo.disconnect();
    window.removeEventListener("keydown", onModalKeyDown, true);
    detachModalInput();
    unmountBtNav();
    if (gpRetryTimer) {
      clearTimeout(gpRetryTimer);
      gpRetryTimer = null;
    }
    if (gpOsdTimer) {
      clearTimeout(gpOsdTimer);
      gpOsdTimer = null;
    }
    stopGpH264();
    gpOsd.remove();
    gpOverlay.remove();
    modalBackdrop.remove();
    overlay.remove();
    btSec.remove();
    style.remove();
    delete window.__XBOX_LINK_BP_V33__;
  };
  fetch(API + "/state").then(r => r.json()).then(st => window.__xlUpdateBP(st)).catch(() => {});
  return "installed_bp_v33";
})()
"""


class CefBridge:
    """Watches Steam's local CEF debug server (127.0.0.1:8080) and pushes live state to UI."""

    def __init__(self, mgr: XboxLinkManager):
        self.mgr = mgr
        self.injected_ids: set[str] = set()
        self.target_roles: dict[str, str] = {}
        self.push_ev = threading.Event()
        self.stop_ev = threading.Event()
        self.last_targets: list[dict] = []
        self.last_scan = 0.0
        self.last_batt = read_battery()

    def trigger_push(self):
        self.push_ev.set()

    def _get_targets(self) -> list[dict]:
        try:
            raw = urllib.request.urlopen(CEF_JSON_URL, timeout=1.5).read()
            return json.loads(raw)
        except Exception:
            return []

    def _classify_target(self, t: dict) -> str:
        """Language-independent CEF target classification (works in all 31 SteamOS locales)."""
        tid = t.get("id", "")
        if tid in self.target_roles:
            return self.target_roles[tid]
        title = t.get("title", "")
        url = t.get("url", "")
        ws = t.get("webSocketDebuggerUrl")
        if title.startswith("QuickAccess"):
            role = "qa"
        elif title in ("Steam Big Picture Mode", "SP") or "Big Picture" in title:
            role = "bp"
        elif (
            t.get("type") == "page"
            and ws
            and ("steamloopback.host" in url or url.startswith("about:blank"))
            and not title.startswith(("SharedJSContext", "MainMenu", "notificationtoasts"))
        ):
            try:
                wname = str(cdp_eval(ws, "window.name || ''") or "")
            except Exception:
                return "ignore"
            if wname == "SP" or wname.startswith("SP_"):
                role = "bp"
            elif wname.startswith("QuickAccess"):
                role = "qa"
            else:
                role = "ignore"
        else:
            role = "ignore"
        if tid:
            self.target_roles[tid] = role
        return role

    def _sync_once(self, force_scan: bool = False):
        now = time.monotonic()
        if force_scan or (now - self.last_scan >= 4.0) or not self.last_targets:
            self.last_targets = self._get_targets()
            self.last_scan = now

        if not self.last_targets:
            return

        st_json = json.dumps(self.mgr.snapshot())
        for t in self.last_targets:
            tid = t.get("id", "")
            title = t.get("title", "")
            ws = t.get("webSocketDebuggerUrl")
            if not ws or not tid:
                continue
            role = self._classify_target(t)
            if role == "ignore":
                continue
            try:
                if role == "qa":
                    if tid not in self.injected_ids:
                        cdp_eval(ws, QUICKACCESS_JS)
                        self.injected_ids.add(tid)
                        log(f"Injected Deck Controller switch into {title}")
                    cdp_eval(ws, f"window.__xlUpdateQA && window.__xlUpdateQA({st_json})")
                elif role == "bp":
                    if tid not in self.injected_ids:
                        res = cdp_eval(ws, BIGPICTURE_JS)
                        self.injected_ids.add(tid)
                        log(f"Injected Deck Controller Settings/AOD overlay into {title} ({res})")
                    cdp_eval(ws, f"window.__xlUpdateBP && window.__xlUpdateBP({st_json})")
            except Exception:
                # Target reloaded or closed; drop from cache so next scan re-injects cleanly
                self.injected_ids.discard(tid)
                self.target_roles.pop(tid, None)
                self.last_targets = []

    def run(self):
        # Inject immediately on startup without waiting 5s
        self._sync_once(force_scan=True)
        while not self.stop_ev.is_set():
            # Wake immediately on state change; poll faster (2s) only while streaming is active
            wait_s = 2.0 if self.mgr.gamepad_active else 5.0
            woke = self.push_ev.wait(timeout=wait_s)
            self.push_ev.clear()
            self.mgr.check_gamepad_timeout(7.5)
            cur_batt = read_battery()
            batt_changed = cur_batt != self.last_batt
            self.last_batt = cur_batt
            if woke or batt_changed or not self.injected_ids or (time.monotonic() - self.last_scan >= 5.0):
                self._sync_once(force_scan=not woke)

    def stop(self):
        self.stop_ev.set()
        self.push_ev.set()


def is_loopback(host: str) -> bool:
    """True for 127.0.0.0/8, ::1 and their IPv4-mapped forms (::ffff:127.0.0.1)."""
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    return (getattr(addr, "ipv4_mapped", None) or addr).is_loopback


def start_http_server(mgr: XboxLinkManager) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def _is_local(self) -> bool:
            return is_loopback(self.client_address[0])

        def _allowed(self, method: str, path: str) -> bool:
            """Allow the Deck (loopback) on every route; allow LAN only on NETWORK_ROUTES."""
            if (method, path) in NETWORK_ROUTES or self._is_local():
                return True
            self._reply(403)
            return False

        def _reply(self, code: int, body: bytes = b"", ctype: str = "text/plain"):
            self.send_response(code)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Game-Title")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            if body:
                self.wfile.write(body)

        def _proxy_gamepad_stream(self, req_path: str):
            with mgr.lock:
                active = mgr.gamepad_active
                stream_url = mgr.gamepad_stream_url
            if not active or not stream_url:
                self._reply(404)
                return

            parsed = urllib.parse.urlparse(stream_url)
            if parsed.scheme != "http" or not parsed.hostname:
                self._reply(400)
                return
            host = parsed.hostname
            port = parsed.port or 80
            if req_path == "/gamepad/stream.h264":
                target_path = "/stream.h264"
                default_ctype = "application/octet-stream"
            else:
                target_path = "/stream.mp4"
                default_ctype = "video/mp4"

            try:
                self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 131072)
            except OSError:
                pass

            conn = None
            headers_sent = False
            try:
                conn = http.client.HTTPConnection(host, port, timeout=5.0)
                conn.connect()
                if conn.sock is not None:
                    try:
                        conn.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                        conn.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 131072)
                    except OSError:
                        pass
                conn.request("GET", target_path)
                resp = conn.getresponse()
                if resp.status == 404:
                    self._reply(404)
                    return
                if resp.status != 200:
                    self._reply(502)
                    return

                ctype = resp.getheader("Content-Type") or default_ctype
                vcodec = resp.getheader("X-Video-Codec")
                vwidth = resp.getheader("X-Video-Width")
                vheight = resp.getheader("X-Video-Height")
                self.send_response(200)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header(
                    "Access-Control-Expose-Headers",
                    "X-Video-Codec, X-Video-Width, X-Video-Height",
                )
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
                self.send_header("Pragma", "no-cache")
                self.send_header("Content-Type", ctype)
                if vcodec:
                    self.send_header("X-Video-Codec", vcodec)
                if vwidth:
                    self.send_header("X-Video-Width", vwidth)
                if vheight:
                    self.send_header("X-Video-Height", vheight)
                self.send_header("Connection", "close")
                self.end_headers()
                headers_sent = True

                while mgr.gamepad_active:
                    chunk = resp.read1(32768)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    self.wfile.flush()
            except (
                BrokenPipeError,
                ConnectionResetError,
                ConnectionAbortedError,
                TimeoutError,
                socket.timeout,
                OSError,
                http.client.HTTPException,
            ):
                if not headers_sent:
                    try:
                        self._reply(502)
                    except OSError:
                        pass
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass

        def do_OPTIONS(self):
            if self._allowed("OPTIONS", self.path.split("?", 1)[0]):
                self._reply(204)

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if not self._allowed("GET", path):
                return
            if path == "/ping":
                self._reply(200, b"ok")
            elif path == "/state":
                self._reply(200, json.dumps(mgr.snapshot()).encode(), "application/json")
            elif path in ("/gamepad/stream.mp4", "/gamepad/stream.h264"):
                self._proxy_gamepad_stream(path)
            elif path == "/cover.jpg":
                if os.path.exists(COVER_PATH):
                    try:
                        with open(COVER_PATH, "rb") as f:
                            self._reply(200, f.read(), "image/jpeg")
                        return
                    except OSError:
                        pass
                self._reply(404)
            else:
                self._reply(404)

        def do_POST(self):
            path = self.path.split("?", 1)[0]
            if not self._allowed("POST", path):
                return
            length = int(self.headers.get("Content-Length", "0"))
            if length > 8 * 1024 * 1024:
                self._reply(400)
                return
            raw = self.rfile.read(length) if length > 0 else b""

            if path == "/game":
                if not raw:
                    self._reply(400)
                    return
                title = self.headers.get("X-Game-Title", "").strip()[:60]
                mgr.set_cover(title, raw)
                self._reply(200, b"ok")
            elif path == "/clear":
                mgr.set_cover("", None)
                self._reply(200, b"cleared")
            elif path == "/gamepad/start":
                try:
                    d = json.loads(raw.decode())
                    stream_url = str(d.get("stream_url", "")).strip()
                    touch_port = int(d.get("touch_port", 17894))
                    audio = bool(d.get("audio", False))
                    audio_rate = int(d.get("audio_rate", 48000))
                    audio_channels = int(d.get("audio_channels", 2))
                    parsed = urllib.parse.urlparse(stream_url)
                    if parsed.scheme != "http" or not parsed.netloc:
                        self._reply(400)
                        return
                    host_name = (parsed.hostname or "").strip().lower()
                    if not self._is_local() and (host_name == "localhost" or is_loopback(host_name)):
                        self._reply(403)
                        return
                    touch_host = parsed.hostname or self.client_address[0]
                    mgr.set_gamepad_stream(
                        stream_url,
                        touch_host,
                        touch_port,
                        audio=audio,
                        audio_rate=audio_rate,
                        audio_channels=audio_channels,
                    )
                    self._reply(200, b"ok")
                except Exception:
                    self._reply(400)
            elif path == "/gamepad/stop":
                mgr.clear_gamepad_stream()
                self._reply(200, b"ok")
            elif path == "/gamepad/touch":
                try:
                    d = json.loads(raw.decode())
                    action = str(d.get("action", "")).strip().lower()
                    x = float(d.get("x", 0.0))
                    y = float(d.get("y", 0.0))
                    if action not in ("down", "move", "up"):
                        self._reply(400)
                        return
                    mgr.send_gamepad_touch(action, x, y)
                    self._reply(200, b"ok")
                except Exception:
                    self._reply(400)
            elif path == "/gamepad/keyframe":
                threading.Thread(target=mgr.request_gamepad_keyframe, daemon=True).start()
                self._reply(200, b"ok")
            elif path == "/start":
                threading.Thread(target=mgr.start, kwargs={"pair": False}, daemon=True).start()
                self._reply(200, b"starting")
            elif path == "/stop":
                threading.Thread(target=mgr.stop, daemon=True).start()
                self._reply(200, b"stopping")
            elif path == "/toggle":
                fn = mgr.stop if mgr.enabled else (lambda: mgr.start(pair=False))
                threading.Thread(target=fn, daemon=True).start()
                self._reply(200, b"toggled")
            elif path == "/pair":
                pid: str | None = None
                xm: bool | None = None
                if raw:
                    try:
                        d = json.loads(raw.decode())
                        preset_id = str(d.get("preset", "")).strip()
                        if preset_id in PAIR_PRESET_MAP:
                            pdef = PAIR_PRESET_MAP[preset_id]
                            pid = pdef["profile"]
                            xm = bool(pdef["xbox_mouse"])
                        else:
                            raw_pid = str(d.get("profile", "")).strip()
                            if raw_pid:
                                if raw_pid not in PROFILE_MAP:
                                    self._reply(400)
                                    return
                                pid = raw_pid
                            if "xbox_mouse" in d:
                                xm = bool(d.get("xbox_mouse"))
                    except Exception:
                        self._reply(400)
                        return
                threading.Thread(
                    target=mgr.start_pair,
                    kwargs={"profile_id": pid, "xbox_mouse": xm},
                    daemon=True,
                ).start()
                self._reply(200, b"pairing")
            elif path == "/connect":
                try:
                    d = json.loads(raw.decode())
                    addr = str(d.get("address", "")).strip().upper()
                    if not addr or not MAC_RE.match(addr):
                        self._reply(400)
                        return
                    if not self._is_local():
                        known = {h["address"].upper() for h in mgr._load_all_hosts()}
                        if addr not in known:
                            self._reply(403)
                            return
                    threading.Thread(target=mgr.connect_host, args=(addr,), daemon=True).start()
                    self._reply(200, b"connecting")
                except Exception:
                    self._reply(400)
            elif path == "/modal/open":
                mgr.open_modal()
                self._reply(200, b"ok")
            elif path == "/modal/close":
                mgr.close_modal()
                self._reply(200, b"ok")
            elif path == "/screen":
                mgr.toggle_screen()
                self._reply(200, b"ok")
            elif path == "/wake":
                mgr.wake_temporarily(7.0)
                self._reply(200, b"ok")
            elif path == "/forget":
                addr = ""
                if raw:
                    try:
                        d = json.loads(raw.decode())
                        addr = str(d.get("address", "")).strip()
                    except Exception:
                        addr = ""
                if addr:
                    threading.Thread(target=mgr.forget_host, args=(addr,), daemon=True).start()
                else:
                    threading.Thread(target=mgr.forget_all, daemon=True).start()
                self._reply(200, b"ok")
            elif path == "/profile":
                try:
                    d = json.loads(raw.decode())
                    pid = str(d.get("profile", "")).strip()
                    if pid not in PROFILE_MAP:
                        self._reply(400)
                        return
                    repair_addrs = d.get("repair_addresses")
                    if not isinstance(repair_addrs, list):
                        repair_addrs = None
                    start_pairing = bool(d.get("start_pairing", False))
                    threading.Thread(
                        target=mgr.set_profile,
                        kwargs={
                            "profile_id": pid,
                            "repair_addresses": repair_addrs,
                            "start_pairing": start_pairing,
                        },
                        daemon=True,
                    ).start()
                    self._reply(200, b"ok")
                except Exception:
                    self._reply(400)
            elif path == "/repair":
                try:
                    d = json.loads(raw.decode())
                    addr = str(d.get("address", "")).strip()
                    if not addr:
                        self._reply(400)
                        return
                    threading.Thread(target=mgr.repair_host, args=(addr,), daemon=True).start()
                    self._reply(200, b"ok")
                except Exception:
                    self._reply(400)
            elif path == "/option":
                try:
                    d = json.loads(raw.decode())
                    key = str(d.get("key", ""))
                    val = bool(d.get("value"))
                    if key == "xbox_mouse":
                        threading.Thread(target=mgr.set_option, args=(key, val), daemon=True).start()
                    else:
                        mgr.set_option(key, val)
                    self._reply(200, b"ok")
                except Exception:
                    self._reply(400)
            else:
                self._reply(404)

        def do_DELETE(self):
            path = self.path.split("?", 1)[0]
            if not self._allowed("DELETE", path):
                return
            if path == "/game":
                mgr.set_cover("", None)
                self._reply(200, b"cleared")
            else:
                self._reply(404)

    ThreadingHTTPServer.allow_reuse_address = True
    ThreadingHTTPServer.daemon_threads = True
    srv = ThreadingHTTPServer(("0.0.0.0", HTTP_PORT), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True, name="xbox-link-http").start()
    return srv


def main():
    mgr = XboxLinkManager()
    bridge = CefBridge(mgr)
    mgr.on_change_cb = bridge.trigger_push
    srv = start_http_server(mgr)
    log(f"Xbox Link native Gaming Mode service listening on :{HTTP_PORT}")

    def _sig(*_):
        log("Shutting down Xbox Link service...")
        mgr.clear_gamepad_stream()
        bridge.stop()
        mgr.stop()
        try:
            srv.shutdown()
            srv.server_close()
        except Exception:
            pass
        sys.exit(0)

    signal.signal(signal.SIGTERM, _sig)
    signal.signal(signal.SIGINT, _sig)

    try:
        bridge.run()
    finally:
        mgr.clear_gamepad_stream()
        mgr.stop()


if __name__ == "__main__":
    main()
