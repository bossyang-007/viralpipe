# -*- coding: utf-8 -*-
"""阶段31 事实清单与出处溯源门禁单元测试（纯标准库 + pytest）。"""
import json
import subprocess
import sys

import pytest

from viralpipe import facts, gates


def _fact(claim, status="verified", **kw):
    base = {
        "id": facts._stable_id(claim), "claim": claim, "status": status,
        "source_url": "https://example.com/official/release", "source_date": "2026-12-20",
        "evidence_level": "official", "formula": "", "note": "", "version": "1.0", "used_in": "正文",
    }
    base.update(kw)
    return base


def test_stable_id_deterministic():
    """稳定事实 ID 只取决于有效字流，不受标点/空白影响。"""
    assert facts._stable_id("viralpipe 0.25.0 发布") == facts._stable_id("viralpipe0.25.0发布")
    assert facts._stable_id("A") != facts._stable_id("B")


def test_extract_claims_categories():
    """数字/版本/日期/时效词/官方声明/引文都能被抽成候选事实句。"""
    text = (
        "据官方公告，viralpipe 0.25.0 于 2026-12-20 发布，支持 1080p 输出。\n"
        "最新热搜榜第一名是某开源项目，获 10.6k Stars。\n"
        "他说「不怕辛苦，怕的是不再被人需要」。\n"
        "今天天气不错。"
    )
    claims = facts.extract_claims(text)
    assert len(claims) == 3
    joined = " ".join("/".join(c["reasons"]) for c in claims)
    assert "版本号" in joined and "日期/时间" in joined and "引文/原话" in joined
    assert all(c["id"].startswith("F") and len(c["id"]) == 9 for c in claims)


def test_extract_claims_dedupe_and_file(tmp_path):
    """重复句合并 occurrences，且支持路径输入与行号定位。"""
    p = tmp_path / "稿.txt"
    p.write_text("官方免费开源，支持 16:9。\n官方免费开源，支持 16:9。\n", encoding="utf-8")
    claims = facts.extract_claims(p)
    assert len(claims) == 1
    assert claims[0]["occurrences"] == 2
    assert claims[0]["line"] == 1


def test_normalize_facts_markdown_table():
    """facts.md 中文表头与稳定 ID 解析。"""
    md = (
        "# 事实清单\n\n"
        "| 事实id | 断言 | 状态 | 出处 | 来源日期 | 证据等级 | 算式 | 备注 | 版本 | 用在 |\n"
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |\n"
        "| F123 | 官方免费开源 | 已核 | https://example.com | 2026-12-20 | 官方核对 |  |  | 1.0 | 正文 |\n"
    )
    rows = facts.normalize_facts(md)
    assert len(rows) == 1
    assert rows[0]["status"] == "verified"  # 中文状态归一为规范枚举
    assert rows[0]["evidence_level"] == "official"
    assert rows[0]["source_url"] == "https://example.com"
    assert rows[0]["used_in"] == "正文"


def test_normalize_facts_json_and_aliases():
    """JSON 列表与中文键别名归一。"""
    raw = [{"断言": "支持 16:9", "状态": "verified", "出处": "https://a.com", "访问日期": "2026-12-20"}]
    rows = facts.normalize_facts(json.dumps(raw, ensure_ascii=False))
    assert rows[0]["claim"] == "支持 16:9"
    assert rows[0]["id"] == facts._stable_id("支持 16:9")
    assert rows[0]["source_date"] == "2026-12-20"
    with pytest.raises(ValueError):
        facts.normalize_facts([123])


def test_pass_verified_fact():
    """已核事实：URL/日期/证据等级齐全且稿中候选句全覆盖 → PASS。"""
    text = "据官方公告，viralpipe 0.25.0 于 2026-12-20 发布，支持 1080p 输出。"
    row = _fact(text)
    rec = facts.check_facts([row], text=text)
    assert rec["ok"] is True
    assert rec["summary"]["error_count"] == 0
    assert rec["summary"]["verified_count"] == 1


def test_unverified_and_not_found_blocks():
    """未核实/未找到出处必须硬拦，禁止进入发布稿。"""
    text = "该工具每月收费 99 元。"
    for st in ("unverified", "not_found"):
        rec = facts.check_facts([_fact(text, status=st, source_url="", source_date="")], text=text)
        codes = [e["code"] for e in rec["errors"]]
        assert "fact_unverified" in codes


def test_url_and_date_three_bottom_lines():
    """三条底线：已核/二手缺 URL 或缺日期硬拦；非 http(s) 链接硬拦。"""
    text = "据官方公告，viralpipe 0.25.0 于 2026-12-20 发布。"
    rec = facts.check_facts([_fact(text, source_url="", source_date="")], text=text)
    codes = [e["code"] for e in rec["errors"]]
    assert "fact_url_missing" in codes and "fact_date_missing" in codes
    rec2 = facts.check_facts([_fact(text, source_url="example.com/foo")], text=text)
    assert "fact_url_invalid" in [e["code"] for e in rec2["errors"]]
    rec3 = facts.check_facts([_fact(text, source_date="2026/13/40")], text=text)
    assert "fact_date_invalid" in [e["code"] for e in rec3["errors"]]


def test_measured_evidence_allows_command_note():
    """本机已实测事实可用命令/实测输出代 URL，但仍须来源日期，空口不行。"""
    text = "本机实测 0.25.0 版本音效合成耗时 6.88 秒。"
    row = _fact(text, source_url="", evidence_level="measured", note="$ python -m viralpipe.cli ... 实测输出 6.88s")
    assert facts.check_facts([row], text=text)["ok"] is True
    row2 = _fact(text, source_url="", evidence_level="measured", note="")
    assert "fact_url_missing" in [e["code"] for e in facts.check_facts([row2], text=text)["errors"]]


def test_computed_requires_formula():
    """派生数字状态为计算时必须给算式。"""
    text = "实测提速 43%。"
    rec = facts.check_facts([_fact(text, status="computed", formula="")], text=text)
    assert "fact_formula_missing" in [e["code"] for e in rec["errors"]]
    rec2 = facts.check_facts([_fact(text, status="computed", formula="(65.01-37.0)/65.01")], text=text)
    assert rec2["ok"] is True


def test_uncovered_claim_and_unmatched_fact():
    """稿中有事实句无条目硬拦；表里有条目稿中找不到给警告。"""
    text = "据官方公告，viralpipe 0.25.0 于 2026-12-20 发布。"
    rec = facts.check_facts([], text=text)
    assert "fact_claim_uncovered" in [e["code"] for e in rec["errors"]]
    rec2 = facts.check_facts([_fact("另一句完全无关的 88% 统计")], text=text)
    assert "fact_claim_unmatched" in [w["code"] for w in rec2["warnings"]]


def test_rendered_number_unsourced():
    """画面 spec / 旁白里凭空出现的数字必须被拦。"""
    text = "据官方公告，viralpipe 0.25.0 于 2026-12-20 发布。"
    row = _fact(text)
    spec = {"cover_title": "效率提升 73% 的教程", "steps": []}
    rec = facts.check_facts([row], text=text, spec=spec)
    assert "fact_number_unsourced" in [e["code"] for e in rec["errors"]]
    # 把数字回源登记后放行
    row2 = _fact("该教程效率提升 73%", status="computed", formula="(100-27)/100")
    rec2 = facts.check_facts([row, row2], text=text + " 该教程效率提升 73%", spec=spec)
    assert rec2["ok"] is True


def test_stale_date_and_strict():
    """来源日期超龄仅警告，--strict 才一票否决。"""
    text = "据官方公告，viralpipe 0.25.0 发布。"
    row = _fact(text, source_date="2020-01-01")
    rec = facts.check_facts([row], text=text)
    assert rec["ok"] is True
    assert "fact_stale_date" in [w["code"] for w in rec["warnings"]]
    rec2 = facts.check_facts([row], text=text, strict=True)
    assert rec2["ok"] is False


def test_conditional_no_note_and_conflict():
    """条件性事实缺条件说明给警告；同一断言冲突口径不给分歧说明硬拦。"""
    text = "该套餐仅企业版支持 1080p 导出。"
    row = _fact(text, evidence_level="conditional", note="")
    rec = facts.check_facts([row], text=text)
    assert "fact_conditional_no_note" in [w["code"] for w in rec["warnings"]]
    row2 = _fact(text, id="", source_url="https://other.example.com", source_date="2026-12-21",
                 note="与官方文档口径冲突：第三方报道称免费")
    rec2 = facts.check_facts([row, row2], text=text)
    assert rec2["ok"] is True
    row3 = _fact(text, id="", source_url="https://other.example.com", source_date="2026-12-21", note="")
    rec3 = facts.check_facts([row, row3], text=text)
    assert "fact_conflict_undocumented" in [e["code"] for e in rec3["errors"]]


def test_duplicate_id_empty_claim_invalid_status():
    """脏事实表条目不得静默放过。"""
    text = "据官方公告，viralpipe 0.25.0 发布。"
    good = _fact(text)
    rec = facts.check_facts([good, good, _fact("", status="也许")], text=text)
    codes = [e["code"] for e in rec["errors"]]
    assert "fact_id_duplicate" in codes
    assert "fact_claim_empty" in codes
    assert "fact_status_invalid" in codes


def test_format_and_dump_report(tmp_path):
    """文本/JSON 回执落盘。"""
    text = "据官方公告，viralpipe 0.25.0 于 2026-12-20 发布。"
    rec = facts.run_facts_qc([_fact(text)], text=text)
    assert "PASS" in facts.format_report(rec)
    t = facts.dump_report(rec, tmp_path / "f.txt")
    j = facts.dump_report(rec, tmp_path / "f.json", as_json=True)
    assert "事实清单" in t.read_text(encoding="utf-8")
    assert json.loads(j.read_text(encoding="utf-8"))["schema"] == facts.FACTS_SCHEMA


def test_gate_integration_and_root_cause():
    """统一指标门接入事实门禁，错误码全登记且归 facts 根因类。"""
    text = "据官方公告，viralpipe 0.25.0 于 2026-12-20 发布。"
    rec = gates.run_gate(facts=[], facts_text=text)
    assert rec["ok"] is False
    assert any(s["name"] == "facts" for s in rec["stages"])
    assert rec["decisions"][0]["category"] == "facts"
    assert rec["summary"]["unknown_code_count"] == 0
    for code in facts_check_codes():
        assert code in gates.CODE_CATALOG, code


def facts_check_codes():
    """本模块所有错误码清单（守护 gates 登记完整性）。"""
    return [
        "fact_claim_empty", "fact_id_duplicate", "fact_status_invalid", "fact_unverified",
        "fact_url_missing", "fact_url_invalid", "fact_date_missing", "fact_date_invalid",
        "fact_date_future", "fact_formula_missing", "fact_evidence_invalid",
        "fact_conflict_undocumented", "fact_claim_uncovered", "fact_claim_unmatched",
        "fact_number_unsourced", "fact_stale_date", "fact_conditional_no_note",
    ]


def test_cli_facts_extract_and_qc(tmp_path):
    """CLI 端到端：facts-extract 出模板 → facts-qc 检未填状态 → 补齐后 PASS。"""
    text = "据官方公告，viralpipe 0.25.0 于 2026-12-20 发布。"
    src = tmp_path / "稿.txt"
    src.write_text(text, encoding="utf-8")
    tpl = tmp_path / "facts.md"
    r1 = subprocess.run([sys.executable, "-m", "viralpipe.cli", "facts-extract",
                         "--text", str(src), "--out", str(tpl)],
                        capture_output=True, text=True)
    assert r1.returncode == 0, r1.stderr
    assert "| 状态 |" in tpl.read_text(encoding="utf-8")
    r2 = subprocess.run([sys.executable, "-m", "viralpipe.cli", "facts-qc",
                         "--facts", str(tpl), "--text", str(src)],
                        capture_output=True, text=True)
    assert r2.returncode == 1
    assert "fact_status_invalid" in r2.stdout + r2.stderr
    # 用合法条目覆盖模板
    tpl.write_text("| id | claim | status | source_url | source_date | evidence_level |\n"
                   "| --- | --- | --- | --- | --- | --- |\n"
                   f"| {facts._stable_id(text)} | {text} | 已核 | https://example.com | 2026-12-20 | 官方核对 |\n",
                   encoding="utf-8")
    r3 = subprocess.run([sys.executable, "-m", "viralpipe.cli", "facts-qc",
                         "--facts", str(tpl), "--text", str(src)],
                        capture_output=True, text=True)
    assert r3.returncode == 0, r3.stdout + r3.stderr
