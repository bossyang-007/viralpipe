# -*- coding: utf-8 -*-
"""subtitle 模块测试：首屏钩子预算 + 字幕块字数双口径 + 双轨对齐（阶段 15）。

覆盖：
- split_subtitle：标点优先拆块、无标点硬切不丢字不切 ASCII 词、上限校验；
- resolve_metrics：覆盖/未知键/越界/软硬上限一致性；
- check_hook：首句实测(sidecar 与时间轴)/估算、首画面、最长静止、违规分级；
- check_subtitle_blocks：≤14 软上限/22 硬上限/平均停留/复用 qc 时间轴口径；
- check_dual_track：数字英文读法/长度漂移/缺 tts 不误报；
- run_hook_qc / format_report / dump_report / CLI hook-qc 退出码契约。
"""
import json

import pytest

import viralpipe.subtitle as S
from viralpipe.cli import main as cli_main


def _caps(texts, start=0.0, dwell=2.0, gap=0.0):
    """构造字幕时间轴夹具：texts 为文本列表，逐条顺排start/end。"""
    out, t = [], start  # 结果缓冲与当前游标
    for text in texts:  # 逐条生成
        out.append({"text": text, "start": round(t, 3), "end": round(t + dwell, 3)})
        t += dwell + gap  # 下一条起点
    return out


# ---------- 指标与拆块 ----------

def test_resolve_metrics_defaults_and_override():
    m = S.resolve_metrics({"subtitle_max_chars": 12})  # 只覆盖一个键
    assert m["subtitle_max_chars"] == 12
    assert m["first_sentence_sec"] == S.HOOK_BUDGET["first_sentence_sec"]
    assert S.HOOK_BUDGET["subtitle_max_chars"] == 14  # 全局默认未被污染


@pytest.mark.parametrize("bad", [{"unknown_key": 1}, {"first_frame_sec": 0},
                                 {"first_frame_sec": -1}, {"first_frame_sec": 99},
                                 {"subtitle_max_chars": 30}])
def test_resolve_metrics_rejects_bad_values(bad):
    with pytest.raises(ValueError):
        S.resolve_metrics(bad)


def test_split_subtitle_keeps_all_chars_and_limit():
    raw = "打开软件，先录一段本人声音，再点保存，最后选这个音色生成视频。"
    chunks = S.split_subtitle(raw, max_chars=12)  # 上限 12 字
    assert len(chunks) >= 3  # 确实拆开了
    assert "".join(chunks) == raw  # 逐字符不丢字
    assert all(S.screen_chars(c) <= 12 for c in chunks)


def test_split_subtitle_hard_cut_no_ascii_word_split():
    raw = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"  # 连续 ASCII 串无标点
    chunks = S.split_subtitle(raw, max_chars=10)
    assert "".join(chunks) == raw  # 不丢字
    assert all(S.screen_chars(c) <= 10 for c in chunks)
    assert chunks[0].isalnum() and chunks[0] != raw  # 确实切开了


def test_split_subtitle_short_passthrough_and_bad_limit():
    assert S.split_subtitle("一句话", max_chars=14) == ["一句话"]
    with pytest.raises(ValueError):
        S.split_subtitle("随便", max_chars=0)


# ---------- 首屏钩子 ----------

def test_check_hook_first_sentence_estimated_ok():
    script = "老板嫌我们年纪大，退休又嫌我们年纪小。今天用三步把这件事讲清楚。"
    res = S.check_hook(script)  # 无实测：估算
    assert res["measured"] is False and res["source"] == "estimated"
    assert res["first_sentence_sec"] <= 5.2
    assert res["ok"]


def test_check_hook_first_sentence_estimated_slow_is_warning():
    script = "这是一句特别特别长的开场白用来测试首句预算超了以后在没有字级时间戳的时候只该给警告不该硬阻断的用例。"  # 远 >5.2*5.2 字
    res = S.check_hook(script)
    assert res["measured"] is False
    assert any(v["code"] == "hook_first_sentence_slow" and v["severity"] == "warning"
               for v in res["violations"])
    assert res["ok"]  # 估算不硬阻断


def test_check_hook_first_sentence_sidecar_measured():
    script = "打开软件录一段声音。"  # 10 字
    sidecar = {"text": script, "words": [
        {"t": 0.0, "text": "打开"}, {"t": 0.4, "text": "软件"},
        {"t": 0.8, "text": "录一段"}, {"t": 1.6, "text": "声音"},
        {"t": 2.2, "text": "。"},
    ]}
    res = S.check_hook(script, sidecar=sidecar)
    assert res["measured"] is True and res["source"] == "word_boundary"
    # 有效字在「声音」(1.6s) 处凑齐，末词按语速补 2/5.2 ≈ 0.385s → 1.985s
    assert res["first_sentence_sec"] == pytest.approx(1.985, abs=0.01)
    assert res["ok"]


def test_check_hook_sidecar_slow_is_error(tmp_path):
    script = "打开软件录一段声音。"  # 10 字
    sidecar = tmp_path / "seg_test_00.words.json"
    sidecar.write_text(json.dumps({"words": [
        {"t": 0.0, "text": "打开"}, {"t": 6.0, "text": "软件录一段声音。"},
    ]}, ensure_ascii=False), encoding="utf-8")
    res = S.check_hook(script, sidecar=sidecar)
    assert res["measured"] is True and res["first_sentence_sec"] > 5.2
    assert any(v["code"] == "hook_first_sentence_slow" and v["severity"] == "error"
               for v in res["violations"])
    assert not res["ok"]


def test_check_hook_first_sentence_from_first_caption():
    script = "打开软件录一段声音。"  # 10 字
    caps = _caps(["打开软件录一段声音。", "第二步保存音色。"], dwell=4.0)
    res = S.check_hook(script, timeline=caps)
    assert res["measured"] is True and res["source"] == "first_caption"
    assert res["first_sentence_sec"] == 4.0


def test_check_hook_first_caption_multi_sentence_proportional():
    script = "录完口播最烦删卡壳对字幕。"  # 首句 14 字
    caps = _caps(["录完口播最烦删卡壳对字幕。今天五步，让豆包指挥剪映替你粗剪。"], dwell=7.45)
    res = S.check_hook(script, timeline=caps)
    assert res["measured"] is True and res["source"] == "first_caption"
    # 首句 12 字 / 全条 27 字 ≈ 3.31s，不误用整条 7.45s
    assert res["first_sentence_sec"] == pytest.approx(7.45 * 12 / 27, abs=0.01)
    assert res["ok"]


def test_check_hook_first_frame_and_static():
    caps = _caps(["第一句「结果」直接上。", "第二句讲步骤。", "第三句讲避坑。"], dwell=3.0)
    caps[0]["visual_at"] = 3.0  # 首画面迟于 2.5s
    caps[2]["visual_at"] = 9.0  # 与 3.0s 间隔 6s > 5s
    caps[2]["total"] = 15.0  # 尾部再静止 6s
    res = S.check_hook("第一句「结果」直接上。", timeline=caps)
    assert res["first_frame_sec"] == 3.0
    assert res["max_static_sec"] == 6.0
    codes = {v["code"] for v in res["violations"]}
    assert "hook_first_frame_slow" in codes and "hook_static_too_long" in codes
    assert not res["ok"]


def test_check_hook_empty_timeline_ok():
    res = S.check_hook("短句开场。")
    assert res["first_frame_sec"] == 0.0 and res["max_static_sec"] == 0.0
    assert res["ok"]


# ---------- 字幕块字数与停留 ----------

def test_check_subtitle_blocks_ok():
    caps = _caps(["先录一段本人声音", "再点保存起个名字", "选它生成视频"])
    res = S.check_subtitle_blocks(caps)
    assert res["checked"] == 3 and res["avg_dwell_sec"] == 2.0
    assert res["ok"] and not res["violations"]


def test_check_subtitle_blocks_over_limit_gives_split_suggestion():
    caps = _caps(["打开软件，先录一段本人声音，再点保存音色。"])  # 18 字，落在 14–22 软超区间
    res = S.check_subtitle_blocks(caps)
    assert any(v["code"] == "subtitle_over_limit" for v in res["violations"])
    sug = next(v["suggestion"] for v in res["violations"] if v["code"] == "subtitle_over_limit")
    assert " / " in sug  # 给出了拆块建议
    assert res["ok"]  # 软上限只是警告


def test_check_subtitle_blocks_hard_over_errors():
    caps = _caps(["一" * 25])  # 25 字 > 22 硬上限
    res = S.check_subtitle_blocks(caps)
    assert any(v["code"] == "subtitle_hard_over" and v["severity"] == "error"
               for v in res["violations"])
    assert not res["ok"]


def test_check_subtitle_blocks_avg_dwell_warning():
    caps = _caps(["先录一段声音", "再点保存命名", "选它生成视频"], dwell=0.4)
    res = S.check_subtitle_blocks(caps)
    assert any(v["code"] == "subtitle_avg_dwell_short" for v in res["violations"])
    assert any(v["code"] == "subtitle_too_short" for v in res["violations"])


def test_check_subtitle_blocks_flash_gap_error():
    caps = _caps(["先录一段声音", "再点保存命名"], dwell=1.5, gap=1.0)
    res = S.check_subtitle_blocks(caps)
    assert any(v["code"] == "subtitle_flash_gap" for v in res["violations"])
    assert not res["ok"]


def test_check_subtitle_blocks_accepts_wrapped_config():
    caps = _caps(["先录一段本人声音", "再点保存起个名字"])
    res = S.check_subtitle_blocks({"captions": caps})  # 包装字典
    assert res["checked"] == 2 and res["ok"]


# ---------- 双轨质检 ----------

def test_check_dual_track_ok_with_alignment():
    blocks = [{"text": "3D 模型一键生成", "tts": "3D 模型一键生成"},
              {"text": "先点保存", "tts": "先点保存"}]
    res = S.check_dual_track(blocks)
    assert res["checked"] == 2 and res["ok"]


def test_check_dual_track_detects_missing_pronunciation():
    blocks = [{"text": "2026 年新工具上线", "tts": "今年新工具上线"}]
    res = S.check_dual_track(blocks)
    assert any(v["code"] == "dual_track_pronunciation" for v in res["violations"])
    assert res["ok"]  # 双轨属提示层，不硬阻断


def test_check_dual_track_detects_length_mismatch():
    blocks = [{"text": "点保存", "tts": "点击右下角的蓝色保存按钮然后等待提示出现"}]
    res = S.check_dual_track(blocks)
    assert any(v["code"] == "dual_track_length_mismatch" for v in res["violations"])


def test_check_dual_track_skips_missing_tts():
    assert S.check_dual_track([{"text": "只有屏幕词"}])["checked"] == 0


# ---------- 总开关、报告、CLI ----------

def test_run_hook_qc_strict_blocks_warning():
    caps = _caps(["打开软件，先录一段本人声音，再点保存音色。"])  # 18 字软超
    report = S.run_hook_qc("打开软件录一段声音。", timeline=caps)
    assert report["all_ok"] is True and report["warnings"]
    strict = S.run_hook_qc("打开软件录一段声音。", timeline=caps, strict=True)
    assert strict["all_ok"] is False
    assert "FAIL" in S.format_report(strict)


def test_run_hook_qc_all_three_parts():
    caps = _caps(["先录一段本人声音", "再点保存起个名字"])
    dual = [{"text": "2026 年", "tts": "今年"}]
    report = S.run_hook_qc("先录一段本人声音。", timeline=caps, dual_track=dual)
    assert set(report["checks"]) == {"hook", "subtitle", "dual_track"}
    assert report["dual_track"]["checked"] == 1
    assert report["all_ok"] is True  # 双轨警告不硬阻断


def test_dump_report_writes_json_and_text(tmp_path):
    report = S.run_hook_qc("短句开场。")
    j, t = tmp_path / "r.json", tmp_path / "r.txt"
    S.dump_report(report, out=j, print_report=t)
    assert json.loads(j.read_text(encoding="utf-8"))["schema"] == S.HOOK_SCHEMA
    assert "PASS" in t.read_text(encoding="utf-8")


def test_cli_hook_qc_pass_and_fail(tmp_path, capsys):
    caps = tmp_path / "caps.json"
    caps.write_text(json.dumps(_caps(["先录一段本人声音", "再点保存起个名字"]),
                               ensure_ascii=False), encoding="utf-8")
    j = tmp_path / "report.json"
    assert cli_main(["hook-qc", "--text", "先录一段本人声音。",
                     "--timeline", str(caps), "--out", str(j)]) == 0
    assert json.loads(j.read_text(encoding="utf-8"))["all_ok"] is True
    assert cli_main(["hook-qc"]) == 2  # 无输入 → 参数错
    assert cli_main(["hook-qc", "--timeline", str(tmp_path / "missing.json")]) == 2
    caps.write_text(json.dumps(_caps(["一" * 25]), ensure_ascii=False), encoding="utf-8")
    assert cli_main(["hook-qc", "--timeline", str(caps)]) == 1  # 硬上限 → 不合格
