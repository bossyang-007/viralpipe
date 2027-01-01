# -*- coding: utf-8 -*-
"""阶段29：帧级 readcheck 门禁单元测试（双画幅文字框 + 空白/冻结/闪烁/重复帧）。"""
from __future__ import annotations

import json
import subprocess

import numpy as np
import pytest

from viralpipe import draw, gates, readcheck
from viralpipe.cli import main as cli_main


def _noise(seed: int, h: int = 36, w: int = 64, amp: int = 40) -> np.ndarray:
    """生成确定性随机灰度帧（非空白、帧间有真实运动）。"""
    rng = np.random.default_rng(seed)
    return (128 + rng.integers(-amp, amp, size=(h, w))).clip(0, 255).astype(np.uint8)


# ===== 阈值与输入归一化 =====

def test_resolve_metrics_default_and_override():
    m = readcheck.resolve_metrics({"min_edge_margin": 20, "frozen_max_ms": 300})
    assert m["min_edge_margin"] == 20.0
    assert m["frozen_max_ms"] == 300.0
    assert m["max_text_overlap_ratio"] == readcheck.READCHECK_METRICS["max_text_overlap_ratio"]


@pytest.mark.parametrize("bad", [{"no_such_key": 1}, {"min_edge_margin": 0},
                                 {"max_text_overlap_ratio": 1.5}, {"min_luma": 200, "max_luma": 100},
                                 {"flicker_window": 3.5}, {"min_edge_margin": True}])
def test_resolve_metrics_rejects_invalid(bad):
    with pytest.raises(ValueError):
        readcheck.resolve_metrics(bad)


def test_normalize_boxes_three_forms():
    a = readcheck.normalize_boxes([{"name": "t", "x0": 10, "y0": 20, "x1": 100, "y1": 60}])
    b = readcheck.normalize_boxes({"t": (10, 20, 100, 60)})
    c = readcheck.normalize_boxes([("t", [10, 20, 100, 60])])
    assert a == b == c == [{"name": "t", "x0": 10.0, "y0": 20.0, "x1": 100.0, "y1": 60.0}]
    with pytest.raises(ValueError):
        readcheck.normalize_boxes([("bad", (10, 20, 5, 60))])
    with pytest.raises(ValueError):
        readcheck.normalize_boxes([{"name": "bad", "x0": 0, "y0": 0, "x1": 10}])


def test_normalize_intentional_requires_reason():
    ex = readcheck.normalize_intentional([{"kind": "freeze", "from": 0.0, "to": 1.0, "reason": "故意定格"}])
    assert ex[0]["reason"] == "故意定格"
    with pytest.raises(ValueError):
        readcheck.normalize_intentional([{"kind": "freeze", "from": 0.0, "to": 1.0}])
    with pytest.raises(ValueError):
        readcheck.normalize_intentional([{"kind": "unknown_kind", "reason": "x"}])


# ===== 文字框几何检查（双画幅 / 碰撞 / 豁免台账） =====

def test_check_text_boxes_clean():
    boxes = [{"name": "title", "x0": 100, "y0": 80, "x1": 500, "y1": 150},
             {"name": "sub", "x0": 100, "y0": 170, "x1": 400, "y1": 210}]
    rep = readcheck.check_text_boxes(boxes, 1200, 675)
    assert rep["all_ok"] and not rep["errors"]
    assert rep["checked"] == 2


def test_edge_margin_violation_and_exemption():
    boxes = [{"name": "title", "x0": 5, "y0": 80, "x1": 400, "y1": 140}]
    rep = readcheck.check_text_boxes(boxes, 1200, 675)
    assert any(e["code"] == "text_edge_margin" for e in rep["errors"])
    ex = [{"kind": "edge", "name": "title", "reason": "故意贴左做版式对比"}]
    ok = readcheck.check_text_boxes(boxes, 1200, 675, intentional=ex)
    assert ok["all_ok"] and not ok["errors"]


def test_overlap_violation_and_exemption():
    a = {"name": "a", "x0": 100, "y0": 100, "x1": 300, "y1": 200}  # 面积 20000
    b = {"name": "b", "x0": 150, "y0": 120, "x1": 350, "y1": 220}  # 交叠 150*80=12000 → 0.6
    rep = readcheck.check_text_boxes([a, b], 1200, 675)
    assert any(e["code"] == "text_box_overlap" for e in rep["errors"])
    assert rep["overlap_pairs"][0]["ratio"] == pytest.approx(0.6, abs=0.01)
    ex = [{"kind": "overlap", "names": ["a", "b"], "reason": "刻意倾斜印章叠加"}]
    ok = readcheck.check_text_boxes([a, b], 1200, 675, intentional=ex)
    assert ok["all_ok"] and not ok["errors"]


def test_out_of_canvas():
    boxes = [{"name": "oob", "x0": -10, "y0": 40, "x1": 200, "y1": 90}]
    rep = readcheck.check_text_boxes(boxes, 1200, 675)
    assert any(e["code"] == "text_box_out_of_canvas" for e in rep["errors"])


# ===== 帧级统计与异常检测 =====

def test_frame_stats_blank_vs_varied():
    blank = readcheck.frame_stats(np.full((36, 64), 128, dtype=np.uint8))
    varied = readcheck.frame_stats(_noise(7))
    assert blank["pixel_std"] < readcheck.READCHECK_METRICS["min_pixel_std"]
    assert varied["pixel_std"] > readcheck.READCHECK_METRICS["min_pixel_std"]


def test_analyze_frames_dynamic_pass():
    frames = [_noise(i) for i in range(12)]
    rep = readcheck.analyze_frames(frames, fps=12)
    assert rep["all_ok"] and not rep["errors"]
    assert rep["stats"]["frame_count"] == 12
    assert rep["stats"]["blank_frames"] == 0
    assert rep["stats"]["frozen_stretches"] == 0


def test_analyze_frames_blank_detected():
    frames = [_noise(i) for i in range(4)] + [np.full((36, 64), 128, dtype=np.uint8)] * 5
    rep = readcheck.analyze_frames(frames, fps=12)
    assert any(e["code"] == "frame_blank" for e in rep["errors"])
    assert rep["stats"]["blank_frames"] == 5


def test_analyze_frames_frozen_detected_and_exempted():
    still = _noise(1)
    frames = [_noise(i) for i in range(20, 26)] + [still] * 12
    rep = readcheck.analyze_frames(frames, fps=24)
    assert any(e["code"] == "frame_frozen" for e in rep["errors"])
    ex = [{"kind": "freeze", "from": 0.2, "to": 0.6, "reason": "刻意定格强调步骤"}]
    ok = readcheck.analyze_frames(frames, fps=24, intentional=ex)
    assert not any(e["code"] == "frame_frozen" for e in ok["errors"])


def test_analyze_frames_flicker_detected():
    frames = [np.full((36, 64), 10 if i % 2 else 245, dtype=np.uint8)
              for i in range(10)]
    rep = readcheck.analyze_frames(frames, fps=10)
    assert any(e["code"] == "frame_flicker" for e in rep["errors"])


def test_analyze_frames_duplicate_detected():
    a, b = _noise(101), _noise(202)
    frames = [a if i % 2 == 0 else b for i in range(12)]
    rep = readcheck.analyze_frames(frames, fps=12)
    assert any(w["code"] == "frame_duplicate" for w in rep["warnings"])
    strict = readcheck.run_readcheck(strict=True)
    assert strict["all_ok"]  # 无输入时默认通过


def test_bright_cover_not_blank():
    """白底黑字教程封面（mean_luma>240 但有文字纹理 std>10）不误判空白帧。"""
    frame = np.full((36, 64), 248, dtype=np.uint8)
    frame[10:26, 10:54] = 30  # 深色标题文字
    rep = readcheck.analyze_frames([frame] * 3, fps=12)
    assert not any(e["code"] == "frame_blank" for e in rep["errors"])


def test_low_motion_static_page_warning_not_error():
    """静态步骤页 + 微动字幕：低运动警告而非死帧错误，strict 下才拦截。"""
    base = np.full((36, 64), 230, dtype=np.uint8)
    base[5:15, 5:59] = 30  # 固定步骤卡片提供纹理，避免被判空白帧
    frames = []
    for i in range(12):
        f = base.copy()
        f[28:32, 2 + i:3 + i] = 231  # 字幕带每帧仅 4 像素微变，全画幅占比极小
        frames.append(f)
    rep = readcheck.analyze_frames(frames, fps=12)
    assert not rep["errors"]
    assert any(w["code"] == "frame_static_long" for w in rep["warnings"])
    strict = readcheck.run_readcheck(strict=True)
    assert strict["all_ok"]  # 空输入严格模式仍通过


def test_analyze_frames_empty_rejected():
    rep = readcheck.analyze_frames([], fps=24)
    assert any(e["code"] == "frame_readcheck_no_frames" for e in rep["errors"])


# ===== 受控绘制 API 与 readcheck 闭环 =====

@pytest.mark.parametrize("size", ["16:9", "9:16", "3:4"])
def test_draw_boxes_pass_readcheck(tmp_path, size):
    """draw 三函数用真实 textbbox 登记文字框，三画幅下逐图通过几何检查。"""
    w, h = draw._resolve_size(size)
    for name, fn in (
        ("cover", lambda bs: draw.draw_cover("三步做完教程视频", "零成本零显卡确定性流水线",
                                             ["写步骤", "配音", "出片"], tmp_path / "cover.png",
                                             size=size, boxes=bs)),
        ("steps", lambda bs: draw.draw_steps([("第一步", "准备步骤数据"), ("第二步", "合成中文旁白")],
                                             tmp_path / "steps.png", size=size, boxes=bs)),
        ("pitfalls", lambda bs: draw.draw_pitfalls(["避坑一：别漏字", "避坑二：记得开声音"],
                                                   tmp_path / "pitfalls.png", size=size, boxes=bs)),
    ):
        boxes = []  # 每张图独立画布，不能把不同 PNG 的框混在同一坐标系比较
        fn(boxes)
        assert len(boxes) >= 3, name
        rep = readcheck.check_text_boxes(boxes, w, h)
        assert rep["all_ok"], (name, rep["errors"])


def test_draw_boxes_empty_when_not_collected(tmp_path):
    """不传 boxes 时行为完全不变、无额外开销。"""
    out = draw.draw_cover("标题", "副标题", ["步骤一"], tmp_path / "c.png")
    assert out.exists()


# ===== 真视频解码检查 =====

def _make_video(path, lavfi: str, seconds: float = 1.0) -> None:
    subprocess.run([readcheck._ffmpeg_exe(), "-v", "error", "-y", "-f", "lavfi", "-i", lavfi,
                    "-t", str(seconds), "-c:v", "libx264", "-pix_fmt", "yuv420p",
                    "-an", str(path)], check=True, capture_output=True)


def test_check_video_dynamic_pass(tmp_path):
    p = tmp_path / "dyn.mp4"
    _make_video(p, "testsrc2=size=160x90:rate=10")
    rep = readcheck.check_video(p)
    assert rep["all_ok"], rep["errors"]
    assert rep["stats"]["frame_count"] >= 8
    assert rep["source"]["analysis_size"] == [160, 90]


def test_check_video_blank_fails(tmp_path):
    p = tmp_path / "blank.mp4"
    _make_video(p, "color=c=black:s=160x90:r=10")
    rep = readcheck.check_video(p)
    assert any(e["code"] == "frame_blank" for e in rep["errors"])
    assert any(e["code"] == "frame_frozen" for e in rep["errors"])


def test_check_video_subtitle_band_crop(tmp_path):
    p = tmp_path / "dyn2.mp4"
    _make_video(p, "testsrc2=size=160x90:rate=10")
    rep = readcheck.check_video(p, crop_subtitle_band=0.2)
    assert rep["source"]["subtitle_band_cropped"] is True
    assert rep["source"]["analysis_size"] == [160, 72]  # 90 * 0.8 = 72，偶数对齐
    assert rep["all_ok"]


def test_run_readcheck_union_strict(tmp_path):
    p = tmp_path / "blank3.mp4"
    _make_video(p, "color=c=black:s=160x90:r=10", seconds=0.5)
    bad_boxes = [{"name": "t", "x0": 0, "y0": 0, "x1": 100, "y1": 40}]
    rep = readcheck.run_readcheck(video=p, boxes=bad_boxes, size="16:9")
    codes = {e["code"] for e in rep["errors"]}
    assert {"text_edge_margin", "frame_blank"}.issubset(codes)
    assert not rep["all_ok"]
    txt = readcheck.format_report(rep)
    assert "结论: FAIL" in txt
    out = readcheck.dump_report(rep, tmp_path / "rc.json")
    assert json.loads(out.read_text(encoding="utf-8"))["all_ok"] is False


# ===== CLI 与指标门集成 =====

def test_cli_readcheck_positive_and_negative(tmp_path):
    p = tmp_path / "dyn4.mp4"
    _make_video(p, "testsrc2=size=160x90:rate=10", seconds=0.6)
    assert cli_main(["readcheck", "--video", str(p)]) == 0
    blank = tmp_path / "black4.mp4"
    _make_video(blank, "color=c=black:s=160x90:r=10", seconds=0.6)
    assert cli_main(["readcheck", "--video", str(blank), "--report",
                     str(tmp_path / "r.txt")]) == 1
    assert (tmp_path / "r.txt").exists()
    assert cli_main(["readcheck", "--video", str(p), "--crop-subtitle-band", "0.9"]) == 2


def test_cli_draw_boxes_out_and_readcheck(tmp_path):
    img = tmp_path / "s.png"
    boxes = tmp_path / "boxes.json"
    assert cli_main(["draw", "--steps", "步骤一::说明一|步骤二::说明二",
                     "--out", str(img), "--boxes-out", str(boxes)]) == 0
    assert cli_main(["readcheck", "--boxes", str(boxes), "--size", "16:9"]) == 0


def test_gates_readcheck_category_and_integration(tmp_path):
    r = gates.classify_failure("frame_frozen", "冻结 500ms")
    assert r["category"] == "frame_readcheck"
    assert r["known"] is True
    assert "readcheck" in r["verify"]
    assert gates.classify_failure("text_box_overlap")["category"] == "frame_readcheck"
    p = tmp_path / "dyn5.mp4"
    _make_video(p, "testsrc2=size=160x90:rate=10", seconds=0.6)
    rec = gates.run_gate(readcheck=True, video=p,
                         boxes=[{"name": "t", "x0": 100, "y0": 80, "x1": 300, "y1": 140}])
    stages = {s["name"]: s for s in rec["stages"]}
    assert {"audio_check", "readcheck"}.issubset(stages)
    assert stages["readcheck"]["ok"] is True
    # 本测试视频无音轨，音轨门禁仍按硬门槛报失败（不因帧级通过而放行）
    assert stages["audio_check"]["ok"] is False
    assert gates.classify_failure("audio_track_missing")["category"] == "audio_track"
    clean = gates.run_gate(readcheck=True,
                           boxes=[{"name": "t", "x0": 100, "y0": 80, "x1": 300, "y1": 140}])
    assert clean["ok"] is True
