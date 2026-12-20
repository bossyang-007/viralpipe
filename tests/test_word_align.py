# -*- coding: utf-8 -*-
"""字级字幕对齐测试：sidecar 加载 + 发音进度计算（标点顺延、越界钳制、降级）。"""
import json

import viralpipe.video as vv


# ---------- subtitle_k：字级对齐进度 ----------

WORDS = [  # 模拟 edge-tts WordBoundary：词 + 开口秒数
    {"t": 0.10, "text": "第一"},
    {"t": 0.41, "text": "步"},
    {"t": 0.86, "text": "打开"},
]
SUB = "第一步，打开设置。"  # 字幕全文（含标点）


def test_subtitle_k_before_first_word():
    """第一个词还没开口：一个字都不显示。"""
    assert vv.subtitle_k(WORDS, SUB, 0.05) == 0


def test_subtitle_k_mid_word():
    """「第一」开口后显示 2 字；「步」开口后标点顺延一并显形。"""
    assert vv.subtitle_k(WORDS, SUB, 0.20) == 2   # 第一
    assert vv.subtitle_k(WORDS, SUB, 0.60) == 3   # 第一步（含前面的字）
    assert vv.subtitle_k(WORDS, SUB, 1.00) == 6   # 第一步，打开（标点顺延显形）


def test_subtitle_k_beyond_end_clamped():
    """播完之后显示全部字幕，绝不越界。"""
    k = vv.subtitle_k(WORDS, SUB, 99.0)
    assert 0 < k <= len(SUB)  # 上一个词之后的位置（标点兜底由下游 slice 截住）


def test_subtitle_k_empty_words():
    """无时间戳（空列表）返回 0，调用方降级逻辑自行兜底。"""
    assert vv.subtitle_k([], SUB, 5.0) == 0


def test_subtitle_k_unmatched_word_skipped():
    """时间戳文字在字幕中找不到时跳过该词，不崩不阻塞后续词。"""
    bad = [{"t": 0.1, "text": "不存在的词"}, {"t": 0.5, "text": "步"}]
    assert vv.subtitle_k(bad, SUB, 0.8) >= 3  # 「步」仍能命中


# ---------- load_word_times：sidecar 加载 ----------

def test_load_word_times_missing(tmp_path):
    """sidecar 缺失返回 None（旧产物降级打字机）。"""
    assert vv.load_word_times(tmp_path, 0, "abc") is None


def test_load_word_times_roundtrip(tmp_path):
    """正常 sidecar 读回词表；文件名与 seg_audio_path 的 .words.json 约定一致。"""
    d = tmp_path / "audio"
    d.mkdir()
    side = d / "seg_abc_00.words.json"
    side.write_text(json.dumps({"text": "你好", "words": [{"t": 0.1, "text": "你好"}]},
                               ensure_ascii=False), encoding="utf-8")
    wt = vv.load_word_times(d, 0, "abc")
    assert wt == [{"t": 0.1, "text": "你好"}]


def test_load_word_times_corrupt(tmp_path):
    """sidecar 损坏（非法 JSON）返回 None，绝不让辅助文件崩掉出片。"""
    d = tmp_path
    (d / "seg_p_00.words.json").write_text("{oops", encoding="utf-8")
    assert vv.load_word_times(d, 0, "p") is None
