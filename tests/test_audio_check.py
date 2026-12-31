# -*- coding: utf-8 -*-
"""成片音轨门禁测试：实测有声/无声/静音/中文路径/CLI 退出码/接入链路。"""
import json
import subprocess

import pytest

from viralpipe import audio_check as AC
from viralpipe import cli
from viralpipe.narration import _ffmpeg_exe


def _make_video(path, seconds=1.2, silent=False):
    """生成真实测试视频：正常正弦音轨或数字静音轨（可选无音轨）。"""
    cmd = [_ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y",
           "-f", "lavfi", "-i", f"testsrc=size=320x180:rate=12:duration={seconds}"]
    if silent is not False:
        if silent is None:
            audio = None  # 无音轨
        else:
            audio = f"anullsrc=r=16000:cl=mono:d={seconds}"
    else:
        audio = f"sine=frequency=440:duration={seconds}"
    if audio is not None:
        cmd += ["-f", "lavfi", "-i", audio, "-map", "0:v:0", "-map", "1:a:0",
                "-c:v", "libx264", "-c:a", "aac", "-shortest"]
    else:
        cmd += ["-map", "0:v:0", "-c:v", "libx264"]
    cmd += ["-pix_fmt", "yuv420p", str(path)]
    subprocess.run(cmd, check=True, capture_output=True)
    return path


def test_check_video_audio_pass(tmp_path):
    """正常有声成片：音轨存在、电平达标、音画同步、门禁 PASS。"""
    v = _make_video(tmp_path / "ok.mp4")
    rec = AC.check_video_audio(v)
    assert rec["ok"] and rec["stream"]["codec"] == "aac"
    assert rec["level"]["mean_db"] is not None and rec["level"]["mean_db"] > -42.0
    assert rec["level"]["max_db"] is not None and rec["sync_delta_sec"] is not None
    assert rec["sync_delta_sec"] <= 0.5
    assert rec["errors"] == []


def test_check_video_audio_missing_track(tmp_path):
    """无音轨成片：报 audio_track_missing 并 FAIL。"""
    v = _make_video(tmp_path / "noaudio.mp4", silent=None)
    rec = AC.check_video_audio(v)
    assert not rec["ok"] and rec["stream"]["codec"] is None
    assert any(e["code"] == "audio_track_missing" for e in rec["errors"])


def test_check_video_audio_silent(tmp_path):
    """数字静音轨：报 audio_silent 并 FAIL（音轨存在却没声音）。"""
    v = _make_video(tmp_path / "silent.mp4", silent=True)
    rec = AC.check_video_audio(v)
    assert not rec["ok"] and rec["stream"]["codec"] == "aac"
    assert any(e["code"] == "audio_silent" for e in rec["errors"])


def test_assert_audio_ok_raises(tmp_path):
    """门禁断言：无声成片直接抛 ValueError，阻止流出。"""
    v = _make_video(tmp_path / "silent.mp4", silent=True)
    with pytest.raises(ValueError, match="audio_silent"):
        AC.assert_audio_ok(v)
    ok = _make_video(tmp_path / "ok.mp4")
    assert AC.assert_audio_ok(ok)["ok"]


def test_resolve_limits_validation():
    """阈值合并与非法键/区间拦截。"""
    lim = AC.resolve_limits({"min_mean_db": -30.0})
    assert lim["min_mean_db"] == -30.0 and lim["min_max_db"] == AC.AUDIO_LIMITS["min_max_db"]
    with pytest.raises(ValueError, match="未知音轨阈值键"):
        AC.resolve_limits({"bad_key": 1})
    with pytest.raises(ValueError, match="min_mean_db"):
        AC.resolve_limits({"min_mean_db": 0.0, "min_max_db": -10.0})
    with pytest.raises(ValueError, match="max_silence_ratio"):
        AC.resolve_limits({"max_silence_ratio": 1.5})


def test_report_and_dump(tmp_path):
    """文本/JSON 回执落盘与中文路径兼容。"""
    (tmp_path / "中文目录").mkdir(parents=True, exist_ok=True)
    v = _make_video(tmp_path / "中文目录" / "有声成片.mp4")
    rec = AC.check_video_audio(v)
    assert rec["ok"]
    txt = AC.format_report(rec)
    assert "PASS" in txt and "aac" in txt and "mean=" in txt
    j = AC.dump_report(rec, tmp_path / "r.json")
    t = AC.dump_report(rec, tmp_path / "r.txt")
    assert json.loads(j.read_text(encoding="utf-8"))["ok"] is True
    assert "成片音轨门禁回执" in t.read_text(encoding="utf-8")


def test_cli_audio_check_exit_codes(tmp_path):
    """CLI audio-check：有声 0 / 无声 1 / 参数错误 2，并落盘回执。"""
    ok = _make_video(tmp_path / "ok.mp4")
    bad = _make_video(tmp_path / "bad.mp4", silent=True)
    out = tmp_path / "audio_qc.json"
    assert cli.main(["audio-check", "--video", str(ok), "--out", str(out)]) == 0
    assert json.loads(out.read_text(encoding="utf-8"))["ok"] is True
    assert cli.main(["audio-check", "--video", str(bad)]) == 1
    assert cli.main(["audio-check", "--video", str(tmp_path / "nope.mp4")]) == 2


def test_avatar_gate_blocks_silent_video(tmp_path):
    """接入验证：avatar 叠加遇到静音成片时门禁拦截，不输出无声成品。"""
    from PIL import Image
    from viralpipe import avatar as AV
    v = _make_video(tmp_path / "silent.mp4", silent=True)
    photo = tmp_path / "p.png"
    Image.new("RGB", (120, 160), (220, 180, 150)).save(photo)
    dst = tmp_path / "out.mp4"
    with pytest.raises(ValueError, match="audio_silent"):
        AV.overlay_avatar(v, photo, dst)
    assert not dst.exists()
