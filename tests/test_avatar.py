# -*- coding: utf-8 -*-
"""照片角落出镜测试（阶段 20）：参数校验、照片裁切、音轨能量包络、逐帧动效与原子替换。"""
import json  # 校验 CLI 回执
import subprocess  # 生成真实迷你视频夹具
from pathlib import Path  # 路径操作

from PIL import Image  # 生成照片夹具
import pytest  # 测试框架

import viralpipe.avatar as AV  # 被测模块
from viralpipe.cli import main as cli_main  # CLI 退出码契约
from viralpipe.narration import _ffmpeg_exe  # 复用 ffmpeg 二进制探测


def _make_video(path: Path, seconds=1.2, speech=True):
    """生成真实测试视频：间歇音轨用于检验口型随能量起伏，静音轨用于检验闭合。"""
    audio = ("sine=frequency=440:duration=" + str(seconds) +
             ",volume='if(lt(mod(t,0.5),0.25),1,0.02)':eval=frame"
             if speech else "anullsrc=r=16000:cl=mono:d=" + str(seconds))
    cmd = [_ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y",
           "-f", "lavfi", "-i", f"testsrc=size=320x180:rate=12:duration={seconds}",
           "-f", "lavfi", "-i", audio, "-map", "0:v:0", "-map", "1:a:0",
           "-c:v", "libx264", "-c:a", "aac", "-pix_fmt", "yuv420p", "-shortest", str(path)]
    subprocess.run(cmd, check=True, capture_output=True)
    return path


def _make_photo(path: Path, w=300, h=420):
    """生成竖版测试照片：白底 + 居中色块，用于检验裁切焦点。"""
    im = Image.new("RGB", (w, h), (255, 255, 255))
    from PIL import ImageDraw
    ImageDraw.Draw(im).ellipse((w * 0.25, h * 0.15, w * 0.75, h * 0.65), fill=(220, 170, 140))
    im.save(path)
    return path


def test_resolve_avatar_options_defaults_and_validation():
    """默认值合法，非法枚举/越界/未知键均明确报错。"""
    o = AV.resolve_avatar_options()
    assert o["corner"] == "top_right" and o["mode"] == "mouth" and o["fps"] == 12
    assert AV.resolve_avatar_options({"corner": "bottom_left", "fps": 20})["fps"] == 20
    with pytest.raises(ValueError, match="角落须为"):
        AV.resolve_avatar_options({"corner": "center"})
    with pytest.raises(ValueError, match="未知头像参数"):
        AV.resolve_avatar_options({"unknown": 1})
    with pytest.raises(ValueError, match="超出合法区间"):
        AV.resolve_avatar_options({"mouth_y": 2.0})


def test_load_photo_crop_and_errors(tmp_path):
    """竖照按焦点裁成正方形；损坏/过小/不存在分别报错。"""
    p = _make_photo(tmp_path / "face.png")
    im = AV.load_photo(p, size=128, face_focus_y=0.32)
    assert im.size == (128, 128)
    tiny = tmp_path / "tiny.png"
    Image.new("RGB", (16, 16)).save(tiny)
    with pytest.raises(ValueError, match="尺寸过小"):
        AV.load_photo(tiny)
    bad = tmp_path / "bad.png"
    bad.write_text("not an image", encoding="utf-8")
    with pytest.raises(ValueError, match="照片无法解析"):
        AV.load_photo(bad)
    with pytest.raises(ValueError, match="照片不存在"):
        AV.load_photo(tmp_path / "none.png")


def test_audio_envelope_tracks_speech_and_silence(tmp_path):
    """间歇音轨能量有明显起伏；静音轨能量为 0。"""
    v = _make_video(tmp_path / "speech.mp4", seconds=1.5, speech=True)
    env = AV.audio_envelope(v, fps=12)
    assert len(env) >= 12
    assert max(env) > 0.4 and min(env) < 0.2
    s = _make_video(tmp_path / "silent.mp4", seconds=1.0, speech=False)
    silent = AV.audio_envelope(s, fps=12)
    assert max(silent) < 0.02


def test_render_avatar_frames_motion(tmp_path):
    """逐帧 PNG 数量与包络一致，且说话帧与静音帧确实不同（照片在动）。"""
    p = _make_photo(tmp_path / "face.png")
    env = [0.0, 0.1, 0.5, 0.9, 0.3, 0.0]
    frames = AV.render_avatar_frames(p, env, tmp_path / "frames", AV.resolve_avatar_options())
    assert len(frames) == len(env)
    assert all(f.exists() for f in frames)
    assert Image.open(frames[0]).size == (AV.FRAME_W, AV.FRAME_H)
    assert frames[0].read_bytes() != frames[3].read_bytes()  # 静止 vs 张嘴有差异
    wave = AV.render_avatar_frames(p, env, tmp_path / "wave", {"mode": "wave", "head_bob": 0.0})
    assert wave[0].read_bytes() != wave[3].read_bytes()  # 仅声波模式仍随能量起伏
    assert wave[3].read_bytes() != frames[3].read_bytes()  # 不画嘴，与口型模式不同


def test_overlay_avatar_real_video_and_receipt(tmp_path, caplog):
    """真实叠加：回执 PASS、音频原样拷贝、时长一致、帧数>0。"""
    v = _make_video(tmp_path / "in.mp4", seconds=1.2)
    p = _make_photo(tmp_path / "face.png")
    dst = tmp_path / "out.mp4"
    rec = AV.overlay_avatar(v, p, dst)
    assert rec["ok"] and rec["schema"] == AV.AVATAR_SCHEMA and rec["kind"] == "avatar"
    assert rec["checks"]["photo_loaded"] and rec["checks"]["frames_rendered"] and rec["checks"]["audio_copied"]
    assert dst.exists() and dst.stat().st_size > 0
    assert abs(rec["duration_sec"] - 1.2) < 0.3
    text = AV.format_report(rec)
    assert "结论: PASS" in text and "top_right" in text
    j = tmp_path / "r.json"
    t = tmp_path / "r.txt"
    AV.dump_report(rec, out=j, print_report=t)
    assert json.loads(j.read_text(encoding="utf-8"))["ok"] is True
    assert "结论: PASS" in t.read_text(encoding="utf-8")


def test_overlay_avatar_probe_and_external_provider(tmp_path):
    """probe_only 不落盘视频；external_provider 回调可替换逐帧渲染。"""
    v = _make_video(tmp_path / "in.mp4", seconds=1.0)
    p = _make_photo(tmp_path / "face.png")
    rec = AV.overlay_avatar(v, p, tmp_path / "probe.mp4", probe_only=True)
    assert rec["ok"] and rec["frames"] > 0 and not (tmp_path / "probe.mp4").exists()
    calls = []
    def provider(src, photo, dst, opts):
        calls.append((str(src), str(dst), opts["corner"]))
        subprocess.run([_ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y",
                        "-i", str(src), "-c", "copy", str(dst)], check=True, capture_output=True)
        return Path(dst)
    rec2 = AV.overlay_avatar(v, p, tmp_path / "ext.mp4", {"corner": "top_left"}, external_provider=provider)
    assert rec2["ok"] and rec2["mode"] == "external" and len(calls) == 1 and calls[0][2] == "top_left"


def test_overlay_avatar_bad_inputs_and_no_overwrite(tmp_path, monkeypatch):
    """非法输入明确报错；封装失败不覆盖旧成品。"""
    v = _make_video(tmp_path / "in.mp4", seconds=1.0)
    p = _make_photo(tmp_path / "face.png")
    with pytest.raises(ValueError, match="视频不存在"):
        AV.overlay_avatar(tmp_path / "none.mp4", p)
    with pytest.raises(ValueError, match="照片不存在"):
        AV.overlay_avatar(v, tmp_path / "none.png")
    out = tmp_path / "keep.mp4"
    out.write_bytes(b"original-bytes")
    monkeypatch.setattr(AV, "render_avatar_frames", lambda *a, **k: [])  # 制造空帧序列
    with pytest.raises(ValueError, match="头像叠加失败"):
        AV.overlay_avatar(v, p, out)
    assert out.read_bytes() == b"original-bytes"  # 失败不损坏旧文件


def test_cli_avatar_exit_codes(tmp_path):
    """CLI avatar：正常 0、参数错误 2、输出 JSON 回执。"""
    v = _make_video(tmp_path / "in.mp4", seconds=1.0)
    p = _make_photo(tmp_path / "face.png")
    out = tmp_path / "out.mp4"
    j = tmp_path / "receipt.json"
    assert cli_main(["avatar", "--video", str(v), "--photo", str(p),
                     "--out-file", str(out), "--out", str(j)]) == 0
    assert json.loads(j.read_text(encoding="utf-8"))["ok"] is True
    assert cli_main(["avatar", "--video", str(v), "--photo", str(p), "--fps", "99"]) == 2
