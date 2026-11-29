"""Debug telemetry: one JSON line per second describing the mirroring pipeline.

Turn it on with `"debug": true` in config.json, `AIRMIRROR_DEBUG=1`, or `airmirror mirror --debug`.
Lines go to telemetry.jsonl next to airmirror.log, so a watcher can spot lag, stalls and flicker live.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from collections import deque
from datetime import datetime
from pathlib import Path

log = logging.getLogger(__name__)

PROGRESS_RE = re.compile(r"^[a-z0-9_]+=")
BLACK_RE = re.compile(r"black_start:(\S+) black_end:(\S+) black_duration:(\S+)")
PROGRESS_KEYS = {"fps": "enc_fps", "dup_frames": "dup", "drop_frames": "drop", "speed": "speed",
                 "bitrate": "enc_bitrate"}


def debug_enabled() -> bool:
    if os.environ.get("AIRMIRROR_DEBUG", "").lower() in ("1", "true", "yes"):
        return True
    from .receivers import load_settings

    return bool(load_settings().get("debug"))


def telemetry_path() -> Path:
    from .receivers import CONFIG_DIR

    return CONFIG_DIR / "telemetry.jsonl"


class Telemetry:
    """Collects per-frame and FFmpeg stats and writes a summary line every second (when a path is given)."""

    def __init__(self, path: Path | None, target_fps: int) -> None:
        self.target_fps = target_fps
        self._file = None
        if path:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._file = path.open("a", encoding="utf-8", buffering=1)
        self.stderr_tail: deque[str] = deque(maxlen=20)
        self._progress: dict[str, str] = {}
        self._black: list[float] = []
        self._last_frame: float | None = None
        self._audio = False
        self._audio_resyncs = 0
        self._reset(time.monotonic())

    def _reset(self, now: float) -> None:
        self._window = now
        self._frames = self._bytes = self._idr = 0
        self._drain_max = self._drain_sum = self._gap_max = 0.0
        self._audio_packets = self._audio_bytes = self._audio_errors = self._audio_rtx = 0

    # ----- inputs -----
    def frame(self, nbytes: int, idr: bool, drain_s: float) -> None:
        now = time.monotonic()
        if self._last_frame is not None:
            self._gap_max = max(self._gap_max, now - self._last_frame)
        self._last_frame = now
        self._frames += 1
        self._bytes += nbytes
        self._idr += idr
        self._drain_max = max(self._drain_max, drain_s)
        self._drain_sum += drain_s

    def audio_started(self) -> None:
        self._audio = True

    def audio_packet(self, nbytes: int) -> None:
        self._audio_packets += 1
        self._audio_bytes += nbytes

    def audio_error(self) -> None:
        self._audio_errors += 1

    def audio_retransmit(self, count: int) -> None:
        self._audio_rtx += count

    def audio_resyncs(self, total: int) -> None:
        self._audio_resyncs = total

    def stderr_line(self, line: str) -> None:
        line = line.rstrip()
        if not line:
            return
        if PROGRESS_RE.match(line):  # -progress output: key=value (speed is padded with spaces)
            key, value = line.split("=", 1)
            self._progress[key] = value.strip()
            return
        self.stderr_tail.append(line)
        match = BLACK_RE.search(line)
        if match:
            self._black.append(round(float(match.group(3)), 3))
            log.info("ffmpeg black frames for %ss", match.group(3))
        elif any(tag in line for tag in ("[warning]", "[error]", "[fatal]")) or "[" not in line:
            log.warning("ffmpeg: %s", line)
        else:
            log.debug("ffmpeg: %s", line)

    # ----- output -----
    def tick(self) -> dict:
        """Write the summary for the window that just ended. Call about once a second."""
        now = time.monotonic()
        elapsed = max(now - self._window, 1e-3)
        gap = self._gap_max
        if self._last_frame is not None:
            gap = max(gap, now - self._last_frame)  # a stall with no frames at all still counts
        record = {
            "t": datetime.now().isoformat(timespec="milliseconds"),
            "fps": round(self._frames / elapsed, 1),
            "target_fps": self.target_fps,
            "kbps": round(self._bytes * 8 / elapsed / 1000),
            "idr": self._idr,
            "drain_ms_max": round(self._drain_max * 1000, 1),
            "drain_ms_avg": round(self._drain_sum / self._frames * 1000, 2) if self._frames else 0,
            "gap_ms_max": round(gap * 1000, 1),
            "black": self._black,
        }
        for key, name in PROGRESS_KEYS.items():
            if key in self._progress:
                record[name] = self._progress[key]
        if self._audio:
            record.update(audio_pps=round(self._audio_packets / elapsed, 1),
                          audio_kbps=round(self._audio_bytes * 8 / elapsed / 1000), audio_err=self._audio_errors,
                          audio_rtx=self._audio_rtx, audio_resyncs=self._audio_resyncs)
        self._black = []
        self._reset(now)
        if self._file:
            self._file.write(json.dumps(record) + "\n")
        return record

    def event(self, kind: str, **fields) -> None:
        if self._file:
            self._file.write(json.dumps({"t": datetime.now().isoformat(timespec="milliseconds"),
                                         "event": kind, **fields}) + "\n")

    def close(self) -> None:
        if self._file:
            self._file.close()
            self._file = None
