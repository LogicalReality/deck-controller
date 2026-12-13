"""Abstract backend interface for capturing Cemu's GamePad window and injecting touch."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
import threading
from typing import Callable


@dataclass(frozen=True)
class WindowTarget:
    """Platform-neutral descriptor for the captured Cemu GamePad window."""

    handle: int
    title: str


class GamePadBackend(ABC):
    """Platform backend contract (Windows WGC today; X11/Wayland/Rust-ready)."""

    @abstractmethod
    def find_window(self, title_hint: str | None = None) -> WindowTarget | None:
        """Locate the active Cemu GamePad window, or return None if not open."""

    @abstractmethod
    def run_capture(
        self,
        target: WindowTarget,
        on_frame: Callable[[object], None],
        stop_event: threading.Event,
        fps: int = 60,
        quality: int = 85,
        width: int = 1280,
        height: int = 720,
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
        """Capture frames from `target`, encode as MJPEG or H.264 (raw Annex-B + fMP4), and invoke callbacks."""

    @abstractmethod
    def inject_touch(
        self,
        target: WindowTarget,
        action: str,
        nx: float,
        ny: float,
    ) -> None:
        """Inject a touch event ('down', 'move', 'up') at normalized [0..1] coords into `target`."""
