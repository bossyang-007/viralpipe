# -*- coding: utf-8 -*-
"""阶段 13 镜头停留参数化测试：闭式公式、实测时长、字级时间戳、CLI 与 video.init 集成。"""
import json
import subprocess
import sys

import pytest

import viralpipe.timeline as tl
import viralpipe.video as vv
from viralpipe.qc import METRICS


def _cfg(segments, **extra):
    """构造最小视频配置（不依赖图片文件）。"""
    cfg = {"root": ".", "header": "时间轴测试", "segments": segments}
    cfg.update(extra)
    return cfg


# ---------- 阈值解析 ----------

def test_resolve_metrics_defaults_follow_qc():
    """缺省末元素停留必须与 qc.METRICS 单一事实源一致。"""
    m = tl.resolve_metrics()
    assert m["min_tail_hold_sec"] == METRICS["min_dwell_sec"]
    assert m["buffer_sec"] == 0.8
    assert m["min_segment_sec"] == 0.6


def test_resolve_metrics_precedence():
    """配置字段可用，显式覆盖优先级最高。"""
    cfg = {"tail_hold_sec": 2.0, "buffer_sec": 1.2}
    assert tl.resolve_metrics(cfg)["min_tail_hold_sec"] == 2.0
    assert tl.resolve_metrics(cfg, {"min_tail_hold_sec": 1.5})["min_tail_hold_sec"] == 1.5
    assert tl.resolve_metrics(cfg, {"min_tail_hold_sec": 1.5})["buffer_sec"] == 1.2


@pytest.mark.parametrize("bad", [{"min_tail_hold_sec": 0}, {"buffer_sec": -1},
                                 {"min_tail_hold_sec": "abc"}, {"min_segment_sec": 40}])
def test_resolve_metrics_invalid(bad):
    """非法阈值抛 ValueError，不静默回退。"""
    with pytest.raises(ValueError):
        tl.resolve_metrics(bad)


# ---------- 元素完成时刻（与 video.draw_segment 逐项对应） ----------

@pytest.mark.parametrize("seg,dur,expected", [
    ({"type": "cover", "subtitle": "口播字幕"}, 8.0, 0.9 + 8.0 * 0.85),
    ({"type": "cover", "lines": ["标题"]}, 4.0, 0.7),
    ({"type": "step", "subtitle": "第 1 步说明"}, 4.0, 0.3 + 4.0 * 0.8),
    ({"type": "case", "cmd": "pip install viralpipe"}, 4.0, 0.4 + 4.0 * 0.85),
    ({"type": "end", "text": "照着做就行"}, 4.0, 0.2 + 4.0 * 0.5),
    ({"type": "pit", "highlight_count": 3}, 3.0, 2.0),
    ({"type": "image"}, 4.0, 0.0),
])
def test_element_done_at(seg, dur, expected):
    """打字机/高亮轮播/淡入/静态元素完成时刻与 draw_segment 公式一致。"""
    assert tl.element_done_at(seg, dur) == pytest.approx(expected)


def test_element_done_at_word_times():
    """有字级时间戳时口播字幕完成时刻取末词时刻，与镜头时长无关。"""
    wt = [{"t": 0.2, "text": "第"}, {"t": 1.8, "text": "步"}]
    seg = {"type": "step", "subtitle": "第一步"}
    assert tl.element_done_at(seg, 5.0, wt) == pytest.approx(1.8)
    assert tl.element_done_at(seg, 2.0, wt) == pytest.approx(1.8)  # 钳制不超过时长


# ---------- 最短合规时长（闭式求解） ----------

@pytest.mark.parametrize("seg,expected", [
    ({"type": "step", "subtitle": "说明"}, (1.1 + 0.3) / 0.2),   # 7.0
    ({"type": "case", "cmd": "cmd"}, (1.1 + 0.4) / 0.15),        # 10.0 -> ceil 10.0
    ({"type": "end", "text": "片尾"}, (1.1 + 0.2) / 0.5),        # 2.6
    ({"type": "cover", "lines": ["标题"]}, 0.7 + 1.1),           # 1.8
    ({"type": "pit", "highlight_count": 3}, 3.3),                # 1.1 * 3
    ({"type": "image"}, 1.1),                                    # 静态停留
])
def test_required_duration_closed_form(seg, expected):
    """闭式求解满足末元素停留 >=1.1s 的最短镜头时长。"""
    assert tl.required_duration(seg, tl.resolve_metrics()) == pytest.approx(expected, abs=0.01)


def test_required_duration_word_times_and_narration():
    """字级时间戳与实测旁白时长两条约束取最大值。"""
    m = tl.resolve_metrics()
    wt = [{"t": 2.0, "text": "步"}]
    seg = {"type": "step", "subtitle": "第一步", "_word_times": wt}
    assert tl.required_duration(seg, m, wt) == pytest.approx(3.1)  # 2.0 + 1.1
    seg["narration_sec"] = 5.0
    assert tl.required_duration(seg, m, wt) == pytest.approx(5.8)  # 5.0 + 0.8 缓冲更大


# ---------- 只读检查与自动补足 ----------

def test_check_timeline_detects_violations():
    """过短停留与旁白缓冲不足都能被精确抓到。"""
    cfg = _cfg([
        {"type": "step", "duration": 2.0, "subtitle": "说明"},
        {"type": "image", "duration": 1.0, "narration": "旁白", "narration_sec": 0.9},
        {"type": "image", "duration": 2.0},
    ])
    r = tl.check_timeline(cfg)
    assert r["ok"] is False
    codes = {v["code"] for v in r["violations"]}
    assert codes == {"tail_hold_short", "narration_buffer_short"}
    assert "FAIL" in tl.format_report(r)


def test_plan_timeline_extends_only_and_keeps_original():
    """默认只补不缩、不污染原配置，复检必过。"""
    cfg = _cfg([
        {"type": "step", "duration": 2.0, "subtitle": "说明"},
        {"type": "image", "duration": 20.0},  # 过长镜头不应被压缩
    ])
    new_cfg, r = tl.plan_timeline(cfg)
    assert cfg["segments"][0]["duration"] == 2.0  # 原配置未变
    assert new_cfg["segments"][0]["duration"] == pytest.approx(7.0)
    assert new_cfg["segments"][1]["duration"] == 20.0  # 默认不压缩
    assert r["adjusted_count"] == 1
    assert r["ok"] is True
    assert r["total_before"] == 22.0 and r["total_after"] == 27.0
    assert "PASS" in tl.format_report(r)


def test_plan_timeline_allow_shrink_and_in_place():
    """allow_shrink 压到最短合规时长；in_place 原地修改。"""
    cfg = _cfg([{"type": "image", "duration": 20.0}])
    same, r = tl.plan_timeline(cfg, allow_shrink=True, in_place=True)
    assert same is cfg
    assert cfg["segments"][0]["duration"] == pytest.approx(1.1)
    assert r["adjusted_count"] == 1 and r["ok"] is True


def test_attach_word_times_sidecar(tmp_path):
    """sidecar .words.json 命中后按真实发音结束时刻计算停留。"""
    p = vv.seg_audio_path(tmp_path, 0, prefix="ut", ext=".mp3").with_suffix(".words.json")
    p.write_text(json.dumps({"words": [{"t": 0.1, "text": "第"}, {"t": 2.0, "text": "步"}]}),
                 encoding="utf-8")
    cfg = _cfg([{"type": "step", "subtitle": "第一步", "duration": 3.0,
                 "narration": "第一步", "narration_sec": 2.0}],
               audio_dir=str(tmp_path), audio_prefix="ut")
    r = tl.check_timeline(cfg, attach_sidecars=True)
    assert r["segments"][0]["has_word_times"] is True
    assert r["segments"][0]["element_done_at"] == pytest.approx(2.0)
    assert r["segments"][0]["tail_hold"] == pytest.approx(1.0)
    assert r["ok"] is False  # 1.0 < 1.1，需补 0.1s
    _, planned = tl.plan_timeline(cfg, attach_sidecars=True)
    assert planned["ok"] is True
    assert planned["segments"][0]["duration"] == pytest.approx(3.1)


# ---------- retime 模式：按实测时长反推打字机节奏 ----------

def test_plan_timeline_retime_keeps_duration():
    """retime 模式优先缩短打字机占镜比例，保持时长和旁白同步不变。"""
    cfg = _cfg([{"type": "step", "duration": 6.2, "subtitle": "第一步说明",
                 "narration_sec": 5.4}])
    new_cfg, r = tl.plan_timeline(cfg, mode="retime")
    assert r["ok"] is True and r["mode"] == "retime" and r["retimed_count"] == 1
    assert r["total_before"] == r["total_after"] == 6.2  # 时长不变，无静音尾
    # 反推 fill = (6.2 - 1.1 - 0.3) / 6.2 ≈ 0.7742
    assert new_cfg["segments"][0]["typewriter_fill"] == pytest.approx(0.7741, abs=0.0002)
    assert tl.element_done_at(new_cfg["segments"][0], 6.2) == pytest.approx(5.1, abs=0.001)


def test_plan_timeline_retime_falls_back_to_pad():
    """打字机需快过 0.2 占镜比例时退回补足时长，保证可读。"""
    cfg = _cfg([{"type": "case", "duration": 1.6, "cmd": "pip install viralpipe"}])
    new_cfg, r = tl.plan_timeline(cfg, mode="retime")
    assert r["ok"] is True and r["retimed_count"] == 0
    assert new_cfg["segments"][0]["typewriter_fill"] == tl.TYPEWRITER_MIN_FILL
    assert new_cfg["segments"][0]["duration"] == pytest.approx(1.88)


def test_plan_timeline_invalid_mode():
    """非法 mode 直接报 ValueError。"""
    with pytest.raises(ValueError):
        tl.plan_timeline(_cfg([]), mode="unknown")


def test_draw_segment_honors_typewriter_fill():
    """video.draw_segment 真实渲染读取 typewriter_fill（参数生效非摆设）。"""
    vv.init(_cfg([{"type": "end", "duration": 4.0, "text": "照着做就行",
                   "typewriter_fill": 0.5}]))
    seg = vv.SEGS[0][3]
    im_early = vv.draw_segment(1.0, 0.0, 4.0, 0, seg)  # 0.2 + 0.5*1.0 = 0.7 字
    im_late = vv.draw_segment(2.5, 0.0, 4.0, 0, seg)   # 0.2 + 0.5*2.5 = 1.45 字
    assert im_early.tobytes() != im_late.tobytes()  # 字幕推进，画面确实变化


# ---------- video.init 集成与向后兼容 ----------

def test_video_init_opt_in_padding():
    """显式开启 tail_hold_sec 时 video.SEGS 自动补足时长。"""
    cfg = _cfg([{"type": "image", "duration": 0.5}], tail_hold_sec=1.1)
    vv.init(cfg)
    assert vv.SEGS[0][2] - vv.SEGS[0][1] == pytest.approx(1.1)
    assert cfg["segments"][0]["duration"] == pytest.approx(1.1)  # 原地写回


def test_video_init_backward_compatible():
    """不配置停留阈值时历史时长逐秒保留。"""
    cfg = _cfg([{"type": "image", "duration": 0.5}])
    vv.init(cfg)
    assert vv.SEGS[0][2] - vv.SEGS[0][1] == pytest.approx(0.5)


# ---------- CLI 冒烟 ----------

def test_cli_timeline_plan_and_check(tmp_path):
    """timeline-plan 写回配置；timeline-check 检查前后退出码 1 → 0；坏输入码 2。"""
    src = tmp_path / "cfg.json"
    out = tmp_path / "cfg_planned.json"
    rep = tmp_path / "report.txt"
    src.write_text(json.dumps(_cfg([{"type": "step", "duration": 2.0, "subtitle": "说明"}])),
                   encoding="utf-8")
    cmd = [sys.executable, "-m", "viralpipe.cli", "timeline-check", "--config", str(src)]
    assert subprocess.run(cmd, capture_output=True, text=True).returncode == 1
    cmd = [sys.executable, "-m", "viralpipe.cli", "timeline-plan", "--config", str(src),
           "--out", str(out), "--report", str(rep)]
    r = subprocess.run(cmd, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert json.loads(out.read_text(encoding="utf-8"))["segments"][0]["duration"] == pytest.approx(7.0)
    assert "PASS" in rep.read_text(encoding="utf-8")
    assert subprocess.run([sys.executable, "-m", "viralpipe.cli", "timeline-check",
                           "--config", str(out)], capture_output=True, text=True).returncode == 0
    assert subprocess.run([sys.executable, "-m", "viralpipe.cli", "timeline-check",
                           "--config", str(tmp_path / "missing.json")],
                          capture_output=True, text=True).returncode == 2
    # retime 模式：时长不变，写回 typewriter_fill
    rt = tmp_path / "cfg_retime.json"
    r = subprocess.run([sys.executable, "-m", "viralpipe.cli", "timeline-plan",
                        "--config", str(src), "--out", str(rt), "--mode", "retime"],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    rt_cfg = json.loads(rt.read_text(encoding="utf-8"))
    assert rt_cfg["segments"][0]["duration"] == 2.0
    assert "typewriter_fill" in rt_cfg["segments"][0]
    assert subprocess.run([sys.executable, "-m", "viralpipe.cli", "timeline-check",
                           "--config", str(rt)], capture_output=True, text=True).returncode == 0
