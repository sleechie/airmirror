"""Live watcher for AirMirror debug telemetry: prints one line per problem worth acting on.

    python tools/watch.py            # follow telemetry.jsonl, airmirror.log, game logs and the system

Turn on telemetry first with `"debug": true` in %APPDATA%/airmirror/config.json and restart the tray app.
Each output line starts with a tag: LAG, STALL, NET, ENCODER, FLICKER, FFMPEG, ERROR, GAME, WIFI, CPU, GPU,
SESSION or OK (a periodic all-clear summary). Repeats of a tag are throttled.
"""
from __future__ import annotations

import glob
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

CONFIG_DIR = Path(os.environ.get("APPDATA", Path.home())) / "airmirror"
TELEMETRY = CONFIG_DIR / "telemetry.jsonl"
APP_LOG = CONFIG_DIR / "airmirror.log"
GAME_LOG_GLOBS = [
    str(Path.home() / "AppData/LocalLow/Jackbox*/**/Player.log"),
    str(Path.home() / "AppData/LocalLow/*/*/Player.log"),
]

THROTTLE = {"FLICKER": 5, "ERROR": 5, "SESSION": 0}
DEFAULT_THROTTLE = 15
SUMMARY_EVERY = 120

_last: dict[str, float] = {}
_lock = threading.Lock()


def emit(tag: str, msg: str) -> None:
    now = time.monotonic()
    with _lock:
        if now - _last.get(tag, -1e9) < THROTTLE.get(tag, DEFAULT_THROTTLE):
            return
        _last[tag] = now
        print(f"{time.strftime('%H:%M:%S')} {tag}: {msg}", flush=True)


class Tail:
    """Follow a file from its current end, surviving truncation and late creation."""

    def __init__(self, path: Path, from_start: bool = False) -> None:
        self.path = path
        self.pos = 0 if from_start or not path.exists() else path.stat().st_size

    def lines(self) -> list[str]:
        try:
            size = self.path.stat().st_size
        except OSError:
            return []
        if size < self.pos:
            self.pos = 0
        if size == self.pos:
            return []
        with self.path.open("r", encoding="utf-8", errors="replace") as f:
            f.seek(self.pos)
            data = f.read()
            self.pos = f.tell()
        return data.splitlines()


class TelemetryRules:
    def __init__(self) -> None:
        self.low_fps_streak = 0
        self.windows = 0
        self.last_drop = 0
        self.window_stats: list[dict] = []
        self.last_summary = time.monotonic()
        self.live = False

    def handle(self, rec: dict) -> None:
        if "event" in rec:
            self.event(rec)
            return
        self.live = True
        self.windows += 1
        self.window_stats.append(rec)
        target = rec.get("target_fps", 30)
        warm = self.windows > 3  # FFmpeg and the TV take a moment to settle

        if rec["black"]:
            emit("FLICKER", f"near-black frames on the captured screen for {rec['black']} s "
                            f"(capture lost the game or the screen blanked)")
        if warm and rec["fps"] < 0.85 * target:
            self.low_fps_streak += 1
            if self.low_fps_streak >= 2:
                cause = self.cause(rec)
                emit("LAG", f"sending {rec['fps']} fps (target {target}); {cause}")
        else:
            self.low_fps_streak = 0
        if warm and rec["gap_ms_max"] > 250:
            emit("STALL", f"no frame for {rec['gap_ms_max']:.0f} ms; {self.cause(rec)}")
        if rec["drain_ms_max"] > 80:
            emit("NET", f"socket backpressure {rec['drain_ms_max']:.0f} ms max "
                        f"(avg {rec['drain_ms_avg']} ms) at {rec['kbps']} kbps; TV or Wi-Fi can't keep up")
        speed = _num(rec.get("speed"))
        if warm and speed is not None and speed < 0.9:
            emit("ENCODER", f"FFmpeg running at {speed}x real time (enc {rec.get('enc_fps')} fps); "
                            f"capture or encoder is starved")
        drop = int(_num(rec.get("drop")) or 0)
        if drop > self.last_drop:
            emit("ENCODER", f"FFmpeg dropped {drop - self.last_drop} frames (total {drop})")
        self.last_drop = drop
        if "audio_pps" in rec:
            if rec["audio_err"]:
                emit("AUDIO", f"{rec['audio_err']} audio send errors this second (TV not taking audio packets?)")
            if warm and rec["audio_pps"] < 100:
                emit("AUDIO", f"only {rec['audio_pps']} audio packets/s (expect ~125); capture paused or silent")

        if time.monotonic() - self.last_summary > SUMMARY_EVERY and self.window_stats:
            s = self.window_stats
            emit("OK", f"last {len(s)}s: fps avg {sum(r['fps'] for r in s) / len(s):.1f} "
                       f"min {min(r['fps'] for r in s)}, drain max {max(r['drain_ms_max'] for r in s):.0f} ms, "
                       f"gap max {max(r['gap_ms_max'] for r in s):.0f} ms, "
                       f"kbps avg {sum(r['kbps'] for r in s) / len(s):.0f}")
            self.window_stats = []
            self.last_summary = time.monotonic()

    @staticmethod
    def cause(rec: dict) -> str:
        if rec["drain_ms_max"] > 50:
            return f"network backpressure ({rec['drain_ms_max']:.0f} ms drain)"
        speed = _num(rec.get("speed"))
        if speed is not None and speed < 0.95:
            return f"encoder/capture slow ({speed}x)"
        return "frames not arriving from capture (game or GPU busy?)"

    def event(self, rec: dict) -> None:
        kind = rec["event"]
        if kind == "start":
            self.__init__()
            emit("SESSION", f"mirroring started: {rec.get('receiver')} via {rec.get('encoder')} "
                            f"{rec.get('width')}x{rec.get('height')}@{rec.get('fps')} {rec.get('bitrate')}")
        elif kind == "stop":
            self.live = False
            emit("SESSION", f"mirroring stopped after {rec.get('frames')} frames")
        elif kind == "feedback_failed":
            emit("NET", f"TV stopped answering feedback: {rec.get('error')}")
        elif kind == "audio_failed":
            emit("AUDIO", f"audio stream not set up, video only: {rec.get('error')}")


def _num(value) -> float | None:
    if value is None:
        return None
    m = re.search(r"[\d.]+", str(value))
    return float(m.group()) if m else None


APP_PATTERNS = [
    (re.compile(r"Traceback|mirroring failed|pairing failed|Exception", re.I), "ERROR"),
    (re.compile(r"Receiver closed the connection|FFmpeg stopped", re.I), "ERROR"),
    (re.compile(r"ffmpeg: "), "FFMPEG"),
]
SYSTEM_PROBE = (
    "(Get-CimInstance Win32_Processor | Measure-Object LoadPercentage -Average).Average;"
    "netsh wlan show interfaces | Select-String '^\\s+(Signal|Receive rate|Transmit rate)'"
)
GAME_PATTERN = re.compile(r"exception|error|crash|out of memory|d3d11|device removed|fail", re.I)


def system_sampler(rules: TelemetryRules) -> None:
    nvsmi = shutil.which("nvidia-smi")
    cpu_hot = 0
    while True:
        if rules.live:
            try:
                out = subprocess.run(["powershell", "-NoProfile", "-Command", SYSTEM_PROBE],
                                     capture_output=True, text=True, timeout=15).stdout
                lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
                cpu = _num(lines[0]) if lines else None
                cpu_hot = cpu_hot + 1 if cpu is not None and cpu > 90 else 0
                if cpu_hot >= 3:
                    emit("CPU", f"CPU at {cpu:.0f}% for 15s+; encoder and game are fighting for it")
                wifi = {ln.split(":")[0].strip(): ln.split(":", 1)[1].strip() for ln in lines[1:] if ":" in ln}
                signal = _num(wifi.get("Signal"))
                if signal is not None and signal < 60:
                    emit("WIFI", f"Wi-Fi signal {signal:.0f}% (rx {wifi.get('Receive rate (Mbps)')} / "
                                 f"tx {wifi.get('Transmit rate (Mbps)')} Mbps); expect stutter")
            except Exception as exc:
                emit("ERROR", f"system sampler failed: {exc}")
            if nvsmi:
                try:
                    gpu = subprocess.run([nvsmi, "--query-gpu=utilization.gpu,utilization.encoder",
                                          "--format=csv,noheader,nounits"],
                                         capture_output=True, text=True, timeout=10).stdout.split(",")
                    util, enc = float(gpu[0]), float(gpu[1])
                    if util > 95:
                        emit("GPU", f"NVIDIA GPU at {util:.0f}% (encoder {enc:.0f}%); game may starve the encoder")
                except Exception:
                    pass
        time.sleep(5)


def main() -> int:
    print(f"watching {TELEMETRY}, {APP_LOG} and game logs (Ctrl+C to stop)", flush=True)
    rules = TelemetryRules()
    telemetry, app = Tail(TELEMETRY), Tail(APP_LOG)
    game_tails: dict[str, Tail] = {}
    threading.Thread(target=system_sampler, args=(rules,), daemon=True).start()
    last_scan = 0.0
    while True:
        for line in telemetry.lines():
            try:
                rules.handle(json.loads(line))
            except (ValueError, KeyError) as exc:
                emit("ERROR", f"bad telemetry line ({exc}): {line[:120]}")
        for line in app.lines():
            for pattern, tag in APP_PATTERNS:
                if pattern.search(line):
                    emit(tag, line[24:].strip() if line[:4].isdigit() else line.strip())
                    break
        if time.monotonic() - last_scan > 10:
            last_scan = time.monotonic()
            for pattern in GAME_LOG_GLOBS:
                for path in glob.glob(pattern, recursive=True):
                    if path not in game_tails and time.time() - os.path.getmtime(path) < 3600:
                        game_tails[path] = Tail(Path(path))
        for path, tail in game_tails.items():
            for line in tail.lines():
                if GAME_PATTERN.search(line):
                    emit("GAME", f"{Path(path).parent.name}: {line.strip()[:200]}")
        time.sleep(0.5)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(0)
