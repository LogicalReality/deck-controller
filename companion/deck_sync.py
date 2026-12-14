"""Steam Deck <-> PC Companion Bluetooth sync and Windows health diagnostics.

Provides:
  1. Reading Deck live state (/state) including bt_mac, active preset, and paired hosts.
  2. Matching the current PC against paired hosts (by local Bluetooth MAC or hostname).
  3. Auto-connecting the Steam Deck with this PC's paired controller preset.
  4. Windows Bluetooth HID health inspection (detects missing 00001124 HID node,
     Code 10 / Error state, or cached BTHPORT VID:PID mismatch) and 1-key launch
     of companion/reset-bt-profile.bat.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import glob
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.request

DECK_HTTP_PORT = 17892
MAC_RE = re.compile(r"^[0-9A-F]{2}(:[0-9A-F]{2}){5}$")

PROFILE_EXPECTED_VID_PID: dict[str, tuple[int, int]] = {
    "xbox_elite": (0x045E, 0x0B05),
    "dualsense_edge": (0x054C, 0x0DF2),
    "dualsense": (0x054C, 0x0CE6),
    "steam_controller": (0x28DE, 0x1302),
    "switch_pro": (0x057E, 0x2009),
}

NATIVE_GYRO_PROFILES = {"dualsense_edge", "dualsense", "steam_controller", "switch_pro"}

PRESET_LABELS: dict[str, str] = {
    "xbox_elite_mouse": "Xbox Elite 2 + Mouse",
    "xbox_elite_pure": "Xbox Elite 2 (Solo mando)",
    "dualsense_edge": "DualSense Edge",
    "dualsense": "DualSense",
    "steam_controller": "Steam Controller",
    "switch_pro": "Switch Pro",
}


@dataclass
class BtHealthReport:
    status: str  # ok | missing_hid | hid_error | vid_pid_mismatch | not_paired | unknown
    summary: str
    detail: str = ""
    needs_reset: bool = False
    local_bt_macs: list[str] = field(default_factory=list)


@dataclass
class DeckSyncResult:
    state: dict | None = None
    pc_host: dict | None = None
    profile: str = "xbox_elite"
    preset: str = "xbox_elite_mouse"
    preset_name: str = "Xbox Elite 2 + Mouse"
    native_gyro: bool = False
    use_dsu: bool = True
    bt_health: BtHealthReport | None = None
    abort_requested: bool = False


def normalize_mac(raw: str | None) -> str:
    s = re.sub(r"[^0-9A-Fa-f]", "", str(raw or "")).upper()
    if len(s) != 12:
        return ""
    return ":".join(s[i:i + 2] for i in range(0, 12, 2))


def preset_id_for(profile: str | None, xbox_mouse: bool = True, preset: str | None = None) -> str:
    if preset and preset in PRESET_LABELS:
        return preset
    pid = str(profile or "xbox_elite").strip()
    if pid == "xbox_elite":
        return "xbox_elite_mouse" if xbox_mouse else "xbox_elite_pure"
    return pid if pid in PRESET_LABELS else "xbox_elite_mouse"


def preset_label(profile: str | None, xbox_mouse: bool = True, preset: str | None = None) -> str:
    pid = preset_id_for(profile, xbox_mouse, preset)
    return PRESET_LABELS.get(pid, pid)


def fetch_deck_state(deck_ip: str, port: int | None = None, timeout: float = 2.0) -> dict | None:
    p = DECK_HTTP_PORT if port is None else int(port)
    url = f"http://{deck_ip}:{p}/state"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            if resp.status != 200:
                return None
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            return data if isinstance(data, dict) else None
    except Exception:
        return None


def post_deck_connect(deck_ip: str, address: str, port: int | None = None, timeout: float = 2.0) -> bool:
    p = DECK_HTTP_PORT if port is None else int(port)
    url = f"http://{deck_ip}:{p}/connect"
    payload = json.dumps({"address": address}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= resp.status < 300
    except Exception:
        return False


def _read_linux_local_bt_macs() -> list[str]:
    macs: list[str] = []
    if not sys.platform.startswith("linux"):
        return macs
    for path in sorted(glob.glob("/sys/class/bluetooth/hci*/address")):
        try:
            with open(path, encoding="utf-8") as f:
                m = normalize_mac(f.read().strip())
            if m and m not in macs:
                macs.append(m)
        except OSError:
            continue
    return macs


def read_windows_bt_registry(deck_bt_mac: str) -> dict:
    """Read Windows BTHPORT cached metadata for the Steam Deck MAC (<1 ms, no admin required)."""
    out: dict = {"exists": False, "vid": None, "pid": None, "local_bt_macs": []}
    if sys.platform != "win32":
        return out
    mac12 = re.sub(r"[^0-9A-Fa-f]", "", str(deck_bt_mac or "")).lower()
    if len(mac12) != 12:
        return out
    try:
        import winreg  # type: ignore[import-not-found]
    except ImportError:
        return out

    key_path = rf"SYSTEM\CurrentControlSet\Services\BTHPORT\Parameters\Devices\{mac12}"
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key_path) as key:
            out["exists"] = True
            for val_name, dst in (("VID", "vid"), ("PID", "pid")):
                try:
                    v, _ = winreg.QueryValueEx(key, val_name)
                    if isinstance(v, int):
                        out[dst] = v
                except OSError:
                    pass
            idx = 0
            while True:
                try:
                    sub = winreg.EnumKey(key, idx)
                    idx += 1
                except OSError:
                    break
                if sub.lower().startswith("servicesfor") and len(sub) >= 23:
                    mac = normalize_mac(sub[11:23])
                    if mac and mac not in out["local_bt_macs"]:
                        out["local_bt_macs"].append(mac)
    except OSError:
        pass
    return out


def query_windows_pnp_devices(deck_bt_mac: str, timeout: float = 5.0) -> list[dict] | None:
    """Query Windows PnP Bluetooth nodes for the Steam Deck MAC via PowerShell."""
    if sys.platform != "win32":
        return None
    mac12 = re.sub(r"[^0-9A-Fa-f]", "", str(deck_bt_mac or "")).upper()
    if len(mac12) != 12:
        return None
    ps_cmd = (
        f"Get-PnpDevice -ErrorAction SilentlyContinue | "
        f"Where-Object {{ $_.InstanceId -match '{mac12}' }} | "
        f"Select-Object Status, Class, FriendlyName, InstanceId | "
        f"ConvertTo-Json -Compress"
    )
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if res.returncode != 0:
            return None
        raw = (res.stdout or "").strip()
        if not raw:
            return []
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return [parsed]
        if isinstance(parsed, list):
            return [x for x in parsed if isinstance(x, dict)]
        return []
    except Exception:
        return None


def inspect_windows_bt_health(
    deck_bt_mac: str,
    expected_profile: str | None = None,
    reg_info: dict | None = None,
    pnp_devices: list[dict] | None = None,
) -> BtHealthReport:
    """Diagnose Windows Bluetooth HID health for the Steam Deck (pure/testable)."""
    mac_norm = normalize_mac(deck_bt_mac)
    mac12 = mac_norm.replace(":", "")
    if not mac12:
        return BtHealthReport("unknown", "No se pudo leer la MAC Bluetooth del Steam Deck.")

    reg = reg_info if reg_info is not None else read_windows_bt_registry(mac_norm)
    local_macs = list(reg.get("local_bt_macs") or [])
    devs = pnp_devices if pnp_devices is not None else query_windows_pnp_devices(mac_norm)

    dev_paired = False
    hid_nodes: list[dict] = []
    if devs is not None:
        for d in devs:
            iid = str(d.get("InstanceId") or "").upper()
            cls = str(d.get("Class") or "").upper()
            if f"DEV_{mac12}" in iid or cls == "BLUETOOTH":
                dev_paired = True
            if "00001124" in iid or cls == "HIDCLASS":
                hid_nodes.append(d)

    if not reg.get("exists") and not dev_paired and not hid_nodes:
        return BtHealthReport(
            status="not_paired",
            summary="No emparejado en Windows todavia",
            detail="Empareja el Steam Deck desde Ajustes -> Bluetooth en Windows.",
            needs_reset=False,
            local_bt_macs=local_macs,
        )

    # Check Windows BTHPORT cached VID/PID vs expected Deck profile
    vid = reg.get("vid")
    pid = reg.get("pid")
    if expected_profile and expected_profile in PROFILE_EXPECTED_VID_PID and vid is not None and pid is not None:
        exp_vid, exp_pid = PROFILE_EXPECTED_VID_PID[expected_profile]
        if (vid, pid) != (exp_vid, exp_pid):
            return BtHealthReport(
                status="vid_pid_mismatch",
                summary=f"Cache Bluetooth desfasada en Windows (VID:PID {vid:04X}:{pid:04X} != {exp_vid:04X}:{exp_pid:04X})",
                detail=(
                    f"Windows recuerda otro perfil de mando ({vid:04X}:{pid:04X}) mientras el Steam Deck "
                    f"esta emparejado como '{expected_profile}' ({exp_vid:04X}:{exp_pid:04X})."
                ),
                needs_reset=True,
                local_bt_macs=local_macs,
            )

    if devs is None:
        return BtHealthReport(
            status="unknown",
            summary="No se pudo consultar PnP de Windows",
            needs_reset=False,
            local_bt_macs=local_macs,
        )

    if not hid_nodes:
        return BtHealthReport(
            status="missing_hid",
            summary="Falta el nodo HID Bluetooth (00001124) en Windows",
            detail=(
                "Windows tiene el Steam Deck emparejado pero no cargo el servicio HID de mando "
                "(los botones/mouse no responderan en Windows ni Cemu hasta limpiar la cache Bluetooth)."
            ),
            needs_reset=True,
            local_bt_macs=local_macs,
        )

    err_nodes = [n for n in hid_nodes if str(n.get("Status") or "").strip().upper() == "ERROR"]
    if err_nodes:
        fname = str(err_nodes[0].get("FriendlyName") or "HID Bluetooth")
        return BtHealthReport(
            status="hid_error",
            summary=f"Error en driver HID de Windows (Code 10): {fname}",
            detail=(
                "El nodo HID Bluetooth tiene error en el Administrador de dispositivos de Windows. "
                "Limpia con reset-bt-profile.bat y haz un Reinicio real de Windows."
            ),
            needs_reset=True,
            local_bt_macs=local_macs,
        )

    ok_nodes = [n for n in hid_nodes if str(n.get("Status") or "").strip().upper() == "OK"]
    if ok_nodes:
        return BtHealthReport(
            status="ok",
            summary="OK (driver HID Bluetooth activo)",
            needs_reset=False,
            local_bt_macs=local_macs,
        )

    # Status == "Unknown" simply means the controller is paired cleanly in Windows and currently offline/connecting
    return BtHealthReport(
        status="ok",
        summary="OK (emparejado en Windows, esperando conexion)",
        needs_reset=False,
        local_bt_macs=local_macs,
    )


def find_local_pc_host(
    all_hosts: list[dict],
    local_bt_macs: list[str] | None = None,
    hostname: str | None = None,
) -> dict | None:
    """Identify this PC inside the Steam Deck's all_hosts list."""
    if not all_hosts:
        return None
    mac_set = {normalize_mac(m) for m in (local_bt_macs or []) if normalize_mac(m)}
    if not mac_set:
        mac_set = set(_read_linux_local_bt_macs())
    if mac_set:
        for h in all_hosts:
            if normalize_mac(h.get("address")) in mac_set:
                return h

    host_raw = (hostname if hostname is not None else socket.gethostname()).strip().upper()
    host_short = host_raw.split(".", 1)[0]
    if host_short:
        for h in all_hosts:
            name = str(h.get("name") or "").strip().upper()
            if name == host_raw or name == host_short:
                return h
    return None


def _prompt_yes_no(prompt: str, default_yes: bool = False) -> bool:
    try:
        ans = input(prompt).strip().lower()
    except (EOFError, KeyboardInterrupt):
        return False
    if not ans:
        return default_yes
    return ans in ("s", "si", "sí", "y", "yes")


def launch_windows_bt_reset(companion_dir: str) -> bool:
    """Launch companion/reset-bt-profile.bat on Windows in its own console window."""
    bat_path = os.path.join(companion_dir, "reset-bt-profile.bat")
    if not os.path.isfile(bat_path):
        return False
    try:
        subprocess.Popen(["cmd", "/c", "start", "", bat_path], cwd=companion_dir)
        return True
    except OSError:
        return False


def sync_deck_and_check_bt(
    deck_ip: str,
    companion_dir: str,
    auto_connect: bool = True,
    check_bt: bool = True,
    interactive: bool = True,
) -> DeckSyncResult:
    """Sync controller connection with Steam Deck and run Windows Bluetooth health check."""
    st = fetch_deck_state(deck_ip)
    if not st:
        return DeckSyncResult()

    deck_bt_mac = normalize_mac(st.get("bt_mac"))
    reg_info = read_windows_bt_registry(deck_bt_mac) if (sys.platform == "win32" and deck_bt_mac) else None
    local_macs = list(reg_info.get("local_bt_macs") or []) if reg_info else []

    all_hosts = st.get("all_hosts") if isinstance(st.get("all_hosts"), list) else []
    pc_host = find_local_pc_host(all_hosts, local_bt_macs=local_macs)

    if pc_host is not None:
        eff_profile = str(pc_host.get("profile") or st.get("profile") or "xbox_elite")
        eff_xm = bool(pc_host.get("xbox_mouse", True))
        eff_preset = preset_id_for(eff_profile, eff_xm, pc_host.get("preset"))
    else:
        eff_profile = str(st.get("profile") or "xbox_elite")
        eff_xm = bool(st.get("xbox_mouse", True))
        eff_preset = preset_id_for(eff_profile, eff_xm, st.get("preset"))

    eff_name = preset_label(eff_profile, eff_xm, eff_preset)
    eff_native_gyro = eff_profile in NATIVE_GYRO_PROFILES
    eff_use_dsu = eff_preset == "xbox_elite_mouse"

    # 1. Auto-connect Deck to this PC if paired
    if auto_connect and pc_host is not None:
        pc_addr = normalize_mac(pc_host.get("address"))
        pc_name = str(pc_host.get("name") or pc_addr)
        enabled = bool(st.get("enabled"))
        cur_state = str(st.get("state") or "off")
        cur_target = normalize_mac(st.get("target"))
        cur_host_name = str(st.get("host") or "")

        already_here = enabled and (
            (pc_addr and cur_target == pc_addr)
            or (cur_state == "connected" and cur_host_name.upper() == pc_name.upper())
        )
        should_connect = False
        if already_here:
            if cur_state == "connected":
                print(f"[OK] Steam Deck ya esta conectado a '{pc_name}' como {eff_name}.")
            else:
                print(f"[*] Steam Deck conectando a '{pc_name}' ({eff_name})...")
        elif not enabled or cur_state in ("off", "idle", "choose_host"):
            should_connect = True
        elif cur_state == "connected" and cur_host_name:
            print(f"[*] Steam Deck esta conectado actualmente a '{cur_host_name}'.")
            if interactive and _prompt_yes_no(
                f"    Cambiar el mando del Steam Deck a este PC ({pc_name} · {eff_name})? [S/n]: ",
                default_yes=True,
            ):
                should_connect = True

        if should_connect and pc_addr:
            print(f"[*] Auto-conectando Steam Deck a '{pc_name}' ({eff_name})...")
            if post_deck_connect(deck_ip, pc_addr):
                deadline = time.monotonic() + 6.0
                while time.monotonic() < deadline:
                    time.sleep(0.5)
                    st2 = fetch_deck_state(deck_ip, timeout=1.5)
                    if st2:
                        st = st2
                        if st2.get("enabled") and st2.get("state") == "connected":
                            print(f"[OK] Steam Deck conectado como {eff_name}.")
                            break
    elif pc_host is None and all_hosts:
        print(
            "[*] Este PC no figura aun en los dispositivos vinculados del Steam Deck "
            "(en la Deck: Ajustes -> Bluetooth -> Dispositivos y emparejamiento -> Emparejar nuevo dispositivo)."
        )

    # 2. Windows Bluetooth HID health check (Code 10 / missing 00001124 / VID:PID mismatch)
    bt_health: BtHealthReport | None = None
    abort_requested = False
    if check_bt and sys.platform == "win32" and deck_bt_mac:
        expected_prof = eff_profile if pc_host is not None else None
        bt_health = inspect_windows_bt_health(
            deck_bt_mac,
            expected_profile=expected_prof,
            reg_info=reg_info,
        )
        if bt_health.needs_reset:
            print("")
            print("!" * 68)
            print(f"  [!] ALERTA BLUETOOTH WINDOWS: {bt_health.summary}")
            if bt_health.detail:
                print(f"      {bt_health.detail}")
            print("  Solucion: ejecutar companion\\reset-bt-profile.bat, reiniciar Windows")
            print("            si se indica y volver a emparejar el Steam Deck.")
            print("!" * 68)
            bat_path = os.path.join(companion_dir, "reset-bt-profile.bat")
            if interactive and os.path.isfile(bat_path):
                if _prompt_yes_no("  Ejecutar companion\\reset-bt-profile.bat ahora? [s/N]: ", default_yes=False):
                    if launch_windows_bt_reset(companion_dir):
                        print("[OK] Se abrio reset-bt-profile.bat. Sigue las instrucciones y vuelve a abrir el Companion.")
                        abort_requested = True
                    else:
                        print("[!] No se pudo abrir reset-bt-profile.bat automaticamente.")
            print("")

    return DeckSyncResult(
        state=st,
        pc_host=pc_host,
        profile=eff_profile,
        preset=eff_preset,
        preset_name=eff_name,
        native_gyro=eff_native_gyro,
        use_dsu=eff_use_dsu,
        bt_health=bt_health,
        abort_requested=abort_requested,
    )
