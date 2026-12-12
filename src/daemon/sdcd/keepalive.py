"""Stdlib-only /dev/uinput activity keepalive for SteamOS Gaming Mode.

While Controller mode grabs the physical Steam Deck controller away from usbhid,
Steam / Gamescope stops seeing gamepad events and eventually dims the screen or
launches the SteamOS screensaver even while the user is actively playing Cemu.

This module creates a minimal virtual input device via /dev/uinput while a
controller session is connected (both AOD battery-ring mode and GamePad
streaming) and emits a harmless KEY_F24 tap every ~20s ONLY while real
controller activity has been observed recently. If the user sets the Deck down,
pulses stop so normal screen protection / idle dimming still works.
"""
import fcntl
import logging
import os
import struct
import time

log = logging.getLogger("sdcd.keepalive")

UINPUT_PATH = "/dev/uinput"

# Linux x86_64 UAPI constants (<linux/uinput.h>, <linux/input-event-codes.h>)
UI_SET_EVBIT = 0x40045564
UI_SET_KEYBIT = 0x40045565
UI_DEV_SETUP = 0x405C5503
UI_DEV_CREATE = 0x5501
UI_DEV_DESTROY = 0x5502

BUS_VIRTUAL = 0x06
EV_SYN = 0x00
EV_KEY = 0x01
SYN_REPORT = 0x00
KEY_F24 = 194

PULSE_INTERVAL_S = 20.0
ACTIVITY_WINDOW_S = 30.0


class UinputKeepalive:
    """Minimal virtual keyboard emitting benign KEY_F24 pulses to reset SteamOS idle timers."""

    def __init__(
        self,
        pulse_interval: float = PULSE_INTERVAL_S,
        activity_window: float = ACTIVITY_WINDOW_S,
    ):
        self.pulse_interval = float(pulse_interval)
        self.activity_window = float(activity_window)
        self._fd: int | None = None
        self._active = False
        self._last_pulse = 0.0
        self._failed = False

    def set_active(self, active: bool):
        active = bool(active)
        if active == self._active:
            return
        self._active = active
        if active:
            self._failed = False
            self._open()
        else:
            self.close()

    def _open(self):
        if self._fd is not None or self._failed:
            return
        fd = None
        try:
            fd = os.open(UINPUT_PATH, os.O_WRONLY | os.O_NONBLOCK)
            fcntl.ioctl(fd, UI_SET_EVBIT, EV_KEY)
            fcntl.ioctl(fd, UI_SET_KEYBIT, KEY_F24)
            # struct uinput_setup (92 bytes): input_id(4*u16) + name(80s) + ff_effects_max(u32)
            setup = struct.pack("<HHHH80sI", BUS_VIRTUAL, 0x1209, 0x0001, 1, b"Deck Controller Keepalive", 0)
            fcntl.ioctl(fd, UI_DEV_SETUP, setup)
            fcntl.ioctl(fd, UI_DEV_CREATE)
            self._fd = fd
            self._last_pulse = 0.0
            log.info("uinput keepalive device active (KEY_F24 every %.0fs while playing)", self.pulse_interval)
        except OSError as e:
            self._failed = True
            log.warning("uinput keepalive unavailable (%s): %s", UINPUT_PATH, e)
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass

    def _write_event(self, ev_type: int, code: int, value: int):
        if self._fd is None:
            return
        now = time.time()
        sec = int(now)
        usec = int((now - sec) * 1_000_000)
        # struct input_event on 64-bit Linux (24 bytes): timeval(i64, i64) + u16 + u16 + i32
        os.write(self._fd, struct.pack("<qqHHi", sec, usec, ev_type, code, value))

    def maybe_pulse(self, now: float, last_activity: float) -> bool:
        """Emit a benign KEY_F24 tap if streaming is active and user played recently."""
        if not self._active:
            return False
        if (now - last_activity) > self.activity_window:
            return False
        if self._last_pulse > 0.0 and (now - self._last_pulse) < self.pulse_interval:
            return False
        if self._fd is None:
            self._open()
            if self._fd is None:
                return False
        try:
            self._write_event(EV_KEY, KEY_F24, 1)
            self._write_event(EV_SYN, SYN_REPORT, 0)
            self._write_event(EV_KEY, KEY_F24, 0)
            self._write_event(EV_SYN, SYN_REPORT, 0)
            self._last_pulse = now
            return True
        except OSError as e:
            log.debug("uinput keepalive write failed: %s", e)
            self.close()
            return False

    def close(self):
        fd = self._fd
        self._fd = None
        self._last_pulse = 0.0
        if fd is not None:
            try:
                fcntl.ioctl(fd, UI_DEV_DESTROY)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass
