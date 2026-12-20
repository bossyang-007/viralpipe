# -*- coding: utf-8 -*-
"""draw 模块冒烟测试：中文渲染、截断、编号连续、输出文件落盘。

冒烟策略：
- 用 tmp_path 落盘真实 PNG，验证文件生成且非空；
- 用长标题验证 _trunc 截断不溢出（截断后宽度必须 ≤ 上限）；
- 编号连续性由调用顺序保证，这里验证步骤数与图内编号渲染逻辑不崩。
"""
import pytest
from PIL import Image

from viralpipe.draw import _trunc, draw_cover, draw_pitfalls, draw_steps, load_fonts

# Windows 测试机必有微软雅黑；其他平台 load_fonts 自动兜底探测
FONT = load_fonts(32)


def test_load_fonts_chinese_ok():
    """中文字体加载成功且能测量中文宽度（>0 表示字形存在）。"""
    # 中文「测」字宽度必须大于 0，等于 0 说明字体缺字
    assert FONT.getlength("测") > 0


def test_trunc_long_title():
    """超长标题截断后带省略号，且像素宽度不超过上限。"""
    long_title = "这是一个非常非常非常长的教程标题用来测试截断逻辑是否正常工作不溢出边框"
    max_w = 200
    t = _trunc(long_title, FONT, max_w)
    # 截断必须发生（原标题远超 200px）
    assert t != long_title
    # 截断结果以省略号收尾且实测宽度达标
    assert t.endswith("…")
    assert FONT.getlength(t) <= max_w


def test_trunc_short_title_untouched():
    """短标题不截断，原样返回。"""
    assert _trunc("短标题", FONT, 500) == "短标题"


def test_draw_steps_smoke(tmp_path):
    """步骤分解图冒烟：3 步出图、文件存在、可正常打开且尺寸合理。"""
    out = tmp_path / "steps.png"
    steps = [("打开设置", "点击右上角齿轮进入设置页"),
             ("新建应用", "选择空白模板后点确定"),
             ("发布上线", "点右上角发布并等待审核")]
    ret = draw_steps(steps, out)
    # 返回路径与落盘文件一致
    assert ret == out
    assert out.exists() and out.stat().st_size > 1000
    img = Image.open(out)
    # 逻辑宽 1200，高度按行数公式 = 70 + 150*3 + 60 = 580
    assert img.size[0] == 1200
    assert img.size[1] == 580


def test_draw_cover_smoke(tmp_path):
    """封面总览图冒烟：长标题自动截断不抛异常，步骤条最多 6 条。"""
    out = tmp_path / "cover.png"
    ret = draw_cover("超长标题" * 20, "副标题：三步搞定",
                     ["第一步", "第二步", "第三步"], out)
    assert ret == out
    assert out.exists() and out.stat().st_size > 1000


def test_draw_steps_many_numbers(tmp_path):
    """8 步长列表渲染不崩，编号连续由循环顺序保证（i+1）。"""
    out = tmp_path / "many.png"
    steps = [(f"步骤标题{i}", f"说明文字{i}") for i in range(8)]
    draw_steps(steps, out)
    assert out.exists()


def test_draw_pitfalls_smoke(tmp_path):
    """避坑卡冒烟：3 条提示正常出图。"""
    out = tmp_path / "pit.png"
    draw_pitfalls(["坑一：不要用默认字体", "坑二：先测宽再画字", "坑三：逻辑画布放大"], out)
    assert out.exists() and out.stat().st_size > 1000
