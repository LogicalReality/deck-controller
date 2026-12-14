"""Emulated controller types."""
from .base import Battery, Encoder, Profile
from .dualsense import DualSense
from .steam import SteamController
from .switch_pro import SwitchPro
from .xbox import Xbox

PROFILES: dict[str, Profile] = {p.id: p for p in (DualSense(), DualSense(edge=True), Xbox(), SwitchPro(),
                                                  SteamController())}
DEFAULT_PROFILE = "dualsense_edge"


def profile_list() -> list[dict]:
    """The types for the frontend. usb: the type also works over a USB cable.
    qam: the type has a ⋯ button the Deck's can be passed on to."""
    return [{"id": p.id, "label": p.label, "bt_name": p.bt_name,
             "usb": bool(p.usb_descriptor), "qam": p.qam_button, "native_gyro": p.native_gyro}
            for p in PROFILES.values()]


def get_profile(profile_id: str, xbox_mouse: bool = True) -> Profile:
    if profile_id == "xbox_elite":
        return Xbox(mouse_enabled=bool(xbox_mouse))
    return PROFILES.get(profile_id) or PROFILES[DEFAULT_PROFILE]
