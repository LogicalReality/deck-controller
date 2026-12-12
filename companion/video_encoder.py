"""Low-latency H.264 fragmented-MP4 (fMP4) encoder using PyAV.

Supports GPU hardware encoders on Windows (NVENC, AMF, Intel QuickSync, Windows
Media Foundation) with automatic fallback to libx264 CPU ultrafast zerolatency.
Outputs MSE-compatible fMP4 init segments (ftyp+moov) and per-frame moof+mdat
media fragments for hardware-accelerated decoding inside Steam CEF.
"""
from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
import io
import struct
import time

# Ordered candidate H.264 encoders: dedicated GPU encoders first, then CPU fallback.
# Each entry: (codec_name, is_hardware, human_label, pix_fmt, codec_options)
# Intel QuickSync (h264_qsv) and Windows Media Foundation (h264_mf) expect nv12.
ENCODER_CANDIDATES: list[tuple[str, bool, str, str, dict[str, str]]] = [
    (
        "h264_nvenc",
        True,
        "NVIDIA NVENC",
        "yuv420p",
        {"preset": "p1", "tune": "ull", "zerolatency": "1", "rc": "cbr", "forced-idr": "1"},
    ),
    (
        "h264_amf",
        True,
        "AMD AMF",
        "yuv420p",
        {"usage": "ultralowlatency", "quality": "speed"},
    ),
    (
        "h264_qsv",
        True,
        "Intel QuickSync",
        "nv12",
        {"preset": "veryfast", "async_depth": "1", "forced_idr": "1", "idr_interval": "0"},
    ),
    (
        "h264_mf",
        True,
        "Windows Media Foundation GPU",
        "nv12",
        {"rate_control": "cbr", "hw_encoding": "1"},
    ),
    (
        "libx264",
        False,
        "CPU libx264",
        "yuv420p",
        {"preset": "ultrafast", "tune": "zerolatency", "profile": "baseline"},
    ),
]


@dataclass(frozen=True)
class H264ProbeResult:
    available: bool
    pyav_installed: bool
    encoder_name: str
    is_hardware: bool
    label: str


class _ChunkSink(io.RawIOBase):
    """In-memory write-only sink capturing muxed MP4 bytes without disk I/O."""

    def __init__(self):
        self._buf: list[bytes] = []

    def writable(self) -> bool:
        return True

    def write(self, b) -> int:
        data = bytes(b)
        if data:
            self._buf.append(data)
        return len(data)

    def take(self) -> bytes:
        if not self._buf:
            return b""
        out = b"".join(self._buf)
        self._buf.clear()
        return out


def _iter_mp4_boxes(buf: bytes):
    pos = 0
    n = len(buf)
    while pos + 8 <= n:
        sz, name = struct.unpack_from(">I4s", buf, pos)
        if sz < 8 or pos + sz > n:
            break
        yield name, buf[pos : pos + sz], buf[pos + 8 : pos + sz]
        pos += sz


def extract_avc_codec_mime(init_segment: bytes) -> str:
    """Extract RFC 6381 avc1.XXXXXX codec string from the avcC box inside ftyp+moov."""
    idx = init_segment.find(b"avcC")
    if idx != -1 and idx + 8 <= len(init_segment):
        # avcC payload starts at idx + 4: version(1), profile(1), compat(1), level(1)
        profile = init_segment[idx + 5]
        compat = init_segment[idx + 6]
        level = init_segment[idx + 7]
        return f"avc1.{profile:02X}{compat:02X}{level:02X}"
    return "avc1.42E01F"


def moof_is_keyframe(fragment: bytes) -> bool:
    """Inspect MP4 moof->traf->(tfhd/trun) sample flags to detect an IDR keyframe."""
    for n1, _, b1 in _iter_mp4_boxes(fragment):
        if n1 != b"moof":
            continue
        for n2, _, b2 in _iter_mp4_boxes(b1):
            if n2 != b"traf":
                continue
            tfhd_default_flags = None
            for n3, _, b3 in _iter_mp4_boxes(b2):
                if n3 == b"tfhd" and len(b3) >= 8:
                    flags = int.from_bytes(b3[1:4], "big")
                    off = 8
                    if flags & 0x000001:
                        off += 8
                    if flags & 0x000002:
                        off += 4
                    if flags & 0x000008:
                        off += 4
                    if flags & 0x000010:
                        off += 4
                    if (flags & 0x000020) and off + 4 <= len(b3):
                        tfhd_default_flags = struct.unpack_from(">I", b3, off)[0]
                elif n3 == b"trun" and len(b3) >= 8:
                    flags = int.from_bytes(b3[1:4], "big")
                    off = 8
                    if flags & 0x000001:
                        off += 4  # data_offset
                    if (flags & 0x000004) and off + 4 <= len(b3):
                        sflags = struct.unpack_from(">I", b3, off)[0]
                        return (sflags & 0x00010000) == 0
                    if flags & 0x000400:
                        if flags & 0x000100:
                            off += 4
                        if flags & 0x000200:
                            off += 4
                        if off + 4 <= len(b3):
                            sflags = struct.unpack_from(">I", b3, off)[0]
                            return (sflags & 0x00010000) == 0
            if tfhd_default_flags is not None:
                return (tfhd_default_flags & 0x00010000) == 0
    return False


def _global_header_flag() -> int:
    try:
        from av.codec.context import Flags

        return int(getattr(Flags, "global_header", getattr(Flags, "GLOBAL_HEADER", 0x00400000)))
    except Exception:
        return 0x00400000


def _open_fmp4_stream(
    name: str,
    width: int,
    height: int,
    fps: int,
    bitrate_bps: int,
    pix_fmt: str,
    options: dict[str, str],
):
    import av

    sink = _ChunkSink()
    container = av.open(
        sink,
        mode="w",
        format="mp4",
        options={
            "movflags": "empty_moov+default_base_moof+frag_every_frame+omit_tfhd_offset",
        },
    )
    time_base = Fraction(1, 90000)
    stream = container.add_stream(name, rate=fps)
    stream.width = width
    stream.height = height
    stream.pix_fmt = pix_fmt
    stream.bit_rate = bitrate_bps
    stream.time_base = time_base
    stream.codec_context.time_base = time_base
    stream.codec_context.gop_size = fps
    stream.codec_context.max_b_frames = 0
    stream.codec_context.flags |= _global_header_flag()
    if options:
        stream.codec_context.options = dict(options)
    return sink, container, stream


def _probe_single_encoder(name: str, pix_fmt: str, options: dict[str, str]) -> dict[str, str] | None:
    """Verify an encoder can both encode AND mux valid fMP4; return working options or None."""
    import av
    from av.video.frame import PictureType

    time_base = Fraction(1, 90000)
    frame_dur = 1500
    for attempt_opts in (options, {}):
        container = None
        try:
            sink, container, stream = _open_fmp4_stream(
                name=name,
                width=640,
                height=360,
                fps=60,
                bitrate_bps=2_000_000,
                pix_fmt=pix_fmt,
                options=attempt_opts,
            )
            emitted = bytearray()
            last_dts = -1
            for i in range(6):
                frame = av.VideoFrame(640, 360, pix_fmt)
                frame.pts = i * frame_dur
                frame.time_base = time_base
                if i == 0:
                    frame.pict_type = PictureType.I
                for pkt in stream.encode(frame):
                    pkt.time_base = time_base
                    if pkt.pts is None or pkt.pts <= last_dts:
                        pkt.pts = 0 if last_dts < 0 else (last_dts + frame_dur)
                    pkt.dts = pkt.pts
                    pkt.duration = frame_dur
                    last_dts = pkt.dts
                    container.mux(pkt)
                emitted.extend(sink.take())
            for pkt in stream.encode(None):
                pkt.time_base = time_base
                if pkt.pts is None or pkt.pts <= last_dts:
                    pkt.pts = 0 if last_dts < 0 else (last_dts + frame_dur)
                pkt.dts = pkt.pts
                pkt.duration = frame_dur
                last_dts = pkt.dts
                container.mux(pkt)
            container.close()
            container = None
            emitted.extend(sink.take())
            if b"ftyp" in emitted and b"moov" in emitted and b"avcC" in emitted and b"moof" in emitted:
                return dict(attempt_opts)
        except Exception:
            if container is not None:
                try:
                    container.close()
                except Exception:
                    pass
            if not attempt_opts:
                return None
    return None


def probe_h264_encoder() -> H264ProbeResult:
    """Detect the best working H.264 encoder on this host (GPU first, then libx264)."""
    try:
        import av  # noqa: F401
    except ImportError:
        return H264ProbeResult(
            available=False,
            pyav_installed=False,
            encoder_name="",
            is_hardware=False,
            label="PyAV no instalado",
        )

    for name, is_hw, label, pix_fmt, opts in ENCODER_CANDIDATES:
        if _probe_single_encoder(name, pix_fmt, opts) is not None:
            return H264ProbeResult(
                available=True,
                pyav_installed=True,
                encoder_name=name,
                is_hardware=is_hw,
                label=label,
            )

    return H264ProbeResult(
        available=False,
        pyav_installed=True,
        encoder_name="",
        is_hardware=False,
        label="Ningun encoder H.264 disponible",
    )


class H264Fmp4Encoder:
    """Encodes BGR frames into MSE-ready fragmented MP4 (ftyp+moov + per-frame moof+mdat)."""

    def __init__(
        self,
        width: int = 1280,
        height: int = 720,
        fps: int = 60,
        bitrate_kbps: int = 6000,
        preferred_encoder: str | None = None,
    ):
        # H.264 yuv420p/nv12 requires even dimensions
        self.width = max(320, int(width) & ~1)
        self.height = max(180, int(height) & ~1)
        self.fps = max(1, min(120, int(fps)))
        self.bitrate_bps = max(500, int(bitrate_kbps)) * 1000
        self.time_base = Fraction(1, 90000)
        self.frame_duration = max(1, int(round(90000 / float(self.fps))))

        self._sink = _ChunkSink()
        self._container = None
        self._stream = None
        self.encoder_name = ""
        self.encoder_label = ""
        self.pix_fmt = "yuv420p"
        self.is_hardware = False
        self.init_segment = b""
        self.codec_mime = "avc1.42E01F"
        self._start_ts: float | None = None
        self._last_pts = -1
        self._last_mux_dts = -1
        self._frame_count = 0

        candidates = list(ENCODER_CANDIDATES)
        if preferred_encoder:
            candidates.sort(key=lambda item: 0 if item[0] == preferred_encoder else 1)

        last_err: Exception | None = None
        for name, is_hw, label, pix_fmt, opts in candidates:
            working_opts = _probe_single_encoder(name, pix_fmt, opts)
            if working_opts is None:
                continue
            container = None
            try:
                sink, container, stream = _open_fmp4_stream(
                    name=name,
                    width=self.width,
                    height=self.height,
                    fps=self.fps,
                    bitrate_bps=self.bitrate_bps,
                    pix_fmt=pix_fmt,
                    options=working_opts,
                )
                self._sink = sink
                self._container = container
                self._stream = stream
                self.encoder_name = name
                self.encoder_label = label
                self.pix_fmt = pix_fmt
                self.is_hardware = is_hw
                return
            except Exception as exc:
                last_err = exc
                if container is not None:
                    try:
                        container.close()
                    except Exception:
                        pass

        raise RuntimeError(f"Could not initialize any H.264 encoder: {last_err}")

    def _split_emitted(self, raw: bytes) -> tuple[bytes | None, list[tuple[bool, bytes]]]:
        """Split raw muxer bytes into optional init segment (ftyp+moov) and moof+mdat fragments."""
        new_init: bytes | None = None
        fragments: list[tuple[bool, bytes]] = []
        if not raw:
            return new_init, fragments

        init_parts: list[bytes] = []
        cur_moof: bytes | None = None

        for name, full_box, _ in _iter_mp4_boxes(raw):
            if name in (b"ftyp", b"moov"):
                init_parts.append(full_box)
            elif name == b"moof":
                if cur_moof is not None:
                    fragments.append((moof_is_keyframe(cur_moof), cur_moof))
                cur_moof = full_box
            elif name == b"mdat":
                if cur_moof is not None:
                    frag = cur_moof + full_box
                    fragments.append((moof_is_keyframe(frag), frag))
                    cur_moof = None
            else:
                if init_parts and not self.init_segment:
                    init_parts.append(full_box)

        if cur_moof is not None:
            fragments.append((moof_is_keyframe(cur_moof), cur_moof))

        if init_parts and not self.init_segment:
            self.init_segment = b"".join(init_parts)
            self.codec_mime = extract_avc_codec_mime(self.init_segment)
            new_init = self.init_segment

        return new_init, fragments

    def encode_bgr(
        self,
        bgr_image,
        force_keyframe: bool = False,
        now: float | None = None,
    ) -> tuple[bytes | None, list[tuple[bool, bytes]]]:
        """Encode one BGR24 ndarray frame and return (new_init_seg_or_None, [(is_kf, moof_mdat), ...])."""
        import av
        from av.video.frame import PictureType

        if self._container is None or self._stream is None:
            return None, []

        ts = time.monotonic() if now is None else now
        if self._start_ts is None:
            self._start_ts = ts
            pts = 0
        else:
            pts = int(round((ts - self._start_ts) * 90000.0))
            if pts <= self._last_pts:
                pts = self._last_pts + self.frame_duration
        self._last_pts = pts

        frame = av.VideoFrame.from_ndarray(bgr_image, format="bgr24").reformat(format=self.pix_fmt)
        frame.pts = pts
        frame.time_base = self.time_base
        if force_keyframe or self._frame_count == 0 or (self._frame_count % self.fps == 0):
            frame.pict_type = PictureType.I
        self._frame_count += 1

        for pkt in self._stream.encode(frame):
            pkt.time_base = self.time_base
            if pkt.pts is None or pkt.pts <= self._last_mux_dts:
                pkt.pts = 0 if self._last_mux_dts < 0 else (self._last_mux_dts + self.frame_duration)
            pkt.dts = pkt.pts
            pkt.duration = self.frame_duration
            self._last_mux_dts = pkt.dts
            self._container.mux(pkt)

        raw = self._sink.take()
        return self._split_emitted(raw)

    def close(self) -> None:
        container = self._container
        self._container = None
        self._stream = None
        if container is not None:
            try:
                container.close()
            except Exception:
                pass
