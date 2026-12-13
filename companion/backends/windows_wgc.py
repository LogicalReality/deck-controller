"""Windows Graphics Capture (WGC) + Win32 touch injection backend for Cemu GamePad."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
import threading
import time
from typing import Callable

from .base import GamePadBackend, WindowTarget

DWMWA_EXTENDED_FRAME_BOUNDS = 9
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
MK_LBUTTON = 0x0001

MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004

TARGET_WIDTH = 1280
TARGET_HEIGHT = 720


class _LatestFrameBox:
    """Single-slot drop-oldest mailbox decoupling WGC capture from JPEG/H.264 encoding."""

    def __init__(self):
        self._cond = threading.Condition()
        self._frame = None
        self._woken = False
        self._closed = False

    def put(self, frame) -> None:
        with self._cond:
            self._frame = frame
            self._cond.notify()

    def wake(self) -> None:
        with self._cond:
            self._woken = True
            self._cond.notify_all()

    def take(self):
        with self._cond:
            while self._frame is None and not self._woken and not self._closed:
                self._cond.wait(timeout=0.5)
            frame = self._frame
            self._frame = None
            self._woken = False
            return frame, self._closed

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class _POINT(ctypes.Structure):
    _fields_ = [
        ("x", ctypes.c_long),
        ("y", ctypes.c_long),
    ]


def _enable_dpi_awareness() -> None:
    """Ensure physical pixel coordinates on >100% DPI displays."""
    try:
        shcore = ctypes.windll.shcore
        shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
        return
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


class WindowsWgcBackend(GamePadBackend):
    """Captures Cemu's GamePad window via Windows Graphics Capture and injects Win32 touches."""

    def __init__(self, fallback_cursor: bool = False):
        _enable_dpi_awareness()
        self.fallback_cursor = bool(fallback_cursor)
        self._user32 = ctypes.windll.user32
        self._kernel32 = ctypes.windll.kernel32
        self._dwmapi = getattr(ctypes.windll, "dwmapi", None)

    def _get_process_basename(self, hwnd: int) -> str:
        pid = wintypes.DWORD(0)
        self._user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return ""
        hproc = self._kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
        if not hproc:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = wintypes.DWORD(len(buf))
            if self._kernel32.QueryFullProcessImageNameW(hproc, 0, buf, ctypes.byref(size)):
                return os.path.basename(buf.value).lower()
            return ""
        finally:
            self._kernel32.CloseHandle(hproc)

    def _get_window_title(self, hwnd: int) -> str:
        length = self._user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(length + 1)
        self._user32.GetWindowTextW(hwnd, buf, length + 1)
        return buf.value

    def find_window(self, title_hint: str | None = None) -> WindowTarget | None:
        matches_cemu: list[WindowTarget] = []
        matches_any: list[WindowTarget] = []
        needle = title_hint.lower() if title_hint else "gamepad"

        enum_proc_t = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def _callback(hwnd: int, _lparam: int) -> bool:
            if not self._user32.IsWindowVisible(hwnd):
                return True
            if self._user32.IsIconic(hwnd):
                return True
            title = self._get_window_title(hwnd)
            if not title or needle not in title.lower():
                return True
            proc_name = self._get_process_basename(hwnd)
            if proc_name == "cemu.exe":
                matches_cemu.append(WindowTarget(handle=int(hwnd), title=title))
            elif title_hint:
                matches_any.append(WindowTarget(handle=int(hwnd), title=title))
            return True

        self._user32.EnumWindows(enum_proc_t(_callback), 0)
        if matches_cemu:
            return matches_cemu[0]
        if matches_any:
            return matches_any[0]
        return None

    def _get_client_crop_ratios(self, hwnd: int, frame_w: int, frame_h: int) -> tuple[int, int, int, int] | None:
        """Compute (x0, y0, x1, y1) pixel crop for the client area inside the WGC frame."""
        win_rect = _RECT()
        got_dwm = False
        if self._dwmapi is not None:
            try:
                hr = self._dwmapi.DwmGetWindowAttribute(
                    hwnd,
                    DWMWA_EXTENDED_FRAME_BOUNDS,
                    ctypes.byref(win_rect),
                    ctypes.sizeof(win_rect),
                )
                got_dwm = (hr == 0)
            except Exception:
                got_dwm = False
        if not got_dwm:
            if not self._user32.GetWindowRect(hwnd, ctypes.byref(win_rect)):
                return None

        cli_rect = _RECT()
        if not self._user32.GetClientRect(hwnd, ctypes.byref(cli_rect)):
            return None
        cw = cli_rect.right - cli_rect.left
        ch = cli_rect.bottom - cli_rect.top
        win_w = win_rect.right - win_rect.left
        win_h = win_rect.bottom - win_rect.top
        if cw < 32 or ch < 32 or win_w <= 0 or win_h <= 0:
            return None

        origin = _POINT(0, 0)
        if not self._user32.ClientToScreen(hwnd, ctypes.byref(origin)):
            return None

        sx = frame_w / float(win_w)
        sy = frame_h / float(win_h)
        x0 = int(round((origin.x - win_rect.left) * sx))
        y0 = int(round((origin.y - win_rect.top) * sy))
        x1 = int(round((origin.x - win_rect.left + cw) * sx))
        y1 = int(round((origin.y - win_rect.top + ch) * sy))

        x0 = max(0, min(frame_w - 1, x0))
        y0 = max(0, min(frame_h - 1, y0))
        x1 = max(x0 + 1, min(frame_w, x1))
        y1 = max(y0 + 1, min(frame_h, y1))
        if (x1 - x0) < 32 or (y1 - y0) < 32:
            return None
        return x0, y0, x1, y1

    def _create_capture(self, target: WindowTarget):
        from windows_capture import WindowsCapture

        try:
            try:
                return WindowsCapture(
                    window_hwnd=target.handle,
                    cursor_capture=False,
                    draw_border=False,
                )
            except TypeError:
                raise
            except Exception:
                return WindowsCapture(
                    window_hwnd=target.handle,
                    cursor_capture=False,
                    draw_border=None,
                )
        except TypeError:
            try:
                return WindowsCapture(
                    window_name=target.title,
                    cursor_capture=False,
                    draw_border=False,
                )
            except Exception:
                return WindowsCapture(
                    window_name=target.title,
                    cursor_capture=False,
                    draw_border=None,
                )

    def run_capture(
        self,
        target: WindowTarget,
        on_frame: Callable[[object], None],
        stop_event: threading.Event,
        fps: int = 60,
        quality: int = 85,
        width: int = TARGET_WIDTH,
        height: int = TARGET_HEIGHT,
        codec: str = "mjpeg",
        bitrate_kbps: int = 6000,
        encoder_name: str | None = None,
        on_init_segment: Callable[[bytes, str], None] | None = None,
        keyframe_event: threading.Event | None = None,
        on_raw_h264: Callable[[bool, int, bytes, str, int, int], None] | None = None,
        has_clients: Callable[[], bool] | None = None,
        on_wake_ready: Callable[[Callable[[], None] | None], None] | None = None,
        has_mse_clients: Callable[[], bool] | None = None,
    ) -> None:
        import cv2

        hwnd = target.handle
        use_h264 = (codec == "h264")
        target_w = max(320, int(width))
        target_h = max(180, int(height))
        h264_enc = None
        if use_h264:
            from video_encoder import H264Fmp4Encoder

            h264_enc = H264Fmp4Encoder(
                width=target_w,
                height=target_h,
                fps=fps,
                bitrate_kbps=bitrate_kbps,
                preferred_encoder=encoder_name,
            )
            target_w = h264_enc.width
            target_h = h264_enc.height
            print(f"[OK] H.264 encoder active: {h264_enc.encoder_name} ({h264_enc.encoder_label})")

        min_interval = 1.0 / float(max(1, min(120, fps)))
        capture_gate = min_interval * 0.55  # absorb WGC 60 Hz jitter without dropping frames
        encode_params = [int(cv2.IMWRITE_JPEG_QUALITY), max(10, min(100, int(quality)))]

        capture = self._create_capture(target)
        closed_event = threading.Event()
        capture_error: list[BaseException] = []
        control_holder: list[object] = []
        last_captured = [0.0]
        mailbox = _LatestFrameBox()
        if on_wake_ready is not None:
            on_wake_ready(mailbox.wake)

        def _emit_h264(bgr_img, want_kf: bool, ts: float):
            mux_fmp4 = True if has_mse_clients is None else bool(has_mse_clients())
            new_init, frags, raw_units = h264_enc.encode_bgr_with_raw(
                bgr_img,
                force_keyframe=want_kf,
                now=ts,
                mux_fmp4=mux_fmp4,
            )
            if on_raw_h264 is not None:
                for is_kf, ts_us, au_bytes in raw_units:
                    on_raw_h264(is_kf, ts_us, au_bytes, h264_enc.codec_mime, target_w, target_h)
            if not mux_fmp4:
                return
            if new_init and on_init_segment is not None:
                on_init_segment(new_init, h264_enc.codec_mime)
            got_kf = False
            for is_kf, frag in frags:
                if is_kf:
                    got_kf = True
                on_frame((is_kf, frag))
            # Flush 1-frame mov muxer pipeline immediately when a newly joined MSE client requested a keyframe
            if want_kf and not got_kf:
                new_init2, frags2, raw_units2 = h264_enc.encode_bgr_with_raw(
                    bgr_img,
                    force_keyframe=False,
                    now=ts + 0.002,
                    mux_fmp4=True,
                )
                if on_raw_h264 is not None:
                    for is_kf, ts_us, au_bytes in raw_units2:
                        on_raw_h264(is_kf, ts_us, au_bytes, h264_enc.codec_mime, target_w, target_h)
                if new_init2 and on_init_segment is not None:
                    on_init_segment(new_init2, h264_enc.codec_mime)
                for is_kf, frag in frags2:
                    on_frame((is_kf, frag))

        def _encoder_worker():
            prev_sig: bytes | None = None
            latest_raw = None
            last_resized = None
            last_emitted_ts = 0.0
            was_idle = False
            while not stop_event.is_set():
                img, closed = mailbox.take()
                if img is not None:
                    latest_raw = img
                if closed:
                    break

                active = True if has_clients is None else bool(has_clients())
                if not active:
                    was_idle = True
                    prev_sig = None
                    continue

                now = time.monotonic()
                want_kf = bool(keyframe_event is not None and keyframe_event.is_set())
                if was_idle:
                    was_idle = False
                    if img is None and latest_raw is not None:
                        img = latest_raw
                    if use_h264:
                        want_kf = True

                if img is None:
                    if use_h264:
                        if last_resized is None and latest_raw is not None:
                            img = latest_raw
                        elif last_resized is not None and (want_kf or (now - last_emitted_ts) >= 0.15):
                            if want_kf and keyframe_event is not None:
                                keyframe_event.clear()
                            _emit_h264(last_resized, want_kf, now)
                            last_emitted_ts = now
                            continue
                        else:
                            continue
                    else:
                        if latest_raw is not None and prev_sig is None:
                            img = latest_raw
                        else:
                            continue

                sig = img[::16, ::16].tobytes()
                if use_h264:
                    if sig == prev_sig and not want_kf and (now - last_emitted_ts) < 0.15:
                        continue
                else:
                    if sig == prev_sig:
                        continue
                prev_sig = sig

                ih, iw = img.shape[0], img.shape[1]
                if iw != target_w or ih != target_h:
                    img = cv2.resize(img, (target_w, target_h), interpolation=cv2.INTER_LINEAR)

                if use_h264:
                    last_resized = img
                    if want_kf and keyframe_event is not None:
                        keyframe_event.clear()
                    _emit_h264(img, want_kf, now)
                    last_emitted_ts = now
                else:
                    ok, encoded = cv2.imencode(".jpg", img, encode_params)
                    if ok:
                        on_frame(encoded.tobytes())
                        last_emitted_ts = now

        @capture.event
        def on_frame_arrived(frame, capture_control):
            if not control_holder:
                control_holder.append(capture_control)
            if stop_event.is_set() or not self._user32.IsWindow(hwnd):
                try:
                    capture_control.stop()
                except Exception:
                    pass
                return

            now = time.monotonic()
            active = True if has_clients is None else bool(has_clients())
            gate = capture_gate if active else 0.5
            if last_captured[0] > 0.0 and (now - last_captured[0]) < gate:
                return

            buf = frame.frame_buffer
            if buf is None or buf.ndim < 3:
                return
            fh, fw = buf.shape[0], buf.shape[1]
            if fw < 32 or fh < 32:
                # Minimized or invalid surface: discard without closing the WGC session
                return

            crop = self._get_client_crop_ratios(hwnd, fw, fh)
            if crop is not None:
                x0, y0, x1, y1 = crop
                img = buf[y0:y1, x0:x1, :3]
            else:
                if self._user32.IsIconic(hwnd):
                    return
                img = buf[:, :, :3]

            if img.shape[1] < 32 or img.shape[0] < 32:
                return

            last_captured[0] = now
            # Copy slice so WGC can reuse its internal frame buffer immediately
            mailbox.put(img.copy())

        @capture.event
        def on_closed():
            closed_event.set()

        def _capture_worker():
            try:
                capture.start()
            except BaseException as exc:
                capture_error.append(exc)
            finally:
                closed_event.set()

        enc_thread = threading.Thread(target=_encoder_worker, daemon=True, name="video-encoder")
        enc_thread.start()
        worker = threading.Thread(target=_capture_worker, daemon=True, name="wgc-capture")
        worker.start()

        try:
            while not closed_event.wait(0.2):
                if stop_event.is_set() or not self._user32.IsWindow(hwnd):
                    if control_holder:
                        try:
                            control_holder[0].stop()
                        except Exception:
                            pass
                    break
        finally:
            if on_wake_ready is not None:
                on_wake_ready(None)
            mailbox.close()
            worker.join(timeout=2.0)
            enc_thread.join(timeout=2.0)
            if h264_enc is not None:
                h264_enc.close()

        if capture_error and not stop_event.is_set():
            raise capture_error[0]

    def _find_touch_hwnd(self, parent_hwnd: int) -> int:
        """Select the largest visible child window inside Cemu's GamePad window (fallback to parent)."""
        best_hwnd = parent_hwnd
        best_area = 0

        enum_child_t = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def _child_cb(child: int, _lparam: int) -> bool:
            nonlocal best_hwnd, best_area
            if not self._user32.IsWindowVisible(child):
                return True
            rect = _RECT()
            if not self._user32.GetClientRect(child, ctypes.byref(rect)):
                return True
            w = rect.right - rect.left
            h = rect.bottom - rect.top
            area = w * h
            if w > 0 and h > 0 and area > best_area:
                best_area = area
                best_hwnd = int(child)
            return True

        self._user32.EnumChildWindows(parent_hwnd, enum_child_t(_child_cb), 0)
        return best_hwnd

    def inject_touch(
        self,
        target: WindowTarget,
        action: str,
        nx: float,
        ny: float,
    ) -> None:
        hwnd = target.handle
        if not self._user32.IsWindow(hwnd) or self._user32.IsIconic(hwnd):
            return

        dst_hwnd = self._find_touch_hwnd(hwnd)
        rect = _RECT()
        if not self._user32.GetClientRect(dst_hwnd, ctypes.byref(rect)):
            return
        w = rect.right - rect.left
        h = rect.bottom - rect.top
        if w <= 1 or h <= 1:
            return

        nx = max(0.0, min(1.0, float(nx)))
        ny = max(0.0, min(1.0, float(ny)))
        cx = max(0, min(w - 1, int(round(nx * (w - 1)))))
        cy = max(0, min(h - 1, int(round(ny * (h - 1)))))

        if self.fallback_cursor:
            pt = _POINT(cx, cy)
            if not self._user32.ClientToScreen(dst_hwnd, ctypes.byref(pt)):
                return
            self._user32.SetCursorPos(pt.x, pt.y)
            if action == "down":
                self._user32.mouse_event(MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
            elif action == "up":
                self._user32.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
            return

        lparam = ((cy & 0xFFFF) << 16) | (cx & 0xFFFF)
        if action == "down":
            self._user32.PostMessageW(dst_hwnd, WM_MOUSEMOVE, 0, lparam)
            self._user32.PostMessageW(dst_hwnd, WM_LBUTTONDOWN, MK_LBUTTON, lparam)
        elif action == "move":
            self._user32.PostMessageW(dst_hwnd, WM_MOUSEMOVE, MK_LBUTTON, lparam)
        elif action == "up":
            self._user32.PostMessageW(dst_hwnd, WM_MOUSEMOVE, MK_LBUTTON, lparam)
            self._user32.PostMessageW(dst_hwnd, WM_LBUTTONUP, 0, lparam)
