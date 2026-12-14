"""Low-latency Wii U GamePad audio capture and UDP streamer for the PC companion.

Captures Cemu's dedicated GamePad audio output routed through a virtual audio cable
(e.g. VB-Cable: Cemu -> Audio -> GamePad -> "CABLE Input", captured here from
"CABLE Output") and streams unfragmented s16le PCM packets over UDP (:17895) to
the Steam Deck's native PipeWire receiver (service.py).
"""
from __future__ import annotations

from dataclasses import dataclass
import socket
import struct
import threading

DEFAULT_AUDIO_PORT = 17895
AUDIO_MAGIC = b"DCAU"
AUDIO_HDR_FMT = "<4sIHBB"
DEFAULT_SAMPLE_RATE = 48000
DEFAULT_CHANNELS = 2
BLOCK_FRAMES = 320  # 6.67 ms @ 48 kHz -> 1280 B PCM + 12 B header = 1292 B (< 1472 B MTU)

# Preferred host API ranking on Windows (lower is better latency/stability)
_HOSTAPI_RANK = (
    "windows wasapi",
    "windows directsound",
    "mme",
    "alsa",
    "pipewire",
    "pulse",
    "core audio",
)

# Dedicated virtual cable recording devices (ordered by preference; excludes Steam Streaming)
_AUTO_DEVICE_PATTERNS = (
    "cable output",
    "cable-a output",
    "cable-b output",
    "cable-c output",
    "cable-d output",
    "vb-audio",
    "virtual audio cable",
    "voicemeeter out",
)

_EXCLUDED_AUTO_PATTERNS = (
    "steam streaming",
)


@dataclass(frozen=True)
class AudioDeviceInfo:
    index: int
    name: str
    hostapi: str
    channels: int
    default_samplerate: int


def _import_sounddevice():
    try:
        import sounddevice as sd  # type: ignore
        return sd
    except Exception:
        return None


def sounddevice_available() -> bool:
    return _import_sounddevice() is not None


def _hostapi_priority(hostapi_name: str) -> int:
    low = hostapi_name.strip().lower()
    for idx, needle in enumerate(_HOSTAPI_RANK):
        if needle in low:
            return idx
    return len(_HOSTAPI_RANK)


def list_input_devices() -> list[AudioDeviceInfo]:
    """Return all available audio input devices (preferring WASAPI on Windows)."""
    sd = _import_sounddevice()
    if sd is None:
        return []
    try:
        hostapis = sd.query_hostapis()
        devices = sd.query_devices()
    except Exception:
        return []

    out: list[AudioDeviceInfo] = []
    for idx, dev in enumerate(devices):
        max_in = int(dev.get("max_input_channels", 0) or 0)
        if max_in < 1:
            continue
        ha_idx = int(dev.get("hostapi", 0) or 0)
        ha_name = str(hostapis[ha_idx].get("name", "")) if 0 <= ha_idx < len(hostapis) else ""
        sr = int(round(float(dev.get("default_samplerate", DEFAULT_SAMPLE_RATE) or DEFAULT_SAMPLE_RATE)))
        out.append(
            AudioDeviceInfo(
                index=idx,
                name=str(dev.get("name", f"Device {idx}")),
                hostapi=ha_name,
                channels=min(2, max_in),
                default_samplerate=max(8000, min(48000, sr)),
            )
        )
    return out


def find_audio_device(query: str | None = None) -> AudioDeviceInfo | None:
    """Locate a virtual audio cable input device (or explicit user-specified device)."""
    devices = list_input_devices()
    if not devices:
        return None

    if query is not None and str(query).strip():
        q = str(query).strip()
        if q.isdigit():
            want_idx = int(q)
            for dev in devices:
                if dev.index == want_idx:
                    return dev
            return None
        q_low = q.lower()
        matches = [d for d in devices if q_low in d.name.lower()]
        if not matches:
            return None
        matches.sort(key=lambda d: (_hostapi_priority(d.hostapi), d.index))
        return matches[0]

    candidates: list[tuple[int, int, int, AudioDeviceInfo]] = []
    for dev in devices:
        low = dev.name.lower()
        if any(ex in low for ex in _EXCLUDED_AUTO_PATTERNS):
            continue
        for pat_rank, pat in enumerate(_AUTO_DEVICE_PATTERNS):
            if pat in low:
                candidates.append((pat_rank, _hostapi_priority(dev.hostapi), dev.index, dev))
                break
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1], item[2]))
    return candidates[0][3]


def pack_audio_packets(
    pcm: bytes,
    seq: int,
    rate: int,
    channels: int,
    max_pcm_bytes: int = BLOCK_FRAMES * DEFAULT_CHANNELS * 2,
) -> tuple[list[bytes], int]:
    """Slice raw s16le PCM into MTU-safe DCAU UDP packets."""
    frame_bytes = max(2, channels * 2)
    usable_len = (len(pcm) // frame_bytes) * frame_bytes
    if usable_len <= 0:
        return [], seq
    step = max(frame_bytes, (max_pcm_bytes // frame_bytes) * frame_bytes)
    packets: list[bytes] = []
    for off in range(0, usable_len, step):
        chunk = pcm[off:off + step]
        hdr = struct.pack(AUDIO_HDR_FMT, AUDIO_MAGIC, seq & 0xFFFFFFFF, rate, channels, 0)
        packets.append(hdr + chunk)
        seq = (seq + 1) & 0xFFFFFFFF
    return packets, seq


class GamePadAudioStreamer:
    """Captures PCM from the selected virtual cable input and sends UDP packets to Steam Deck."""

    def __init__(
        self,
        deck_ip: str,
        device: AudioDeviceInfo,
        audio_port: int = DEFAULT_AUDIO_PORT,
        sample_rate: int = DEFAULT_SAMPLE_RATE,
        channels: int = DEFAULT_CHANNELS,
    ):
        self.deck_ip = deck_ip
        self.device = device
        self.audio_port = int(audio_port)
        self.sample_rate = max(8000, min(48000, int(sample_rate)))
        self.channels = 1 if min(int(channels), device.channels) == 1 else 2
        self._lock = threading.Lock()
        self._stream = None
        self._sock: socket.socket | None = None
        self._seq = 0
        self._running = False

    @property
    def running(self) -> bool:
        return self._running

    def start(self) -> bool:
        sd = _import_sounddevice()
        if sd is None:
            return False
        with self._lock:
            if self._running:
                return True
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            target = (self.deck_ip, self.audio_port)
            self._seq = 0

            def _callback(indata, frames, time_info, status):
                if not self._running:
                    return
                pcm = bytes(indata)
                pkts, next_seq = pack_audio_packets(
                    pcm,
                    self._seq,
                    self.sample_rate,
                    self.channels,
                    max_pcm_bytes=BLOCK_FRAMES * self.channels * 2,
                )
                self._seq = next_seq
                for pkt in pkts:
                    try:
                        sock.sendto(pkt, target)
                    except OSError:
                        break

            # Try requested sample rate first, then fall back to device's native rate
            rates_to_try = [self.sample_rate]
            if self.device.default_samplerate not in rates_to_try:
                rates_to_try.append(self.device.default_samplerate)

            last_err: Exception | None = None
            stream = None
            chosen_rate = self.sample_rate
            for sr in rates_to_try:
                try:
                    stream = sd.RawInputStream(
                        device=self.device.index,
                        samplerate=sr,
                        channels=self.channels,
                        dtype="int16",
                        blocksize=BLOCK_FRAMES,
                        latency="low",
                        callback=_callback,
                    )
                    chosen_rate = sr
                    break
                except Exception as exc:
                    last_err = exc
                    stream = None

            if stream is None:
                sock.close()
                print(f"[!] Could not open audio device '{self.device.name}': {last_err}")
                return False

            self.sample_rate = chosen_rate
            self._sock = sock
            self._stream = stream
            self._running = True
            try:
                stream.start()
            except Exception as exc:
                self._running = False
                self._stream = None
                self._sock = None
                try:
                    stream.close()
                except Exception:
                    pass
                sock.close()
                print(f"[!] Could not start audio capture on '{self.device.name}': {exc}")
                return False
            return True

    def stop(self) -> None:
        with self._lock:
            self._running = False
            stream = self._stream
            sock = self._sock
            self._stream = None
            self._sock = None
        if stream is not None:
            try:
                stream.stop()
            except Exception:
                pass
            try:
                stream.close()
            except Exception:
                pass
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
