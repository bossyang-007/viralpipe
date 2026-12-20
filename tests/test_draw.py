# -*- coding: utf-8 -*-
"""draw 模块冒烟测试：中文渲染、截断、编号连续、输出文件落盘。

冒烟策略：
- 用 tmp_path 落盘真实 PNG，验证文件生成且非空；
- 用长标题验证 _trunc 截断不溢出（截断后宽度必须 ≤ 上限）；
- 编号连续性由调用顺序保证，这里验证步骤数与图内编号渲染逻辑不崩；
- 多尺寸（P0-B）：三种预设版式出图、实际像素尺寸正确、竖版自适应不崩、
  自定义元组尺寸可用、非法尺寸报错、draw_all_sizes 一次出 9 张图。
"""
import pytest
from PIL import Image

from viralpipe.draw import (SIZE_PRESETS, _resolve_size, _trunc, draw_all_sizes,
                            draw_cover, draw_pitfalls, draw_steps, load_fonts)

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


# ===== 多尺寸（P0-B 一稿多尺寸）测试 =====

# 三种尺寸下复用的步骤样例数据（同一份数据喂三种版式，验证自适应）
SAMPLE_STEPS = [("打开设置", "点击右上角齿轮进入设置页"),
                ("新建应用", "选择空白模板后点确定"),
                ("发布上线", "点右上角发布并等待审核通过")]
SAMPLE_PITS = ["坑一：不要用默认字体渲染中文", "坑二：文字先测宽再画", "坑三：逻辑画布放大抗锯齿"]


def test_resolve_size_presets_and_invalid():
    """尺寸解析：三预设查表正确、自定义元组透传、非法输入报 ValueError。"""
    assert _resolve_size("16:9") == (1200, 675)
    assert _resolve_size("9:16") == (720, 1280)
    assert _resolve_size("3:4") == (900, 1200)
    assert _resolve_size((640, 640)) == (640, 640)
    # 未知预设名必须报错，不允许静默退回默认
    with pytest.raises(ValueError):
        _resolve_size("1:1")
    # 过小的自定义画布必须报错（文字根本放不下）
    with pytest.raises(ValueError):
        _resolve_size((100, 100))


@pytest.mark.parametrize("preset", ["16:9", "9:16", "3:4"])
def test_draw_steps_three_sizes(tmp_path, preset):
    """步骤图三种尺寸：宽度与预设一致（高度随内容伸缩，是设计语义）。"""
    out = tmp_path / f"steps_{preset.replace(':', '')}.png"
    draw_steps(SAMPLE_STEPS, out, size=preset)
    img = Image.open(out)
    assert img.size[0] == SIZE_PRESETS[preset][0]  # 版式由宽度锁定
    assert img.size[1] > 300  # 内容驱动高度但必须可读（不为 0/负值）


@pytest.mark.parametrize("preset", ["9:16", "3:4"])
def test_draw_vertical_adaptive(tmp_path, preset):
    """竖版自适应冒烟：封面/步骤/避坑在 9:16 与 3:4 下都正常出图不崩。"""
    cover = tmp_path / f"cover_{preset.replace(':', '')}.png"
    draw_cover("零基础给娃做一个能玩的 3D 网页小工具", "一句话搞定，全程不写代码",
               ["准备素材", "生成网页", "本地打开", "发给朋友"], cover, size=preset)
    assert cover.exists() and cover.stat().st_size > 1000
    steps = tmp_path / f"steps_{preset.replace(':', '')}.png"
    draw_steps(SAMPLE_STEPS, steps, size=preset)
    assert steps.exists() and steps.stat().st_size > 1000
    pits = tmp_path / f"pit_{preset.replace(':', '')}.png"
    draw_pitfalls(SAMPLE_PITS, pits, size=preset)
    assert pits.exists() and pits.stat().st_size > 1000


def test_draw_cover_vertical_overflow(tmp_path):
    """竖版封面极限情况：9 条长步骤在 9:16 画布上自动压缩/截断不崩。"""
    many = [f"这是一条非常长的步骤短语用来撑爆竖版画布高度{i}" for i in range(9)]
    out = tmp_path / "overflow.png"
    draw_cover("极限测试标题", "副标题", many, out, size="9:16")
    assert out.exists() and out.stat().st_size > 1000


def test_draw_steps_custom_size(tmp_path):
    """自定义 (宽, 高) 元组尺寸可用：640 竖版正常落盘，宽度精确锁定。"""
    out = tmp_path / "custom.png"
    draw_steps(SAMPLE_STEPS, out, size=(640, 960))
    img = Image.open(out)
    assert img.size[0] == 640  # 宽按自定义值
    assert img.size[1] > 300   # 高随内容伸缩，非空图


def test_draw_all_sizes_nine_files(tmp_path):
    """一稿多尺寸核心入口：一份样例数据 × 3 尺寸 = 9 张图（封面/步骤/避坑 × 3 版式）。"""
    base = tmp_path / "tutorial.png"
    outs = draw_all_sizes("一句话给娃做 3D 网页", "不会建模不会写代码也能玩",
                          ["准备素材", "生成网页", "本地打开"],
                          SAMPLE_STEPS, SAMPLE_PITS, base)
    # 3 尺寸 × 3 类型 = 9 张图
    assert len(outs) == 9
    for p in outs:
        assert p.exists() and p.stat().st_size > 1000
    # 命名必须带尺寸标签与类型标签，且不含冒号非法字符
    names = {p.name for p in outs}
    for tag in ("16x9", "9x16", "3x4"):
        for kind in ("cover", "steps", "pitfalls"):
            assert f"tutorial_{tag}_{kind}.png" in names
    # 每种尺寸的三张图实际像素必须与预设一致
    for tag, preset in (("16x9", "16:9"), ("9x16", "9:16"), ("3x4", "3:4")):
        img = Image.open(tmp_path / f"tutorial_{tag}_cover.png")
        assert img.size == SIZE_PRESETS[preset]
