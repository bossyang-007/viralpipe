# -*- coding: utf-8 -*-
"""manifest 模块测试：确定性可证伪闭环。

覆盖：
- 出图落 manifest.json，结构字段齐全、逐产物 sha256 可复算；
- verify 三态：完好通过 / 改图被抓 / 缺图被抓；
- rerender=True 时同 spec 重渲逐张 sha256 一致（确定性硬证据）；
- 篡改 spec 后重渲 hash 变化（证伪能力）；
- schema 不兼容 / manifest 损坏 / 缺 spec 等异常路径。
"""
import json

import pytest

from viralpipe import manifest as M

# 复用的最小 spec：1 主题 × 1 尺寸 = 3 张图，跑得快且覆盖 cover/steps/pitfalls 三类
SPEC = M.normalize_spec(
    "manifest 确定性测试标题", "同一输入必得同一输出",
    ["准备", "执行", "验收"],
    [("准备", "打开工具"), ("执行", "点击生成"), ("验收", "核对摘要")],
    ["坑一：别换字体", "坑二：别改尺寸"],
    themes=("classic",), sizes=("16:9",),
)


def test_env_fingerprint_has_required_keys():
    """环境指纹含库版本/Pillow/字体三项，字体指纹非空（Windows 测试机）。"""
    env = M.env_fingerprint()
    assert "viralpipe" in env and "pillow" in env and "fonts" in env
    assert env["fonts"]  # 至少一套字体被记录


def test_normalize_spec_is_json_stable():
    """spec 归一化后 JSON 序列化稳定（同输入两次结果一致），steps 转 list[list]。"""
    s = M.normalize_spec("标题", "副标题", ["A"], [("T", "D")], ["坑"],
                         themes=("classic",), sizes=("16:9",))
    assert s["steps"] == [["T", "D"]]
    # 序列化确定性：dict 插入序固定，同内容两次 JSON 字符串完全相同
    assert json.dumps(s, ensure_ascii=False) == json.dumps(
        M.normalize_spec("标题", "副标题", ["A"], [("T", "D")], ["坑"],
                         themes=("classic",), sizes=("16:9",)), ensure_ascii=False)


def test_render_tracked_writes_manifest(tmp_path):
    """出图落 manifest.json：结构字段齐全，3 张图逐产物记录可复算 sha256。"""
    mp = M.render_tracked(SPEC, tmp_path, "demo")
    assert mp.exists() and mp.name == "manifest.json"
    data = json.loads(mp.read_text(encoding="utf-8"))
    # 结构字段齐全
    assert data["schema"] == M.SCHEMA
    assert data["spec"] == SPEC
    assert len(data["files"]) == 3  # cover/steps/pitfalls
    # 每张产物存在且 sha256 可复算一致
    for rec in data["files"]:
        p = tmp_path / rec["path"]
        assert p.exists() and p.stat().st_size == rec["bytes"]
        assert M._sha256(p) == rec["sha256"]
        assert len(rec["size"]) == 2


def test_verify_manifest_ok_and_rerender(tmp_path):
    """完好产物 verify 全绿；rerender=True 时用同 spec 重渲逐张一致。"""
    mp = M.render_tracked(SPEC, tmp_path, "demo")
    # 不重渲：文件/hash/环境/总开关全 True，rerender_ok=None 表示未执行
    r = M.verify(mp)
    assert r["readable"] and r["schema_ok"]
    assert r["files_present"] and r["hashes_ok"] and r["env_ok"]
    assert r["rerender_ok"] is None and r["all_ok"]
    # 重渲：逐张 sha256 一致，确定性可证伪
    r2 = M.verify(mp, rerender=True)
    assert r2["rerender_ok"] is True, f"重渲比对失败：{r2}"
    assert r2["all_ok"]


def test_verify_detects_modified_image(tmp_path):
    """改一张产物一个字节 → hashes_ok=False（防产物被人工偷改）。"""
    mp = M.render_tracked(SPEC, tmp_path, "demo")
    data = json.loads(mp.read_text(encoding="utf-8"))
    target = tmp_path / data["files"][0]["path"]
    # 在 PNG 末尾追加字节，破坏 sha256
    with target.open("ab") as f:
        f.write(b"tampered")
    r = M.verify(mp)
    assert r["files_present"] is True  # 文件还在
    assert r["hashes_ok"] is False  # hash 不符被抓
    assert r["all_ok"] is False


def test_verify_detects_missing_image(tmp_path):
    """删一张产物 → files_present=False（防漏交图）。"""
    mp = M.render_tracked(SPEC, tmp_path, "demo")
    data = json.loads(mp.read_text(encoding="utf-8"))
    (tmp_path / data["files"][0]["path"]).unlink()
    r = M.verify(mp)
    assert r["files_present"] is False and r["all_ok"] is False


def test_verify_detects_tampered_spec_on_rerender(tmp_path):
    """篡改 spec 后重渲 → rerender_ok=False（证伪能力：输入变了输出必变）。"""
    mp = M.render_tracked(SPEC, tmp_path, "demo")
    data = json.loads(mp.read_text(encoding="utf-8"))
    # 改标题但不改 files 摘要：静态校验仍过，重渲必不过
    data["spec"]["cover_title"] = "被篡改的标题"
    mp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    r_static = M.verify(mp)
    assert r_static["all_ok"] is True  # 静态校验只看产物 hash，发现不了 spec 被改
    r_rerender = M.verify(mp, rerender=True)
    assert r_rerender["rerender_ok"] is False  # 重渲抓到输入与产物不匹配
    assert r_rerender["all_ok"] is False


def test_verify_bad_manifest_and_schema(tmp_path):
    """损坏 JSON / 不兼容 schema / 空 spec 三条异常路径都不崩且 all_ok=False。"""
    # 1. 非法 JSON
    bad = tmp_path / "bad.json"
    bad.write_text("not json at all", encoding="utf-8")
    assert M.verify(bad)["all_ok"] is False
    # 2. schema 不兼容
    wrong = tmp_path / "wrong.json"
    wrong.write_text(json.dumps({"schema": "old/0.1", "files": []}, ensure_ascii=False),
                     encoding="utf-8")
    assert M.verify(wrong)["schema_ok"] is False
    # 3. 合法 schema 但缺 spec（重渲无法进行）
    nospec = tmp_path / "nospec.json"
    nospec.write_text(json.dumps({"schema": M.SCHEMA, "files": [], "spec": {}},
                                 ensure_ascii=False), encoding="utf-8")
    assert M.verify(nospec, rerender=True)["rerender_ok"] is False


def test_render_from_spec_sorted_and_files_exist(tmp_path):
    """render_from_spec 返回按文件名排序的路径，多主题多尺寸文件齐全。"""
    files = M.render_from_spec(SPEC, tmp_path, "multi")
    names = [p.name for p in files]
    assert names == sorted(names)  # 升序，保证重渲对齐
    assert len(files) == 3
    for p in files:
        assert p.exists() and p.stat().st_size > 1000
