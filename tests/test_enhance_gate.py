# -*- coding: utf-8 -*-
"""阶段27 增强自适应门控测试：清晰度测量、确定性决策、防抖、参数校验与渲染路径一致性。"""
import subprocess
import sys

import cv2
import numpy as np
import pytest

from viralpipe import cli, enhance, lipsync


def _checkerboard(size=256, cell=16):
    """合成高对比度棋盘图（BGR），拉普拉斯方差高且完全确定性。"""
    yy, xx = np.mgrid[0:size, 0:size]
    v = (((xx // cell) + (yy // cell)) % 2 * 220 + 25).astype(np.uint8)
    return cv2.cvtColor(v, cv2.COLOR_GRAY2BGR)


def test_resolve_adaptive_options():
    """默认关、合法覆盖、非法键/越界/阈值倒置均明确报错。"""
    d = enhance.resolve_adaptive_options()
    assert d["enabled"] is False and d["samples"] == 5 and d["low"] < d["high"]
    o = enhance.resolve_adaptive_options({"enabled": True, "low": 100, "high": 500, "samples": 3})
    assert o["enabled"] is True and o["high"] == 500.0 and o["samples"] == 3
    with pytest.raises(ValueError, match="未知自适应门控参数"):
        enhance.resolve_adaptive_options({"bogus": 1})
    with pytest.raises(ValueError, match="高阈值须大于低阈值"):
        enhance.resolve_adaptive_options({"low": 900, "high": 100})
    with pytest.raises(ValueError, match="超出合法区间"):
        enhance.resolve_adaptive_options({"min_strength": 1.5})


def test_frame_sharpness_distinguishes_blur():
    """清晰棋盘与高斯模糊图清晰度可区分；ROI 只统计指定区域。"""
    sharp = _checkerboard()
    blur = cv2.GaussianBlur(sharp, (0, 0), 6.0)
    s_sharp = enhance.frame_sharpness(sharp)
    s_blur = enhance.frame_sharpness(blur)
    assert s_sharp["laplacian_var"] > s_blur["laplacian_var"] * 5
    assert s_sharp["pixels"] == sharp.shape[0] * sharp.shape[1]
    # 口周小 ROI 的像素数应远小于全图
    roi = enhance.frame_sharpness(sharp, roi=(80, 120, 176, 200))
    assert roi["pixels"] == 96 * 80
    with pytest.raises(ValueError, match="空帧"):
        enhance.frame_sharpness(None)


def test_sample_indices_deterministic():
    """均匀采样确定、首尾必含、count=1 只取首帧。"""
    assert enhance.sample_indices(10, 5) == [0, 2, 5, 7, 9]
    assert enhance.sample_indices(10, 1) == [0]
    assert enhance.sample_indices(3, 9) == [0, 1, 2]
    assert enhance.sample_indices(0, 5) == []


def test_decide_enhance_skip_already_sharp():
    """源图已足够清晰时跳过 GFPGAN，回执给出 already_sharp 与省算力原因。"""
    d = enhance.decide_enhance([1000, 1200, 1100], {"enabled": True}, face_px=300)
    assert d["enabled"] is False and d["band"] == "skip" and d["reason"] == "already_sharp"
    assert d["strength"] == 0.0 and d["median"] == 1100.0 and d["samples"] == 3


def test_decide_enhance_full_and_partial():
    """低清晰度全力增强；中档按中位数线性插值并保底 min_strength。"""
    full = enhance.decide_enhance([40, 60, 50], {"enabled": True}, base_strength=1.0, face_px=300)
    assert full["enabled"] is True and full["band"] == "full" and full["strength"] == 1.0
    mid = enhance.decide_enhance([400, 500, 450], {"enabled": True}, base_strength=1.0, face_px=300)
    assert mid["enabled"] is True and mid["band"] == "partial" and mid["reason"] == "moderate"
    assert 0.55 < mid["strength"] < 1.0


def test_decide_enhance_face_too_small():
    """脸框短边过小则 512 放大无收益，跳过增强并记录 face_too_small。"""
    d = enhance.decide_enhance([50, 60], {"enabled": True}, face_px=48)
    assert d["enabled"] is False and d["reason"] == "face_too_small" and d["face_px"] == 48.0


def test_decide_enhance_backend_forced_and_none():
    """gfpgan 强制后端不被门控关闭；none 明确关闭；未开 adaptive 时默认不干预。"""
    forced = enhance.decide_enhance([2000], {"enabled": True}, backend="gfpgan", base_strength=0.8)
    assert forced["forced"] is True and forced["enabled"] is True and forced["strength"] == 0.8
    off = enhance.decide_enhance([20], {"enabled": True}, backend="none")
    assert off["enabled"] is False and off["strength"] == 0.0
    disabled = enhance.decide_enhance([20], {"enabled": False}, backend="auto")
    assert disabled["enabled"] is False and disabled["reason"] == "source_blurry"


def test_decide_enhance_median_robust():
    """单个离群帧不改变决策（多样本中位数防抖，杜绝逐帧开关抖动）。"""
    a = enhance.decide_enhance([100, 110, 105, 10000], {"enabled": True})
    b = enhance.decide_enhance([100, 110, 105], {"enabled": True})
    assert a["band"] == b["band"] == "full" and a["reason"] == b["reason"]


def test_lipsync_options_and_cli_adaptive():
    """口型参数与 CLI 均支持自适应门控新键并做越界校验。"""
    o = lipsync.resolve_lipsync_options({"adaptive": True, "adaptive_high": 700, "adaptive_samples": 3})
    assert o["adaptive"] is True and o["adaptive_high"] == 700.0 and o["adaptive_samples"] == 3
    with pytest.raises(ValueError, match="adaptive_high 须大于"):
        lipsync.resolve_lipsync_options({"adaptive_low": 800, "adaptive_high": 700})
    with pytest.raises(ValueError, match="adaptive_samples 须在"):
        lipsync.resolve_lipsync_options({"adaptive_samples": 99})
    help_txt = subprocess.run([sys.executable, "-m", "viralpipe.cli", "lipsync", "--help"],
                              capture_output=True, text=True, check=True).stdout
    for flag in ("--adaptive", "--adaptive-low", "--adaptive-high",
                 "--adaptive-min-strength", "--adaptive-min-face-px", "--adaptive-samples"):
        assert flag in help_txt


def test_compose_frame_matches_gate_scoring_path():
    """门控评分与 writer 写入调用同一 _compose_frame；清晰/模糊样本给出不同档位。"""
    face = _checkerboard(200, 10)
    o = lipsync.resolve_lipsync_options({"adaptive": True})
    alpha = np.ones((200, 200, 1), dtype=np.float32)
    pred_sharp = _checkerboard(96, 4)
    pred_blur = cv2.GaussianBlur(pred_sharp, (0, 0), 5.0)
    f_sharp = lipsync._compose_frame(pred_sharp, face, alpha, o, None, None, 0, 0, 200, 200)
    f_blur = lipsync._compose_frame(pred_blur, face, alpha, o, None, None, 0, 0, 200, 200)
    roi = (30, 80, 170, 190)
    s_sharp = enhance.frame_sharpness(f_sharp, roi=roi)
    s_blur = enhance.frame_sharpness(f_blur, roi=roi)
    assert s_sharp["laplacian_var"] > s_blur["laplacian_var"]
    d = enhance.decide_enhance([s_blur, s_blur, s_sharp], {"enabled": True}, face_px=200)
    assert d["samples"] == 3 and d["median"] == round(float(np.median([s_blur["laplacian_var"],
                                                                       s_blur["laplacian_var"],
                                                                       s_sharp["laplacian_var"]])), 2)
