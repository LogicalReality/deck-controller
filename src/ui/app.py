#!/usr/bin/env python3
"""Xbox Link — Minimalist Glassmorphism Neon UI (GTK4 + Cairo) for Steam Deck."""
import argparse
import fcntl
import glob
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
import queue
import re
import signal
import subprocess
import sys
import threading
import time

_UI_DIR = os.path.dirname(os.path.abspath(__file__))
if _UI_DIR not in sys.path:
    sys.path.insert(0, _UI_DIR)
from i18n import APP_I18N as I18N, detect_steam_lang

DAEMON_CMD = ["/usr/bin/sudo", "-n", "/usr/bin/python3", "-I", "/var/lib/deck-controller/run_daemon.py"]
CONFIG_DIR = os.path.expanduser("~/.config/deck-controller")
CONFIG_FILE = os.path.join(CONFIG_DIR, "ui_config.json")
LOG_FILE = os.path.join(CONFIG_DIR, "app.log")
LOCK_FILE = "/tmp/deck-controller.lock"
COVER_HTTP_PORT = 17892
COVER_CACHE_PATH = "/tmp/deck-controller-cover.img"

WPCTL_GUARD_SECONDS = 45
WPCTL_STUCK_AFTER = 5.0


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


class BacklightManager:
    def __init__(self):
        paths = sorted(glob.glob("/sys/class/backlight/*/brightness"))
        self.path = paths[0] if paths else None
        self.max_brightness = 65535
        if self.path:
            max_path = os.path.join(os.path.dirname(self.path), "max_brightness")
            try:
                with open(max_path) as f:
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

    def dim_aod(self, full_off: bool = False):
        """Lower backlight to ultra-dim ambient level (~1.2%) for faint neon battery, or 0 for max savings."""
        if self.dimmed or not self.path:
            return
        cur = self._read()
        if cur is not None and cur > 0:
            self.saved = cur
        if full_off:
            self._write(0)
        else:
            aod_level = max(1, int(self.max_brightness * 0.012))
            if self.saved is not None:
                aod_level = min(aod_level, max(1, self.saved // 2))
            self._write(aod_level)
        self.dimmed = True

    def on(self):
        if not self.path:
            return
        if self.dimmed:
            restore_val = self.saved if (self.saved is not None and self.saved > 0) else 20000
            self._write(restore_val)
            self.dimmed = False


class DaemonController:
    def __init__(self, on_event, on_log):
        self.on_event = on_event
        self.on_log = on_log
        self.proc: subprocess.Popen | None = None
        self.inhibit_proc: subprocess.Popen | None = None
        self.lock = threading.Lock()
        self.profile = "xbox_elite"

    def _start_inhibit(self):
        if self.inhibit_proc and self.inhibit_proc.poll() is None:
            return
        try:
            self.inhibit_proc = subprocess.Popen(
                [
                    "systemd-inhibit",
                    "--what=idle",
                    "--who=Deck controller",
                    "--why=Steam Deck Bluetooth Xbox controller",
                    "sleep",
                    "infinity",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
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

    def start(self, profile: str = "xbox_elite", screen_off: bool = True, debug: bool = False):
        self.stop(restore_after=False)
        self.profile = profile
        self._start_inhibit()
        cmd = list(DAEMON_CMD) + ["--profile", profile]
        if not screen_off:
            cmd.append("--no-screen-off")
        if debug:
            cmd.append("--debug")
        self.on_log(f"Starting daemon: profile={profile}")
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        with self.lock:
            self.proc = proc
        spawn_wpctl_guard()
        threading.Thread(target=self._read_stdout, args=(proc,), daemon=True).start()
        threading.Thread(target=self._read_stderr, args=(proc,), daemon=True).start()

    def _read_stdout(self, proc: subprocess.Popen):
        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                self.on_log(f"stdout: {line}")
                continue
            self.on_event(ev)
        code = proc.wait()
        self.on_event({"type": "_exited", "code": code})

    def _read_stderr(self, proc: subprocess.Popen):
        assert proc.stderr is not None
        for line in proc.stderr:
            self.on_log(line.rstrip())

    def send(self, msg: dict):
        with self.lock:
            proc = self.proc
        if proc and proc.poll() is None and proc.stdin:
            try:
                proc.stdin.write(json.dumps(msg) + "\n")
                proc.stdin.flush()
            except OSError:
                pass

    def stop(self, restore_after: bool = True):
        with self.lock:
            proc = self.proc
            self.proc = None
        if proc and proc.poll() is None:
            try:
                if proc.stdin:
                    proc.stdin.write(json.dumps({"cmd": "stop"}) + "\n")
                    proc.stdin.flush()
            except OSError:
                pass
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    proc.kill()
        if restore_after:
            self.restore()
            self._stop_inhibit()

    def restore(self):
        try:
            subprocess.run(
                list(DAEMON_CMD) + ["--restore"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
            )
            spawn_wpctl_guard()
        except Exception:
            pass


def load_ui_config() -> dict:
    try:
        with open(CONFIG_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"profile": "xbox_elite", "auto_screen_off": True, "aod_battery": True, "aod_game_cover": True}


def save_ui_config(cfg: dict):
    os.makedirs(CONFIG_DIR, exist_ok=True)
    with open(CONFIG_FILE, "w") as f:
        json.dump(cfg, f)


def read_battery() -> tuple[int, bool]:
    try:
        with open("/sys/class/power_supply/BAT1/capacity") as f:
            cap = int(f.read().strip())
        with open("/sys/class/power_supply/BAT1/status") as f:
            st = f.read().strip()
        return cap, st == "Charging"
    except (OSError, ValueError):
        return 100, False


# ---------------- Cairo Vector & Glassmorphism Helpers ----------------

def rounded_rect(cr, x, y, w, h, r):
    r = min(r, w / 2, h / 2)
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
    cr.close_path()


def draw_orb(cr, cx, cy, radius, rgb, alpha):
    pat = cairo.RadialGradient(cx, cy, 0, cx, cy, radius)
    r, g, b = rgb
    pat.add_color_stop_rgba(0.0, r, g, b, alpha)
    pat.add_color_stop_rgba(0.45, r, g, b, alpha * 0.45)
    pat.add_color_stop_rgba(1.0, r, g, b, 0.0)
    cr.set_source(pat)
    cr.arc(cx, cy, radius, 0, math.tau)
    cr.fill()


def draw_gamepad_icon(cr, cx, cy, scale, rgb, alpha=1.0, glow=True):
    r, g, b = rgb
    if glow:
        draw_orb(cr, cx, cy, 62 * scale, rgb, 0.24 * alpha)

    cr.save()
    cr.translate(cx, cy)
    cr.scale(scale, scale)

    # Outer sleek controller silhouette
    cr.new_path()
    cr.move_to(-26, -15)
    cr.curve_to(-12, -18, 12, -18, 26, -15)
    cr.curve_to(40, -12, 46, 5, 42, 22)
    cr.curve_to(39, 31, 30, 32, 24, 24)
    cr.curve_to(18, 15, 13, 12, 0, 12)
    cr.curve_to(-13, 12, -18, 15, -24, 24)
    cr.curve_to(-30, 32, -39, 31, -42, 22)
    cr.curve_to(-46, 5, -40, -12, -26, -15)
    cr.close_path()

    # Translucent neon glass fill
    cr.set_source_rgba(r, g, b, 0.14 * alpha)
    cr.fill_preserve()
    cr.set_source_rgba(r, g, b, 0.92 * alpha)
    cr.set_line_width(2.4)
    cr.stroke()

    # Left stick / D-pad minimalist cross
    cr.set_source_rgba(1, 1, 1, 0.88 * alpha)
    cr.set_line_width(2.4)
    cr.set_line_cap(cairo.LINE_CAP_ROUND)
    cr.move_to(-24, -2)
    cr.line_to(-14, -2)
    cr.move_to(-19, -7)
    cr.line_to(-19, 3)
    cr.stroke()

    # Right 4 subtle neon dots (ABXY)
    for dx, dy in ((19, -7), (24, -2), (19, 3), (14, -2)):
        cr.arc(dx, dy, 2.2, 0, math.tau)
        cr.fill()

    # Center glowing Xbox/link dot
    cr.set_source_rgba(r, g, b, alpha)
    cr.arc(0, -6, 3.8, 0, math.tau)
    cr.fill()
    cr.restore()


def draw_icon_glyph(cr, kind, cx, cy, size, rgb, alpha=0.95):
    r, g, b = rgb
    cr.save()
    cr.translate(cx, cy)
    s = size / 24.0
    cr.scale(s, s)
    cr.set_source_rgba(r, g, b, alpha)
    cr.set_line_width(2.2)
    cr.set_line_cap(cairo.LINE_CAP_ROUND)
    cr.set_line_join(cairo.LINE_JOIN_ROUND)

    if kind == "moon":
        cr.arc(2, 0, 8, 0.75 * math.pi, 2.25 * math.pi)
        cr.arc_negative(6, -3, 6.8, 1.95 * math.pi, 0.95 * math.pi)
        cr.close_path()
        cr.stroke()
    elif kind == "power":
        cr.arc(0, 1, 7.5, -0.30 * math.pi, 1.30 * math.pi)
        cr.stroke()
        cr.move_to(0, -9)
        cr.line_to(0, -1)
        cr.stroke()
    elif kind == "bt":
        cr.move_to(-4, -5)
        cr.line_to(5, 4)
        cr.line_to(0, 9)
        cr.line_to(0, -9)
        cr.line_to(5, -4)
        cr.line_to(-4, 5)
        cr.stroke()
    elif kind == "gear":
        cr.arc(0, 0, 4.2, 0, math.tau)
        cr.stroke()
        for k in range(8):
            a = k * math.pi / 4
            cr.move_to(math.cos(a) * 6.8, math.sin(a) * 6.8)
            cr.line_to(math.cos(a) * 9.5, math.sin(a) * 9.5)
        cr.stroke()
    elif kind == "back":
        cr.move_to(5, 0)
        cr.line_to(-6, 0)
        cr.move_to(-1, -5)
        cr.line_to(-6, 0)
        cr.line_to(-1, 5)
        cr.stroke()
    elif kind == "trash":
        cr.move_to(-7, -5)
        cr.line_to(7, -5)
        cr.move_to(-3, -8)
        cr.line_to(3, -8)
        cr.move_to(-5, -5)
        cr.line_to(-4, 8)
        cr.line_to(4, 8)
        cr.line_to(5, -5)
        cr.stroke()
    elif kind == "close":
        cr.move_to(-6, -6)
        cr.line_to(6, 6)
        cr.move_to(6, -6)
        cr.line_to(-6, 6)
        cr.stroke()
    elif kind == "check":
        cr.move_to(-6, 0.5)
        cr.line_to(-1.5, 5)
        cr.line_to(7, -4.5)
        cr.stroke()
    elif kind == "rumble":
        cr.arc(0, 0, 3.2, 0, math.tau)
        cr.fill()
        for rad in (6.5, 10.0):
            cr.arc(0, 0, rad, -0.35 * math.pi, 0.35 * math.pi)
            cr.stroke()
            cr.arc(0, 0, rad, 0.65 * math.pi, 1.35 * math.pi)
            cr.stroke()
    elif kind == "pad":
        rounded_rect(cr, -8, -6, 16, 12, 3)
        cr.stroke()
        cr.move_to(0, -5)
        cr.line_to(0, 5)
        cr.stroke()
    cr.restore()


def draw_qam_badge(cr, x, cy, alpha=0.55):
    """Draw a crisp native SteamOS-style (•••) QAM button pill in pure vector Cairo."""
    w, h = 28, 16
    y = cy - h / 2
    rounded_rect(cr, x, y, w, h, h / 2)
    cr.set_source_rgba(1.0, 1.0, 1.0, alpha * 0.22)
    cr.fill_preserve()
    cr.set_source_rgba(0.85, 0.93, 1.0, alpha * 0.85)
    cr.set_line_width(1.1)
    cr.stroke()
    cr.set_source_rgba(0.92, 0.97, 1.0, alpha * 1.15)
    for dx in (-6.0, 0.0, 6.0):
        cr.arc(x + w / 2 + dx, cy, 1.75, 0, math.tau)
        cr.fill()
    return w


def draw_text_centered(cr, text, cx, y, size, weight, rgba, family="Sans"):
    cr.select_font_face(
        family,
        cairo.FONT_SLANT_NORMAL,
        cairo.FONT_WEIGHT_BOLD if weight == "bold" else cairo.FONT_WEIGHT_NORMAL,
    )
    cr.set_font_size(size)
    ext = cr.text_extents(text)
    cr.set_source_rgba(*rgba)
    cr.move_to(cx - ext.width / 2 - ext.x_bearing, y)
    cr.show_text(text)


# ---------------- Main GTK4 Application ----------------

import cairo  # noqa: E402
import gi  # noqa: E402
gi.require_version("Gtk", "4.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gdk, GdkPixbuf, GLib, Gtk  # noqa: E402


def load_dimmed_hero_surface(img_path: str, target_w: int = 1280, target_h: int = 800) -> tuple[cairo.ImageSurface, tuple[float, float, float]]:
    """Decode & pre-scale a game hero cover once into a Cairo surface and extract a vibrant neon accent."""
    pb = GdkPixbuf.Pixbuf.new_from_file(img_path)
    sw, sh = pb.get_width(), pb.get_height()
    scale = max(target_w / sw, target_h / sh)
    nw, nh = max(target_w, int(round(sw * scale))), max(target_h, int(round(sh * scale)))
    scaled = pb.scale_simple(nw, nh, GdkPixbuf.InterpType.BILINEAR)
    ox = max(0, (nw - target_w) // 2)
    oy = max(0, (nh - target_h) // 2)
    cropped = scaled.new_subpixbuf(ox, oy, target_w, target_h)

    n_ch = cropped.get_n_channels()
    rs = cropped.get_rowstride()
    pixels = cropped.get_pixels()

    surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, target_w, target_h)
    data = surf.get_data()
    stride = surf.get_stride()

    # Sample vibrant pixels while transferring into ARGB32 (pre-darkened to 42% for subtle AOD look)
    r_sum = g_sum = b_sum = w_sum = 0.0
    for y in range(target_h):
        src_row = y * rs
        dst_row = y * stride
        sample_y = (y & 31) == 0
        for x in range(target_w):
            sp = src_row + x * n_ch
            dp = dst_row + x * 4
            r, g, b = pixels[sp], pixels[sp + 1], pixels[sp + 2]
            data[dp] = (b * 108) >> 8
            data[dp + 1] = (g * 108) >> 8
            data[dp + 2] = (r * 108) >> 8
            data[dp + 3] = 255
            if sample_y and (x & 31) == 0:
                mx = max(r, g, b)
                mn = min(r, g, b)
                sat = (mx - mn) / 255.0
                if mx > 55 and sat > 0.22:
                    wt = sat * (mx / 255.0)
                    r_sum += r * wt
                    g_sum += g * wt
                    b_sum += b * wt
                    w_sum += wt
    surf.mark_dirty()

    # Bake cinematic dark vignette directly into the cached surface (0% per-frame cost!)
    cr = cairo.Context(surf)
    vig = cairo.RadialGradient(target_w / 2, target_h / 2, target_h * 0.12, target_w / 2, target_h / 2, target_w * 0.65)
    vig.add_color_stop_rgba(0.0, 0.0, 0.0, 0.0, 0.28)
    vig.add_color_stop_rgba(0.65, 0.0, 0.0, 0.0, 0.56)
    vig.add_color_stop_rgba(1.0, 0.0, 0.0, 0.0, 0.84)
    cr.set_source(vig)
    cr.paint()

    if w_sum > 0.1:
        ar = min(1.0, (r_sum / w_sum) / 255.0 * 1.15)
        ag = min(1.0, (g_sum / w_sum) / 255.0 * 1.15)
        ab = min(1.0, (b_sum / w_sum) / 255.0 * 1.15)
        # Keep accent bright enough for neon ring readability
        m = max(ar, ag, ab, 0.01)
        if m < 0.78:
            k = 0.85 / m
            ar, ag, ab = min(1.0, ar * k), min(1.0, ag * k), min(1.0, ab * k)
        accent = (ar, ag, ab)
    else:
        accent = (0.06, 0.90, 0.54)
    return surf, accent


def start_cover_server(on_cover_update):
    """Zero-CPU event-driven local HTTP receiver for Windows game hero covers."""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def _reply(self, code: int, body: bytes = b""):
            self.send_response(code)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            if body:
                self.wfile.write(body)

        def do_GET(self):
            if self.path == "/ping":
                self._reply(200, b"ok")
                return
            self._reply(404)

        def do_POST(self):
            if self.path == "/clear":
                try:
                    if os.path.exists(COVER_CACHE_PATH):
                        os.remove(COVER_CACHE_PATH)
                except OSError:
                    pass
                on_cover_update("", None)
                self._reply(200, b"cleared")
                return
            if self.path != "/game":
                self._reply(404)
                return
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 8 * 1024 * 1024:
                self._reply(400)
                return
            raw = self.rfile.read(length)
            title = self.headers.get("X-Game-Title", "").strip()[:60]
            try:
                tmp = COVER_CACHE_PATH + ".tmp"
                with open(tmp, "wb") as f:
                    f.write(raw)
                os.replace(tmp, COVER_CACHE_PATH)
                on_cover_update(title, COVER_CACHE_PATH)
                self._reply(200, b"ok")
            except Exception:
                self._reply(500)

        def do_DELETE(self):
            if self.path == "/game":
                try:
                    if os.path.exists(COVER_CACHE_PATH):
                        os.remove(COVER_CACHE_PATH)
                except OSError:
                    pass
                on_cover_update("", None)
                self._reply(200, b"cleared")
                return
            self._reply(404)

    try:
        ThreadingHTTPServer.allow_reuse_address = True
        srv = ThreadingHTTPServer(("0.0.0.0", COVER_HTTP_PORT), Handler)
    except OSError:
        return None
    threading.Thread(target=srv.serve_forever, daemon=True, name="cover-http").start()
    return srv


class XboxLinkApp(Gtk.Application):
    def __init__(self, initial_profile: str | None, force_pair: bool, debug: bool):
        super().__init__(application_id="org.steamdeck.DeckController")
        self.cfg = load_ui_config()
        self.tr = I18N.get(detect_steam_lang(), I18N["en"])
        if initial_profile:
            self.cfg["profile"] = initial_profile
        self.profile = self.cfg.get("profile", "xbox_elite")
        self.auto_screen_off = bool(self.cfg.get("auto_screen_off", True))
        self.aod_battery = bool(self.cfg.get("aod_battery", True))
        self.aod_game_cover = bool(self.cfg.get("aod_game_cover", True))
        self.force_pair = force_pair
        self.debug = debug

        self.ev_q: queue.Queue = queue.Queue()
        os.makedirs(CONFIG_DIR, exist_ok=True)
        self.log_fh = open(LOG_FILE, "a", encoding="utf-8")
        self.backlight = BacklightManager()
        self.ctrl = DaemonController(self._on_ev, self._on_log)
        self.cover_srv = None

        self.state = "starting"
        self.host = ""
        self.hosts: list[dict] = []
        self.error_msg = ""
        self.screen_off = False
        self.settings_open = False
        self.closing = False
        self.game_title = ""
        self.game_cover_surf: cairo.ImageSurface | None = None
        self.game_accent: tuple[float, float, float] | None = None

        self.t0 = time.monotonic()
        self.blank_timer_id: int | None = None
        self.frame_timer_id: int | None = None
        self.last_blank_tap = 0.0
        self.batt_pct, self.batt_chg = read_battery()
        self.last_batt_check = 0.0

        self.hit_targets: list[tuple[str, float, float, float, float]] = []
        self.hover_id: str | None = None
        self.pressed_id: str | None = None
        self.win: Gtk.ApplicationWindow | None = None
        self.canvas: Gtk.DrawingArea | None = None
        # Lightweight offscreen surface for silky low-CPU ambient orbs
        self.bg_surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, 256, 160)

    def _on_log(self, msg: str):
        ts = time.strftime("%H:%M:%S")
        try:
            self.log_fh.write(f"[{ts}] {msg}\n")
            self.log_fh.flush()
        except OSError:
            pass

    def _on_cover_received(self, title: str, img_path: str | None):
        """Runs on background HTTP thread: decodes cover once, then hands surface to GTK thread."""
        if not img_path:
            def _clear():
                self.game_title = ""
                self.game_cover_surf = None
                self.game_accent = None
                if self.canvas:
                    self.canvas.queue_draw()
                return False
            GLib.idle_add(_clear)
            return

        try:
            surf, accent = load_dimmed_hero_surface(img_path, 1280, 800)
        except Exception as e:
            self._on_log(f"cover decode error: {e}")
            return

        def _apply():
            self.game_title = title
            self.game_cover_surf = surf
            self.game_accent = accent
            if self.canvas:
                self.canvas.queue_draw()
            return False

        GLib.idle_add(_apply)

    def _on_ev(self, ev: dict):
        self.ev_q.put(ev)
        GLib.idle_add(self._poll_events_once)

    def _poll_events_once(self):
        if not self.closing:
            self._poll_events()
        return False

    def do_activate(self):
        if self.win is not None:
            self.win.present()
            return

        self.win = Gtk.ApplicationWindow(application=self)
        self.win.set_title(self.tr["title"])
        self.win.set_default_size(1280, 800)
        self.win.set_decorated(False)
        self.win.fullscreen()

        self.canvas = Gtk.DrawingArea()
        self.canvas.set_draw_func(self._on_draw)
        self.canvas.set_hexpand(True)
        self.canvas.set_vexpand(True)

        # Touch / click handler
        click = Gtk.GestureClick()
        click.connect("pressed", self._on_press)
        click.connect("released", self._on_release)
        self.canvas.add_controller(click)

        # Hover tracking
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", self._on_motion)
        motion.connect("leave", self._on_leave)
        self.canvas.add_controller(motion)

        # Keyboard Esc to exit cleanly
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._on_key)
        self.win.add_controller(keys)

        self.win.connect("close-request", lambda _w: (self.shutdown(), False)[1])
        self.win.set_child(self.canvas)
        self.win.present()

        self.cover_srv = start_cover_server(self._on_cover_received)

        threading.Thread(
            target=lambda: self.ctrl.start(
                profile=self.profile,
                screen_off=self.auto_screen_off,
                debug=self.debug,
            ),
            daemon=True,
        ).start()

        self._set_frame_rate(deep_sleep=False)

    def _set_frame_rate(self, deep_sleep: bool):
        if self.frame_timer_id is not None:
            GLib.source_remove(self.frame_timer_id)
            self.frame_timer_id = None
        # Deep sleep while dimmed: wake only 1x/10s for battery check (~0.0% CPU/GPU);
        # daemon events (like ⋯ tap/hold) wake instantly via GLib.idle_add!
        interval_ms = 10000 if deep_sleep else 66
        self.frame_timer_id = GLib.timeout_add(interval_ms, self._on_frame)

    def _on_key(self, _ctrl, keyval, _keycode, _state):
        if keyval == Gdk.KEY_Escape:
            self.shutdown()
            return True
        return False

    def _hit_test(self, x: float, y: float) -> str | None:
        for tid, rx, ry, rw, rh in reversed(self.hit_targets):
            if rx <= x <= rx + rw and ry <= y <= ry + rh:
                return tid
        return None

    def _on_motion(self, _ctrl, x, y):
        if self.screen_off:
            return
        hid = self._hit_test(x, y)
        if hid != self.hover_id:
            self.hover_id = hid
            if self.canvas:
                self.canvas.queue_draw()

    def _on_leave(self, _ctrl):
        self.hover_id = None

    def _on_press(self, _gesture, _n_press, x, y):
        if self.screen_off:
            # Single tap on the dimmed battery screen wakes the UI immediately
            self._set_screen_off(False)
            if self.state == "connected":
                self.ctrl.send({"cmd": "screen"})
                if self.auto_screen_off:
                    self._cancel_blank_timer()
                    self.blank_timer_id = GLib.timeout_add(
                        7000, lambda: (self.ctrl.send({"cmd": "screen"}), False)[1] if (self.state == "connected" and not self.settings_open and not self.screen_off) else False
                    )
            return
        self.pressed_id = self._hit_test(x, y)
        if self.canvas:
            self.canvas.queue_draw()

    def _on_release(self, _gesture, _n_press, x, y):
        if self.screen_off:
            return
        target = self._hit_test(x, y)
        was = self.pressed_id
        self.pressed_id = None
        if target and target == was:
            self._handle_action(target)
        if self.canvas:
            self.canvas.queue_draw()

    def _handle_action(self, action: str):
        if action == "gear":
            self.settings_open = not self.settings_open
        elif action == "back":
            self.settings_open = False
        elif action == "pair":
            self.settings_open = False
            self.ctrl.send({"cmd": "pair"})
        elif action == "screen":
            if self.state == "connected":
                self.ctrl.send({"cmd": "screen"})
            else:
                self._set_screen_off(True)
        elif action == "toggle_auto":
            self.auto_screen_off = not self.auto_screen_off
            self.cfg["auto_screen_off"] = self.auto_screen_off
            save_ui_config(self.cfg)
            self.ctrl.send({"cmd": "options", "screen_off": self.auto_screen_off})
        elif action == "toggle_aod":
            self.aod_battery = not self.aod_battery
            self.cfg["aod_battery"] = self.aod_battery
            save_ui_config(self.cfg)
        elif action == "toggle_cover":
            self.aod_game_cover = not self.aod_game_cover
            self.cfg["aod_game_cover"] = self.aod_game_cover
            save_ui_config(self.cfg)
        elif action == "forget":
            for h in list(self.hosts):
                addr = h.get("address")
                if addr:
                    self.ctrl.send({"cmd": "forget", "address": addr})
            self.settings_open = False
            self.ctrl.send({"cmd": "pair"})
        elif action == "exit":
            self.shutdown()
        elif action.startswith("host:"):
            addr = action[5:]
            if addr:
                self.ctrl.send({"cmd": "connect", "address": addr})

    def _cancel_blank_timer(self):
        if self.blank_timer_id is not None:
            GLib.source_remove(self.blank_timer_id)
            self.blank_timer_id = None

    def _set_screen_off(self, turn_off: bool):
        self._cancel_blank_timer()
        self.screen_off = turn_off
        if turn_off:
            self.batt_pct, self.batt_chg = read_battery()
            self._set_frame_rate(deep_sleep=True)
            if self.canvas:
                self.canvas.queue_draw()
            full_off = not self.aod_battery
            GLib.timeout_add(60, lambda: (self.backlight.dim_aod(full_off=full_off), False)[1])
        else:
            self.backlight.on()
            self._set_frame_rate(deep_sleep=False)
            if self.canvas:
                self.canvas.queue_draw()

    def _poll_events(self):
        while True:
            try:
                ev = self.ev_q.get_nowait()
            except queue.Empty:
                break
            kind = ev.get("type")
            if kind == "state":
                prev = self.state
                self.state = ev.get("state", "idle")
                self.host = ev.get("host", "")
                self.hosts = ev.get("hosts", [])
                self.error_msg = ""

                if self.state == "connected":
                    want_off = bool(ev.get("screen_off", False))
                    if want_off and not self.screen_off:
                        if prev != "connected":
                            self._cancel_blank_timer()
                            self.blank_timer_id = GLib.timeout_add(
                                2400, lambda: (self._set_screen_off(True), False)[1]
                            )
                        else:
                            self._set_screen_off(True)
                    elif not want_off and self.screen_off:
                        self._set_screen_off(False)
                else:
                    if self.screen_off:
                        self._set_screen_off(False)

                if self.force_pair and self.state in ("idle", "reconnecting", "choose_host"):
                    self.force_pair = False
                    self.ctrl.send({"cmd": "pair"})
                elif self.state == "pairing":
                    self.force_pair = False

            elif kind == "error":
                self._set_screen_off(False)
                self.error_msg = ev.get("message", "Error")
            elif kind == "stopped":
                reason = ev.get("reason", "")
                if reason in ("stopped from the Deck", "system sleep"):
                    self.shutdown()
                    return
                if reason.startswith("error"):
                    self._set_screen_off(False)
                    self.state = "error"
                    self.error_msg = reason

    def _on_frame(self):
        if self.closing:
            return False
        self._poll_events()
        now = time.monotonic()
        if now - self.last_batt_check > 10.0:
            new_pct, new_chg = read_battery()
            changed = (new_pct != self.batt_pct) or (new_chg != self.batt_chg)
            self.batt_pct, self.batt_chg = new_pct, new_chg
            self.last_batt_check = now
            if self.screen_off and self.canvas and changed:
                self.canvas.queue_draw()
        if self.canvas and not self.screen_off:
            self.canvas.queue_draw()
        return True

    def shutdown(self):
        if self.closing:
            return
        self.closing = True
        self._cancel_blank_timer()
        self.backlight.on()
        self.state = "closing"
        if self.canvas:
            self.canvas.queue_draw()

        def _stop_bg():
            if self.cover_srv:
                try:
                    self.cover_srv.shutdown()
                    self.cover_srv.server_close()
                except Exception:
                    pass
            self.ctrl.stop(restore_after=True)
            try:
                self.log_fh.close()
            except Exception:
                pass
            GLib.idle_add(self.quit)

        threading.Thread(target=_stop_bg, daemon=True).start()

    # ---------------- Cairo Drawing ----------------

    def _draw_pill_button(self, cr, tid, x, y, w, h, label, icon_kind, accent_rgb, primary=False):
        self.hit_targets.append((tid, x, y, w, h))
        hovered = self.hover_id == tid
        pressed = self.pressed_id == tid
        r, g, b = accent_rgb

        # Soft neon outer halo on primary / hover
        if primary or hovered:
            rounded_rect(cr, x - 3, y - 3, w + 6, h + 6, (h + 6) / 2)
            cr.set_source_rgba(r, g, b, 0.20 if hovered else 0.12)
            cr.fill()

        rounded_rect(cr, x, y, w, h, h / 2)
        if primary:
            fill_a = 0.30 if pressed else (0.24 if hovered else 0.18)
            cr.set_source_rgba(r, g, b, fill_a)
        else:
            fill_a = 0.14 if pressed else (0.10 if hovered else 0.06)
            cr.set_source_rgba(1.0, 1.0, 1.0, fill_a)
        cr.fill_preserve()

        # Subtle top glass reflection
        pat = cairo.LinearGradient(x, y, x, y + h)
        pat.add_color_stop_rgba(0, 1, 1, 1, 0.14 if hovered else 0.09)
        pat.add_color_stop_rgba(0.5, 1, 1, 1, 0.0)
        cr.set_source(pat)
        cr.fill_preserve()

        border_a = 0.80 if primary else (0.38 if hovered else 0.16)
        if primary:
            cr.set_source_rgba(r, g, b, border_a)
        else:
            cr.set_source_rgba(1.0, 1.0, 1.0, border_a)
        cr.set_line_width(1.4)
        cr.stroke()

        # Measure icon + label centered cleanly
        cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(15.5)
        ext = cr.text_extents(label)
        gap = 10 if icon_kind else 0
        icon_w = 18 if icon_kind else 0
        total_w = icon_w + gap + ext.width
        start_x = x + (w - total_w) / 2

        if icon_kind:
            draw_icon_glyph(cr, icon_kind, start_x + icon_w / 2, y + h / 2, 18, accent_rgb if primary else (0.92, 0.96, 1.0), 0.95)
        cr.set_source_rgba(0.95, 0.98, 1.0, 0.96)
        cr.move_to(start_x + icon_w + gap - ext.x_bearing, y + h / 2 + ext.height / 2 - 1)
        cr.show_text(label)

    def _draw_chip(self, cr, cx, y, label, icon_kind, accent_rgb):
        cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        cr.set_font_size(13)
        ext = cr.text_extents(label)
        w = ext.width + (36 if icon_kind else 24)
        h = 30
        x = cx - w / 2
        r, g, b = accent_rgb
        rounded_rect(cr, x, y, w, h, 15)
        cr.set_source_rgba(r, g, b, 0.09)
        cr.fill_preserve()
        cr.set_source_rgba(r, g, b, 0.28)
        cr.set_line_width(1.0)
        cr.stroke()
        if icon_kind:
            draw_icon_glyph(cr, icon_kind, x + 16, y + h / 2, 13, accent_rgb, 0.92)
            tx = x + 28
        else:
            tx = x + 12
        cr.set_source_rgba(0.88, 0.95, 0.98, 0.88)
        cr.move_to(tx - ext.x_bearing, y + h / 2 + ext.height / 2 - 1)
        cr.show_text(label)

    def _draw_aod_battery(self, cr, w, h):
        """Ultra-minimal faint neon battery ring + optional fullscreen dimmed game hero cover."""
        cr.set_source_rgb(0.0, 0.0, 0.0)
        cr.paint()

        has_cover = self.aod_game_cover and (self.game_cover_surf is not None)
        if has_cover:
            sw = self.game_cover_surf.get_width()
            sh = self.game_cover_surf.get_height()
            cr.save()
            cr.scale(w / sw, h / sh)
            cr.set_source_surface(self.game_cover_surf, 0, 0)
            cr.paint()
            cr.restore()

        pct = max(0, min(100, self.batt_pct))
        cx, cy = w / 2, h / 2

        # Reactive neon color: follows game hero cover accent when healthy, warns amber/red when low
        if pct <= 15 and not self.batt_chg:
            col = (1.00, 0.30, 0.36)      # Soft neon coral-red (low battery)
        elif pct <= 25 and not self.batt_chg:
            col = (0.98, 0.68, 0.14)      # Soft warm amber
        elif has_cover and self.game_accent is not None:
            col = self.game_accent        # Reactive game cover neon accent!
        elif self.batt_chg:
            col = (0.06, 0.92, 0.72)      # Soft aqua-emerald (charging)
        else:
            col = (0.06, 0.90, 0.54)      # Serene neon emerald
        r, g, b = col

        # 1. Very faint ambient neon orb behind the ring (plus soft dark backing if over cover)
        if has_cover:
            draw_orb(cr, cx, cy, 220, (0.0, 0.0, 0.0), 0.58)
        draw_orb(cr, cx, cy, 240, col, 0.085)

        # 2. Subtle frosted dark ring track
        rad = 152
        cr.set_source_rgba(1.0, 1.0, 1.0, 0.09 if has_cover else 0.06)
        cr.set_line_width(6.0)
        cr.arc(cx, cy, rad, 0, math.tau)
        cr.stroke()

        # 3. Soft glowing neon arc proportional to battery %
        if pct > 0:
            start_a = -math.pi / 2
            end_a = start_a + math.tau * (pct / 100.0)
            cr.set_line_cap(cairo.LINE_CAP_ROUND)
            cr.set_source_rgba(r, g, b, 0.16 if has_cover else 0.13)
            cr.set_line_width(18.0)
            cr.arc(cx, cy, rad, start_a, end_a)
            cr.stroke()
            cr.set_source_rgba(r, g, b, 0.58 if has_cover else 0.50)
            cr.set_line_width(5.5)
            cr.arc(cx, cy, rad, start_a, end_a)
            cr.stroke()

        # 4. Large, faint, clean battery percentage in the center
        num_str = f"{pct}"
        cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        cr.set_font_size(94)
        e_num = cr.text_extents(num_str)
        cr.set_font_size(34)
        e_pct = cr.text_extents("%")

        total_w = e_num.width + 6 + e_pct.width
        start_x = cx - total_w / 2
        base_y = cy + e_num.height / 2 - (4 if self.batt_chg else 0)

        cr.set_font_size(94)
        cr.set_source_rgba(0.92, 0.97, 1.0, 0.52 if has_cover else 0.44)
        cr.move_to(start_x - e_num.x_bearing, base_y)
        cr.show_text(num_str)

        cr.set_font_size(34)
        cr.set_source_rgba(r, g, b, 0.56 if has_cover else 0.48)
        cr.move_to(start_x + e_num.width + 6 - e_pct.x_bearing, base_y - 4)
        cr.show_text("%")

        # 5. Subtle sleek vector bolt only while charging
        if self.batt_chg:
            cr.save()
            cr.translate(cx, cy + 78)
            cr.set_source_rgba(r, g, b, 0.58)
            cr.new_path()
            cr.move_to(2, -13)
            cr.line_to(-8, 2)
            cr.line_to(0, 2)
            cr.line_to(-2, 13)
            cr.line_to(8, -2)
            cr.line_to(0, -2)
            cr.close_path()
            cr.fill()
            cr.restore()

        # 6. Ultra-subtle game title at bottom only when cover is active
        if has_cover and self.game_title:
            safe_title = "".join(c for c in self.game_title if ord(c) < 256)
            if safe_title:
                draw_text_centered(cr, safe_title.upper(), cx, h - 62, 13.5, "bold", (0.90, 0.95, 1.0, 0.36))

        # 7. Subtle exit hint with crisp vector (•••) QAM badge
        cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        cr.set_font_size(13.5)
        pre = self.tr["exit_pre"]
        post = self.tr["exit_post"]
        e_pre = cr.text_extents(pre) if pre else None
        e_post = cr.text_extents(post)
        bw_badge = 28
        gap = 8
        total_w = (e_pre.width + gap if e_pre else 0) + bw_badge + gap + e_post.width
        cur_x = cx - total_w / 2
        hint_cy = h - 28
        text_y = hint_cy + e_post.height / 2 - 1
        hint_col = (0.86, 0.94, 1.0, 0.34)
        if e_pre:
            cr.set_source_rgba(*hint_col)
            cr.move_to(cur_x - e_pre.x_bearing, text_y)
            cr.show_text(pre)
            cur_x += e_pre.width + gap
        draw_qam_badge(cr, cur_x, hint_cy, alpha=0.40)
        cur_x += bw_badge + gap
        cr.set_source_rgba(*hint_col)
        cr.move_to(cur_x - e_post.x_bearing, text_y)
        cr.show_text(post)

    def _on_draw(self, _area, cr, w, h):
        self.hit_targets = []

        if self.screen_off:
            if self.aod_battery:
                self._draw_aod_battery(cr, w, h)
            else:
                cr.set_source_rgb(0.0, 0.0, 0.0)
                cr.paint()
            return

        t = time.monotonic() - self.t0

        # Accent palette by state
        if self.state == "connected":
            accent = (0.06, 0.91, 0.55)      # Neon emerald
            orb2_col = (0.02, 0.78, 0.85)    # Soft cyan
        elif self.state == "pairing":
            accent = (0.05, 0.88, 0.72)      # Aqua-emerald neon
            orb2_col = (0.08, 0.62, 1.00)    # Electric blue
        elif self.state == "error":
            accent = (1.00, 0.36, 0.42)      # Coral neon
            orb2_col = (0.95, 0.55, 0.25)
        else:
            accent = (0.20, 0.76, 1.00)      # Soft cyan-blue
            orb2_col = (0.42, 0.38, 0.96)    # Subtle indigo

        # 1-2. Deep obsidian + soft low-opacity drifting neon orbs rendered on lightweight 256x160 buffer
        bw, bh = 256, 160
        bcr = cairo.Context(self.bg_surf)
        bg = cairo.LinearGradient(0, 0, bw, bh)
        bg.add_color_stop_rgb(0.0, 0.024, 0.035, 0.058)
        bg.add_color_stop_rgb(0.5, 0.031, 0.045, 0.072)
        bg.add_color_stop_rgb(1.0, 0.018, 0.028, 0.048)
        bcr.set_source(bg)
        bcr.paint()

        o1x = bw * (0.30 + 0.08 * math.sin(t * 0.38))
        o1y = bh * (0.34 + 0.07 * math.cos(t * 0.29))
        draw_orb(bcr, o1x, o1y, min(bw, bh) * 0.56, accent, 0.14)

        o2x = bw * (0.72 + 0.07 * math.cos(t * 0.33))
        o2y = bh * (0.68 + 0.08 * math.sin(t * 0.41))
        draw_orb(bcr, o2x, o2y, min(bw, bh) * 0.54, orb2_col, 0.11)

        o3x = bw * (0.50 + 0.10 * math.sin(t * 0.22 + 1.4))
        o3y = bh * (0.18 + 0.05 * math.cos(t * 0.26))
        draw_orb(bcr, o3x, o3y, min(bw, bh) * 0.42, (0.38, 0.42, 0.98), 0.065)

        cr.save()
        cr.scale(w / bw, h / bh)
        cr.set_source_surface(self.bg_surf, 0, 0)
        cr.get_source().set_filter(cairo.FILTER_BILINEAR)
        cr.paint()
        cr.restore()

        # 3. Minimal floating top bar
        top_y = 38
        # Status dot + brand mark
        pulse = 0.65 + 0.35 * math.sin(t * 2.6)
        draw_orb(cr, 48, top_y, 12, accent, 0.28 * pulse)
        cr.set_source_rgba(*accent, 0.95)
        cr.arc(48, top_y, 4.0, 0, math.tau)
        cr.fill()

        cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(13)
        cr.set_source_rgba(0.86, 0.92, 0.98, 0.58)
        cr.move_to(64, top_y + 4.5)
        cr.show_text(self.tr["brand"])

        # Battery indicator (minimal)
        bx = w - 134
        cr.set_source_rgba(0.86, 0.92, 0.98, 0.55)
        cr.set_line_width(1.3)
        rounded_rect(cr, bx, top_y - 7, 24, 14, 3)
        cr.stroke()
        cr.rectangle(bx + 25.5, top_y - 3, 2.5, 6)
        cr.fill()
        fill_w = max(2, (self.batt_pct / 100.0) * 19.0)
        cr.set_source_rgba(*(accent if self.batt_chg or self.batt_pct > 20 else (1.0, 0.35, 0.35)), 0.85)
        rounded_rect(cr, bx + 2.5, top_y - 4.5, fill_w, 9, 1.5)
        cr.fill()

        cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        cr.set_font_size(13)
        cr.set_source_rgba(0.86, 0.92, 0.98, 0.55)
        cr.move_to(bx + 34, top_y + 4.5)
        cr.show_text(f"{self.batt_pct}%")

        # Top-right circular glass gear button
        gx, gy, gr = w - 50, top_y, 20
        self.hit_targets.append(("gear", gx - gr, gy - gr, gr * 2, gr * 2))
        gear_hi = self.hover_id == "gear" or self.settings_open
        cr.arc(gx, gy, gr, 0, math.tau)
        cr.set_source_rgba(1, 1, 1, 0.11 if gear_hi else 0.05)
        cr.fill_preserve()
        cr.set_source_rgba(*(accent if self.settings_open else (1, 1, 1)), 0.45 if gear_hi else 0.12)
        cr.set_line_width(1.1)
        cr.stroke()
        draw_icon_glyph(cr, "gear", gx, gy, 17, accent if self.settings_open else (0.88, 0.94, 1.0), 0.85)

        # 4. Single Centered Glassmorphism Card
        cw, ch = 560, 420
        cx, cy = w / 2, h / 2 - 8
        rx, ry = cx - cw / 2, cy - ch / 2

        # Soft outer card shadow + subtle neon rim aura
        draw_orb(cr, cx, cy + 16, cw * 0.58, accent, 0.075)
        rounded_rect(cr, rx, ry + 14, cw, ch, 34)
        cr.set_source_rgba(0.0, 0.0, 0.0, 0.42)
        cr.fill()

        # Translucent dark frosted glass body
        rounded_rect(cr, rx, ry, cw, ch, 34)
        card_grad = cairo.LinearGradient(rx, ry, rx + cw * 0.4, ry + ch)
        card_grad.add_color_stop_rgba(0.0, 0.095, 0.135, 0.195, 0.62)
        card_grad.add_color_stop_rgba(0.55, 0.055, 0.082, 0.125, 0.58)
        card_grad.add_color_stop_rgba(1.0, 0.045, 0.068, 0.105, 0.64)
        cr.set_source(card_grad)
        cr.fill_preserve()

        # Subtle top specular glass sheen
        sheen = cairo.LinearGradient(rx, ry, rx, ry + ch * 0.45)
        sheen.add_color_stop_rgba(0.0, 1.0, 1.0, 1.0, 0.085)
        sheen.add_color_stop_rgba(1.0, 1.0, 1.0, 1.0, 0.0)
        cr.set_source(sheen)
        cr.fill_preserve()

        # Razor-thin frosted border with subtle neon tint
        border = cairo.LinearGradient(rx, ry, rx + cw, ry + ch)
        border.add_color_stop_rgba(0.0, 1.0, 1.0, 1.0, 0.22)
        border.add_color_stop_rgba(0.5, 1.0, 1.0, 1.0, 0.07)
        border.add_color_stop_rgba(1.0, *accent, 0.36)
        cr.set_source(border)
        cr.set_line_width(1.3)
        cr.stroke()

        # 5. Card Interior — STRICTLY ONE FOCUS AT A TIME
        if self.settings_open:
            draw_text_centered(cr, self.tr["settings"], cx, ry + 46, 22, "bold", (0.95, 0.98, 1.0, 0.95))
            bw, bh = 396, 44
            bx0 = cx - bw / 2

            cover_lbl = self.tr["cover_on"] if self.aod_game_cover else self.tr["cover_off"]
            self._draw_pill_button(
                cr, "toggle_cover", bx0, ry + 72, bw, bh, cover_lbl, "pad", accent, primary=self.aod_game_cover
            )
            aod_lbl = self.tr["aod_on"] if self.aod_battery else self.tr["aod_off"]
            self._draw_pill_button(
                cr, "toggle_aod", bx0, ry + 126, bw, bh, aod_lbl, "moon", accent, primary=self.aod_battery
            )
            auto_lbl = self.tr["auto_on"] if self.auto_screen_off else self.tr["auto_off"]
            self._draw_pill_button(
                cr, "toggle_auto", bx0, ry + 180, bw, bh, auto_lbl, "check", accent, primary=self.auto_screen_off
            )
            self._draw_pill_button(
                cr, "pair", bx0, ry + 234, bw, bh, self.tr["pair_new"], "bt", accent, primary=False
            )
            self._draw_pill_button(
                cr, "forget", bx0, ry + 288, bw, bh, self.tr["forget"], "trash", (1.0, 0.42, 0.46), primary=False
            )
            self._draw_pill_button(
                cr, "back", cx - 95, ry + 348, 190, 44, self.tr["back"], "back", accent, primary=False
            )

        elif self.state in ("starting", "closing"):
            icon_y = ry + 165
            # Minimalist neon spinning arc
            cr.save()
            cr.translate(cx, icon_y)
            cr.set_source_rgba(*accent, 0.14)
            cr.set_line_width(3.0)
            cr.arc(0, 0, 42, 0, math.tau)
            cr.stroke()

            ang = t * 3.2
            cr.set_source_rgba(*accent, 0.95)
            cr.set_line_width(3.4)
            cr.set_line_cap(cairo.LINE_CAP_ROUND)
            cr.arc(0, 0, 42, ang, ang + 1.5)
            cr.stroke()
            cr.restore()
            draw_gamepad_icon(cr, cx, icon_y, 0.62, accent, alpha=0.85, glow=True)

            lbl = self.tr["restoring"] if self.state == "closing" else self.tr["starting"]
            draw_text_centered(cr, lbl, cx, ry + 266, 23, "bold", (0.94, 0.97, 1.0, 0.90))

        elif self.state == "pairing":
            icon_y = ry + 134
            # Soft expanding neon ripples
            for k in range(3):
                phase = (t * 0.48 + k / 3.0) % 1.0
                rad = 44 + phase * 58
                al = (1.0 - phase) * 0.32
                cr.set_source_rgba(*accent, al)
                cr.set_line_width(1.6)
                cr.arc(cx, icon_y, rad, 0, math.tau)
                cr.stroke()

            draw_gamepad_icon(cr, cx, icon_y, 1.05, accent, alpha=1.0, glow=True)
            draw_text_centered(cr, "Steam Deck Controller", cx, ry + 236, 24, "bold", (0.96, 0.99, 1.0, 0.96))
            draw_text_centered(cr, self.tr["bt_win"], cx, ry + 268, 14.5, "normal", (0.76, 0.85, 0.92, 0.60))

            self._draw_pill_button(
                cr, "exit", cx - 100, ry + 324, 200, 50, self.tr["exit"], "close", (1.0, 0.42, 0.46), primary=False
            )

        elif self.state == "connected":
            icon_y = ry + 128
            # Serene breathing emerald aura ring
            cr.set_source_rgba(*accent, 0.22 + 0.12 * math.sin(t * 2.0))
            cr.set_line_width(2.0)
            cr.arc(cx, icon_y, 58, 0, math.tau)
            cr.stroke()
            draw_gamepad_icon(cr, cx, icon_y, 1.08, accent, alpha=1.0, glow=True)

            host_title = self.host or "Windows PC"
            draw_text_centered(cr, host_title, cx, ry + 226, 24, "bold", (0.96, 0.99, 1.0, 0.96))

            # 3 ultra-clean minimal neon feature chips
            self._draw_chip(cr, cx - 135, ry + 248, "XInput", "check", accent)
            self._draw_chip(cr, cx, ry + 248, self.tr["rumble"], "rumble", accent)
            self._draw_chip(cr, cx + 135, ry + 248, self.tr["trackpads"], "pad", accent)

            # 2 sleek glass neon buttons
            self._draw_pill_button(
                cr, "screen", cx - 208, ry + 320, 194, 52, self.tr["screen"], "moon", accent, primary=True
            )
            self._draw_pill_button(
                cr, "exit", cx + 14, ry + 320, 194, 52, self.tr["exit"], "power", (1.0, 0.42, 0.46), primary=False
            )

        elif self.state == "error":
            icon_y = ry + 132
            draw_gamepad_icon(cr, cx, icon_y, 0.95, accent, alpha=0.9, glow=True)
            draw_text_centered(cr, self.tr["no_conn"], cx, ry + 228, 24, "bold", (1.0, 0.72, 0.74, 0.95))
            short_err = (self.error_msg or "")[:52]
            draw_text_centered(cr, short_err, cx, ry + 260, 13.5, "normal", (0.85, 0.85, 0.90, 0.65))
            self._draw_pill_button(
                cr, "pair", cx - 208, ry + 320, 194, 52, self.tr["pair"], "bt", (0.06, 0.91, 0.55), primary=True
            )
            self._draw_pill_button(
                cr, "exit", cx + 14, ry + 320, 194, 52, self.tr["exit"], "close", accent, primary=False
            )

        elif self.state == "choose_host":
            draw_text_centered(cr, self.tr["choose_host"], cx, ry + 54, 22, "bold", (0.95, 0.98, 1.0, 0.96))
            bw, bh = 396, 48
            bx0 = cx - bw / 2
            visible_hosts = self.hosts[:4]
            for idx, h in enumerate(visible_hosts):
                addr = h.get("address", "")
                label = (h.get("name") or addr or "PC")[:34]
                self._draw_pill_button(
                    cr, f"host:{addr}", bx0, ry + 86 + idx * 58, bw, bh, label, "bt", accent, primary=(idx == 0)
                )
            self._draw_pill_button(
                cr, "pair", cx - 208, ry + 332, 194, 48, self.tr["pair"], "bt", (0.06, 0.91, 0.55), primary=False
            )
            self._draw_pill_button(
                cr, "exit", cx + 14, ry + 332, 194, 48, self.tr["exit"], "power", (1.0, 0.42, 0.46), primary=False
            )

        else:  # reconnecting / idle
            icon_y = ry + 132
            pulse_r = 46 + 10 * math.sin(t * 2.8)
            cr.set_source_rgba(*accent, 0.25)
            cr.set_line_width(1.8)
            cr.arc(cx, icon_y, pulse_r, 0, math.tau)
            cr.stroke()
            draw_gamepad_icon(cr, cx, icon_y, 1.0, accent, alpha=0.95, glow=True)

            target_name = self.hosts[0].get("name", self.tr["connecting"]) if self.hosts else self.tr["waiting"]
            draw_text_centered(cr, target_name, cx, ry + 232, 24, "bold", (0.95, 0.98, 1.0, 0.95))
            draw_text_centered(cr, self.tr["searching"], cx, ry + 264, 14.5, "normal", (0.76, 0.85, 0.92, 0.58))

            self._draw_pill_button(
                cr, "pair", cx - 208, ry + 320, 194, 52, self.tr["pair"], "bt", (0.06, 0.91, 0.55), primary=True
            )
            self._draw_pill_button(
                cr, "exit", cx + 14, ry + 320, 194, 52, self.tr["exit"], "power", (1.0, 0.42, 0.46), primary=False
            )

        # 6. Ultra-subtle bottom micro-hint with crisp vector (•••) QAM button badges (no Unicode tofu!)
        cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        cr.set_font_size(13)
        t1 = self.tr["hint_screen"]
        t2 = self.tr["hint_hold"]
        t3 = self.tr["hint_exit"]
        e1, e2, e3 = cr.text_extents(t1), cr.text_extents(t2), cr.text_extents(t3)
        bw_badge = 28
        gap = 8
        sep = 28
        total = bw_badge + gap + e1.width + sep + e2.width + gap + bw_badge + gap + e3.width
        cur_x = cx - total / 2
        hint_cy = h - 34
        text_y = hint_cy + e1.height / 2 - 1
        hint_col = (0.82, 0.90, 0.98, 0.48)

        draw_qam_badge(cr, cur_x, hint_cy, alpha=0.55)
        cur_x += bw_badge + gap
        cr.set_source_rgba(*hint_col)
        cr.move_to(cur_x - e1.x_bearing, text_y)
        cr.show_text(t1)
        cur_x += e1.width + sep / 2

        # Crisp vector divider dot
        cr.set_source_rgba(0.82, 0.90, 0.98, 0.30)
        cr.arc(cur_x, hint_cy, 2.0, 0, math.tau)
        cr.fill()
        cur_x += sep / 2

        cr.set_source_rgba(*hint_col)
        cr.move_to(cur_x - e2.x_bearing, text_y)
        cr.show_text(t2)
        cur_x += e2.width + gap

        draw_qam_badge(cr, cur_x, hint_cy, alpha=0.55)
        cur_x += bw_badge + gap

        cr.set_source_rgba(*hint_col)
        cr.move_to(cur_x - e3.x_bearing, text_y)
        cr.show_text(t3)


def acquire_single_instance():
    fh = open(LOCK_FILE, "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit(0)
    fh.write(str(os.getpid()))
    fh.flush()
    return fh


def main():
    parser = argparse.ArgumentParser(description="Deck Controller for Steam Deck")
    parser.add_argument("--profile", default=None)
    parser.add_argument("--pair", action="store_true")
    parser.add_argument("--debug", action="store_true")
    args = parser.parse_args()

    lock_fh = acquire_single_instance()
    app = XboxLinkApp(args.profile, args.pair, args.debug)

    def _on_unix_sig():
        app.shutdown()
        return GLib.SOURCE_REMOVE

    GLib.unix_signal_add(GLib.PRIORITY_HIGH, signal.SIGTERM, _on_unix_sig)
    GLib.unix_signal_add(GLib.PRIORITY_HIGH, signal.SIGINT, _on_unix_sig)
    try:
        app.run([])
    finally:
        app.backlight.on()
        lock_fh.close()


if __name__ == "__main__":
    main()
