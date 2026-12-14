"""Controller-mode daemon: makes the Deck a game controller for a host, over Bluetooth
(a paired host) or a USB cable (option "connection": "usb", see usb.py).

Talks to the Decky plugin over stdio using JSON lines:
  stdin  commands: {"cmd": "pair"} | {"cmd": "stop"} | {"cmd": "screen"}
                   {"cmd": "connect", "address": str (optional)}
                   {"cmd": "forget", "address": str}
                   {"cmd": "options", "screen_off": bool, "pad_haptics": bool, "qam_to_host": bool,
                    "keep_awake": bool, "switch_deck_layout": bool}
  stdout events:   {"type": "state", ...} | {"type": "error", "message": str}
                   {"type": "stopped", "reason": str}
The controller type ("profile") sets the Bluetooth identity, so it's fixed for
the daemon's lifetime; the plugin restarts the daemon to change it. The same goes
for "connection".
"""
import json
import logging
import os
import signal
import socket
import sys
import threading
import time

import dbus
import dbus.mainloop.glib
from gi.repository import GLib

from . import bluez, hid, usb
from .deck import DIGITAL, DeckController, DeckInput, SharedInput, rebind_all
from .dsu import DsuServer
from .keepalive import UinputKeepalive
from .profiles import DEFAULT_PROFILE, Battery, Encoder, get_profile, profile_list

try:
    import power
except ImportError:
    power = None

log = logging.getLogger("sdcd")

PAIRING_SECONDS = 180
RECONNECT_INTERVAL = 2.5
QAM_TAP_MAX = 0.6  # seconds: tap ⋯ toggles the screen
QAM_HOLD_STOP = 2.0  # seconds: hold ⋯ stops controller mode
STEAM_TAP_MAX = 0.6  # seconds: quick tap on STEAM forwards Xbox Guide button
STEAM_TAP_PULSE = 0.08  # seconds: pulse width for deferred Guide button tap
BRIGHTNESS_DEADZONE = 8000
BRIGHTNESS_TICK_S = 0.14
BRIGHTNESS_STEP_PCT = 5
BATTERY = "/sys/class/power_supply/BAT1"
BT_ADDRESS = "/sys/class/bluetooth/hci0/address"
RUNTIME_OPTIONS = ("screen_off", "xbox_mouse", "pad_haptics", "qam_to_host", "keep_awake", "switch_deck_layout")
USB_POLL = 0.5  # seconds between checks for a computer on the USB cable


class Hosts:
    """Remembered hosts, most recent first, each with the profile it was paired as."""

    def __init__(self, settings_dir: str):
        self.path = os.path.join(settings_dir, "hosts.json")
        try:
            with open(self.path) as f:
                self.items = json.load(f)
        except (OSError, ValueError):
            self.items = []
        for h in self.items:
            h.setdefault("profile", DEFAULT_PROFILE)  # hosts saved before profiles existed

    def get(self, address: str) -> dict | None:
        addr = (address or "").upper()
        return next((h for h in self.items if h["address"].upper() == addr), None)

    def remember(self, address: str, name: str, profile: str, xbox_mouse: bool | None = None):
        addr_up = (address or "").strip().upper()
        entry: dict = {"address": addr_up, "name": name, "profile": profile}
        if profile == "xbox_elite":
            if xbox_mouse is not None:
                entry["xbox_mouse"] = bool(xbox_mouse)
            else:
                prev = self.get(addr_up)
                entry["xbox_mouse"] = bool(prev.get("xbox_mouse", True)) if prev else True
        self.items = ([entry] + [h for h in self.items if h["address"].upper() != addr_up])
        self._save()

    def forget(self, address: str):
        addr_up = (address or "").strip().upper()
        self.items = [h for h in self.items if h["address"].upper() != addr_up]
        self._save()

    def _save(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "w") as f:
            json.dump(self.items, f)


def read_battery() -> Battery:
    try:
        with open(f"{BATTERY}/capacity") as f:
            percent = int(f.read())
        with open(f"{BATTERY}/status") as f:
            status = f.read().strip()
    except (OSError, ValueError):
        return Battery()
    return Battery(percent=percent, charging=status in ("Charging", "Full"))


def bt_address_bytes() -> bytes:
    """The Deck's Bluetooth address (a stable serial number in wired mode too)."""
    try:
        with open(BT_ADDRESS) as f:
            return bytes.fromhex(f.read().strip().replace(":", ""))
    except (OSError, ValueError):
        return bytes(6)


class Daemon:
    def __init__(self, settings_dir: str, options: dict):
        self.options = {"screen_off": True, "xbox_mouse": True, "pad_haptics": True, "qam_to_host": False,
                        "keep_awake": True, "switch_deck_layout": False,
                        "profile": DEFAULT_PROFILE, "connection": "bluetooth",
                        **options}
        self.usb = self.options["connection"] == "usb"
        self.profile = get_profile(self.options["profile"], xbox_mouse=bool(self.options.get("xbox_mouse", True)))
        if self.usb and not self.profile.usb_descriptor:
            log.warning("%s has no wired mode; using %s", self.profile.id, DEFAULT_PROFILE)
            self.profile = get_profile(DEFAULT_PROFILE)
        self.usb_fd: int | None = None
        self.hosts = Hosts(settings_dir)
        self.loop = GLib.MainLoop()
        self.out_lock = threading.Lock()
        self.link_lock = threading.Lock()
        self.link: hid.Link | usb.Link | None = None
        self.encoder: Encoder | None = None
        self.session_thread: threading.Thread | None = None
        self.link_name = ""
        self.stopping = threading.Event()
        self.reconnect_now = threading.Event()
        self.stop_reason = "stopped"
        self.adapter: bluez.Adapter | None = None
        self.last_state: dict | None = None
        # Deck screen blanking is drawn by the plugin frontend; we only own the flag.
        self.screen_off = False
        self.battery = read_battery()
        self.tick_count = 0
        # Reconnect automatically only when a single connectable host is paired
        # (or after the user explicitly selects a host when >1 are paired).
        self.auto_reconnect = False
        self.target: str | None = None
        self.stats_since = time.monotonic()
        self.dsu: DsuServer | None = None
        self.streaming_active = False
        self.stream_view = "stream"
        self.keepalive = UinputKeepalive()
        self.sleep_inhibit_fd: int | None = None
        self._sleep_signal_match = None

    def _connectable_hosts(self) -> list[dict]:
        """Paired hosts compatible with the active profile and still paired in BlueZ."""
        ph = [h for h in self.hosts.items if h.get("profile") == self.profile.id]
        if self.adapter is not None:
            return [h for h in ph if self.adapter.is_paired(h["address"])]
        return ph

    def _init_target(self):
        """Auto-target only if exactly 1 connectable host is paired; never auto-connect if >1."""
        hosts = self._connectable_hosts()
        if len(hosts) == 1:
            self.target = hosts[0]["address"]
            self.auto_reconnect = True
        else:
            self.target = None
            self.auto_reconnect = False

    # ---- IPC -------------------------------------------------------------

    def emit(self, **event):
        with self.out_lock:
            sys.stdout.write(json.dumps(event) + "\n")
            sys.stdout.flush()

    def emit_state(self):
        if self.stopping.is_set():
            return
        connectable = self._connectable_hosts()
        if self.link:
            state = "connected"
        elif self.usb:
            state = "waiting"  # for a computer on the USB cable
        elif self.adapter and self.adapter.pairing_open():
            state = "pairing"
        elif self.auto_reconnect and self.target:
            state = "reconnecting"
        elif len(connectable) > 1 and not self.target:
            state = "choose_host"
        else:
            state = "idle"
        event = dict(type="state", state=state, host=self.link_name, target=self.target,
                     hosts=connectable if not self.usb else self.hosts.items,
                     screen_off=self.screen_off, stream_view=self.stream_view,
                     options=self.options, profiles=profile_list())
        if event != self.last_state:
            self.last_state = json.loads(json.dumps(event))  # deep copy
            self.emit(**event)

    def _stdin_loop(self):
        for line in sys.stdin:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            cmd = msg.get("cmd")
            if cmd == "stop":
                self.stop("stopped")
            elif cmd in ("pair", "connect", "forget") and self.usb:
                continue  # Bluetooth only
            elif cmd == "pair":
                GLib.idle_add(self._open_pairing)
            elif cmd == "connect":
                self._connect(msg.get("address"))
            elif cmd == "forget":
                self._forget(msg.get("address", ""))
            elif cmd == "screen":
                view = msg.get("view")
                if view in ("stream", "ring", "off") and self.link:
                    self.stream_view = view
                    self.screen_off = (view != "off")
                    self.emit_state()
                else:
                    self.toggle_screen()
            elif cmd == "streaming":
                active = bool(msg.get("active", False))
                prev = self.streaming_active
                self.streaming_active = active
                if power is not None:
                    power.set_streaming_mode(active)
                self.stream_view = ("stream" if self.screen_off else "off") if active else "stream"
                if active != prev:
                    self.emit_state()
            elif cmd == "options":
                self.options.update({k: v for k, v in msg.items() if k in RUNTIME_OPTIONS})
                if self.encoder:
                    self.encoder.set_options(self.options)
                self.emit_state()
        self.stop("plugin went away")

    def _connect(self, address: str | None):
        host = self.hosts.get(address) if address else self.hosts.get(self.target or "")
        if not host:
            return
        if host["profile"] != self.profile.id:
            self.emit(type="error", message=f"{host['name']} was paired as a different controller "
                                            "type. Switch the type, or pair it again.")
            return
        if self.adapter and not self.adapter.is_paired(host["address"]):
            log.warning("host %s (%s) is no longer paired in BlueZ", host["name"], host["address"])
            self.emit(type="error", message=f"{host['name']} is no longer paired — please pair it again.")
            return
        self.target = host["address"]
        self.auto_reconnect = True
        if self.adapter and self.adapter.pairing_open():
            GLib.idle_add(self.adapter.close_pairing)
        link = self.link
        if link and link.address.upper() != self.target.upper():
            link.close()  # switching hosts; the session ends and we reconnect to the new one
        self.reconnect_now.set()
        self.emit_state()

    def _forget(self, address: str):
        addr = (address or "").strip().upper()
        if not addr:
            return
        if self.link and self.link.address.upper() == addr:
            self.link.close()
        self.hosts.forget(addr)
        if (self.target or "").upper() == addr:
            self._init_target()
        if self.adapter:
            GLib.idle_add(lambda a=addr: (self.adapter.remove_device(a), False)[1])
        self.emit_state()

    # ---- lifecycle -------------------------------------------------------

    def _setup_sleep_watch(self):
        """Hold a logind sleep delay lock so controller mode exits cleanly before suspend."""
        try:
            bus = dbus.SystemBus()
            login1 = dbus.Interface(
                bus.get_object("org.freedesktop.login1", "/org/freedesktop/login1"),
                "org.freedesktop.login1.Manager",
            )
            fd = login1.Inhibit(
                "sleep",
                "Deck controller",
                "Restore Steam Deck controls and Bluetooth before sleep",
                "delay",
            )
            self.sleep_inhibit_fd = fd.take() if hasattr(fd, "take") else int(fd)
            self._sleep_signal_match = bus.add_signal_receiver(
                self._on_prepare_for_sleep,
                signal_name="PrepareForSleep",
                dbus_interface="org.freedesktop.login1.Manager",
                bus_name="org.freedesktop.login1",
                path="/org/freedesktop/login1",
            )
            log.info("acquired logind sleep delay inhibitor (fd=%d)", self.sleep_inhibit_fd)
        except Exception as e:
            log.warning("could not set up logind sleep watch: %s", e)

    def _on_prepare_for_sleep(self, sleeping: bool):
        if sleeping:
            log.info("system entering sleep — stopping controller mode cleanly")
            self.stop("system sleep")

    def release_sleep_inhibit(self):
        """Release the logind sleep delay lock so the system can finish suspending."""
        if self._sleep_signal_match is not None:
            try:
                self._sleep_signal_match.remove()
            except Exception:
                pass
            self._sleep_signal_match = None
        fd = self.sleep_inhibit_fd
        self.sleep_inhibit_fd = None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

    def run(self):
        dbus.mainloop.glib.threads_init()
        dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
        signal.signal(signal.SIGTERM, lambda *_: self.stop("terminated"))
        self._setup_sleep_watch()
        self.emit(type="state", state="starting", host="", target=None, hosts=self.hosts.items,
                  screen_off=False, stream_view="stream", options=self.options)
        try:
            if self.usb:
                loops = (self._stdin_loop, self._usb_loop)
                self._start_usb()
            else:
                loops = (self._stdin_loop, self._listen_loop, self._reconnect_loop)
                bluez.enter_gamepad_mode(self.profile)
                self.adapter = bluez.Adapter(dbus.SystemBus(), self.profile, on_paired=self._on_host_paired)
                self._init_target()
                if not self._connectable_hosts():
                    self.adapter.open_pairing(PAIRING_SECONDS)
            for target in loops:
                threading.Thread(target=target, daemon=True, name=target.__name__).start()
            GLib.timeout_add_seconds(2, self._tick)
            self.emit_state()
            self.loop.run()
        except Exception as e:
            log.exception("daemon failed")
            self.stop_reason = f"error: {e}"
        finally:
            self._cleanup()
            self.emit(type="stopped", reason=self.stop_reason)

    def toggle_screen(self):
        if self.link:
            if self.streaming_active:
                if not self.screen_off or self.stream_view == "off":
                    self.stream_view = "stream"
                    self.screen_off = True
                elif self.stream_view == "stream":
                    self.stream_view = "ring"
                    self.screen_off = True
                else:
                    self.stream_view = "off"
                    self.screen_off = False
            else:
                self.screen_off = not self.screen_off
                self.stream_view = "stream"
        self.emit_state()

    def stop(self, reason: str):
        if self.stopping.is_set():
            return
        self.stop_reason = reason
        self.auto_reconnect = False
        self.stopping.set()
        self.emit(type="stopping", reason=reason)
        if self.link:
            self.link.close()
        GLib.idle_add(self.loop.quit)

    def _cleanup(self):
        self.keepalive.close()
        if self.link:
            self.link.close()
        if self.session_thread:
            self.session_thread.join(timeout=3)
        rebind_all()
        if self.usb:
            if self.usb_fd is not None:
                os.close(self.usb_fd)
            try:
                usb.remove_gadget()
            except OSError:
                log.exception("removing the USB gadget failed")
            return
        try:
            bluez.restore_stock(settle=0.4 if self.stop_reason == "system sleep" else 2.0)
        except Exception:
            log.exception("restoring bluetoothd failed")

    def _tick(self):
        """Every 2 s: expire the pairing window, refresh battery, log link stats, update UI."""
        if self.adapter and self.adapter.pairing_until and not self.adapter.pairing_open():
            self.adapter.close_pairing()
        self.tick_count += 1
        if self.tick_count % 5 == 0:  # every 10 s
            self.battery = read_battery()
            dsu = self.dsu
            if dsu is not None:
                dsu.set_battery(self.battery)
            link = self.link
            if link:
                for report in self.profile.side_reports(self.battery):
                    link.send_extra(report)
                now = time.monotonic()
                log.info("link: %.0f reports/s sent, %d skipped (link busy)",
                         link.sent / (now - self.stats_since), link.skipped)
                link.sent = link.skipped = 0
                self.stats_since = now
        self.emit_state()
        return True

    def _on_host_paired(self, address: str):
        """Called when a host completes SSP pairing while the pairing window is open.

        Give Windows a few seconds to finish SDP discovery and Plug-and-Play HID
        driver setup (xinputhid / HidBth) without racing it. If the host connects
        L2CAP HID on its own, _listen_loop accepts it immediately; otherwise we
        close pairing and initiate the outgoing HID link after the grace period.
        """
        if self.link or self.stopping.is_set():
            return
        name = self.adapter.device_name(address) if self.adapter else address
        log.info("newly paired host %s (%s) — waiting for host HID setup", name, address)
        xm = bool(self.options.get("xbox_mouse", True)) if self.profile.id == "xbox_elite" else None
        self.hosts.remember(address, name, self.profile.id, xbox_mouse=xm)
        self.target = address
        self.auto_reconnect = True
        self.emit_state()

        def _delayed_connect():
            if self.stopping.is_set():
                return False
            if self.adapter and self.adapter.pairing_open():
                self.adapter.close_pairing()
            if not self.link and self.target == address:
                log.info("host %s did not initiate HID after pairing — connecting outgoing", address)
                self.reconnect_now.set()
            self.emit_state()
            return False

        GLib.timeout_add_seconds(4, _delayed_connect)

    def _open_pairing(self):
        self.auto_reconnect = False
        self.target = None
        link = self.link
        if link:
            link.close()
        self.adapter.open_pairing(PAIRING_SECONDS)
        self.emit_state()
        return False

    # ---- connections -----------------------------------------------------

    def _listen_loop(self):
        """Hosts connecting to us: first pairing, or a host that reconnects itself."""
        ctrl_srv, intr_srv = hid.listen(hid.PSM_CTRL), hid.listen(hid.PSM_INTR)
        while not self.stopping.is_set():
            # Python 3.14+ adds cid/bdaddr_type to L2CAP addresses; only the bdaddr matters
            ctrl, address = ctrl_srv.accept()
            address = address[0]
            intr_srv.settimeout(10)
            try:
                intr, address2 = intr_srv.accept()
                address2 = address2[0]
            except socket.timeout:
                ctrl.close()
                continue
            if address2 != address:
                ctrl.close()
                intr.close()
                continue
            if not self.adapter.pairing_open():
                # Never allow a device paired under a DIFFERENT profile (e.g. TV paired as DualSense
                # while Deck is booting as Xbox for a PC) to hijack the link or corrupt hosts.json.
                existing = self.hosts.get(address)
                if existing is not None and existing.get("profile") != self.profile.id:
                    log.info("rejecting cross-profile connection from %s (paired as %s, active is %s)",
                             address, existing.get("profile"), self.profile.id)
                    ctrl.close()
                    intr.close()
                    continue
                if self.target is not None and address.upper() != self.target.upper():
                    log.info("ignoring unsolicited connection from %s (waiting for target %s)",
                             address, self.target)
                    ctrl.close()
                    intr.close()
                    continue
                if self.target is None and len(self._connectable_hosts()) > 1:
                    log.info("ignoring unsolicited connection from %s (waiting for user selection)", address)
                    ctrl.close()
                    intr.close()
                    continue
            self._start_session(ctrl, intr, address)

    def _reconnect_loop(self):
        """Reconnect to the target host while not connected (like a real controller)."""
        while not self.stopping.is_set():
            self.reconnect_now.wait(RECONNECT_INTERVAL)
            self.reconnect_now.clear()
            address = self.target
            if (self.stopping.is_set() or self.link or not self.auto_reconnect
                    or not address or self.adapter.pairing_open()):
                continue
            try:
                ctrl, intr = hid.connect(address)
            except OSError as e:
                log.info("reconnect to %s failed: %s", address, e)
                continue
            self._start_session(ctrl, intr, address)

    def _start_usb(self):
        if not usb.udc_name():
            raise RuntimeError("USB mode is off. Turn it on in the plugin (the Deck restarts), "
                               "or set USB Dual Role Device to DRD in the BIOS.")
        usb.create_gadget(self.profile, bt_address_bytes())
        for _ in range(50):  # /dev/hidg0 appears once udev has seen the gadget
            if os.path.exists(usb.HIDG):
                break
            time.sleep(0.1)
        self.usb_fd = usb.open_hidg(self.profile, bt_address_bytes())

    def _usb_loop(self):
        """Wired mode: start a session whenever a computer has set up the controller."""
        while not self.stopping.is_set():
            if not self.link and usb.host_connected():
                self._start_usb_session()
            self.stopping.wait(USB_POLL)

    def _start_usb_session(self):
        with self.link_lock:
            if self.link or self.stopping.is_set():
                return
            deck = DeckController()
            encoder = self.profile.new_encoder()
            encoder.set_options(self.options)
            latest = SharedInput()
            link = usb.Link(self.usb_fd, self.profile,
                            get_report=lambda: encoder.encode(latest.take(), self.battery),
                            on_rumble=lambda low, high, duration: _safe(deck.rumble, low, high, duration))
            self.link = link
            self.encoder = encoder
            self.session_thread = threading.Thread(target=self._session, args=(link, deck, latest),
                                                   daemon=True, name="session")
            self.session_thread.start()

    def _start_session(self, ctrl, intr, address: str):
        with self.link_lock:
            if self.link or self.stopping.is_set():
                ctrl.close()
                intr.close()
                return
            deck = DeckController()
            encoder = self.profile.new_encoder()
            encoder.set_options(self.options)
            latest = SharedInput()
            link = hid.Link(ctrl, intr, address, self.adapter.mac_bytes, self.profile,
                            get_report=lambda: encoder.encode(latest.take(), self.battery),
                            has_urgent=lambda: latest.urgent,
                            on_rumble=lambda low, high, duration: _safe(deck.rumble, low, high, duration),
                            on_haptic=lambda cmd: _safe(deck.haptic, cmd),
                            on_output=lambda msg: encoder.handle_output(msg, self.adapter.mac_bytes))
            encoder.start_bluetooth()
            self.link = link
            self.encoder = encoder
            try:
                if self.profile.host_sniff:
                    hid.allow_sniff(ctrl, intr)
                else:
                    hid.keep_active(address)
            except OSError as e:
                log.warning("could not set sniff mode: %s", e)
            self.session_thread = threading.Thread(target=self._session, args=(link, deck, latest),
                                                   daemon=True, name="session")
            self.session_thread.start()

    def _session(self, link: hid.Link | usb.Link, deck: DeckController, latest: SharedInput):
        if self.usb:
            name = "your computer (USB)"
        else:
            name = self.adapter.device_name(link.address)
            xm = bool(self.options.get("xbox_mouse", True)) if self.profile.id == "xbox_elite" else None
            self.hosts.remember(link.address, name, self.profile.id, xbox_mouse=xm)
            self.target = link.address
            self.auto_reconnect = True
            GLib.idle_add(self.adapter.close_pairing)
        self.link_name = name
        log.info("connected to %s (%s) as %s", name, link.address, self.profile.id)
        try:
            deck.grab()
        except Exception as e:
            log.exception("could not grab the Deck controller")
            self.emit(type="error", message=f"Could not take over the Deck controller: {e}")
            link.close()
        else:
            self.screen_off = self.options["screen_off"]
            self.stream_view = "stream" if self.screen_off else "off"
            self.emit_state()
            if self.profile.use_dsu:
                mac = (self.adapter.mac_bytes if (self.adapter and len(self.adapter.mac_bytes) == 6)
                       else bt_address_bytes())
                dsu = DsuServer(mac=mac, battery=self.battery)
                dsu.set_battery(self.battery)
                dsu.start()
                self.dsu = dsu
            elif self.profile.native_gyro:
                log.info("Skipping DSU server: profile %s sends native gyro+accel over Bluetooth", self.profile.id)
            else:
                log.info("Skipping DSU server: pure gamepad mode (%s)", self.profile.id)
            self.keepalive.set_active(True)
            threading.Thread(target=self._read_deck, args=(link, deck, latest), daemon=True,
                             name="deck-reader").start()
            self.stats_since = time.monotonic()
            for report in self.profile.side_reports(self.battery):
                link.send_extra(report)
            link.run()
        finally:
            self.keepalive.set_active(False)
            dsu = self.dsu
            self.dsu = None
            if dsu is not None:
                dsu.stop()
            deck.release()
            self.screen_off = False
            self.stream_view = "stream"
            if self.streaming_active:
                self.streaming_active = False
                if power is not None:
                    power.set_streaming_mode(False)
            with self.link_lock:
                self.link = None
                self.encoder = None
                self.link_name = ""
            log.info("disconnected from %s%s", name,
                     " (host removed the pairing)" if link.unplugged
                     else " (by host)" if link.closed_by_host else "")
            if link.unplugged:
                self._forget(link.address)
                GLib.idle_add(self._open_pairing)
            elif link.closed_by_host:
                self.auto_reconnect = False
                if len(self._connectable_hosts()) > 1:
                    self.target = None
            self.emit_state()

    def _read_deck(self, link: hid.Link | usb.Link, deck: DeckController, latest: SharedInput):
        qam_down_at = None
        qam_ours = True  # the current ⋯ press is for the plugin, not for the host
        qam_chord_used = False
        steam_down_at = None
        steam_chord_used = False
        steam_tap_until = None
        last_bri_tick = 0.0
        last_bri_pct = -1
        last_activity = time.monotonic()
        last_config = last_activity
        pads_clicked = (False, False)
        while link.alive.is_set():
            try:
                raw = deck.read()
            except OSError as e:
                log.warning("Deck controller read failed: %s", e)
                link.close()
                return
            now = time.monotonic()
            if now - last_config > 5:  # re-assert settings in case the controller reset
                _safe(deck.configure)
                last_config = now
            state = DeckInput.parse(raw) if raw else None
            if state is None:
                self.keepalive.maybe_pulse(now, last_activity)
                continue

            # Track real controller usage so uinput keepalive only fires while actively playing
            if (
                any(getattr(state, n) for n in DIGITAL)
                or abs(state.lx) > 6000
                or abs(state.ly) > 6000
                or abs(state.rx) > 6000
                or abs(state.ry) > 6000
                or state.lt > 4000
                or state.rt > 4000
            ):
                last_activity = now
            self.keepalive.maybe_pulse(now, last_activity)

            # ⋯ (QAM) is ours unless the option passes it on to a controller type
            # that has the button; then Steam + ⋯ is ours instead.
            qam = state.qam
            raw_steam = state.steam
            raw_ly = state.ly
            if qam and qam_down_at is None:
                qam_ours = (not (self.options["qam_to_host"] and self.profile.qam_button)
                            or raw_steam)
                qam_down_at = now
                qam_chord_used = False

            if raw_steam and steam_down_at is None:
                steam_down_at = now
                steam_chord_used = False
            if qam and raw_steam:
                steam_chord_used = True

            # Brightness control chords (⋯/STEAM + Left Stick ↑/↓) only apply while streaming
            bri_enabled = self.streaming_active
            in_qam_bri = bri_enabled and qam and qam_ours and (qam_chord_used or abs(raw_ly) > BRIGHTNESS_DEADZONE)
            in_steam_bri = bri_enabled and raw_steam and not qam and (steam_chord_used or abs(raw_ly) > BRIGHTNESS_DEADZONE)
            if in_qam_bri:
                qam_chord_used = True
            if in_steam_bri:
                steam_chord_used = True

            if in_qam_bri or in_steam_bri:
                state.lx = 0
                state.ly = 0
                if abs(raw_ly) > BRIGHTNESS_DEADZONE:
                    if (now - last_bri_tick) >= BRIGHTNESS_TICK_S:
                        step = BRIGHTNESS_STEP_PCT if raw_ly > 0 else -BRIGHTNESS_STEP_PCT
                        last_bri_tick = now
                        if power is not None:
                            pct = power.step_brightness(step)
                            if pct is not None and pct != last_bri_pct:
                                last_bri_pct = pct
                                self.emit(type="brightness", percent=pct)
                else:
                    last_bri_tick = 0.0
            else:
                last_bri_tick = 0.0
                last_bri_pct = -1

            # While streaming, hold back STEAM (Xbox Guide) so STEAM+Stick adjusts brightness
            # without popping Windows Game Bar; quick tap still forwards Guide. Outside streaming
            # (normal AOD ring mode), pass STEAM straight through like stock Deck Controller.
            if bri_enabled:
                if raw_steam:
                    state.steam = False
                elif steam_down_at is not None:
                    if not steam_chord_used and (now - steam_down_at) <= STEAM_TAP_MAX:
                        steam_tap_until = now + STEAM_TAP_PULSE
                    steam_down_at = None
                    steam_chord_used = False
                if steam_tap_until is not None:
                    if now < steam_tap_until:
                        state.steam = True
                    else:
                        steam_tap_until = None
            else:
                steam_down_at = None
                steam_chord_used = False
                steam_tap_until = None

            state.qam = qam and not qam_ours
            latest.update(state)
            link.notify_input()
            dsu = self.dsu
            if dsu is not None:
                dsu.update(state)
            enc = self.encoder
            if enc is not None and hasattr(enc, "on_raw_input"):
                enc.on_raw_input(state, link, deck)

            # Steam normally gives a haptic tick when a trackpad is clicked; we own the pads now.
            clicked = (state.lpad_click, state.rpad_click)
            if self.options["pad_haptics"] and not self.profile.host_haptics:
                for left, (was, now_down) in ((True, (pads_clicked[0], clicked[0])),
                                              (False, (pads_clicked[1], clicked[1]))):
                    if now_down and not was:
                        log.debug("trackpad click (%s): haptic tick", "left" if left else "right")
                        _safe(deck.click_pulse, left)
            pads_clicked = clicked

            # Our ⋯ press: tap toggles the screen. Holding ⋯ without chord always stops.
            if qam and not qam_chord_used and qam_down_at is not None and now - qam_down_at >= QAM_HOLD_STOP:
                _safe(deck.rumble, 0, 200)
                self.stop("stopped from the Deck")
                return
            elif not qam and qam_down_at is not None:
                if qam_ours and not qam_chord_used and now - qam_down_at <= QAM_TAP_MAX:
                    self.toggle_screen()
                qam_down_at = None
                qam_chord_used = False


def _safe(fn, *args):
    try:
        fn(*args)
    except OSError as e:
        log.debug("%s failed: %s", getattr(fn, "__name__", fn), e)
