# -*- coding: utf-8 -*-
"""qc 模块测试：可证伪质量指标集 + 渲染前/后自动质检。

覆盖：
- 正常 spec 在三尺寸下版面质检零错误；
- 截断/丢步骤/说明溢出/避坑溢出等错误被真实字体测量抓到；
- 单字成行与视频号中央 60% 安全区作为警告分级；
- 语速（字/秒）、字幕停留/闪断/末镜停留指标；
- 出图文件级质检（缺失/空白/过小）；
- run_qc 严格模式、报告渲染、manifest 联动、CLI 退出码契约。
"""
import json
import subprocess
import sys

from PIL import Image

from viralpipe import manifest as M
from viralpipe import qc as Q
from viralpipe.cli import main as cli_main

# 三尺寸通用正常 spec：短标题、短说明，确保零截断
GOOD_SPEC = M.normalize_spec(
    "三步做出教程图", "确定性出图流水线",
    ["准备", "生成", "验收"],
    [("准备", "整理步骤"), ("生成", "运行脚本"), ("验收", "核对摘要")],
    ["坑一：别换字体", "坑二：别改尺寸"],
    themes=("classic",), sizes=("16:9", "9:16", "3:4"),
)


def _codes(issues):
    """抽取问题码集合，便于断言具体检出项。"""
    return {x["code"] for x in issues}


def test_normal_spec_passes_all_sizes():
    """正常 spec 在 16:9 / 9:16 / 3:4 下版面零错误。"""
    r = Q.check_layout(GOOD_SPEC)
    assert r["errors"] == [], f"正常 spec 误报错误：{r['errors']}"
    assert r["stats"]["cover_checked"] == 3
    assert r["stats"]["steps_checked"] == 3
    assert r["stats"]["pitfalls_checked"] == 3


def test_detect_truncation_and_drop():
    """超长标题/步骤溢出/横版步骤超 6 条，都被抓成 error。"""
    spec = M.normalize_spec(
        "这是一个刻意写到极其长以至于在任何尺寸下都必然被截断的主标题用于质检测试",
        "同样非常长的副标题用来验证单行截断检测是否真的按字体宽度测量而不是按字数估算",
        ["第一步很长很长很长很长很长很长", "二", "三",
         "四", "五", "六", "第七条会被横版丢弃"],
        [("标题也很长很长很长很长很长很长很长很长很长很长", "说明" * 60),
         ("第二步", "说明二")],
        ["避坑" * 80],
        themes=("classic",), sizes=("16:9", "9:16", "3:4"),
    )
    r = Q.check_layout(spec)
    codes = _codes(r["errors"])
    assert "cover_title_truncated" in codes or "cover_title_overflow" in codes
    assert "cover_subtitle_truncated" in codes
    assert "cover_step_dropped" in codes
    assert "cover_step_overflow" in codes
    assert "step_title_truncated" in codes
    assert "step_desc_overflow" in codes
    assert "pitfall_overflow" in codes


def test_warnings_are_non_blocking_by_default():
    """单字成行 / 安全区超出归入 warnings，strict=True 才一票否决。"""
    spec = M.normalize_spec(
        "超长标题需要折行并且宽度会超出视频号分享卡片中央百分之六十安全区范围",
        "副标题", ["A", "B", "C"], [("一", "说明一")], ["坑一"],
        themes=("classic",), sizes=("9:16",),
    )
    r = Q.run_qc(spec=spec)
    codes = _codes(r["warnings"])
    assert "safe_zone_violation" in codes
    assert r["all_ok"] is True  # 默认只卡 errors
    r_strict = Q.run_qc(spec=spec, strict=True)
    assert r_strict["all_ok"] is False
    assert r_strict["checks"]["all_ok"] is False


def test_pace_ok_and_too_fast():
    """语速指标：合规通过，超标报错，段数不匹配抛 ValueError。"""
    ok = Q.check_pace("这是一段正常语速的教程旁白内容", 10.0)
    assert ok["ok"] is True and ok["chars_per_sec"] <= Q.METRICS["max_chars_per_sec"]
    fast = Q.check_pace("一二三四五六七八九十" * 6, 2.0)
    assert fast["ok"] is False and len(fast["violations"]) == 1
    # 多段列表口径
    multi = Q.check_pace(["一二三四五" * 4, "一二三四五"], [2.0, 2.0])
    assert multi["ok"] is False
    try:
        Q.check_pace(["甲", "乙"], [1.0])
    except ValueError:
        pass
    else:
        raise AssertionError("段数不一致应抛 ValueError")


def test_timeline_short_dwell_gap_and_last_dwell():
    """时间轴指标：字幕过短、闪断空档、末镜停留不足都能被量化。"""
    bad = Q.check_timeline([
        {"text": "一", "start": 0.0, "end": 0.2},   # 过短（0.2 < 0.55）
        {"text": "二", "start": 2.0, "end": 2.8},   # 与前一条空档 1.8s > 0.6
        {"text": "三", "start": 2.8, "end": 3.6, "total": 3.8},  # 末停留 0.2 < 1.1
    ])
    assert bad["ok"] is False
    assert bad["short_dwell_count"] == 1
    assert bad["flash_gap_count"] == 1
    assert bad["last_dwell"] == 0.2
    assert {"subtitle_too_short", "subtitle_flash_gap", "min_dwell_short"} <= \
        {v["code"] for v in bad["violations"]}
    good = Q.check_timeline([
        {"text": "一", "start": 0.0, "end": 1.0},
        {"text": "二", "start": 1.2, "end": 2.0, "total": 3.5},
    ])
    assert good["ok"] is True


def test_check_images_missing_blank_and_small(tmp_path):
    """文件级质检：缺图 / 纯色空白 / 尺寸过小都被抓，正常图通过。"""
    ok = tmp_path / "ok.png"
    # 制造非空白：黄底 + 深色方块（先在内存对象上画再落盘，避免懒加载覆盖）
    from PIL import ImageDraw
    im = Image.new("RGB", (600, 200), (250, 204, 21))
    ImageDraw.Draw(im).rectangle((10, 10, 100, 100), fill=(30, 30, 30))
    im.save(ok)
    blank = tmp_path / "blank.png"
    Image.new("RGB", (600, 200), (255, 255, 255)).save(blank)
    small = tmp_path / "small.png"
    Image.new("RGB", (100, 50), (255, 0, 0)).save(small)
    r = Q.check_images([ok, blank, small, tmp_path / "missing.png"])
    codes = _codes(r["errors"])
    assert {"image_missing", "image_blank", "image_too_small"} <= codes
    assert r["checked"] == 3
    assert Q.check_images([ok])["errors"] == []


def test_run_qc_combines_all_dimensions(tmp_path):
    """run_qc 汇总版面/产物/语速/时间轴四类指标与报告文本。"""
    files = M.render_from_spec(GOOD_SPEC, tmp_path, "qc_demo")
    report = Q.run_qc(
        spec=GOOD_SPEC, files=files,
        narration="正常语速的旁白", duration=5.0,
        captions=[{"text": "一", "start": 0.0, "end": 1.0, "total": 2.5}],
    )
    assert report["all_ok"] is True
    assert report["checks"]["layout_ok"] is True
    assert report["checks"]["images_ok"] is True
    assert report["checks"]["pace_ok"] is True
    assert report["checks"]["timeline_ok"] is True
    text = Q.format_report(report)
    assert "PASS" in text and "schema: viralpipe.qc/1.0" in text


def test_manifest_qc_integration(tmp_path):
    """render_tracked --qc 落报告；verify --qc 能抓篡改 spec 后的版面错误。"""
    mp = M.render_tracked(GOOD_SPEC, tmp_path, "demo", qc_check=True)
    data = json.loads(mp.read_text(encoding="utf-8"))
    assert data["qc"]["all_ok"] is True
    r = M.verify(mp, qc_check=True)
    assert r["qc_ok"] is True and r["all_ok"] is True
    assert "qc" in r and isinstance(r["qc"], dict)
    # 篡改 spec：塞超长标题（静态 hash 仍对，但 --qc 立刻抓到版面溢出）
    data["spec"]["cover_title"] = "超长" * 40
    mp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    r2 = M.verify(mp, qc_check=True)
    assert r2["qc_ok"] is False and r2["all_ok"] is False
    # 不传 qc_check 时旧行为完全不变
    assert M.verify(mp)["all_ok"] is True


def test_cli_qc_exit_codes(tmp_path):
    """CLI qc：合格退出码 0，语速/版面超标退出码 1，参数错误退出码 2。"""
    spec_file = tmp_path / "spec.json"
    spec_file.write_text(json.dumps(GOOD_SPEC, ensure_ascii=False), encoding="utf-8")
    out_json = tmp_path / "report.json"
    out_txt = tmp_path / "report.txt"
    assert cli_main(["qc", "--spec", str(spec_file), "--out", str(out_json),
                     "--report", str(out_txt)]) == 0
    assert json.loads(out_json.read_text(encoding="utf-8"))["all_ok"] is True
    assert "PASS" in out_txt.read_text(encoding="utf-8")
    # 语速超标 → 1
    assert cli_main(["qc", "--narration", "一二三四五六七八九十" * 6,
                     "--duration", "1.0"]) == 1
    # spec 文件缺失 → 2
    assert cli_main(["qc", "--spec", str(tmp_path / "nope.json")]) == 2


def test_cli_manifest_render_and_verify_with_qc(tmp_path):
    """CLI manifest-render --qc → manifest-verify --qc --rerender 全闭环。"""
    spec_file = tmp_path / "spec.json"
    spec_file.write_text(json.dumps(GOOD_SPEC, ensure_ascii=False), encoding="utf-8")
    out_dir = tmp_path / "out"
    assert cli_main(["manifest-render", "--spec", str(spec_file),
                     "--out", str(out_dir), "--name", "demo", "--qc"]) == 0
    mp = out_dir / "manifest.json"
    assert json.loads(mp.read_text(encoding="utf-8"))["qc"]["all_ok"] is True
    assert cli_main(["manifest-verify", str(mp), "--rerender", "--qc"]) == 0
