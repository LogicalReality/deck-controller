"""Steam Deck Controller (Windows XInput mode, 045E:0B05) + Dual-Trackpad Mouse over Bluetooth Classic.

Top-Level Collection 1 (Reports 0x01, 0x02, 0x03, 0x04):
  Microsoft Xbox Wireless Windows-mode HID descriptor (paired as 045E:0B05)
  so Windows' inbox xinputhid.sys / GameInput binds natively as an XInput
  controller with full vibration/rumble in Game Pass, Steam, and every
  Windows XInput/DirectInput game.

Top-Level Collection 2 (Report 0x05):
  Standard Plug-and-Play HID Mouse + Vertical/Horizontal Scroll driven by both
  Steam Deck trackpads (Right pad = mouse + left click, Left pad = scroll + right click).
"""
import math
import struct
import time

from ..deck import DeckInput, haptic_pulse_cmd
from .base import Battery, Encoder, Profile, hat_direction, stick_unit

# Exact Microsoft Xbox One S Wireless (Windows mode, 045E:02FD) descriptor
# (pure Gamepad collection — required on Linux, Samsung TizenOS, Android TV).
DESCRIPTOR_GAMEPAD = bytes([
    # --- Collection 1: Xbox Wireless Controller (Windows Mode) ---
    0x05, 0x01,        # Usage Page (Generic Desktop)
    0x09, 0x05,        # Usage (Game Pad)
    0xA1, 0x01,        # Collection (Application)
    0x85, 0x01,        #   Report ID (1) - Gamepad State (16 bytes total)
    0x09, 0x01,        #   Usage (Pointer)
    0xA1, 0x00,        #   Collection (Physical)
    0x09, 0x30,        #     Usage (X)
    0x09, 0x31,        #     Usage (Y)
    0x15, 0x00,        #     Logical Min (0)
    0x27, 0xFF, 0xFF, 0x00, 0x00,  # Logical Max (65535)
    0x95, 0x02,        #     Report Count (2)
    0x75, 0x10,        #     Report Size (16)
    0x81, 0x02,        #     Input (Data, Var, Abs)
    0xC0,              #   End Collection
    0x09, 0x01,        #   Usage (Pointer)
    0xA1, 0x00,        #   Collection (Physical)
    0x09, 0x33,        #     Usage (Rx)
    0x09, 0x34,        #     Usage (Ry)
    0x15, 0x00,        #     Logical Min (0)
    0x27, 0xFF, 0xFF, 0x00, 0x00,  # Logical Max (65535)
    0x95, 0x02,        #     Report Count (2)
    0x75, 0x10,        #     Report Size (16)
    0x81, 0x02,        #     Input (Data, Var, Abs)
    0xC0,              #   End Collection
    0x05, 0x01,        #   Usage Page (Generic Desktop)
    0x09, 0x32,        #   Usage (Z) - Left Trigger
    0x15, 0x00,        #   Logical Min (0)
    0x26, 0xFF, 0x03,  #   Logical Max (1023)
    0x95, 0x01,        #   Report Count (1)
    0x75, 0x0A,        #   Report Size (10)
    0x81, 0x02,        #   Input (Data, Var, Abs)
    0x15, 0x00, 0x25, 0x00, 0x75, 0x06, 0x95, 0x01, 0x81, 0x03,
    0x05, 0x01,        #   Usage Page (Generic Desktop)
    0x09, 0x35,        #   Usage (Rz) - Right Trigger
    0x15, 0x00,        #   Logical Min (0)
    0x26, 0xFF, 0x03,  #   Logical Max (1023)
    0x95, 0x01,        #   Report Count (1)
    0x75, 0x0A,        #   Report Size (10)
    0x81, 0x02,        #   Input (Data, Var, Abs)
    0x15, 0x00, 0x25, 0x00, 0x75, 0x06, 0x95, 0x01, 0x81, 0x03,
    0x05, 0x01,        #   Usage Page (Generic Desktop)
    0x09, 0x39,        #   Usage (Hat Switch)
    0x15, 0x01, 0x25, 0x08, 0x35, 0x00, 0x46, 0x3B, 0x01, 0x66, 0x14, 0x00,
    0x75, 0x04, 0x95, 0x01, 0x81, 0x42,
    0x75, 0x04, 0x95, 0x01, 0x15, 0x00, 0x25, 0x00, 0x35, 0x00, 0x45, 0x00, 0x65, 0x00, 0x81, 0x03,
    0x05, 0x09,        #   Usage Page (Button)
    0x19, 0x01,        #   Usage Min (1)
    0x29, 0x0A,        #   Usage Max (10)
    0x15, 0x00, 0x25, 0x01, 0x75, 0x01, 0x95, 0x0A, 0x81, 0x02,
    0x15, 0x00, 0x25, 0x00, 0x75, 0x06, 0x95, 0x01, 0x81, 0x03,
    # Report ID 0x02: Xbox Guide Button (System Main Menu)
    0x05, 0x01, 0x09, 0x80, 0x85, 0x02, 0xA1, 0x00,
    0x09, 0x85, 0x15, 0x00, 0x25, 0x01, 0x95, 0x01, 0x75, 0x01, 0x81, 0x02,
    0x15, 0x00, 0x25, 0x00, 0x75, 0x07, 0x95, 0x01, 0x81, 0x03,
    0xC0,
    # Report ID 0x03: Rumble Output Report (exact 9-byte report: ID + 8 bytes)
    0x05, 0x0F, 0x09, 0x21, 0x85, 0x03, 0xA1, 0x02,
    0x09, 0x97, 0x15, 0x00, 0x25, 0x01, 0x75, 0x04, 0x95, 0x01, 0x91, 0x02,
    0x15, 0x00, 0x25, 0x00, 0x75, 0x04, 0x95, 0x01, 0x91, 0x03,
    0x09, 0x70, 0x15, 0x00, 0x25, 0x64, 0x75, 0x08, 0x95, 0x04, 0x91, 0x02,
    0x09, 0x50, 0x66, 0x01, 0x10, 0x55, 0x0E, 0x15, 0x00, 0x26, 0xFF, 0x00, 0x75, 0x08, 0x95, 0x01, 0x91, 0x02,
    0x09, 0xA7, 0x15, 0x00, 0x26, 0xFF, 0x00, 0x75, 0x08, 0x95, 0x01, 0x91, 0x02,
    0x65, 0x00, 0x55, 0x00,
    0x09, 0x7C, 0x15, 0x00, 0x26, 0xFF, 0x00, 0x75, 0x08, 0x95, 0x01, 0x91, 0x02,
    0xC0,
    # Report ID 0x04: Battery Strength
    0x85, 0x04, 0x05, 0x06, 0x09, 0x20, 0x15, 0x00, 0x26, 0xFF, 0x00, 0x75, 0x08, 0x95, 0x01, 0x81, 0x02,
    0xC0,              # End Collection (Game Pad)
])

# Optional Top-Level Collection 2 (Report ID 0x05: standard HID Mouse + Scroll).
# Windows splits this into a separate child PDO; Linux/Tizen/Android merge it with
# Collection 1 into a single evdev node unless omitted via xbox_mouse=False.
DESCRIPTOR_MOUSE = bytes([
    # --- Collection 2: Plug-and-Play HID Mouse + Scroll (Both Steam Deck Trackpads) ---
    0x05, 0x01,        # Usage Page (Generic Desktop)
    0x09, 0x02,        # Usage (Mouse)
    0xA1, 0x01,        # Collection (Application)
    0x85, 0x05,        #   Report ID (5) - Mouse State (6 bytes total)
    0x09, 0x01,        #   Usage (Pointer)
    0xA1, 0x00,        #   Collection (Physical)
    0x05, 0x09,        #     Usage Page (Button)
    0x19, 0x01,        #     Usage Min (1 - Left)
    0x29, 0x03,        #     Usage Max (3 - Middle)
    0x15, 0x00,        #     Logical Min (0)
    0x25, 0x01,        #     Logical Max (1)
    0x95, 0x03,        #     Report Count (3)
    0x75, 0x01,        #     Report Size (1)
    0x81, 0x02,        #     Input (Data, Var, Abs)
    0x95, 0x01,        #     Report Count (1)
    0x75, 0x05,        #     Report Size (5)
    0x81, 0x03,        #     Input (Const)
    0x05, 0x01,        #     Usage Page (Generic Desktop)
    0x09, 0x30,        #     Usage (X)
    0x09, 0x31,        #     Usage (Y)
    0x09, 0x38,        #     Usage (Wheel)
    0x15, 0x81,        #     Logical Min (-127)
    0x25, 0x7F,        #     Logical Max (127)
    0x75, 0x08,        #     Report Size (8)
    0x95, 0x03,        #     Report Count (3)
    0x81, 0x06,        #     Input (Data, Var, Rel)
    0x05, 0x0C,        #     Usage Page (Consumer)
    0x0A, 0x38, 0x02,  #     Usage (AC Pan - Horizontal Scroll)
    0x15, 0x81,        #     Logical Min (-127)
    0x25, 0x7F,        #     Logical Max (127)
    0x75, 0x08,        #     Report Size (8)
    0x95, 0x01,        #     Report Count (1)
    0x81, 0x06,        #     Input (Data, Var, Rel)
    0xC0,              #   End Collection (Physical)
    0xC0,              # End Collection (Mouse)
])

DESCRIPTOR = DESCRIPTOR_GAMEPAD + DESCRIPTOR_MOUSE


def _axis(v: float) -> int:
    return max(0, min(0xFFFF, round(32768 + v * 32767)))


def _clamp_i8(v: int) -> int:
    return max(-127, min(127, v))


class XboxEncoder(Encoder):
    def __init__(self, mouse_enabled: bool = True):
        self.mouse_enabled = bool(mouse_enabled)
        self.prev_guide = False
        # Right trackpad -> Mouse cursor
        self.r_was_touch = False
        self.r_prev_x = 0
        self.r_prev_y = 0
        self.r_acc_x = 0.0
        self.r_acc_y = 0.0
        self.r_click_freeze_until = 0.0
        # Left trackpad -> Vertical + Horizontal Scroll
        self.l_was_touch = False
        self.l_prev_x = 0
        self.l_prev_y = 0
        self.l_acc_v = 0.0
        self.l_acc_h = 0.0
        # Mouse button state
        self.prev_mouse_btns = 0
        self.last_mouse_send = 0.0

    def set_options(self, options: dict):
        if "xbox_mouse" in options:
            self.mouse_enabled = bool(options["xbox_mouse"])
            if not self.mouse_enabled:
                self.r_was_touch = False
                self.l_was_touch = False
                self.r_acc_x = self.r_acc_y = 0.0
                self.l_acc_v = self.l_acc_h = 0.0

    def encode(self, d: DeckInput | None, battery: Battery) -> bytes:
        r = bytearray(16)
        r[0] = 0x01
        if d is None:
            struct.pack_into("<4H", r, 1, 0x8000, 0x8000, 0x8000, 0x8000)
            return bytes(r)
        lx, ly = stick_unit(d.lx, d.ly)
        rx, ry = stick_unit(d.rx, d.ry)
        struct.pack_into("<4H", r, 1, _axis(lx), _axis(-ly), _axis(rx), _axis(-ry))
        struct.pack_into("<2H", r, 9, d.lt >> 5, d.rt >> 5)  # 15-bit -> 10-bit
        hat = hat_direction(d)
        r[13] = 0 if hat is None else hat + 1
        # Standard Windows-mode 10-button Xbox layout + Back paddles mapped like Elite default (R4=A, R5=B, L4=X, L5=Y)
        a_btn = d.a or d.r4
        b_btn = d.b or d.r5
        x_btn = d.x or d.l4
        y_btn = d.y or d.l5
        r[14] = (
            (0x01 if a_btn else 0)
            | (0x02 if b_btn else 0)
            | (0x04 if x_btn else 0)
            | (0x08 if y_btn else 0)
            | (0x10 if d.l1 else 0)
            | (0x20 if d.r1 else 0)
            | (0x40 if d.view else 0)
            | (0x80 if d.menu else 0)
        )
        r[15] = (0x01 if d.l3 else 0) | (0x02 if d.r3 else 0)
        return bytes(r)

    def on_raw_input(self, d: DeckInput, link, deck):
        """Send Xbox Guide (Report 0x02) and Dual-Trackpad HID Mouse (Report 0x05) events."""
        now = time.monotonic()

        # 1) Xbox Guide button (STEAM button -> Report ID 0x02)
        if d.steam != self.prev_guide:
            self.prev_guide = d.steam
            link.send_extra(bytes([0x02, 0x01 if d.steam else 0x00]))

        # When mouse mode is disabled, release any held click once and skip Report 0x05
        if not self.mouse_enabled:
            if self.prev_mouse_btns:
                self.prev_mouse_btns = 0
                link.send_extra(struct.pack("<BBbbbb", 0x05, 0, 0, 0, 0, 0))
            return

        # 2) Mouse buttons: Right trackpad click = Left click, Left trackpad click = Right click
        mouse_btns = (0x01 if d.rpad_click else 0) | (0x02 if d.lpad_click else 0)
        btn_changed = mouse_btns != self.prev_mouse_btns
        if btn_changed:
            # Briefly dampen cursor jitter while finger presses down or releases click
            self.r_click_freeze_until = now + 0.045
            self.prev_mouse_btns = mouse_btns

        # 3) Right trackpad -> Smooth relative mouse cursor
        dx = 0
        dy = 0
        if d.rpad_touch:
            if self.r_was_touch and now >= self.r_click_freeze_until:
                raw_dx = d.rpad_x - self.r_prev_x
                raw_dy = -(d.rpad_y - self.r_prev_y)  # Deck Y is up, mouse Y is down
                # Ignore jump glitches on initial palm/edge noise
                if abs(raw_dx) < 12000 and abs(raw_dy) < 12000:
                    speed = math.hypot(raw_dx, raw_dy)
                    # Gentle natural acceleration: fine precision when slow, effortless sweep when fast
                    gain = (1.0 / 56.0) * (1.0 + min(1.8, speed / 900.0))
                    self.r_acc_x += raw_dx * gain
                    self.r_acc_y += raw_dy * gain
                    dx = _clamp_i8(int(self.r_acc_x))
                    dy = _clamp_i8(int(self.r_acc_y))
                    self.r_acc_x -= dx
                    self.r_acc_y -= dy
            else:
                self.r_acc_x = 0.0
                self.r_acc_y = 0.0
            self.r_prev_x = d.rpad_x
            self.r_prev_y = d.rpad_y
            self.r_was_touch = True
        else:
            self.r_was_touch = False
            self.r_acc_x = 0.0
            self.r_acc_y = 0.0

        # 4) Left trackpad -> Vertical & horizontal scroll wheel (with subtle tactile notch haptics)
        wheel = 0
        hwheel = 0
        if d.lpad_touch and not d.lpad_click:
            if self.l_was_touch:
                raw_lx = d.lpad_x - self.l_prev_x
                raw_ly = d.lpad_y - self.l_prev_y
                if abs(raw_lx) < 12000 and abs(raw_ly) < 12000:
                    # Dominant axis lock so vertical scrolling stays crisp
                    if abs(raw_ly) >= abs(raw_lx):
                        self.l_acc_v += raw_ly / 2600.0
                        wheel = _clamp_i8(int(self.l_acc_v))
                        self.l_acc_v -= wheel
                    else:
                        self.l_acc_h += raw_lx / 3200.0
                        hwheel = _clamp_i8(int(self.l_acc_h))
                        self.l_acc_h -= hwheel
                    if wheel or hwheel:
                        try:
                            deck.haptic(haptic_pulse_cmd(1, 350, 0, 1))
                        except OSError:
                            pass
            self.l_prev_x = d.lpad_x
            self.l_prev_y = d.lpad_y
            self.l_was_touch = True
        else:
            self.l_was_touch = False
            self.l_acc_v = 0.0
            self.l_acc_h = 0.0

        # Send Report 0x05 immediately on click or movement (~83Hz throttle for smooth BT flow)
        if btn_changed or ((dx or dy or wheel or hwheel) and (now - self.last_mouse_send >= 0.012)):
            self.last_mouse_send = now
            link.send_extra(struct.pack("<BBbbbb", 0x05, mouse_btns, dx, dy, wheel, hwheel))


class Xbox(Profile):
    id = "xbox_elite"
    label = "Steam Deck Controller"
    vendor_id = 0x045E
    product_id = 0x0B05
    version = 0x0515
    bt_name = "Steam Deck (Xbox Elite 2)"
    service_name = "Steam Deck (Xbox Elite 2)"
    provider = "Microsoft"
    descriptor = DESCRIPTOR
    # Xbox has no IMU: send immediately on any button/stick/trigger change (urgent, <1ms),
    # and 20 Hz idle keepalive so the BT radio stays hot/active while cutting idle TX by ~75%.
    report_interval = 0.05

    def __init__(self, mouse_enabled: bool = True):
        self.mouse_enabled = bool(mouse_enabled)
        self.descriptor = DESCRIPTOR if self.mouse_enabled else DESCRIPTOR_GAMEPAD
        self.use_dsu = self.mouse_enabled

    def new_encoder(self) -> Encoder:
        return XboxEncoder(mouse_enabled=self.mouse_enabled)

    def parse_rumble(self, msg: bytes) -> tuple[int, int, float | None] | None:
        # a2 03 <enable> <lt> <rt> <strong> <weak> [<duration> [<delay> [<loop>]]]
        # Magnitudes 0..100; duration in 10 ms units, played (loop + 1) times.
        if len(msg) < 7 or msg[0] != 0xA2 or msg[1] != 0x03:
            return None
        enable = msg[2]
        lt = msg[3] if enable & 0x08 else 0
        rt = msg[4] if enable & 0x04 else 0
        low = msg[5] if enable & 0x02 else 0
        high = msg[6] if enable & 0x01 else 0
        if lt and (lt * 6 // 10) > low:
            low = lt * 6 // 10
        if rt and (rt * 6 // 10) > high:
            high = rt * 6 // 10
        dur_raw = msg[7] if len(msg) > 7 else 0
        loop_raw = msg[9] if len(msg) > 9 else 0
        duration = dur_raw * 0.01 * (loop_raw + 1) if dur_raw > 0 else None
        return min(255, low * 255 // 100), min(255, high * 255 // 100), duration

    def side_reports(self, battery: Battery) -> list[bytes]:
        level = 3 if battery.percent > 70 else 2 if battery.percent > 40 else 1 if battery.percent > 10 else 0
        source = 0 if battery.charging else 0x04
        return [bytes([0x04, source | level])]
