# -*- coding: utf-8 -*-
"""混音封装回视频测试（阶段 19）：视频流不重编码 + 音画时长验收 + 失败不覆盖旧成品。"""
import json  # 反解 CLI 回执
import subprocess  # 生成真实迷你视频夹具
from pathlib import Path  # 路径比较

import pytest  # 测试框架

import viralpipe.mixing as MX  # 被测模块
from viralpipe.cli import main as cli_main  # CLI 退出码契约
from viralpipe.narration import _ffmpeg_exe  # 复用 ffmpeg 二进制探测


def _make_video(path: Path, seconds=1.2, with_video=True):
    """ffmpeg 生成真实测试视频：默认 testsrc 画面 + 300Hz 音轨。"""
    cmd = [_ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
           "-i", f"testsrc=size=160x90:rate=10:duration={seconds}", "-f", "lavfi",
           "-i", f"sine=frequency=300:duration={seconds}"]
    if not with_video:
        cmd = [_ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
               "-i", f"sine=duration={seconds}", "-c:a", "aac", str(path)]
        subprocess.run(cmd, check=True, capture_output=True)
        return path
    cmd += ["-map", "0:v:0", "-map", "1:a:0", "-c:v", "libx264", "-c:a", "aac",
            "-pix_fmt", "yuv420p", "-shortest", str(path)]
    subprocess.run(cmd, check=True, capture_output=True)
    return path


def _video_hash(path):
    """对编码后的视频载荷做 sha256：封装前后相同即证明没有重编码。"""
    p = subprocess.run([_ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-i", str(path),
                        "-map", "0:v:0", "-c", "copy", "-f", "hash", "-hash", "sha256", "-"],
                       check=True, capture_output=True)
    return p.stdout.decode().strip()


def test_mux_copies_video_and_receipt(tmp_path):
    """真实封装：视频载荷哈希不变，AAC 音轨存在，回执 PASS。"""
    video = _make_video(tmp_path / "in.mp4")
    audio = tmp_path / "mix.wav"
    # 直接复用原视频音轨作为已验收混音，避免额外编码变量
    subprocess.run([_ffmpeg_exe(), "-y", "-i", str(video), "-vn", "-c:a", "pcm_s16le", str(audio)],
                   check=True, capture_output=True)
    before = _video_hash(video)
    dst = tmp_path / "out.mp4"
    rec = MX.mux_file(video, audio, dst)
    assert rec["ok"] and rec["kind"] == "mux" and rec["schema"] == MX.MUX_SCHEMA
    assert rec["streams"]["video"] == "copy" and rec["streams"]["audio"] == "aac"
    assert _video_hash(dst) == before
    assert rec["checks"]["video_copied"] and rec["checks"]["audio_encoded"]
    assert "原样拷贝" in MX.format_report(rec) and "结论: PASS" in MX.format_report(rec)


def test_mux_short_audio_warns_and_shortest(tmp_path):
    """短音轨允许封装但警告音画漂移，成品按 shortest 不拖长。"""
    video = _make_video(tmp_path / "in.mp4", seconds=2.0)
    audio = tmp_path / "short.wav"
    subprocess.run([_ffmpeg_exe(), "-y", "-f", "lavfi", "-i", "sine=duration=0.5", str(audio)],
                   check=True, capture_output=True)
    rec = MX.mux_file(video, audio, tmp_path / "out.mp4", tolerance_sec=0.1)
    assert rec["ok"] and rec["checks"]["audio_video_ok"] is False
    assert any(w["code"] == "audio_video_drift" for w in rec["warnings"])


def test_mux_rejects_bad_inputs(tmp_path):
    """缺失文件、路径冲突、容器不支持、无视频流、非法容差均明确报错。"""
    video = _make_video(tmp_path / "in.mp4")
    with pytest.raises(ValueError, match="原视频不存在"):
        MX.mux_file(tmp_path / "no.mp4", video, tmp_path / "o.mp4")
    with pytest.raises(ValueError, match="不能与原视频"):
        MX.mux_file(video, video, video)
    with pytest.raises(ValueError, match="不支持的输出格式"):
        MX.mux_file(video, video, tmp_path / "o.mov")
    with pytest.raises(ValueError, match="没有可读取的视频流"):
        MX.mux_file(_make_video(tmp_path / "audio.mp4", with_video=False), video, tmp_path / "o.mp4")
    with pytest.raises(ValueError, match="容差必须大于"):
        MX.mux_file(video, video, tmp_path / "o.mp4", tolerance_sec=0)


def test_mux_failure_keeps_existing_destination(tmp_path, monkeypatch):
    """渲染失败时目标旧成品一字节不动，临时件被清理。"""
    video = _make_video(tmp_path / "in.mp4")
    dst = tmp_path / "out.mp4"
    dst.write_bytes(b"old-good-file")
    # _probe_streams 保留真实探测，只让带滤镜/映射参数的封装命令失败
    real_run = subprocess.run
    def fake(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 1, b"", b"bad") if "-map" in cmd else real_run(cmd, **kwargs)
    monkeypatch.setattr(MX.subprocess, "run", fake)
    with pytest.raises(ValueError, match="封装回视频失败"):
        MX.mux_file(video, video, dst)
    assert dst.read_bytes() == b"old-good-file"
    assert not list(tmp_path.glob(".*mux-tmp*"))


def test_cli_mux_exit_codes(tmp_path):
    """CLI：合格 0，参数错 2，并落 JSON 回执。"""
    video = _make_video(tmp_path / "in.mp4")
    dst, report = tmp_path / "out.mp4", tmp_path / "r.json"
    assert cli_main(["mux-video", "--video", str(video), "--audio", str(video),
                     "--out-file", str(dst), "--out", str(report)]) == 0
    assert json.loads(report.read_text(encoding="utf-8"))["ok"] is True
    assert cli_main(["mux-video", "--video", str(video), "--audio", str(video),
                     "--out-file", str(tmp_path / "bad.mov")]) == 2
