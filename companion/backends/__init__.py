"""Backend factory for the Cemu GamePad PC companion."""
from __future__ import annotations

import sys

from .base import GamePadBackend, WindowTarget

__all__ = ["GamePadBackend", "WindowTarget", "create_backend"]


def create_backend(fallback_cursor: bool = False) -> GamePadBackend:
    """Instantiate the appropriate platform capture/touch backend."""
    if sys.platform == "win32":
        from .windows_wgc import WindowsWgcBackend

        return WindowsWgcBackend(fallback_cursor=fallback_cursor)

    if sys.platform.startswith("linux"):
        raise NotImplementedError(
            "Linux X11/Wayland capture backend is not implemented yet. "
            "Implement GamePadBackend in companion/backends/linux_*.py and wire it in create_backend()."
        )

    raise NotImplementedError(f"Unsupported platform: {sys.platform}")
