# -*- coding: utf-8 -*-
"""Wav2Lip 真口型角落出镜测试（阶段 21）：梅尔谱、人脸框、逐帧推理与角落叠加。"""
import json  # 校验回执
import subprocess  # 生成真实音视频夹具
from pathlib import Path  # 路径操作

import cv2  # 生成照片夹具
import numpy as np  # 假推理会话
import pytest  # 测试框架
from PIL import Image  # 生成照片夹具

import viralpipe.lipsync as LS  # 被测模块
from viralpipe.cli import main as cli_main  # CLI 退出码契约
from viralpipe.narration import _ffmpeg_exe  # 复用 ffmpeg 二进制探测


class _FakeSession:
    """确定性假 ONNX 会话：输出随 mel 变化，用于验证逐帧驱动与贴回链路。"""

    def __init__(self):
        self.inputs = [type("I", (), {"name": n})() for n in ("mel", "vid")]
        self.seen = []

    def get_inputs(self):
        return self.inputs

    def run(self, _out, feed):
        mel = feed["mel"]  # (1,1,80,16)
        self.seen.append(float(mel.mean()))
        v = float(mel.mean())
        # 用 mel 均值控制下半部亮度，模拟「口型随发音变化」
        img = np.zeros((1, 3, 96, 96), dtype=np.float32)
        img[0, :, 48:, :] = np.clip(0.3 + v * 0.1, 0.0, 1.0)
        return [img]


def _make_audio(path: Path, seconds=0.8):
    """ffmpeg 生成真实间歇音轨 wav。"""
    cmd = [_ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y",
           "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
           "-ac", "1", "-ar", "16000", str(path)]
    subprocess.run(cmd, check=True, capture_output=True)
    return path


def _make_photo(path: Path, size=320):
    """生成纯色测试照片，配合 box 参数绕开人脸检测器。"""
    Image.new("RGB", (size, size), (210, 180, 160)).save(path)
    return path


def _make_video(path: Path, seconds=1.0):
    """生成带音轨的真实测试视频。"""
    cmd = [_ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y",
           "-f", "lavfi", "-i", f"testsrc=size=320x180:rate=12:duration={seconds}",
           "-f", "lavfi", "-i", f"sine=frequency=300:duration={seconds}",
           "-map", "0:v:0", "-map", "1:a:0", "-c:v", "libx264", "-c:a", "aac",
           "-pix_fmt", "yuv420p", "-shortest", str(path)]
    subprocess.run(cmd, check=True, capture_output=True)
    return path


def test_resolve_lipsync_options_validation():
    """默认值合法，非法枚举/越界/未知键明确报错。"""
    o = LS.resolve_lipsync_options()
    assert o["fps"] == 24 and o["corner"] == "top_right" and o["shape"] == "rounded"
    assert o["blend_mode"] == "ellipse" and o["color_match"] is True and o["tight_box"] is True
    assert o["full_head"] is True and o["size_ratio"] == pytest.approx(0.30)
    assert o["sharpness"] == pytest.approx(0.35)
    assert LS.resolve_lipsync_options({"corner": "bottom_left", "fps": 20})["fps"] == 20
    assert LS.resolve_lipsync_options({"blend_mode": "linear", "sharpness": 0.0})["blend_mode"] == "linear"
    with pytest.raises(ValueError, match="未知口型参数"):
        LS.resolve_lipsync_options({"nope": 1})
    with pytest.raises(ValueError, match="角落须为"):
        LS.resolve_lipsync_options({"corner": "middle"})
    with pytest.raises(ValueError, match="仅支持 img_size=96"):
        LS.resolve_lipsync_options({"img_size": 128})
    with pytest.raises(ValueError, match="人脸框须为"):
        LS.resolve_lipsync_options({"box": (10, 20, 10, 80)})
    with pytest.raises(ValueError, match="blend_mode 须为"):
        LS.resolve_lipsync_options({"blend_mode": "radial"})
    with pytest.raises(ValueError, match="sharpness 须在"):
        LS.resolve_lipsync_options({"sharpness": 2.0})
    with pytest.raises(ValueError, match="tight_box 须为布尔值"):
        LS.resolve_lipsync_options({"tight_box": "yes"})
    with pytest.raises(ValueError, match="full_head 须为布尔值"):
        LS.resolve_lipsync_options({"full_head": 1})


def test_full_head_keeps_whole_head_canvas(tmp_path):
    """整头保留：输出 512 方形整头画布，head_box 大于 face_box；关闭后回到脸框尺寸。"""
    p = tmp_path / "tall.png"
    Image.new("RGB", (320, 480), (205, 180, 165)).save(p)
    a = _make_audio(tmp_path / "a.wav", 0.5)
    rec = LS.synth_talking_head(p, a, tmp_path / "full.mp4",
                                {"fps": 12, "box": (60, 60, 260, 260), "enhance": "none"},
                                session=_FakeSession())
    assert rec["out_size"] == [LS.HEAD_CANVAS_SIZE, LS.HEAD_CANVAS_SIZE]
    hb, fb = rec["head_box"], rec["face_box"]
    assert (hb[2] - hb[0]) > (fb[2] - fb[0]) and hb[0] <= fb[0] and hb[1] <= fb[1]
    rec2 = LS.synth_talking_head(p, a, tmp_path / "face.mp4",
                                 {"fps": 12, "box": (60, 60, 260, 260), "full_head": False,
                                  "enhance": "none"},
                                 session=_FakeSession())
    assert rec2["out_size"] == [fb[2] - fb[0], fb[3] - fb[1]]
    cap = cv2.VideoCapture(str(tmp_path / "full.mp4"))
    ok, frame = cap.read()
    cap.release()
    assert ok and frame.shape[0] == LS.HEAD_CANVAS_SIZE and frame.shape[1] == LS.HEAD_CANVAS_SIZE


def test_quality_helpers_ellipse_color_sharp():
    """画质三件套：椭圆羽化中心强边缘零、Lab 色度匹配与锐化保持形状。"""
    a = LS.ellipse_alpha((200, 200))
    assert a.shape == (200, 200, 1)
    assert float(a[146, 100, 0]) == pytest.approx(1.0)
    assert float(a[0, 0, 0]) == 0.0
    face = np.full((120, 120, 3), (150, 160, 170), dtype=np.uint8)
    pred = np.full((120, 120, 3), (170, 120, 200), dtype=np.uint8)
    matched = LS._match_color(face, pred, LS.ellipse_alpha(face.shape))
    assert matched.shape == pred.shape
    assert abs(float(matched[:, :, 1].mean()) - 160.0) < abs(float(pred[:, :, 1].mean()) - 160.0)
    assert LS._sharpen(face, 0.35).shape == face.shape


def test_melspectrogram_shape_and_silence(tmp_path):
    """梅尔谱 80×T 且有界 [-4,4]；静音与有声能量显著不同。"""
    wav = LS.load_wav(_make_audio(tmp_path / "s.wav", 0.8))
    mel = LS.melspectrogram(wav)
    assert mel.shape[0] == 80 and mel.shape[1] > 30
    assert float(mel.min()) >= -4.0 and float(mel.max()) <= 4.0
    silent = LS.melspectrogram(np.zeros(16000, dtype=np.float32))
    # Wav2Lip 对称归一化下静音恒为 -max_abs_value（-4），有声 mel 均值显著更高
    assert float(silent.mean()) == pytest.approx(-4.0, abs=0.01)
    assert float(mel.mean()) > -3.0


def test_find_face_box_with_box_and_bad_photo(tmp_path):
    """手工 box 生效；损坏照片报错；缺检测权重时走中心框兜底。"""
    p = _make_photo(tmp_path / "face.png")
    im, box = LS.find_face_box(p, box=(40, 40, 240, 240), pad_bottom=10)
    assert im.shape[:2] == (320, 320) and box[2] > box[0] and box[3] > box[1]
    bad = tmp_path / "bad.png"
    bad.write_text("not image", encoding="utf-8")
    with pytest.raises(ValueError, match="照片无法解析"):
        LS.find_face_box(bad)
    # 模拟无 YuNet 权重时走确定性中心框
    orig = LS.default_model_dir
    LS.default_model_dir = lambda: tmp_path / "empty_models"
    try:
        _, box2 = LS.find_face_box(p)
        assert box2[2] > box2[0]
    finally:
        LS.default_model_dir = orig


def test_synth_talking_head_fake_session(tmp_path):
    """假会话逐帧消费 mel，输出说话人视频且音频合入、时长对齐。"""
    p = _make_photo(tmp_path / "face.png")
    a = _make_audio(tmp_path / "a.wav", 0.8)
    dst = tmp_path / "talk.mp4"
    sess = _FakeSession()
    rec = LS.synth_talking_head(p, a, dst, {"fps": 12, "box": (40, 40, 240, 240), "enhance": "none"},
                                session=sess)
    assert rec["ok"] and rec["frames"] >= 8 and dst.exists()
    assert len(sess.seen) == rec["frames"]
    assert 0.5 <= rec["duration_sec"] <= 1.2
    # 守护：羽化带变量不得覆盖人脸框 y1，回执 face_box 须等于 find_face_box 结果
    assert tuple(rec["face_box"]) == LS.find_face_box(p, box=(40, 40, 240, 240))[1]


def test_overlay_lipsync_fake_session(tmp_path):
    """真口型角落叠加：回执 PASS、音频原样、时长一致、帧数>0。"""
    v = _make_video(tmp_path / "in.mp4", 1.0)
    p = _make_photo(tmp_path / "face.png")
    dst = tmp_path / "out.mp4"
    sess = _FakeSession()
    rec = LS.overlay_lipsync(v, p, dst, {"fps": 12, "box": (40, 40, 240, 240), "enhance": "none"},
                             session=sess)
    assert rec["ok"] and rec["kind"] == "lipsync_overlay" and rec["schema"] == LS.LIPSYNC_SCHEMA
    assert rec["checks"]["audio_copied"] and rec["checks"]["duration_ok"]
    assert dst.exists() and dst.stat().st_size > 0
    text = LS.format_report(rec)
    assert "结论: PASS" in text and "wav2lip.onnx" in text
    j, t = tmp_path / "r.json", tmp_path / "r.txt"
    LS.dump_report(rec, out=j, print_report=t)
    assert json.loads(j.read_text(encoding="utf-8"))["ok"] is True
    assert "结论: PASS" in t.read_text(encoding="utf-8")


def test_check_env_and_cli_bad_args(tmp_path):
    """环境体检字段齐全；CLI 真口型参数错误退出码 2。"""
    env = LS.check_env()
    assert env["onnxruntime"] and "model_file" in env and "detector_file" in env
    v = _make_video(tmp_path / "in.mp4", 0.6)
    p = _make_photo(tmp_path / "face.png")
    assert cli_main(["lipsync", "--video", str(v), "--photo", str(p), "--fps", "99"]) == 2
