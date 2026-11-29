"""System audio for a mirroring session: WASAPI loopback capture sent as an AirPlay 2 realtime audio stream.

The audio stream is a second `SETUP` on the mirroring RTSP session (stream type 96). Packets are RTP over UDP:

    12-byte RTP header: 0x80, 0x60 (0xE0 on the first packet), seq u16 BE, timestamp u32 BE, ssrc u32 BE
    payload: ChaCha20-Poly1305(key=shk, nonce=00000000 + 8-byte LE counter, aad=header[4:12])
             followed by the 16-byte tag and the 8-byte counter

That layout and the PCM stream fields match pyatv's AirPlay 2 audio sender (pyatv/protocols/raop/protocols/
airplayv2.py), which streams to real receivers. Once a second a sync packet on the control port maps RTP time
to NTP time, so the TV plays a sample captured at wall-clock time `t` at `t + latency`, on the same NTP clock
the video timestamps use.
"""
from __future__ import annotations

import array
import asyncio
import logging
import os
import struct
import sys
from collections import OrderedDict
from collections.abc import Callable

from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from pyatv.protocols.raop import timing

log = logging.getLogger(__name__)

SAMPLE_RATE = 44100
CHANNELS = 2
FRAME_BYTES = CHANNELS * 2  # 16-bit stereo
FRAMES_PER_PACKET = 352  # 1408 bytes of PCM: the packet still fits one Ethernet frame
STREAM_TYPE_AUDIO = 96

# Compression types (`ct`) and their `audioFormat` bits for 44.1 kHz / 16-bit / stereo.
CODECS = {
    "pcm": {"ct": 1, "audioFormat": 0x800},  # PCM/44100/16/2, what pyatv sends
    "alac": {"ct": 2, "audioFormat": 0x40000},  # ALAC/44100/16/2, sent as uncompressed ("escape") frames
}

RTP_FIRST, RTP_AUDIO, RTP_SYNC, RTP_RETRANSMIT_REQUEST, RTP_RETRANSMIT_REPLY = 0xE0, 0x60, 0xD4, 0x55, 0xD6
NTP_UNIT = 1 << 32  # NTP time is seconds << 32 | fraction
MAX_DRIFT_FRAMES = SAMPLE_RATE * 40 // 1000  # re-anchor the RTP clock if capture drifts >40 ms from wall time
BACKLOG = 512  # packets kept for retransmit requests (about 4 s)


# ----- codec selection and SETUP -----
def receiver_formats(info: dict | None) -> int | None:
    """`audioInputFormats` bitmask the receiver advertises for realtime audio (type 96), if it says."""
    for entry in (info or {}).get("audioFormats", []) or []:
        if isinstance(entry, dict) and entry.get("type") == STREAM_TYPE_AUDIO:
            value = entry.get("audioInputFormats")
            return int(value) if value is not None else None
    return None


def pick_codec(info: dict | None, wanted: str = "auto") -> str:
    if wanted in CODECS:
        return wanted
    formats = receiver_formats(info)
    if formats is None:
        return "pcm"
    for name in ("pcm", "alac"):
        if formats & CODECS[name]["audioFormat"]:
            return name
    raise RuntimeError(f"receiver advertises no PCM or ALAC 44.1 kHz stereo input (audioInputFormats={formats:#x})")


def latency_frames(latency_ms: int) -> int:
    return latency_ms * SAMPLE_RATE // 1000


def setup_body(codec: str, control_port: int, latency: int, shk: bytes, connection_id: int) -> dict:
    """The `streams` SETUP body for the realtime audio stream."""
    return {"streams": [{
        "type": STREAM_TYPE_AUDIO, **CODECS[codec],
        "audioMode": "default", "controlPort": control_port, "isMedia": True, "usingScreen": True,
        "latencyMin": latency, "latencyMax": max(latency, 88200),
        "shk": shk, "spf": FRAMES_PER_PACKET, "sr": SAMPLE_RATE,
        "streamConnectionID": connection_id, "supportsDynamicStreamID": False,
    }]}


# ----- payloads -----
def to_big_endian(pcm: bytes) -> bytes:
    """Capture hands us native little-endian s16; AirPlay PCM is big-endian (pyatv byteswaps the same way)."""
    samples = array.array("h", pcm)
    if sys.byteorder == "little":
        samples.byteswap()
    return samples.tobytes()


ALAC_HEADER = (1 << 20) | 1  # 23 bits: tag CPE(001), instance 0000, 12 unused, partial 0, shift 00, escape 1
ALAC_HEADER_BITS = 23
ALAC_END = 0b111  # ID_END


def alac_frame(pcm_be: bytes) -> bytes:
    """Wrap big-endian s16 stereo PCM in an uncompressed ALAC frame of exactly FRAMES_PER_PACKET frames."""
    sample_bits = len(pcm_be) * 8
    value = (ALAC_HEADER << sample_bits) | int.from_bytes(pcm_be, "big")
    value = (value << 3) | ALAC_END
    bits = ALAC_HEADER_BITS + sample_bits + 3
    pad = -bits % 8
    return (value << pad).to_bytes((bits + pad) // 8, "big")


def encode_payload(codec: str, pcm_le: bytes) -> bytes:
    pcm_be = to_big_endian(pcm_le)
    return alac_frame(pcm_be) if codec == "alac" else pcm_be


# ----- packets -----
def rtp_header(seq: int, timestamp: int, ssrc: int, first: bool = False) -> bytes:
    return struct.pack(">BBHII", 0x80, RTP_FIRST if first else RTP_AUDIO, seq & 0xFFFF,
                       timestamp & 0xFFFFFFFF, ssrc & 0xFFFFFFFF)


def sync_packet(rtp_now: int, ntp: int, latency: int, first: bool = False) -> bytes:
    """RTP `rtp_now - latency` is playing at NTP time `ntp`; packets stamped `rtp_now` play `latency` later."""
    sec, frac = timing.ntp2parts(ntp)
    return struct.pack(">BBHIIII", 0x90 if first else 0x80, RTP_SYNC, 7, (rtp_now - latency) & 0xFFFFFFFF,
                       sec, frac, rtp_now & 0xFFFFFFFF)


class AudioSealer:
    """Encrypts RTP audio payloads the way AirPlay 2 realtime audio expects."""

    def __init__(self, key: bytes) -> None:
        self._aead = ChaCha20Poly1305(key)
        self.counter = 0

    def seal(self, header: bytes, payload: bytes) -> bytes:
        nonce8 = struct.pack("<Q", self.counter)
        self.counter += 1
        return header + self._aead.encrypt(b"\x00" * 4 + nonce8, payload, header[4:12]) + nonce8


# ----- clock -----
class Packetizer:
    """Splits captured PCM into fixed-size packets stamped with RTP time locked to the NTP wall clock.

    `wall_rtp(t)` is the stream's RTP clock: `rtp0` at NTP time `t0`, advancing SAMPLE_RATE per second. Samples
    are counted continuously while capture keeps pace; if the count drifts from the wall clock by more than
    `max_drift` frames (a capture gap when nothing is playing, or sound-card clock drift) the timeline is
    re-anchored to the wall clock. Sync packets always report `wall_rtp`, so the TV's mapping never jumps.
    """

    def __init__(self, t0: int, rtp0: int, delay_frames: int = 0, max_drift: int = MAX_DRIFT_FRAMES,
                 spf: int = FRAMES_PER_PACKET) -> None:
        self.t0, self.rtp0, self.delay, self.max_drift, self.spf = t0, rtp0, delay_frames, max_drift, spf
        self.resyncs = 0
        self._pending = bytearray()
        self._ts: int | None = None  # RTP time of the first pending sample

    def wall_rtp(self, ntp: int) -> int:
        return self.rtp0 + (ntp - self.t0) * SAMPLE_RATE // NTP_UNIT

    def feed(self, pcm: bytes, end_ntp: int) -> list[tuple[int, bytes, bool]]:
        """Add a chunk captured ending at NTP time `end_ntp`. Returns (rtp_ts, pcm, first_after_sync) packets."""
        frames = len(pcm) // FRAME_BYTES
        start = self.wall_rtp(end_ntp) - frames + self.delay
        restart = self._ts is None
        if not restart and abs(self._ts + len(self._pending) // FRAME_BYTES - start) > self.max_drift:
            self.resyncs += 1
            restart = True
        if restart:
            self._pending.clear()
            self._ts = start
        self._pending += pcm[:frames * FRAME_BYTES]
        size = self.spf * FRAME_BYTES
        packets = []
        while len(self._pending) >= size:
            packets.append((self._ts, bytes(self._pending[:size]), restart))
            del self._pending[:size]
            self._ts += self.spf
            restart = False
        return packets


# ----- capture -----
class LoopbackCapture:
    """WASAPI loopback of the default output device through miniaudio (already a pyatv dependency).

    miniaudio converts whatever the device mixes (often 48 kHz float) to 44.1 kHz s16 stereo. `on_pcm(bytes)` is
    called on miniaudio's audio thread every period (10 ms).
    """

    def __init__(self, on_pcm: Callable[[bytes], None], period_ms: int = 10) -> None:
        import miniaudio
        from miniaudio import ffi, lib

        if not miniaudio.is_loopback_supported(miniaudio.Backend.WASAPI):
            raise RuntimeError("WASAPI loopback is not available")
        self._ffi, self._lib = ffi, lib
        self._on_pcm = on_pcm
        self._device = miniaudio.AbstractDevice()  # owns the ma_device and context; close() uninits both
        self._device._data_callback = self._data_callback
        self._handle = ffi.new_handle(self._device)
        config = lib.ma_device_config_init(lib.ma_device_type_loopback)
        config.sampleRate = SAMPLE_RATE
        config.capture.channels = CHANNELS
        config.capture.format = miniaudio.SampleFormat.SIGNED16.value
        config.capture.pDeviceID = ffi.NULL  # NULL = the default playback device
        config.periodSizeInMilliseconds = period_ms
        config.pUserData = self._handle
        config.dataCallback = lib._internal_data_callback
        config.stopCallback = lib._internal_stop_callback
        self._config = config
        self._device._context = self._device._make_context([miniaudio.Backend.WASAPI])
        result = lib.ma_device_init(self._device._context, ffi.addressof(config), self._device._device)
        if result != lib.MA_SUCCESS:
            self._device._device = None  # never initialised: don't uninit it
            self._device.close()
            raise RuntimeError(f"no audio output device to capture (miniaudio error {result})")

    def _data_callback(self, device, output, data, frames: int) -> None:
        try:
            self._on_pcm(bytes(self._ffi.buffer(data, frames * FRAME_BYTES)))
        except Exception:  # never raise into the audio thread
            log.debug("audio callback failed", exc_info=True)

    def start(self) -> None:
        if self._lib.ma_device_start(self._device._device) != self._lib.MA_SUCCESS:
            raise RuntimeError("could not start audio capture")
        self._device.running = True

    def close(self) -> None:
        self._device.close()


# ----- network -----
class _ControlProtocol(asyncio.DatagramProtocol):
    def __init__(self, stream: AudioStream) -> None:
        self.stream = stream

    def datagram_received(self, data: bytes, addr) -> None:
        if len(data) >= 8 and data[1] & 0x7F == RTP_RETRANSMIT_REQUEST:
            seq, count = struct.unpack(">HH", data[4:8])
            self.stream.retransmit(seq, count, addr)

    def error_received(self, exc) -> None:
        log.debug("audio control error: %s", exc)


class _DataProtocol(asyncio.DatagramProtocol):
    def __init__(self, stream: AudioStream) -> None:
        self.stream = stream

    def error_received(self, exc) -> None:  # e.g. ICMP port unreachable
        self.stream.send_error(exc)


class AudioStream:
    """Captures system audio and streams it on an already set-up mirroring RTSP session."""

    def __init__(self, rtsp, address: str, *, latency_ms: int = 90, codec: str = "auto", delay_ms: int = 0,
                 info: dict | None = None, telemetry=None, source_factory=LoopbackCapture) -> None:
        self.rtsp, self.address, self.telemetry = rtsp, address, telemetry
        self.latency = latency_frames(latency_ms)
        self.delay_frames = latency_frames(delay_ms)
        self.codec = pick_codec(info, codec)
        self._source_factory = source_factory
        self._source = None
        self._control = self._data = None
        self._sync_task: asyncio.Task | None = None
        self._backlog: OrderedDict[int, bytes] = OrderedDict()
        self.seq = int.from_bytes(os.urandom(2), "big")
        self.ssrc = getattr(rtsp, "session_id", None) or int.from_bytes(os.urandom(4), "big")
        self.packets = self.errors = 0

    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        self._control, _ = await loop.create_datagram_endpoint(lambda: _ControlProtocol(self),
                                                               local_addr=("0.0.0.0", 0))
        control_port = self._control.get_extra_info("socket").getsockname()[1]
        shk = os.urandom(32)
        from pyatv.support.http import decode_bplist_from_body

        resp = decode_bplist_from_body(await self.rtsp.setup(
            body=setup_body(self.codec, control_port, self.latency, shk, self.ssrc)))
        stream = resp["streams"][0]
        log.debug("audio SETUP: %s", stream)
        self._remote_control = (self.address, stream["controlPort"])
        self._data, _ = await loop.create_datagram_endpoint(lambda: _DataProtocol(self),
                                                            remote_addr=(self.address, stream["dataPort"]))
        self._sealer = AudioSealer(shk)
        now = timing.ntp_now()
        self._clock = Packetizer(now, int.from_bytes(os.urandom(4), "big"), self.delay_frames)

        def on_pcm(pcm: bytes) -> None:  # audio thread
            ntp = timing.ntp_now()
            try:
                loop.call_soon_threadsafe(self._on_pcm, pcm, ntp)
            except RuntimeError:  # loop closed while stopping
                pass

        self._source = self._source_factory(on_pcm)
        self._sync_task = asyncio.ensure_future(self._sync_loop())
        self._source.start()
        if self.telemetry:
            self.telemetry.audio_started()
        log.info("Audio: %s, data port %s, control port %s", self.codec, stream["dataPort"], stream["controlPort"])

    def _on_pcm(self, pcm: bytes, ntp: int) -> None:
        if not self._data or self._data.is_closing():
            return
        for ts, frames, first in self._clock.feed(pcm, ntp):
            packet = self._sealer.seal(rtp_header(self.seq, ts, self.ssrc, first), encode_payload(self.codec, frames))
            self._backlog[self.seq] = packet
            if len(self._backlog) > BACKLOG:
                self._backlog.popitem(last=False)
            self.seq = (self.seq + 1) & 0xFFFF
            try:
                self._data.sendto(packet)
            except OSError as exc:
                self.send_error(exc)
                continue
            self.packets += 1
            if self.telemetry:
                self.telemetry.audio_packet(len(packet))
        if self.telemetry:
            self.telemetry.audio_resyncs(self._clock.resyncs)

    def send_error(self, exc) -> None:
        self.errors += 1
        if self.telemetry:
            self.telemetry.audio_error()
        if self.errors in (1, 10, 100) or self.errors % 1000 == 0:
            log.warning("audio send failed (%d so far): %s", self.errors, exc)

    def retransmit(self, seq: int, count: int, addr) -> None:
        for s in range(seq, seq + min(count, 64)):
            packet = self._backlog.get(s & 0xFFFF)
            if packet and self._control:
                self._control.sendto(bytes([0x80, RTP_RETRANSMIT_REPLY]) + struct.pack(">H", s & 0xFFFF) + packet,
                                     addr)
        if self.telemetry:
            self.telemetry.audio_retransmit(count)

    async def _sync_loop(self) -> None:
        first = True
        while True:
            now = timing.ntp_now()
            if self._control:
                self._control.sendto(sync_packet(self._clock.wall_rtp(now), now, self.latency, first),
                                     self._remote_control)
            first = False
            await asyncio.sleep(1)

    async def stop(self) -> None:
        if self._source:
            try:
                self._source.close()
            except Exception:
                log.debug("closing audio capture failed", exc_info=True)
            self._source = None
        if self._sync_task:
            self._sync_task.cancel()
        for transport in (self._data, self._control):
            if transport:
                transport.close()
        self._data = self._control = None
