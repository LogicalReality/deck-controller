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
        "Intel QuickSync Low-Power",
        "nv12",
        {"preset": "veryfast", "low_power": "1", "look_ahead": "0", "async_depth": "1", "forced_idr": "1", "idr_interval": "0"},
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
        {"preset": "ultrafast", "tune": "zerolatency", "profile": "baseline", "scenecut": "0"},
    ),
]

# Max u16 GOP size (safe for Intel QuickSync mfxU16 GopPicSize; ~18 min at 60 FPS).
# Keyframes are emitted on frame 0 and on demand via force_keyframe (no periodic IDR spikes).
INFINITE_GOP_SIZE = 65535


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


def iter_annexb_nals(data: bytes):
    """Yield raw NAL unit payloads (without start codes) from an Annex-B byte buffer."""
    n = len(data)
    if n < 4:
        return
    starts: list[tuple[int, int]] = []
    pos = 0
    while True:
        idx = data.find(b"\x00\x00\x01", pos)
        if idx == -1:
            break
        if idx > 0 and data[idx - 1] == 0:
            starts.append((idx - 1, idx + 3))
        else:
            starts.append((idx, idx + 3))
        pos = idx + 3
    for i, (_, payload_start) in enumerate(starts):
        end = starts[i + 1][0] if i + 1 < len(starts) else n
        if payload_start < end:
            yield data[payload_start:end]


def extract_sps_pps(data: bytes) -> tuple[bytes, bytes]:
    """Extract (sps, pps) NAL payloads from either Annex-B bytes or an AVCC config record."""
    if not data:
        return b"", b""
    sps = b""
    pps = b""
    # 1) Try Annex-B start codes first
    for nal in iter_annexb_nals(data):
        ntype = nal[0] & 0x1F
        if ntype == 7 and not sps:
            sps = nal
        elif ntype == 8 and not pps:
            pps = nal
    if sps and pps:
        return sps, pps

    # 2) Fallback: AVCC (ISO/IEC 14496-15 AVCDecoderConfigurationRecord, version == 1)
    if len(data) >= 7 and data[0] == 1:
        pos = 5
        num_sps = data[pos] & 0x1F
        pos += 1
        for _ in range(num_sps):
            if pos + 2 > len(data):
                return sps, pps
            slen = struct.unpack_from(">H", data, pos)[0]
            pos += 2
            if pos + slen > len(data):
                return sps, pps
            if not sps and slen > 0:
                sps = data[pos : pos + slen]
            pos += slen
        if pos < len(data):
            num_pps = data[pos]
            pos += 1
            for _ in range(num_pps):
                if pos + 2 > len(data):
                    break
                plen = struct.unpack_from(">H", data, pos)[0]
                pos += 2
                if pos + plen > len(data):
                    break
                if not pps and plen > 0:
                    pps = data[pos : pos + plen]
                pos += plen
    return sps, pps


def codec_mime_from_sps(sps: bytes) -> str:
    """Build RFC 6381 avc1.XXXXXX codec string from an H.264 SPS NAL payload."""
    if len(sps) >= 4:
        return f"avc1.{sps[1]:02X}{sps[2]:02X}{sps[3]:02X}"
    return "avc1.42E01F"


def _avcc_packet_to_annexb(data: bytes) -> bytes | None:
    """Convert 4-byte length-prefixed AVCC packet to Annex-B if valid, else return None."""
    n = len(data)
    if n < 5:
        return None
    pos = 0
    parts: list[bytes] = []
    while pos + 4 <= n:
        nal_len = struct.unpack_from(">I", data, pos)[0]
        pos += 4
        if nal_len == 0 or pos + nal_len > n:
            return None
        parts.append(b"\x00\x00\x00\x01")
        parts.append(data[pos : pos + nal_len])
        pos += nal_len
    if pos != n or not parts:
        return None
    return b"".join(parts)


def ensure_annexb_access_unit(
    raw: bytes,
    is_keyframe: bool,
    sps: bytes,
    pps: bytes,
) -> tuple[bytes, bool]:
    """Ensure raw H.264 packet is Annex-B and prepend SPS+PPS to every IDR keyframe."""
    if not raw:
        return b"", False

    annexb = raw
    has_start_code = raw.startswith(b"\x00\x00\x01") or raw.startswith(b"\x00\x00\x00\x01")
    if not has_start_code:
        converted = _avcc_packet_to_annexb(raw)
        if converted is not None:
            annexb = converted

    has_sps = False
    has_pps = False
    has_idr = False
    for nal in iter_annexb_nals(annexb):
        ntype = nal[0] & 0x1F
        if ntype == 7:
            has_sps = True
        elif ntype == 8:
            has_pps = True
        elif ntype == 5:
            has_idr = True

    actual_kf = bool(is_keyframe or has_idr)
    if actual_kf and (not has_sps or not has_pps) and sps and pps:
        prefix = bytearray()
        if not has_sps:
            prefix.extend(b"\x00\x00\x00\x01")
            prefix.extend(sps)
        if not has_pps:
            prefix.extend(b"\x00\x00\x00\x01")
            prefix.extend(pps)
        prefix.extend(annexb)
        annexb = bytes(prefix)

    return annexb, actual_kf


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
    stream.codec_context.gop_size = INFINITE_GOP_SIZE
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
        self._sps = b""
        self._pps = b""
        self._start_ts: float | None = None
        self._last_pts = -1
        self._last_mux_dts = -1
        self._frame_count = 0
        self._uv_buf = None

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

    def _bgr_to_video_frame(self, bgr_image):
        import av

        try:
            import cv2
            import numpy as np

            h, w = bgr_image.shape[:2]
            i420 = cv2.cvtColor(bgr_image, cv2.COLOR_BGR2YUV_I420)
            if self.pix_fmt == "yuv420p":
                return av.VideoFrame.from_ndarray(i420, format="yuv420p")
            if self.pix_fmt == "nv12":
                y = i420[:h, :]
                u = i420[h : h + h // 4, :].reshape(h // 2, w // 2)
                v = i420[h + h // 4 :, :].reshape(h // 2, w // 2)
                if self._uv_buf is None or self._uv_buf.shape != (h // 2, w):
                    self._uv_buf = np.empty((h // 2, w), dtype=np.uint8)
                self._uv_buf[:, 0::2] = u
                self._uv_buf[:, 1::2] = v
                vf = av.VideoFrame(w, h, "nv12")
                vf.planes[0].update(y)
                vf.planes[1].update(self._uv_buf)
                return vf
        except Exception:
            pass
        return av.VideoFrame.from_ndarray(bgr_image, format="bgr24").reformat(format=self.pix_fmt)

    def _refresh_sps_pps(self, pkt_bytes: bytes) -> None:
        if not self._sps or not self._pps:
            extradata = b""
            if self._stream is not None and self._stream.codec_context.extradata:
                extradata = bytes(self._stream.codec_context.extradata)
            if extradata:
                s, p = extract_sps_pps(extradata)
                if s and not self._sps:
                    self._sps = s
                if p and not self._pps:
                    self._pps = p
        if pkt_bytes and (not self._sps or not self._pps):
            s, p = extract_sps_pps(pkt_bytes)
            if s and not self._sps:
                self._sps = s
            if p and not self._pps:
                self._pps = p
        if self._sps:
            self.codec_mime = codec_mime_from_sps(self._sps)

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
            if not self._sps:
                self.codec_mime = extract_avc_codec_mime(self.init_segment)
            new_init = self.init_segment

        return new_init, fragments

    def encode_bgr_with_raw(
        self,
        bgr_image,
        force_keyframe: bool = False,
        now: float | None = None,
        mux_fmp4: bool = True,
    ) -> tuple[bytes | None, list[tuple[bool, bytes]], list[tuple[bool, int, bytes]]]:
        """Encode one BGR24 frame -> (fmp4_init, fmp4_frags, raw_annexb_units[(is_kf, ts_us, au)])."""
        from av.video.frame import PictureType

        if self._container is None or self._stream is None:
            return None, [], []

        ts = time.monotonic() if now is None else now
        if self._start_ts is None:
            self._start_ts = ts
            pts = 0
        else:
            pts = int(round((ts - self._start_ts) * 90000.0))
            if pts <= self._last_pts:
                pts = self._last_pts + self.frame_duration
        self._last_pts = pts

        frame = self._bgr_to_video_frame(bgr_image)
        frame.pts = pts
        frame.time_base = self.time_base
        if force_keyframe or self._frame_count == 0:
            frame.pict_type = PictureType.I
        self._frame_count += 1

        raw_units: list[tuple[bool, int, bytes]] = []
        for pkt in self._stream.encode(frame):
            pkt.time_base = self.time_base
            if pkt.pts is None or pkt.pts <= self._last_mux_dts:
                pkt.pts = 0 if self._last_mux_dts < 0 else (self._last_mux_dts + self.frame_duration)
            pkt.dts = pkt.pts
            pkt.duration = self.frame_duration
            self._last_mux_dts = pkt.dts

            raw_bytes = bytes(pkt)
            self._refresh_sps_pps(raw_bytes)
            au_bytes, actual_kf = ensure_annexb_access_unit(
                raw_bytes,
                bool(pkt.is_keyframe),
                self._sps,
                self._pps,
            )
            if au_bytes:
                ts_us = int(round(pkt.pts * 1_000_000 / 90000))
                raw_units.append((actual_kf, ts_us, au_bytes))

            if mux_fmp4:
                self._container.mux(pkt)

        if not mux_fmp4:
            return None, [], raw_units
        raw = self._sink.take()
        new_init, frags = self._split_emitted(raw)
        return new_init, frags, raw_units

    def encode_bgr(
        self,
        bgr_image,
        force_keyframe: bool = False,
        now: float | None = None,
    ) -> tuple[bytes | None, list[tuple[bool, bytes]]]:
        """Encode one BGR24 ndarray frame and return (new_init_seg_or_None, [(is_kf, moof_mdat), ...])."""
        new_init, frags, _ = self.encode_bgr_with_raw(
            bgr_image,
            force_keyframe=force_keyframe,
            now=now,
        )
        return new_init, frags

    def close(self) -> None:
        container = self._container
        self._container = None
        self._stream = None
        if container is not None:
            try:
                container.close()
            except Exception:
                pass
