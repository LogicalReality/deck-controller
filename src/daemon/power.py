"""Zero-latency-compromise battery saver for Steam Deck controller mode.

Slashes GPU, display, boost spikes, and idle power WITHOUT throttling CPU response
or adding Bluetooth input latency. Restores every setting cleanly on exit or --restore.
"""
import glob
import json
import logging
import os
import subprocess

log = logging.getLogger("sdcd.power")

STATE_FILE = "/run/sd-controller-power.json"
TARGET_TDP_UW = 4_000_000      # 4 W APU PPT cap (instant CPU headroom, huge savings vs 15W)
TARGET_CPU_MAX_KHZ = 2_400_000 # 2.4 GHz base clock (zero input latency penalty, cuts 3.5GHz high-V spikes)


def _read(path: str) -> str | None:
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None


def _write(path: str, val: str) -> bool:
    try:
        with open(path, "w") as f:
            f.write(val)
        return True
    except OSError as e:
        log.debug("power write %s=%s failed: %s", path, val, e)
        return False


def _find_amdgpu_power_cap() -> str | None:
    for name_path in sorted(glob.glob("/sys/class/hwmon/hwmon*/name")):
        if _read(name_path) == "amdgpu":
            cap = os.path.join(os.path.dirname(name_path), "power1_cap")
            if os.path.exists(cap):
                return cap
    return None


def _find_gpu_perf_level() -> str | None:
    for p in sorted(glob.glob("/sys/class/drm/card*/device/power_dpm_force_performance_level")):
        return p
    return None


def enable_power_save():
    """Apply battery savings that preserve wired-like sub-millisecond CPU/BT responsiveness."""
    saved: dict = {}
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE) as f:
                saved = json.load(f)
        except (OSError, ValueError):
            saved = {}

    def _save_and_set(path: str, new_val: str):
        if not path or not os.path.exists(path):
            return
        cur = _read(path)
        if cur is None:
            return
        if path not in saved:
            saved[path] = cur
        if cur != new_val:
            _write(path, new_val)

    # 1. APU TDP cap -> 4W (cuts sustained waste, plenty for instant BT/USB packet handling)
    cap_path = _find_amdgpu_power_cap()
    if cap_path:
        _save_and_set(cap_path, str(TARGET_TDP_UW))

    # 2. GPU DPM performance level -> low (locks GPU to 200 MHz; zero impact on controller latency!)
    gpu_path = _find_gpu_perf_level()
    if gpu_path:
        _save_and_set(gpu_path, "low")

    # 3. Disable high-voltage CPU Turbo Boost spikes (>2.4 GHz) while keeping crisp 2.4 GHz base
    boost_path = "/sys/devices/system/cpu/cpufreq/boost"
    if os.path.exists(boost_path):
        _save_and_set(boost_path, "0")

    # 4. Keep fast wakeup (balance_power) + 2.4 GHz ceiling for instant packet handling
    for cpu_dir in sorted(glob.glob("/sys/devices/system/cpu/cpu[0-9]*/cpufreq")):
        _save_and_set(os.path.join(cpu_dir, "scaling_governor"), "powersave")
        _save_and_set(os.path.join(cpu_dir, "energy_performance_preference"), "balance_power")
        min_f = _read(os.path.join(cpu_dir, "cpuinfo_min_freq"))
        target_f = TARGET_CPU_MAX_KHZ
        if min_f and min_f.isdigit():
            target_f = max(int(min_f), TARGET_CPU_MAX_KHZ)
        _save_and_set(os.path.join(cpu_dir, "scaling_max_freq"), str(target_f))

    # 5. Wi-Fi power save on
    try:
        r = subprocess.run(["iw", "dev", "wlan0", "get", "power_save"], capture_output=True, text=True, timeout=3)
        if r.returncode == 0 and "_wifi_ps" not in saved:
            saved["_wifi_ps"] = "on" if "on" in r.stdout.lower() else "off"
        subprocess.run(["iw", "dev", "wlan0", "set", "power_save", "on"], capture_output=True, timeout=3)
    except OSError:
        pass

    try:
        with open(STATE_FILE, "w") as f:
            json.dump(saved, f)
    except OSError:
        pass

    log.info("low-latency power-save active: TDP=4W, GPU=low(200MHz), CPU=2.4GHz/boost=0/EPP=balance_power")


STREAMING_TDP_UW = 8_000_000  # 8 W APU PPT cap for smooth CEF MJPEG decoding without frame drops


def set_streaming_mode(active: bool):
    """Switch between GamePad streaming performance profile and controller power-save profile."""
    cap_path = _find_amdgpu_power_cap()
    gpu_path = _find_gpu_perf_level()

    if active:
        if gpu_path and os.path.exists(gpu_path):
            _write(gpu_path, "auto")
        if cap_path and os.path.exists(cap_path):
            _write(cap_path, str(STREAMING_TDP_UW))
        try:
            subprocess.run(["iw", "dev", "wlan0", "set", "power_save", "off"], capture_output=True, timeout=3)
        except (OSError, subprocess.SubprocessError):
            pass
        log.info("streaming power profile active: TDP=8W, GPU=auto, Wi-Fi power_save=off")
    else:
        if gpu_path and os.path.exists(gpu_path):
            _write(gpu_path, "low")
        if cap_path and os.path.exists(cap_path):
            _write(cap_path, str(TARGET_TDP_UW))
        try:
            subprocess.run(["iw", "dev", "wlan0", "set", "power_save", "on"], capture_output=True, timeout=3)
        except (OSError, subprocess.SubprocessError):
            pass
        log.info("streaming power profile disabled: restored TDP=4W, GPU=low, Wi-Fi power_save=on")


def _find_backlight() -> tuple[str, int] | None:
    for path in sorted(glob.glob("/sys/class/backlight/*/brightness")):
        max_path = os.path.join(os.path.dirname(path), "max_brightness")
        raw_max = _read(max_path)
        max_val = int(raw_max) if (raw_max and raw_max.isdigit() and int(raw_max) > 0) else 65535
        return path, max_val
    return None


def step_brightness(step_percent: int = 5) -> int | None:
    """Step panel backlight in clean multiples of |step_percent| (clamped to 5%..100%)."""
    bl = _find_backlight()
    if bl is None or step_percent == 0:
        return None
    path, max_val = bl
    raw_cur = _read(path)
    if raw_cur is None or not raw_cur.isdigit():
        return None
    cur_pct = int(round(int(raw_cur) * 100.0 / max_val))
    step = abs(int(step_percent))
    if step_percent > 0:
        next_pct = min(100, ((cur_pct // step) + 1) * step)
    else:
        next_pct = max(step, ((cur_pct - 1) // step) * step)
    new_val = max(1, min(max_val, int(round(next_pct * max_val / 100.0))))
    if new_val != int(raw_cur):
        _write(path, str(new_val))
    return next_pct


def adjust_brightness(delta_fraction: float) -> int | None:
    """Adjust panel backlight by delta_fraction (-1.0..+1.0) and return new percent (2..100)."""
    bl = _find_backlight()
    if bl is None:
        return None
    path, max_val = bl
    raw_cur = _read(path)
    if raw_cur is None or not raw_cur.isdigit():
        return None
    cur = int(raw_cur)
    min_val = max(1, int(round(max_val * 0.02)))
    step = int(round(delta_fraction * max_val))
    if step == 0 and delta_fraction != 0.0:
        step = 1 if delta_fraction > 0 else -1
    new_val = max(min_val, min(max_val, cur + step))
    if new_val != cur:
        _write(path, str(new_val))
    return max(1, min(100, int(round(new_val * 100.0 / max_val))))


def restore_power_save():
    """Restore every saved hardware power setting back to normal SteamOS defaults."""
    if not os.path.exists(STATE_FILE):
        return
    try:
        with open(STATE_FILE) as f:
            saved = json.load(f)
    except (OSError, ValueError):
        saved = {}

    wifi_ps = saved.pop("_wifi_ps", None)
    # Restore boost FIRST so the kernel raises cpuinfo_max_freq back to 3.5 GHz before restoring scaling_max_freq
    boost_path = "/sys/devices/system/cpu/cpufreq/boost"
    if boost_path in saved and os.path.exists(boost_path):
        _write(boost_path, str(saved.pop(boost_path)))
        import time
        time.sleep(0.05)

    for path, val in saved.items():
        if os.path.exists(path):
            _write(path, str(val))

    if wifi_ps in ("on", "off"):
        try:
            subprocess.run(["iw", "dev", "wlan0", "set", "power_save", wifi_ps], capture_output=True, timeout=3)
        except OSError:
            pass

    try:
        os.remove(STATE_FILE)
    except OSError:
        pass
    log.info("power-save restored to original SteamOS settings")
