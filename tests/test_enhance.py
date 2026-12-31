# -*- coding: utf-8 -*-
"""GFPGAN 面部细节增强测试（阶段 24）：参数校验、张量往返、细节叠加与 lipsync 集成。"""
import subprocess  # 生成真实音视频夹具
from pathlib import Path  # 路径操作

import cv2  # 读回成片帧
import numpy as np  # 合成测试图
import pytest  # 测试框架
from PIL import Image  # 生成照片夹具

import viralpipe.enhance as EH  # 被测增强模块
import viralpipe.lipsync as LS  # 集成被测模块
from viralpipe.cli import main as cli_main  # CLI 退出码契约
from viralpipe.narration import _ffmpeg_exe  # ffmpeg 探测


class _FakeGF:
    """确定性假 GFPGAN 会话：把输入对比度放大，模拟「补回高频细节」。"""

    def __init__(self):
        self.calls = 0
        self.inputs = [type("I", (), {"name": "input"})()]

    def get_inputs(self):
        return self.inputs

    def run(self, _out, feed):
        self.calls += 1
        x = feed["input"]  # (1,3,512,512) in [-1,1]
        return [np.clip(x * 1.15, -1.0, 1.0).astype(np.float32)]


class _FakeW2L:
    """确定性假 Wav2Lip 会话（与 test_lipsync 同构，供集成测试用）。"""

    def get_inputs(self):
        return [type("I", (), {"name": n})() for n in ("mel", "vid")]

    def run(self, _out, feed):
        img = np.zeros((1, 3, 96, 96), dtype=np.float32)
        img[0, :, 48:, :] = 0.45
        return [img]


def _make_face_photo(path: Path):
    """生成带明暗纹理的测试照片，便于观察细节叠加是否生效。"""
    arr = np.zeros((320, 320, 3), dtype=np.uint8)
    for y in range(320):
        for x in range(0, 320, 2):
            arr[y, x] = (200, 170, 150) if (y // 8 + x // 8) % 2 == 0 else (120, 100, 90)
    # OpenCV imwrite 在中文路径上会静默失败，测试夹具统一用 PIL 落盘（与生产代码规范一致）
    Image.fromarray(cv2.cvtColor(arr, cv2.COLOR_BGR2RGB)).save(path)
    return path


def test_resolve_enhance_options_validation():
    """默认 detail 模式；非法后端/模式/强度/未知键明确报错。"""
    o = EH.resolve_enhance_options()
    assert o["backend"] == "auto" and o["mode"] == "blend" and o["strength"] == pytest.approx(1.0)
    assert EH.resolve_enhance_options({"mode": "detail", "strength": 0.3})["mode"] == "detail"
    with pytest.raises(ValueError, match="未知增强参数"):
        EH.resolve_enhance_options({"oops": 1})
    with pytest.raises(ValueError, match="增强后端须为"):
        EH.resolve_enhance_options({"backend": "codeformer"})
    with pytest.raises(ValueError, match="增强模式须为"):
        EH.resolve_enhance_options({"mode": "replace"})
    with pytest.raises(ValueError, match="增强参数 strength"):
        EH.resolve_enhance_options({"strength": 1.5})
    with pytest.raises(ValueError, match="增强参数 sigma"):
        EH.resolve_enhance_options({"sigma": 0.1})


def test_mouth_mask_center_and_corner():
    """口周椭圆：中心为 1、四角为 0、形状 h×w×1。"""
    m = EH.mouth_mask((512, 512), 0.51, 0.65, 0.30, 0.22, 0.25)
    assert m.shape == (512, 512, 1)
    c = int(0.65 * 512)
    assert float(m[c, int(0.51 * 512), 0]) > 0.95
    assert float(m[0, 0, 0]) == 0.0 and float(m[511, 511, 0]) == 0.0


def test_tensor_roundtrip():
    """BGR uint8 → [-1,1] NCHW → BGR 往返误差在 1 个色阶内。"""
    img = np.full((512, 512, 3), (100, 150, 200), dtype=np.uint8)
    t = EH._to_tensor(img, 512)
    assert t.shape == (1, 3, 512, 512) and t.dtype == np.float32
    assert float(t.min()) >= -1.0 and float(t.max()) <= 1.0
    back = EH._from_tensor(t)  # 直接反变换
    assert np.abs(back.astype(int) - img.astype(int)).max() <= 1
    # 小图输入会缩放到 512，再还原成原尺寸
    small = np.full((120, 160, 3), (80, 90, 100), dtype=np.uint8)
    assert EH._to_tensor(small).shape == (1, 3, 512, 512)
    out = EH._from_tensor(np.zeros((1, 3, 512, 512), dtype=np.float32))
    assert out.shape == (512, 512, 3)


def test_merge_detail_preserves_base_when_no_detail():
    """增强输出等于原图时高频为 0，detail 叠加不改原帧（保口型）。"""
    # 平滑底图 + 相同的增强输出 → 高频层为 0，detail 叠加不改原帧（保口型）
    base = np.full((512, 512, 3), 128, dtype=np.uint8)
    mask = EH.mouth_mask((512, 512))
    same = EH.merge_detail(base, base.copy(), mask, 0.65, 2.4)
    assert np.abs(same.astype(int) - base.astype(int)).max() <= 1
    # 增强输出在口周带强边缘时，仅在蒙版内叠加细节，角落（蒙版为 0）保持不变
    enhanced = base.copy()
    enhanced[320:360, 230:290] = 220
    out = EH.merge_detail(base, enhanced, mask, 0.65, 2.4)
    assert np.abs(out.astype(int) - base.astype(int)).max() > 0
    assert np.array_equal(out[0:8, 0:8], base[0:8, 0:8])


def test_merge_blend_strength_extremes():
    """blend 模式：强度 0 保持原图，强度 1 在蒙版中心等于增强图。"""
    base = np.full((64, 64, 3), 50, dtype=np.uint8)
    enh = np.full((64, 64, 3), 200, dtype=np.uint8)
    mask = EH.mouth_mask((64, 64), 0.5, 0.69, 0.36, 0.26, 0.2)
    assert np.array_equal(EH.merge_blend(base, enh, mask, 0.0), base)
    out = EH.merge_blend(base, enh, mask, 1.0)
    assert int(out[44, 32, 0]) == 200  # 中心权重 1


def test_enhance_frame_with_fake_session():
    """enhance_frame 调 GFPGAN 一次；detail/blend 两种模式输出形状与像素合法。"""
    rng = np.random.RandomState(1)
    frame = rng.randint(0, 255, (512, 512, 3), dtype=np.uint8)
    sess = _FakeGF()
    mask = EH.mouth_mask((512, 512))
    d = EH.enhance_frame(frame, sess, "detail", 0.65, 2.4, mask)
    b = EH.enhance_frame(frame, sess, "blend", 0.65, 2.4, mask)
    assert sess.calls == 2
    assert d.shape == frame.shape and b.shape == frame.shape and d.dtype == np.uint8
    assert not np.array_equal(d, b)


def test_check_env_fields(tmp_path):
    """环境体检字段齐全；缺失权重时路径为候选文件名且 ready=False。"""
    env = EH.check_env(model=tmp_path / "none.onnx")
    assert env["onnxruntime"] and env["model_file"] is False and env["ready"] is False
    assert env["model_path"].endswith("none.onnx") and env["quantized"] is False


def _make_audio(path: Path, seconds=0.6):
    """真实音轨夹具。"""
    subprocess.run([_ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
                    "-ac", "1", "-ar", "16000", str(path)], check=True, capture_output=True)
    return path


def test_lipsync_integration_with_fake_gfpgan(tmp_path, monkeypatch):
    """lipsync 接入 GFPGAN：会话只加载一次、回执记录后端/单帧耗时、缺权重按策略降级或报错。"""
    photo = _make_face_photo(tmp_path / "face.png")
    audio = _make_audio(tmp_path / "a.wav")
    fake_model = tmp_path / "gfpgan_1.4.onnx"
    fake_model.write_bytes(b"stub")
    gf = _FakeGF()
    monkeypatch.setattr(EH, "resolve_model_path", lambda model=None: fake_model)
    monkeypatch.setattr(EH, "load_session", lambda model=None, providers=None: gf)
    opts = {"fps": 12, "box": (40, 40, 280, 280), "enhance": "gfpgan",
            "enhance_mode": "detail", "enhance_strength": 0.6}
    rec = LS.synth_talking_head(photo, audio, tmp_path / "out.mp4", opts, session=_FakeW2L())
    assert rec["ok"] and rec["enhance"]["backend"] == "gfpgan"
    assert rec["enhance"]["model"] == "gfpgan_1.4.onnx"
    assert rec["enhance"]["frames"] == rec["frames"] and gf.calls == rec["frames"]
    assert rec["enhance"]["sec_per_frame"] >= 0.0
    text = LS.format_report(rec)
    assert "面部增强: gfpgan" in text
    # 强制 gfpgan 但权重缺失 → 明确报错
    monkeypatch.setattr(EH, "resolve_model_path", lambda model=None: tmp_path / "missing.onnx")
    with pytest.raises(ValueError, match="GFPGAN 权重不存在"):
        LS.synth_talking_head(photo, audio, tmp_path / "bad.mp4",
                              {**opts}, session=_FakeW2L())
    # auto 缺失 → 降级为 none，不中断流水线
    rec_auto = LS.synth_talking_head(photo, audio, tmp_path / "auto.mp4",
                                     {**opts, "enhance": "auto"}, session=_FakeW2L())
    assert rec_auto["enhance"]["backend"] == "none"


def test_cli_lipsync_bad_enhance_args(tmp_path):
    """CLI 增强参数非法 → 退出码 2。"""
    v = tmp_path / "in.mp4"
    subprocess.run([_ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", "testsrc=size=320x180:rate=12:duration=0.6",
                    "-f", "lavfi", "-i", "sine=frequency=300:duration=0.6",
                    "-map", "0:v:0", "-map", "1:a:0", "-c:v", "libx264", "-c:a", "aac",
                    "-pix_fmt", "yuv420p", "-shortest", str(v)], check=True, capture_output=True)
    p = tmp_path / "face.png"
    Image.new("RGB", (320, 320), (210, 180, 160)).save(p)
    assert cli_main(["lipsync", "--video", str(v), "--photo", str(p),
                     "--enhance-strength", "3.0"]) == 2
