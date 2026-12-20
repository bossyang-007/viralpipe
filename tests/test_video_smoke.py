# -*- coding: utf-8 -*-
"""video 模块轻量测试：段音频命名约定 + 无旁白端到端迷你渲染冒烟（不依赖网络）。"""
import json

import pytest

import viralpipe.video as vv


# ---------- 段音频命名约定（缺陷修复回归：与 voice.synth_batch 前缀规则对齐） ----------

def test_seg_audio_path_with_prefix():
    """带前缀时命名必须是 seg_<prefix>_XX.mp3（与 voice.synth_batch 写出一致）。"""
    p = vv.seg_audio_path("d", 3, prefix="abc", ext=".mp3")
    assert str(p).endswith("seg_abc_03.mp3")  # 前缀夹在 seg_ 与序号之间


def test_seg_audio_path_without_prefix():
    """无前缀时回退旧命名 seg_XX.mp3（兼容历史产物）。"""
    p = vv.seg_audio_path("d", 5, prefix="", ext=".mp3")
    assert str(p).endswith("seg_05.mp3")


def test_seg_audio_path_sapi_ext():
    """sapi 引擎走 .wav 扩展名。"""
    p = vv.seg_audio_path("d", 0, prefix="p", ext=".wav")
    assert str(p).endswith("seg_p_00.wav")


# ---------- 端到端迷你渲染冒烟（无旁白：只验证渲染管线，不碰 TTS） ----------

def test_build_smoke_no_narration(tmp_path):
    """最小配置渲染一帧封面 → 无声 mp4 + GIF 两件套都产出且非空。"""
    cfg = {
        "root": str(tmp_path),           # 产物根目录（临时目录）
        "name": "smoke",                 # 输出文件名主干
        "header": "冒烟测试",             # 顶栏标题
        "fps": 2,                        # 低帧率省时间
        "width": 320, "height": 180,     # 迷你分辨率（高为偶数满足 yuv420p）
        "gif_sample_step": 1,            # 每帧都采样进 GIF
        "segments": [                    # 单段封面（纯文字，无图片依赖）
            {"type": "cover", "duration": 1.0,
             "lines": ["冒烟", "一行小字"], "line_y": [40, 90], "line_size": [28, 16],
             "line_bold": [True, False]},
        ],
    }
    vv.build(cfg)  # 全流程：渲染 → mp4 → GIF（无旁白跳过混音）
    mp4 = tmp_path / "videos" / "smoke_silent.mp4"
    gif = tmp_path / "videos" / "smoke.gif"
    assert mp4.exists() and mp4.stat().st_size > 0, "无声 mp4 未产出"
    assert gif.exists() and gif.stat().st_size > 0, "GIF 未产出"
