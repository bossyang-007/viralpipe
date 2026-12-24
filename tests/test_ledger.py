# -*- coding: utf-8 -*-
"""原文块账本（阶段 16）单元测试：逐块对账、漏字定位、格式残留、多流报告与 CLI 契约。"""
import json
from pathlib import Path

import pytest

from viralpipe.ledger import (
    LEDGER_SCHEMA, as_blocks, as_chunks, dump_report, effective,
    format_report, reconcile, run_ledger_qc,
)


def test_effective_keeps_cjk_alnum_only():
    """有效字流只保留汉字/字母/数字，剔标点空白与 markdown 符号。"""
    assert effective("今天五步，学会 **PIL** 出图！\n第 1 步：") == "今天五步学会PIL出图第1步"


def test_effective_none():
    """None 视为空串不报错。"""
    assert effective(None) == ""


def test_as_blocks_plain_text():
    """纯文本按空行/换行切块并给稳定编号。"""
    blocks = as_blocks("第一段内容。\n\n第二段内容。\n第三段内容。")
    assert [b["id"] for b in blocks] == ["b1", "b2", "b3"]
    assert blocks[0]["text"] == "第一段内容。"
    assert all(not b["optional"] for b in blocks)


def test_as_blocks_html_strips_tags_and_script():
    """HTML 抽块级文本，跳过 script/style 与注释。"""
    html = ("<html><head><style>.a{color:red}</style></head><body>"
            "<h1>标题一</h1><p>正文 **粗体**</p>"
            "<script>var x=1;</script><p>第二块</p></body></html>")
    blocks = as_blocks(html)
    assert [b["text"] for b in blocks] == ["标题一", "正文 **粗体**", "第二块"]


def test_as_blocks_list_dict_id_and_optional():
    """列表字典尊重自定义 id 与 optional 标记。"""
    blocks = as_blocks([
        {"id": "s1", "text": "开场钩子"},
        {"id": "s2", "content": "投票互动", "optional": True},
    ])
    assert [b["id"] for b in blocks] == ["s1", "s2"]
    assert blocks[1]["optional"] is True


def test_as_blocks_writer_sections():
    """writer 的 heading+body 结构合成一块。"""
    blocks = as_blocks({"sections": [{"heading": "准备工作", "body": "装好依赖"}]})
    assert blocks[0]["text"] == "准备工作 装好依赖"


def test_as_blocks_from_path(tmp_path):
    """支持 Path 读 txt/json。"""
    p = tmp_path / "src.txt"
    p.write_text("块一\n块二", encoding="utf-8")
    assert [b["text"] for b in as_blocks(p)] == ["块一", "块二"]
    j = tmp_path / "src.json"
    j.write_text(json.dumps({"blocks": [{"text": "甲"}, {"text": "乙"}]}), encoding="utf-8")
    assert [b["text"] for b in as_blocks(j)] == ["甲", "乙"]


def test_as_chunks_plain_and_timeline():
    """纯文本与字幕时间轴归一为带标签块。"""
    assert as_chunks("第一行\n第二行")[0]["label"] == "文本#1"
    tl = [{"text": "第一句", "start": 0, "end": 2}, {"text": "第二句", "start": 2, "end": 4}]
    assert [c["text"] for c in as_chunks(tl)] == ["第一句", "第二句"]


def test_as_chunks_manifest_spec():
    """manifest spec 的封面/步骤/避坑全部展开，顺序确定。"""
    spec = {"cover_title": "标题", "cover_subtitle": "副标题",
            "cover_steps": ["一", "二"], "steps": [["步一", "说明一"]],
            "pitfalls": ["坑一"]}
    chunks = as_chunks(spec)
    assert [c["label"] for c in chunks] == [
        "cover_title", "cover_subtitle", "cover_steps#1", "cover_steps#2",
        "steps#1.1", "steps#1.2", "pitfalls#1"]
    assert chunks[4]["text"] == "步一"


def test_as_chunks_video_config_expands_all_fields():
    """视频配置同时展开字幕/旁白/画面行，不丢字段。"""
    cfg = {"segments": [{"subtitle": "字幕一", "narration": "旁白一",
                         "lines": ["行一", "行二"]}]}
    chunks = as_chunks(cfg)
    assert [c["label"] for c in chunks] == [
        "segments#1.subtitle", "segments#1.narration",
        "segments#1.lines#1", "segments#1.lines#2"]


def test_reconcile_exact_across_chunks():
    """源块被拆到多个产物块里仍算完整承接。"""
    blocks = as_blocks(["第一句原文", "第二句原文"])
    chunks = as_chunks(["第一句", "原文", "第二句原文"])
    res = reconcile(blocks, chunks)
    assert res["ok"] is True
    assert res["blocks_ok"] == 2
    assert res["coverage"] == 1.0
    assert res["rows"][0]["chunks"] == ["块#1", "块#2"]


def test_reconcile_order_enforced():
    """源块顺序倒置必须检出，防止串块。"""
    blocks = as_blocks(["甲内容", "乙内容"])
    chunks = as_chunks(["乙内容", "甲内容"])
    res = reconcile(blocks, chunks)
    assert res["ok"] is False
    assert res["rows"][0]["status"] == "missing"
    assert res["rows"][0]["missing"] == "甲内容"


def test_reconcile_partial_drops_exact_chars():
    """块中间漏字时精确指出漏掉哪些字。"""
    blocks = as_blocks(["今天五步学会做图"])
    chunks = as_chunks(["今天五步学会做图".replace("五", "")])
    res = reconcile(blocks, chunks)
    assert res["ok"] is False
    assert res["rows"][0]["status"] == "partial"
    assert res["rows"][0]["missing"] == "五"
    assert res["missing_chars"] == 1


def test_reconcile_whole_block_missing():
    """整块丢失被标 missing，覆盖率下降。"""
    blocks = as_blocks(["甲内容", "乙内容", "丙内容"])
    chunks = as_chunks(["甲内容", "丙内容"])
    res = reconcile(blocks, chunks)
    assert res["blocks_missing"] == 1
    assert res["rows"][1]["id"] == "b2"
    assert res["rows"][1]["status"] == "missing"
    assert res["coverage"] == pytest.approx(2 / 3, abs=1e-3)


def test_reconcile_allow_omit_and_optional():
    """显式省略与 optional 标记都不算漏字。"""
    blocks = as_blocks([{"id": "a", "text": "开场"},
                        {"id": "b", "text": "投票", "optional": True},
                        {"id": "c", "text": "收尾"}])
    chunks = as_chunks(["开场收尾"])
    res = reconcile(blocks, chunks)
    assert res["ok"] is True
    assert res["blocks_omitted"] == 1
    # 非 optional 的块用 allow_omit 指定也可放行
    blocks2 = as_blocks(["开场", "版权声明", "收尾"])
    res2 = reconcile(blocks2, chunks, allow_omit={"b2"})
    assert res2["ok"] is True


def test_reconcile_duplicate_blocks():
    """原文里重复出现的同内容块需被按次承接。"""
    blocks = as_blocks(["重复内容", "中间块", "重复内容"])
    chunks = as_chunks(["重复内容", "中间块"])
    res = reconcile(blocks, chunks)
    assert res["blocks_missing"] == 1
    assert res["rows"][2]["status"] == "missing"
    assert as_chunks(["重复内容", "中间块", "重复内容"]) and reconcile(
        blocks, as_chunks(["重复内容", "中间块", "重复内容"]))["ok"] is True


def test_reconcile_residual_marker():
    """产物里冒出源文没有的星号等标记，触发格式残留预警。"""
    blocks = as_blocks(["正文不含星号"])
    chunks = as_chunks(["**正文不含星号**"])
    res = reconcile(blocks, chunks)
    assert res["ok"] is False  # reconcile 的 ok 把残留也算不通过
    assert len(res["residual_markers"]) == 1
    assert "**" in res["residual_markers"][0]["markers"]


def test_reconcile_source_marker_not_flagged():
    """源文本身含标记时，产物原样保留不算残留。"""
    blocks = as_blocks(["**加粗原文**"])
    res = reconcile(blocks, as_chunks(["**加粗原文**"]))
    assert res["ok"] is True
    assert not res["residual_markers"]


def test_residual_html_tag_detected():
    """产物残留尖括号标签也进残留清单。"""
    res = reconcile(as_blocks(["纯文本"]), as_chunks(["<p>纯文本</p>"]))
    assert any("<p>" in m["markers"] for m in res["residual_markers"])


def test_reconcile_no_cascade_on_single_block_drop():
    """单块漏字不得引起后续完好块级联误报。"""
    blocks = as_blocks(["第一段完整原文", "第二段完整原文", "第三段完整原文"])
    chunks = as_chunks(["第一段完整原", "第二段完整原文", "第三段完整原文"])
    res = reconcile(blocks, chunks)
    assert res["blocks_missing"] == 1
    assert res["rows"][0]["status"] == "partial"
    assert res["rows"][1]["status"] == "ok"
    assert res["rows"][2]["status"] == "ok"


def test_reconcile_no_fuzzy_misfit():
    """不同块不得因局部重合被模糊对齐误判为「漏一个字」。"""
    blocks = as_blocks(["甲内容", "乙内容", "丙内容"])
    res = reconcile(blocks, as_chunks(["甲内容", "丙内容"]))
    assert res["blocks_missing"] == 1
    assert res["rows"][1]["missing"] == "乙内容"


def test_run_ledger_qc_multi_stream():
    """多流对账各自独立报告，错误与警告分级汇总。"""
    source = "第一段内容。\n第二段内容。"
    targets = {"narration": "第一段内容。\n第二段内容。",
               "subtitles": "第一段内容。\n第二段内。"}
    rep = run_ledger_qc(source, targets)
    assert rep["schema"] == LEDGER_SCHEMA
    assert rep["checks"]["narration"] is True
    assert rep["checks"]["subtitles"] is False
    assert len(rep["errors"]) == 1
    assert rep["errors"][0]["code"] == "ledger_block_partial"
    assert rep["all_ok"] is False


def test_run_ledger_qc_residual_warning_strict():
    """格式残留属警告，strict 才一票否决。"""
    rep = run_ledger_qc("正文一句话", {"narration": "**正文一句话**"})
    assert rep["errors"] == []
    assert len(rep["warnings"]) == 1
    assert rep["all_ok"] is True
    rep_strict = run_ledger_qc("正文一句话", {"narration": "**正文一句话**"}, strict=True)
    assert rep_strict["all_ok"] is False


def test_run_ledger_qc_min_coverage():
    """调用方可设覆盖率硬门槛。"""
    rep = run_ledger_qc(["甲", "乙", "丙"], {"narration": "甲乙"},
                        metrics={"min_coverage": 0.9})
    assert any(e["code"] == "ledger_coverage_low" for e in rep["errors"])


def test_run_ledger_qc_invalid_params():
    """未知指标与空 targets 报 ValueError。"""
    with pytest.raises(ValueError):
        run_ledger_qc("甲", {"narration": "甲"}, metrics={"unknown": 1})
    with pytest.raises(ValueError):
        run_ledger_qc("甲", {})


def test_format_and_dump_report(tmp_path):
    """文本与 JSON 报告均可落盘且内容可读。"""
    rep = run_ledger_qc("甲内容", {"narration": "甲内容"}, strict=True)
    text = format_report(rep)
    assert "PASS" in text and "原文块账本质检报告" in text
    jp, tp = tmp_path / "r.json", tmp_path / "r.txt"
    dump_report(rep, out=jp, print_report=tp)
    assert json.loads(jp.read_text(encoding="utf-8"))["all_ok"] is True
    assert "PASS" in tp.read_text(encoding="utf-8")


def test_cli_ledger_qc(tmp_path):
    """CLI ledger-qc：通过 0、漏字 1、参数错 2，且报告落盘。"""
    from viralpipe.cli import main

    src = tmp_path / "source.txt"
    nar = tmp_path / "nar.txt"
    rep = tmp_path / "report.txt"
    src.write_text("开场钩子。\n第二步说明。", encoding="utf-8")
    nar.write_text("开场钩子。\n第二步说明。", encoding="utf-8")
    assert main(["ledger-qc", "--source", str(src), "--narration", str(nar),
                 "--report", str(rep)]) == 0
    assert "PASS" in rep.read_text(encoding="utf-8")
    # 漏一个字 → 退出码 1
    nar.write_text("开场钩子。\n第二步明。", encoding="utf-8")
    assert main(["ledger-qc", "--source", str(src), "--narration", str(nar)]) == 1
    # 文件不存在 → 退出码 2
    assert main(["ledger-qc", "--source", str(tmp_path / "missing.txt"),
                 "--narration", str(nar)]) == 2


def test_cli_ledger_qc_config_field(tmp_path):
    """CLI --config-field 只取指定字段对账（真实视频配置场景）。"""
    from viralpipe.cli import main

    cfg = tmp_path / "cfg.json"
    cfg.write_text(json.dumps({"segments": [
        {"narration": "旁白一", "subtitle": "字幕一"},
        {"narration": "旁白二", "subtitle": "字幕二"},
    ]}, ensure_ascii=False), encoding="utf-8")
    src = tmp_path / "src.txt"
    src.write_text("旁白一\n旁白二", encoding="utf-8")
    assert main(["ledger-qc", "--source", str(src), "--config", str(cfg),
                 "--config-field", "narration"]) == 0
    # 选错字段（字幕流不含旁白字）→ 退出码 1
    assert main(["ledger-qc", "--source", str(src), "--config", str(cfg),
                 "--config-field", "subtitle"]) == 1
