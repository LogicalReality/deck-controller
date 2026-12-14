#!/usr/bin/env python3
"""Root-owned entry point for standalone Steam Deck Bluetooth Controller daemon."""
import argparse
import json
import logging
import os
import re
import sys

APP_ROOT = "/var/lib/deck-controller"
ALLOWED_SETTINGS_DIR = "/home/deck/.config/deck-controller"
ALLOWED_PROFILES = {"xbox_elite", "dualsense_edge", "dualsense", "switch_pro", "steam_controller"}
MAC_RE = re.compile(r"^[0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2}){5}$")

if APP_ROOT not in sys.path:
    sys.path.insert(0, APP_ROOT)


def main() -> int:
    parser = argparse.ArgumentParser(prog="deck-controller-daemon")
    parser.add_argument("--profile", default="xbox_elite", choices=sorted(ALLOWED_PROFILES | {"steam"}))
    parser.add_argument("--restore", action="store_true")
    parser.add_argument("--forget", default="", metavar="MAC")
    parser.add_argument("--screen-off", action="store_true", default=True)
    parser.add_argument("--no-screen-off", dest="screen_off", action="store_false")
    parser.add_argument("--xbox-mouse", action="store_true", default=True)
    parser.add_argument("--no-xbox-mouse", dest="xbox_mouse", action="store_false")
    parser.add_argument("--debug", action="store_true")
    args = parser.parse_args()
    if args.profile == "steam":
        args.profile = "steam_controller"

    level = logging.DEBUG if (args.debug or os.path.exists("/run/sdcd-debug")) else logging.INFO
    logging.basicConfig(stream=sys.stderr, level=level, format="%(asctime)s %(name)s: %(message)s")

    import power

    if args.restore:
        from sdcd import bluez, deck, usb
        deck.rebind_all()
        usb.remove_gadget()
        bluez.restore_stock()
        power.restore_power_save()
        return 0

    if args.forget:
        mac = args.forget.strip().upper()
        if not MAC_RE.match(mac):
            return 2
        from sdcd import bluez
        bluez.forget_device_globally(mac)
        for cfg_dir in (ALLOWED_SETTINGS_DIR, "/home/deck/.config/deck-xbox-controller"):
            hp = os.path.join(cfg_dir, "hosts.json")
            if os.path.isfile(hp):
                try:
                    with open(hp) as f:
                        items = json.load(f)
                    if isinstance(items, list):
                        new_items = [h for h in items if str(h.get("address", "")).upper() != mac]
                        if len(new_items) != len(items):
                            tmp = hp + ".tmp"
                            with open(tmp, "w") as f:
                                json.dump(new_items, f, indent=2)
                            os.replace(tmp, hp)
                except (OSError, ValueError):
                    pass
        return 0

    os.makedirs(ALLOWED_SETTINGS_DIR, exist_ok=True)
    options = {
        "profile": args.profile,
        "connection": "bluetooth",
        "screen_off": args.screen_off,
        "xbox_mouse": args.xbox_mouse,
        "pad_haptics": True,
        "qam_to_host": False,
        "keep_awake": True,
        "switch_deck_layout": False,
    }
    from sdcd.daemon import Daemon
    # Highest normal-scheduler priority so BT/USB input packets never wait behind background tasks
    try:
        os.nice(-15)
    except OSError:
        pass
    power.enable_power_save()
    daemon = Daemon(ALLOWED_SETTINGS_DIR, options)
    try:
        daemon.run()
    finally:
        power.restore_power_save()
        daemon.release_sleep_inhibit()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
