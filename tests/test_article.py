# -*- coding: utf-8 -*-
"""article 模块测试：产物命名规则、HTML 校验、纯文本提取。

用合成的小型 HTML 夹具验证三大能力，不依赖真实成稿：
- gen_filename：非法字符清理 + 30 字截断 + 时间戳后缀；
- verify_html：八项结构检查（允许视频/GIF 两项按需通过）；
- extract_plain_text：wx-body 提取 + 深色代码块保留文本。
"""
from datetime import datetime

from viralpipe.article import extract_plain_text, gen_filename, verify_html


def test_gen_filename_clean_and_truncate():
    """非法字符全清、超 30 字截断、时间戳格式正确。"""
    ts = datetime(2026, 12, 20, 9, 42)
    title = '同事3小时干的活，我用豆包10分钟搞定！（附教程）/："*?<>|'
    name = gen_filename(title, ts)
    # 时间戳后缀固定为 -20261220-0942
    assert name.endswith("-20261220-0942")
    stem = name[: -len("-20261220-0942")]
    # 不含任何非法字符与空白
    for ch in '\\/:*?"<>| 　，。！':
        assert ch not in stem
    # 截断到 30 字以内
    assert len(stem) <= 30


def test_gen_filename_empty_title_fallback():
    """全非法字符标题退化为 untitled 兜底，不抛异常。"""
    assert gen_filename('???///\\\\', datetime(2026, 1, 1, 0, 0)).startswith("untitled-20260101-0000")


def _make_html(with_video=True):
    """构造最小可交付 HTML 夹具：17px/2.0/justify 各 20 处 + 内嵌图 + 复制按钮。"""
    para = ('<section style="font-size:17px;line-height:2.0;text-align:justify;">'
            "这是正文段落内容。</section>")
    body = para * 20
    video = "<video controls></video><img src=\"data:image/gif;base64,AAAA\"/>" if with_video else ""
    return ('<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8"></head><body>'
            f'<section id="wx-body">{body}'
            '<img src="data:image/png;base64,BBBB"/>'
            '<section class="wx-copy-btn">复制正文（含图）</section>'
            f"{video}</section></body></html>")


def test_verify_html_all_pass(tmp_path):
    """标准成稿夹具八项检查全部通过。"""
    p = tmp_path / "demo.html"
    p.write_text(_make_html(), encoding="utf-8")
    checks = verify_html(p)
    failed = [k for k, v in checks.items() if not v]
    assert failed == [], f"未通过项: {failed}"


def test_verify_html_catches_missing(tmp_path):
    """缺内嵌图/复制按钮/本地路径残留时对应检查项必须 FAIL。"""
    p = tmp_path / "bad.html"
    # 无 data:image、无 wx-copy-btn、残留 images/ 本地路径
    p.write_text('<html><body><img src="images/a.png"></body></html>', encoding="utf-8")
    checks = verify_html(p)
    assert checks["data:image 内嵌图"] is False
    assert checks["复制按钮 wx-copy-btn"] is False
    assert checks["无残留本地路径"] is False


def test_extract_plain_text(tmp_path):
    """纯文本提取：wx-body 内文本保留、标签剥除、代码块文本不丢。"""
    p = tmp_path / "demo.html"
    code = ('<section style="background-color:#1e1e1e;">'
            '<section style="color:#fff;">pip&nbsp;install&nbsp;viralpipe</section>'
            "</section>")
    html = ('<!DOCTYPE html><html><body>'
            f'<section id="wx-body">{code}'
            '<section style="font-size:17px;">正文第一段</section>'
            "</section></body></html>")
    p.write_text(html, encoding="utf-8")
    text = extract_plain_text(p)
    # 代码块文本保留且 &nbsp; 还原为空格
    assert "pip install viralpipe" in text
    # 正文段落保留
    assert "正文第一段" in text
    # 不残留任何 HTML 标签
    assert "<" not in text and ">" not in text
