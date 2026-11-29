import asyncio
import math
import plistlib
import shutil
import struct
import subprocess
import sys
import types

import pytest
from pyatv.protocols.raop import timing
from pyatv.protocols.raop.packets import AudioPacketHeader, SyncPacket
from pyatv.protocols.raop.protocols import StreamContext
from pyatv.protocols.raop.protocols.airplayv2 import AirPlayV2
from pyatv.support.chacha20 import Chacha20Cipher8byteNonce

from airmirror import audio
from airmirror.telemetry import Telemetry

KEY = bytes(range(32))


def tone(frames: int, start: int = 0) -> bytes:
    """Little-endian s16 stereo: a 440 Hz sine on the left, its negation on the right."""
    samples = []
    for i in range(start, start + frames):
        v = int(12000 * math.sin(2 * math.pi * 440 * i / audio.SAMPLE_RATE))
        samples += [v, -v]
    return struct.pack(f"<{len(samples)}h", *samples)


def pyatv_packets(headers_and_payloads):
    """Packets exactly as pyatv's AirPlay 2 audio sender builds them."""
    sent = []
    sender = AirPlayV2(StreamContext(), rtsp=None)
    sender._cipher = Chacha20Cipher8byteNonce(KEY, KEY)
    transport = types.SimpleNamespace(sendto=sent.append)
    for header, payload in headers_and_payloads:
        asyncio.run(sender.send_audio_packet(transport, header, payload))
    return sent


def test_sealed_packets_match_pyatv_byte_for_byte():
    sealer = audio.AudioSealer(KEY)
    frames = [(audio.rtp_header(65535 + i, 4294967000 + i * 352, 0xDEADBEEF, first=i == 0),
               audio.to_big_endian(tone(352, i * 352))) for i in range(3)]
    ours = [sealer.seal(h, p) for h, p in frames]
    assert ours == pyatv_packets(frames)


def test_sealed_packet_decrypts_with_pyatv_cipher():
    payload = audio.to_big_endian(tone(352))
    packet = audio.AudioSealer(KEY).seal(audio.rtp_header(1, 2, 3), payload)
    header, body, nonce = packet[:12], packet[12:-8], packet[-8:]
    assert Chacha20Cipher8byteNonce(KEY, KEY).decrypt(body, nonce=nonce, aad=header[4:12]) == payload
    assert len(packet) == 12 + len(payload) + 16 + 8 <= 1472  # one UDP datagram on Ethernet


def test_rtp_and_sync_headers_match_pyatv_packet_definitions():
    assert audio.rtp_header(7, 1000, 42) == AudioPacketHeader.encode(0x80, 0x60, 7, 1000, 42)
    assert audio.rtp_header(7, 2**32 + 5, 42, first=True) == AudioPacketHeader.encode(0x80, 0xE0, 7, 5, 42)
    ntp = timing.ntp_now()
    sec, frac = timing.ntp2parts(ntp)
    assert audio.sync_packet(50000, ntp, 3969, first=True) == SyncPacket.encode(
        0x90, 0xD4, 7, 50000 - 3969, sec, frac, 50000)


def test_setup_body_is_a_type_96_stream_like_pyatv_sends():
    body = audio.setup_body("pcm", 50123, audio.latency_frames(90), KEY, 1234)
    (stream,) = body["streams"]
    assert stream["type"] == 96 and stream["ct"] == 1 and stream["audioFormat"] == 0x800
    assert stream["spf"] == 352 and stream["sr"] == 44100 and stream["controlPort"] == 50123
    assert stream["shk"] == KEY and stream["streamConnectionID"] == 1234 and stream["usingScreen"] is True
    assert stream["latencyMin"] == 3969 <= stream["latencyMax"]
    alac = audio.setup_body("alac", 1, 1, KEY, 1)["streams"][0]
    assert (alac["ct"], alac["audioFormat"]) == (2, 0x40000)
    plistlib.dumps(body, fmt=plistlib.FMT_BINARY)  # RtspSession sends it as a binary plist


def test_pick_codec_follows_receiver_audio_formats():
    assert audio.pick_codec(None) == "pcm"
    assert audio.pick_codec({"audioFormats": [{"type": 96, "audioInputFormats": 0x40000}]}) == "alac"
    assert audio.pick_codec({"audioFormats": [{"type": 100, "audioInputFormats": 0},
                                              {"type": 96, "audioInputFormats": 0x1FFFFFC}]}) == "pcm"
    assert audio.pick_codec({"audioFormats": [{"type": 96, "audioInputFormats": 0}]}, "alac") == "alac"
    with pytest.raises(RuntimeError, match="no PCM or ALAC"):
        audio.pick_codec({"audioFormats": [{"type": 96, "audioInputFormats": 0x1000000}]})  # AAC-ELD only


def test_to_big_endian_swaps_each_sample():
    assert audio.to_big_endian(struct.pack("<hh", 0x1234, -2)) == struct.pack(">hh", 0x1234, -2)


def read_alac_verbatim(frame: bytes, frames: int) -> bytes:
    """Minimal ALAC bitstream reader for the escape (uncompressed) frames we send."""
    bits = int.from_bytes(frame, "big")
    total = len(frame) * 8
    pos = 0

    def take(n):
        nonlocal pos
        pos += n
        return (bits >> (total - pos)) & ((1 << n) - 1)

    assert take(3) == 1 and take(4) == 0 and take(12) == 0  # CPE, instance 0, unused
    assert (take(1), take(2), take(1)) == (0, 0, 1)  # not partial, no shift, escape
    samples = [take(16) for _ in range(frames * 2)]
    assert take(3) == 7  # ID_END
    assert total - pos < 8
    return b"".join(s.to_bytes(2, "big") for s in samples)


def test_alac_frame_holds_the_pcm_verbatim():
    pcm_be = audio.to_big_endian(tone(352))
    frame = audio.alac_frame(pcm_be)
    assert len(frame) == 1412
    assert read_alac_verbatim(frame, 352) == pcm_be


def caf_alac(packets: list[bytes], frames: int) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return kind + struct.pack(">q", len(data)) + data

    def varint(n: int) -> bytes:
        out = [n & 0x7F]
        while n := n >> 7:
            out.append(0x80 | (n & 0x7F))
        return bytes(reversed(out))

    desc = struct.pack(">d4sIIIII", 44100.0, b"alac", 1, 0, frames, 2, 0)
    kuki = struct.pack(">IBBBBBBHIII", frames, 0, 16, 40, 10, 14, 2, 255, 0, 0, 44100)
    pakt = struct.pack(">qqii", len(packets), len(packets) * frames, 0, 0) + b"".join(varint(len(p)) for p in packets)
    return (b"caff" + struct.pack(">HH", 1, 0) + chunk(b"desc", desc) + chunk(b"kuki", kuki)
            + chunk(b"pakt", pakt) + chunk(b"data", b"\x00\x00\x00\x00" + b"".join(packets)))


def find_ffmpeg():
    try:
        from airmirror.capture import find_ffmpeg

        return find_ffmpeg()
    except Exception:
        return shutil.which("ffmpeg")


@pytest.mark.skipif(not find_ffmpeg(), reason="needs FFmpeg")
def test_ffmpeg_alac_decoder_accepts_our_frames(tmp_path):
    pcm_be = [audio.to_big_endian(tone(352, i * 352)) for i in range(4)]
    path = tmp_path / "tone.caf"
    path.write_bytes(caf_alac([audio.alac_frame(p) for p in pcm_be], 352))
    decoded = subprocess.run([find_ffmpeg(), "-v", "error", "-i", str(path), "-f", "s16be", "-"],
                             capture_output=True, check=True).stdout
    assert decoded == b"".join(pcm_be)


NTP_PER_FRAME = audio.NTP_UNIT / audio.SAMPLE_RATE


def ntp_at(t0: int, frames: float) -> int:
    return t0 + int(frames * NTP_PER_FRAME)


def test_packetizer_cuts_10ms_chunks_into_continuous_352_frame_packets():
    t0 = timing.ntp_now()
    p = audio.Packetizer(t0, rtp0=2**32 - 1000)
    packets = []
    for i in range(1, 9):  # eight 441-frame callbacks, each arriving as its last sample is captured
        packets += p.feed(tone(441, (i - 1) * 441), ntp_at(t0, i * 441))
    assert len(packets) == 8 * 441 // 352
    stamps = [ts for ts, _, _ in packets]
    assert abs(stamps[0] - (2**32 - 1000)) <= 1  # NTP rounding
    assert all(stamps[i + 1] - stamps[i] == 352 for i in range(len(stamps) - 1))
    assert [first for _, _, first in packets] == [True] + [False] * (len(packets) - 1)
    assert b"".join(pcm for _, pcm, _ in packets) == tone(8 * 441)[:len(packets) * 352 * 4]
    assert p.resyncs == 0


def test_packetizer_tolerates_jitter_but_reanchors_after_a_gap():
    t0 = timing.ntp_now()
    p = audio.Packetizer(t0, rtp0=0)
    p.feed(tone(441), ntp_at(t0, 441))
    p.feed(tone(441), ntp_at(t0, 882 + 400))  # callback ~9 ms late: still the same timeline
    assert p.resyncs == 0
    late = ntp_at(t0, 882 + audio.SAMPLE_RATE)  # nothing played for a second, then capture resumes
    packets = p.feed(tone(441), late)
    assert p.resyncs == 1 and packets[0][2] is True
    assert packets[0][0] == p.wall_rtp(late) - 441


def test_samples_play_latency_after_capture_on_the_ntp_clock():
    """Sync packets map wall_rtp(now) - latency to now, so a sample captured at t plays at t + latency."""
    t0, latency = timing.ntp_now(), audio.latency_frames(90)
    p = audio.Packetizer(t0, rtp0=123456, delay_frames=audio.latency_frames(30))
    captured_end = ntp_at(t0, 352 * 10)
    ts = p.feed(tone(352), captured_end)[0][0]
    sync_now = ntp_at(t0, 352 * 12)
    rtp_less_latency = struct.unpack(">I", audio.sync_packet(p.wall_rtp(sync_now), sync_now, latency)[4:8])[0]
    plays_at = sync_now + (ts - rtp_less_latency) * NTP_PER_FRAME  # how a receiver applies the sync packet
    captured_start = ntp_at(t0, 352 * 9)
    assert abs(plays_at - captured_start - (latency + audio.latency_frames(30)) * NTP_PER_FRAME) < 2 * NTP_PER_FRAME


class FakeSource:
    def __init__(self, on_pcm):
        self.on_pcm, self.closed = on_pcm, False

    def start(self):
        pass

    def close(self):
        self.closed = True


class Receiver(asyncio.DatagramProtocol):
    def __init__(self):
        self.packets = asyncio.Queue()

    def datagram_received(self, data, addr):
        self.packets.put_nowait((data, addr))


async def run_stream_against_fake_receiver():
    loop = asyncio.get_running_loop()
    data_t, data_rx = await loop.create_datagram_endpoint(Receiver, local_addr=("127.0.0.1", 0))
    ctrl_t, ctrl_rx = await loop.create_datagram_endpoint(Receiver, local_addr=("127.0.0.1", 0))
    bodies = []

    async def setup(body):
        bodies.append(body)
        reply = {"streams": [{"type": 96, "dataPort": data_t.get_extra_info("sockname")[1],
                              "controlPort": ctrl_t.get_extra_info("sockname")[1]}]}
        return types.SimpleNamespace(body=plistlib.dumps(reply, fmt=plistlib.FMT_BINARY))

    rtsp = types.SimpleNamespace(setup=setup, session_id=0xCAFE)
    sources = []

    def make_source(on_pcm):
        sources.append(FakeSource(on_pcm))
        return sources[-1]

    telemetry = Telemetry(None, 30)
    stream = audio.AudioStream(rtsp, "127.0.0.1", telemetry=telemetry, source_factory=make_source)
    await stream.start()
    pcm = tone(441 * 4)
    for i in range(4):
        sources[0].on_pcm(pcm[i * 1764:(i + 1) * 1764])  # as the audio thread would
    received = [await asyncio.wait_for(data_rx.packets.get(), 2) for _ in range(len(pcm) // 1408)]
    sync, _ = await asyncio.wait_for(ctrl_rx.packets.get(), 2)
    # ask for the first packet again, as a receiver would after a loss
    first_seq = struct.unpack(">H", received[0][0][2:4])[0]
    our_control = ("127.0.0.1", stream._control.get_extra_info("sockname")[1])
    ctrl_t.sendto(struct.pack(">BBHHH", 0x80, 0xD5, 1, first_seq, 1), our_control)
    resent = sync
    while resent[1] != 0xD6:  # skip any further once-a-second sync packets
        resent, _ = await asyncio.wait_for(ctrl_rx.packets.get(), 2)
    record = telemetry.tick()
    await stream.stop()
    data_t.close()
    ctrl_t.close()
    return bodies, received, sync, resent, record, sources[0], pcm


def test_audio_stream_end_to_end_against_a_local_fake_receiver():
    bodies, received, sync, resent, record, source, pcm = asyncio.run(run_stream_against_fake_receiver())
    (setup,) = bodies[0]["streams"]
    shk = setup["shk"]
    cipher = Chacha20Cipher8byteNonce(shk, shk)
    payloads = []
    for packet, _ in received:
        header = AudioPacketHeader.decode(packet[:12])
        assert header.ssrc == 0xCAFE == setup["streamConnectionID"]
        payloads.append(cipher.decrypt(packet[12:-8], nonce=packet[-8:], aad=packet[4:12]))
    assert received[0][0][1] == 0xE0 and all(p[1] == 0x60 for p, _ in received[1:])
    assert b"".join(payloads) == audio.to_big_endian(pcm[:len(payloads) * 1408])
    assert sync[:4] == b"\x90\xd4\x00\x07"
    assert resent[:2] == b"\x80\xd6" and resent[4:] == received[0][0]
    assert record["audio_pps"] > 0 and record["audio_err"] == 0 and record["audio_rtx"] == 1
    assert source.closed


def test_telemetry_reports_audio_only_once_it_started():
    t = Telemetry(None, 30)
    assert "audio_pps" not in t.tick()
    t.audio_started()
    t.audio_packet(1444)
    t.audio_error()
    record = t.tick()
    assert record["audio_err"] == 1 and record["audio_pps"] > 0 and record["audio_kbps"] >= 0


def test_failed_audio_setup_leaves_video_running(caplog):
    from airmirror.session import MirrorOptions, MirrorSession

    async def setup(body):
        raise ConnectionError("SETUP refused")

    session = MirrorSession(types.SimpleNamespace(name="TV"), 1920, 1080, options=MirrorOptions())
    session._rtsp = types.SimpleNamespace(setup=setup, session_id=1)
    asyncio.run(session._start_audio("127.0.0.1", None))
    assert session.audio is None
    assert "mirroring video only" in caplog.text


def test_options_from_settings_reads_config_and_cli_overrides_win(monkeypatch):
    from airmirror import receivers, session

    monkeypatch.setattr(receivers, "load_settings", lambda: {"audio": False, "audio_delay_ms": 40, "other": 1})
    options = session.options_from_settings(fps=60, audio_codec=None)
    assert options.audio is False and options.audio_delay_ms == 40 and options.fps == 60
    assert options.audio_codec == "auto"
    assert session.options_from_settings(audio=True).audio is True
    monkeypatch.setattr(receivers, "load_settings", lambda: {})
    assert session.MirrorOptions().audio is True and session.options_from_settings().audio is True


@pytest.mark.skipif(sys.platform != "win32", reason="WASAPI loopback is Windows-only")
def test_loopback_capture_class_is_constructible_or_fails_cleanly():
    try:
        capture = audio.LoopbackCapture(lambda pcm: None)
    except RuntimeError:
        return  # no output device on this machine (e.g. CI)
    capture.close()
