"""BlueZ setup: run bluetoothd as a gamepad, register the HID profile and a pairing agent.

bluetoothd is restarted with a runtime-only drop-in (under /run), so a reboot or
restore_stock() returns the Deck to its normal Bluetooth configuration.
"""
import json
import os
import re
import shutil
import subprocess
import time

import dbus
import dbus.service

from .profiles import Profile

HID_UUID = "00001124-0000-1000-8000-00805f9b34fb"
GAMEPAD_CLASS = "0x002508"

RUN_DIR = "/run/sd-controller"
DROPIN_DIR = "/run/systemd/system/bluetooth.service.d"
DROPIN = f"{DROPIN_DIR}/sd-controller.conf"
# SteamOS/Arch ship it under /usr/lib, Fedora-based distros (Bazzite) under /usr/libexec.
BLUETOOTHD_PATHS = ("/usr/lib/bluetooth/bluetoothd", "/usr/libexec/bluetooth/bluetoothd")

# Stock adapter settings we change, saved so restore_stock() can put them back.
SAVED_ADAPTER = "/run/sd-controller-adapter.json"
SAVED_PROPS = ("Pairable", "PairableTimeout", "Discoverable", "DiscoverableTimeout")

PROFILE_PATH = "/sdc/profile"
AGENT_PATH = "/sdc/agent"


MAC_RE = re.compile(r"^[0-9A-F]{2}(:[0-9A-F]{2}){5}$")


def forget_device_globally(address: str, bus=None) -> bool:
    """Remove a Bluetooth device globally from BlueZ D-Bus and /var/lib/bluetooth storage + cache."""
    addr = (address or "").strip().upper()
    if not MAC_RE.match(addr):
        return False
    dev_suffix = "/dev_" + addr.replace(":", "_")
    if bus is None:
        bus = dbus.SystemBus()
    try:
        mgr = dbus.Interface(bus.get_object("org.bluez", "/"), "org.freedesktop.DBus.ObjectManager")
        objs = mgr.GetManagedObjects()
        adapters = [str(p) for p, ifaces in objs.items() if "org.bluez.Adapter1" in ifaces]
        for adapter_path in adapters:
            dev_path = adapter_path + dev_suffix
            if dev_path in objs:
                try:
                    dbus.Interface(bus.get_object("org.bluez", dev_path), "org.bluez.Device1").Disconnect()
                except dbus.DBusException:
                    pass
                try:
                    dbus.Interface(bus.get_object("org.bluez", dev_path), "org.freedesktop.DBus.Properties").Set(
                        "org.bluez.Device1", "Trusted", dbus.Boolean(False)
                    )
                except dbus.DBusException:
                    pass
                try:
                    dbus.Interface(bus.get_object("org.bluez", adapter_path), "org.bluez.Adapter1").RemoveDevice(dev_path)
                except dbus.DBusException:
                    pass
    except dbus.DBusException:
        pass

    # Also erase any lingering BlueZ disk record & cache entry so "Show all devices" never resurrects it
    bt_root = "/var/lib/bluetooth"
    try:
        if os.path.isdir(bt_root):
            for adapter_dir in os.listdir(bt_root):
                if not MAC_RE.match(adapter_dir.upper()):
                    continue
                base = os.path.join(bt_root, adapter_dir)
                dev_dir = os.path.join(base, addr)
                if os.path.isdir(dev_dir):
                    shutil.rmtree(dev_dir, ignore_errors=True)
                cache_file = os.path.join(base, "cache", addr)
                if os.path.isfile(cache_file):
                    try:
                        os.unlink(cache_file)
                    except OSError:
                        pass
    except OSError:
        pass
    return True


def gamepad_mode_active() -> bool:
    return os.path.exists(DROPIN)


def _adapter_props() -> dbus.Interface:
    return dbus.Interface(dbus.SystemBus().get_object("org.bluez", "/org/bluez/hci0"),
                          "org.freedesktop.DBus.Properties")


def set_adapter_prop(props: dbus.Interface, name: str, value, attempts: int = 25):
    """Set an Adapter1 property, retrying while bluetoothd is still settling (Busy)."""
    for i in range(attempts):
        try:
            props.Set("org.bluez.Adapter1", name, value)
            return
        except dbus.DBusException as e:
            if i == attempts - 1 or e.get_dbus_name() not in (
                    "org.bluez.Error.Busy", "org.bluez.Error.InProgress"):
                raise
            time.sleep(0.2)


def _bluetoothd() -> str:
    for path in BLUETOOTHD_PATHS:
        if os.path.exists(path):
            return path
    raise RuntimeError("bluetoothd not found in " + ", ".join(BLUETOOTHD_PATHS))


def enter_gamepad_mode(profile: Profile):
    """Restart bluetoothd as a gamepad: the profile's identity, no input/hostname/audio plugins."""
    bluetoothd = _bluetoothd()
    if not gamepad_mode_active() and not os.path.exists(SAVED_ADAPTER):
        props = _adapter_props()
        saved = {name: props.Get("org.bluez.Adapter1", name) for name in SAVED_PROPS}
        with open(SAVED_ADAPTER, "w") as f:
            json.dump({k: (bool(v) if isinstance(v, dbus.Boolean) else int(v)) for k, v in saved.items()}, f)
    os.makedirs(RUN_DIR, exist_ok=True)
    os.makedirs(DROPIN_DIR, exist_ok=True)
    with open("/etc/bluetooth/main.conf") as f:
        conf = f.read()
    # Strip any existing JustWorksRepairing setting so our 'confirm' policy always wins
    conf = "\n".join(
        ln for ln in conf.splitlines()
        if not ln.lstrip().startswith("JustWorksRepairing")
    ) + "\n"
    identity = (f"[General]\nClass = {GAMEPAD_CLASS}\n"
                f"DeviceID = usb:{profile.vendor_id:04X}:{profile.product_id:04X}:{profile.version:04X}\n"
                f"Name = {profile.bt_name}\n"
                f"JustWorksRepairing = confirm\n")
    conf = conf.replace("[General]\n", identity, 1) if "[General]\n" in conf else identity + conf
    with open(f"{RUN_DIR}/main.conf", "w") as f:
        f.write(conf)
    # input: frees L2CAP PSMs 0x11/0x13 so we can serve HID ourselves.
    # hostname: stops it overriding our Class/Name from the chassis type.
    # a2dp, avrcp: without them hosts can't pick the Deck as a speaker. macOS would
    # otherwise switch its output to it, and tearing that audio down when we
    # restore bluetoothd can crash WirePlumber.
    with open(DROPIN, "w") as f:
        f.write("[Service]\nExecStart=\n"
                f"ExecStart={bluetoothd} -P input,hostname,a2dp,avrcp -f {RUN_DIR}/main.conf\n")
    _restart_bluetoothd()


def disconnect_all(settle: float = 2.0):
    """Disconnect every connected device while bluetoothd is still up.

    Restarting bluetoothd under active Bluetooth audio streams can crash
    WirePlumber; an orderly disconnect lets PipeWire tear the streams down first.
    """
    bus = dbus.SystemBus()
    manager = dbus.Interface(bus.get_object("org.bluez", "/"), "org.freedesktop.DBus.ObjectManager")
    disconnected = False
    for path, interfaces in manager.GetManagedObjects().items():
        device = interfaces.get("org.bluez.Device1")
        if device and device.get("Connected"):
            try:
                dbus.Interface(bus.get_object("org.bluez", path), "org.bluez.Device1").Disconnect()
                disconnected = True
            except dbus.DBusException:
                pass
    if disconnected:
        time.sleep(settle)


def restore_stock(settle: float = 2.0):
    """Undo enter_gamepad_mode(). Safe to call when not active."""
    if gamepad_mode_active():
        try:
            disconnect_all(settle=settle)
        except dbus.DBusException:
            pass
        os.remove(DROPIN)
        shutil.rmtree(RUN_DIR, ignore_errors=True)
        _restart_bluetoothd()
    if os.path.exists(SAVED_ADAPTER):
        with open(SAVED_ADAPTER) as f:
            saved = json.load(f)
        props = _adapter_props()
        for name in SAVED_PROPS:
            if name in saved:
                value = saved[name] if isinstance(saved[name], bool) else dbus.UInt32(saved[name])
                set_adapter_prop(props, name, value)
        os.remove(SAVED_ADAPTER)


def _restart_bluetoothd():
    subprocess.run(["systemctl", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "restart", "bluetooth"], check=True)
    # Wait for the adapter to come back on D-Bus.
    bus = dbus.SystemBus()
    for _ in range(50):
        try:
            props = dbus.Interface(bus.get_object("org.bluez", "/org/bluez/hci0"),
                                   "org.freedesktop.DBus.Properties")
            if props.Get("org.bluez.Adapter1", "Powered"):
                return
            props.Set("org.bluez.Adapter1", "Powered", True)
        except dbus.DBusException:
            pass
        time.sleep(0.2)
    raise RuntimeError("Bluetooth adapter did not come back after restarting bluetoothd")


class _Profile(dbus.service.Object):
    @dbus.service.method("org.bluez.Profile1", in_signature="", out_signature="")
    def Release(self):
        pass

    @dbus.service.method("org.bluez.Profile1", in_signature="oha{sv}", out_signature="")
    def NewConnection(self, device, fd, props):
        pass

    @dbus.service.method("org.bluez.Profile1", in_signature="o", out_signature="")
    def RequestDisconnection(self, device):
        pass


class _Agent(dbus.service.Object):
    """Accepts pairing (Just Works) only while the pairing window is open."""

    def __init__(self, bus, path, adapter):
        super().__init__(bus, path)
        self.adapter = adapter

    def _check(self):
        if not self.adapter.pairing_open():
            raise dbus.DBusException("Pairing window closed", name="org.bluez.Error.Rejected")

    @dbus.service.method("org.bluez.Agent1", in_signature="", out_signature="")
    def Release(self):
        pass

    @dbus.service.method("org.bluez.Agent1", in_signature="os", out_signature="")
    def AuthorizeService(self, device, uuid):
        self.adapter.trust_path(device)

    @dbus.service.method("org.bluez.Agent1", in_signature="o", out_signature="s")
    def RequestPinCode(self, device):
        self._check()
        self.adapter.trust_path(device)
        return "0000"

    @dbus.service.method("org.bluez.Agent1", in_signature="o", out_signature="u")
    def RequestPasskey(self, device):
        self._check()
        self.adapter.trust_path(device)
        return dbus.UInt32(0)

    @dbus.service.method("org.bluez.Agent1", in_signature="ouq", out_signature="")
    def DisplayPasskey(self, device, passkey, entered):
        pass

    @dbus.service.method("org.bluez.Agent1", in_signature="os", out_signature="")
    def DisplayPinCode(self, device, pincode):
        pass

    @dbus.service.method("org.bluez.Agent1", in_signature="ou", out_signature="")
    def RequestConfirmation(self, device, passkey):
        self._check()
        self.adapter.trust_path(device)

    @dbus.service.method("org.bluez.Agent1", in_signature="o", out_signature="")
    def RequestAuthorization(self, device):
        self._check()
        self.adapter.trust_path(device)

    @dbus.service.method("org.bluez.Agent1", in_signature="", out_signature="")
    def Cancel(self):
        pass


class Adapter:
    """The Deck's Bluetooth adapter while acting as a gamepad. Needs a GLib main loop."""

    def __init__(self, bus, profile: Profile, on_paired=None):
        self.bus = bus
        self.on_paired = on_paired
        self.pairing_until = 0.0
        obj = bus.get_object("org.bluez", "/org/bluez/hci0")
        self.props = dbus.Interface(obj, "org.freedesktop.DBus.Properties")
        self.address = str(self.props.Get("org.bluez.Adapter1", "Address"))

        _Profile(bus, PROFILE_PATH)
        _Agent(bus, AGENT_PATH, self)
        bluez = bus.get_object("org.bluez", "/org/bluez")
        dbus.Interface(bluez, "org.bluez.ProfileManager1").RegisterProfile(
            PROFILE_PATH, HID_UUID, {
                "ServiceRecord": profile.sdp_record(),
                "Role": "server",
                "RequireAuthentication": False,
                "RequireAuthorization": False,
                "AutoConnect": False,
            })
        agents = dbus.Interface(bluez, "org.bluez.AgentManager1")
        agents.RegisterAgent(AGENT_PATH, "NoInputNoOutput")
        agents.RequestDefaultAgent(AGENT_PATH)
        bus.add_signal_receiver(
            self._on_props_changed,
            dbus_interface="org.freedesktop.DBus.Properties",
            signal_name="PropertiesChanged",
            path_keyword="path",
        )
        # Stored alias would override the Name from main.conf.
        self._set("Alias", "")
        self.close_pairing()

    def _on_props_changed(self, interface, changed, invalidated, path=None):
        if interface != "org.bluez.Device1" or not path:
            return
        if not self.pairing_open():
            return
        if changed.get("Paired"):
            self.trust_path(path)
            dev_prefix = "/org/bluez/hci0/dev_"
            if str(path).startswith(dev_prefix) and self.on_paired:
                addr = str(path)[len(dev_prefix):].replace("_", ":").upper()
                try:
                    self.on_paired(addr)
                except Exception:
                    pass

    def trust_path(self, path: str):
        try:
            props = dbus.Interface(self.bus.get_object("org.bluez", path), "org.freedesktop.DBus.Properties")
            props.Set("org.bluez.Device1", "Trusted", dbus.Boolean(True))
        except dbus.DBusException:
            pass

    @property
    def mac_bytes(self) -> bytes:
        return bytes(int(b, 16) for b in self.address.split(":"))

    def open_pairing(self, seconds: int):
        self.pairing_until = time.monotonic() + seconds
        self._set("Powered", True)
        self._set("PairableTimeout", dbus.UInt32(0))
        self._set("Pairable", True)
        self._set("DiscoverableTimeout", dbus.UInt32(seconds))
        # Pulse Discoverable off->on if already on so BlueZ refreshes the timeout & EIR broadcast
        try:
            if bool(self.props.Get("org.bluez.Adapter1", "Discoverable")):
                self._set("Discoverable", False)
                time.sleep(0.08)
        except dbus.DBusException:
            pass
        self._set("Discoverable", True)

    def close_pairing(self):
        self.pairing_until = 0.0
        self._set("Discoverable", False)
        self._set("Pairable", False)

    def pairing_open(self) -> bool:
        return time.monotonic() < self.pairing_until

    def is_paired(self, address: str) -> bool:
        """True if BlueZ currently holds a pairing (link key) for `address`."""
        path = "/org/bluez/hci0/dev_" + address.upper().replace(":", "_")
        try:
            props = dbus.Interface(self.bus.get_object("org.bluez", path), "org.freedesktop.DBus.Properties")
            return bool(props.Get("org.bluez.Device1", "Paired"))
        except dbus.DBusException:
            return False

    def remove_device(self, address: str):
        """Drop the pairing (link key) and cached BlueZ record for `address` globally."""
        forget_device_globally(address, bus=self.bus)

    def trust_device(self, address: str):
        path = "/org/bluez/hci0/dev_" + address.upper().replace(":", "_")
        try:
            props = dbus.Interface(self.bus.get_object("org.bluez", path), "org.freedesktop.DBus.Properties")
            props.Set("org.bluez.Device1", "Trusted", dbus.Boolean(True))
        except dbus.DBusException:
            pass

    def device_name(self, address: str) -> str:
        path = "/org/bluez/hci0/dev_" + address.upper().replace(":", "_")
        try:
            props = dbus.Interface(self.bus.get_object("org.bluez", path), "org.freedesktop.DBus.Properties")
            try:
                props.Set("org.bluez.Device1", "Trusted", dbus.Boolean(True))
            except dbus.DBusException:
                pass
            return str(props.Get("org.bluez.Device1", "Alias"))
        except dbus.DBusException:
            return address

    def _set(self, name, value):
        set_adapter_prop(self.props, name, value)
