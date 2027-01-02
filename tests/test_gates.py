# -*- coding: utf-8 -*-
"""阶段28：确定性指标门 + 结构化根因分类回执单元测试。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from viralpipe import gates
from viralpipe.cli import main as cli_main


def test_classify_exact_code():
    """已登记错误码给出精确根因、补救动作与复验命令。"""
    r = gates.classify_failure("audio_track_missing", "无音轨")
    assert r["category"] == "audio_track"
    assert r["label"] == "音轨链路"
    assert r["known"] is True
    assert "音频流" in r["root_cause"]
    assert "mux-video" in r["remedy"]
    assert "audio-check" in r["verify"]


def test_classify_prefix_fallback():
    """未登记但命中前缀的错误码归入对应根因类，known=False。"""
    r = gates.classify_failure("ledger_block_newkind", "某块漏字")
    assert r["category"] == "content_ledger"
    assert r["known"] is False
    assert "账本" in r["label"]


def test_classify_unknown():
    """完全未知的错误码归入 unknown 并保留现象描述。"""
    r = gates.classify_failure("zzz_surprise", "奇怪现象")
    assert r["category"] == "unknown"
    assert r["known"] is False
    assert "奇怪现象" in r["root_cause"]
    assert "CODE_CATALOG" in r["remedy"]


def test_categories_cover_all_registered_codes():
    """CODE_CATALOG 所有分类都必须存在于 CATEGORIES，防止脏配置。"""
    assert set(gates.CATEGORIES) - {"unknown"} == {
        "audio_track", "audio_mastering", "narration", "subtitle",
        "layout", "timeline", "content_ledger", "visual_gate", "frame_readcheck", "scene_audio", "facts",
    }
    for code, (cat, cause, remedy) in gates.CODE_CATALOG.items():
        assert cat in gates.CATEGORIES, code
        assert cause and remedy, code


def test_normalize_report_heterogeneous():
    """兼容 errors/warnings/violations 及异构 detail 字段。"""
    rep = {
        "errors": [{"code": "audio_silent", "detail": "mean=-inf"}],
        "warnings": [{"code": "subtitle_over_limit", "message": "22字"}],
        "violations": [{"code": "tail_hold_short", "index": 2, "tail_hold": 0.4}],
    }
    rows = gates.normalize_report("demo", rep)
    assert len(rows) == 3
    assert [r["severity"] for r in rows] == ["error", "warning", "error"]
    assert rows[0]["category"] == "audio_track"
    assert rows[1]["category"] == "subtitle"
    assert rows[2]["category"] == "timeline"
    assert "tail_hold=0.4" in rows[2]["detail"]


def test_build_decisions_grouping_and_escalation():
    """按根因类汇总，错误优先于警告，证据不超过 3 条。"""
    findings = []
    for i in range(5):
        findings.extend(gates.normalize_report("s", {"errors": [
            {"code": "audio_silent", "detail": f"第{i}段静音"},
        ]}))
    findings.extend(gates.normalize_report("s", {"warnings": [
        {"code": "audio_long_silence", "detail": "6s 静音"},
    ]}))
    dec = gates.build_decisions(findings)
    assert len(dec) == 1
    assert dec[0]["category"] == "audio_track"
    assert dec[0]["severity"] == "error"
    assert dec[0]["count"] == 6
    assert len(dec[0]["evidence"]) == 3
    assert set(dec[0]["codes"]) == {"audio_silent", "audio_long_silence"}


def test_run_gate_empty_pass():
    """未传任何输入时门控通过且阶段数为 0。"""
    rec = gates.run_gate()
    assert rec["schema"] == gates.GATE_SCHEMA
    assert rec["ok"] is True
    assert rec["summary"]["stage_count"] == 0
    assert rec["decisions"] == []


def test_run_gate_injected_stages_fail():
    """注入失败回执时汇总 FAIL，且给出结构化根因和机械补救动作。"""
    rec = gates.run_gate(stages={
        "audio_check": {"schema": "viralpipe.audio_check/1.0",
                        "errors": [{"code": "audio_silent", "detail": "mean=-inf"}]},
        "ledger": {"schema": "viralpipe.ledger/1.0",
                   "errors": [{"code": "ledger_block_partial", "detail": "漏「剪映」2字"}]},
    })
    assert rec["ok"] is False
    assert rec["summary"]["error_count"] == 2
    assert {d["category"] for d in rec["decisions"]} == {"audio_track", "content_ledger"}
    assert any("剪映" in f["detail"] for f in rec["findings"])
    text = gates.format_report(rec)
    assert "结构化根因与机械补救" in text
    assert "audio-check" in text and "ledger-qc" in text


def test_run_gate_strict_turns_warning_into_fail():
    """strict=True 下警告也一票否决。"""
    rep = {"warnings": [{"code": "subtitle_over_limit", "detail": "20字"}]}
    assert gates.run_gate(stages={"subtitle": rep})["ok"] is True
    assert gates.run_gate(stages={"subtitle": rep}, strict=True)["ok"] is False


def test_run_gate_narration_real():
    """真实口播脚本检查接入指标门。"""
    rec = gates.run_gate(narration="这是一句超过四十个字的口播文案用来触发硬上限错误并且需要被拆成更短的短句以保证语速稳定和听众能听清楚每一句话的内容不丢字不赶节奏。")
    assert rec["ok"] is False
    assert any(f["code"] == "sentence_over_hard_max" for f in rec["findings"])
    assert any(d["category"] == "narration" for d in rec["decisions"])


def test_run_gate_config_and_spec_real(tmp_path: Path):
    """真实视频配置/出图 spec 接入指标门。"""
    cfg = {"segments": [
        {"type": "cover", "duration": 1.0, "title": "短封面", "subtitle": "", "narration": "测试"},
    ]}
    rec = gates.run_gate(config=cfg)
    assert rec["ok"] is False
    assert any(f["code"] == "tail_hold_short" for f in rec["findings"])
    spec = {"cover_title": "标题", "cover_subtitle": "副标题",
            "cover_steps": ["第一步"], "steps": [["第一步", "说明"]], "pitfalls": []}
    rec2 = gates.run_gate(spec=spec)
    assert rec2["summary"]["stage_count"] == 1
    # 缺键应归 ValueError 而不是裸抛 KeyError
    with pytest.raises(ValueError, match="缺少必需键"):
        gates.run_gate(spec={"cover_title": "标题"})


def test_assert_gate_ok_raises_with_remedy():
    """断言失败抛 ValueError，错误信息含根因补救。"""
    with pytest.raises(ValueError, match="交付指标门未通过"):
        gates.assert_gate_ok(stages={"qc": {"errors": [
            {"code": "step_dropped", "detail": "第6步被丢弃"}]}})


def test_dump_report_txt_and_json(tmp_path: Path):
    """回执可落盘 .txt 与 .json，内容可解析。"""
    rec = gates.run_gate(stages={"s": {"errors": [{"code": "audio_clipped", "detail": "peak=0.2"}]}})
    p_json = gates.dump_report(rec, tmp_path / "gate.json")
    p_txt = gates.dump_report(rec, tmp_path / "gate.txt")
    assert json.loads(p_json.read_text(encoding="utf-8"))["ok"] is False
    assert "音轨链路" in p_txt.read_text(encoding="utf-8")


def test_cli_gate_exit_codes(tmp_path: Path):
    """CLI gate 合格码 0 / 不合格码 1 / 参数错码 2。"""
    good = tmp_path / "good.json"
    bad = tmp_path / "bad.json"
    good.write_text(json.dumps({"errors": []}), encoding="utf-8")
    bad.write_text(json.dumps({"errors": [{"code": "audio_track_missing", "detail": "无音轨"}]}), encoding="utf-8")
    assert cli_main(["gate"]) == 0
    assert cli_main(["gate", "--stage-report", f"audio_check={good}"]) == 0
    assert cli_main(["gate", "--stage-report", f"audio_check={bad}"]) == 1
    assert cli_main(["gate", "--stage-report", "invalid_spec", "--out", str(tmp_path / "o.json")]) == 2
    out = tmp_path / "cli_gate.json"
    assert cli_main(["gate", "--stage-report", f"audio_check={bad}", "--out", str(out)]) == 1
    assert json.loads(out.read_text(encoding="utf-8"))["summary"]["error_count"] == 1


def test_gates_module_bans_os_library():
    """代码规范：禁用 os 库做文件操作。"""
    src = (Path(__file__).resolve().parents[1] / "src" / "viralpipe" / "gates.py").read_text(encoding="utf-8")
    assert "import os" not in src
