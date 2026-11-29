import json

from airmirror.telemetry import Telemetry


def test_tick_writes_summary_with_ffmpeg_progress_and_black_frames(tmp_path):
    path = tmp_path / "t.jsonl"
    t = Telemetry(path, target_fps=30)
    t.frame(1000, True, 0.002)
    t.frame(500, False, 0.010)
    for line in ["fps=29.97", "dup_frames=3", "drop_frames=1", "speed=0.98x", "progress=continue",
                 "[Parsed_blackdetect_3 @ 0000] [info] black_start:1.2 black_end:1.3 black_duration:0.1"]:
        t.stderr_line(line + "\n")
    record = t.tick()
    t.close()
    assert record["idr"] == 1 and record["drain_ms_max"] == 10.0
    assert record["enc_fps"] == "29.97" and record["dup"] == "3" and record["drop"] == "1"
    assert record["black"] == [0.1]
    assert json.loads(path.read_text().splitlines()[0])["kbps"] == record["kbps"]


def test_stderr_tail_keeps_messages_not_progress():
    t = Telemetry(None, 30)
    t.stderr_line("frame=10\n")
    t.stderr_line("Failed to capture frame\n")
    assert list(t.stderr_tail) == ["Failed to capture frame"]
