# -*- coding: utf-8 -*-
"""PIL 中文步骤图模块：封面流程总览、步骤分解图（编号圆圈+箭头）、避坑提示卡。

踩坑经验（来自爆文工厂实战）：
- 中文字体必须用系统微软雅黑（msyh.ttc / msyhbd.ttc），缺字乱码立刻可见；
- 文字一律先测量宽度再截断/换行，禁止溢出边框；
- 逻辑画布绘制后 LANCZOS 放大，边缘平滑不发虚。
"""
import logging
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("viralpipe.draw")

# 逻辑画布宽（等比放大到目标尺寸前的基准宽度）
BASE_W = 1200
# 默认字体路径（Windows）；跨平台时由 load_fonts 兜底探测
FONT_REG = "C:/Windows/Fonts/msyh.ttc"
FONT_BOLD = "C:/Windows/Fonts/msyhbd.ttc"


def load_fonts(size=32, bold=False, font_path=None):
    """加载中文字体，带跨平台兜底。

    :param size: 字号（逻辑画布像素）
    :param bold: 是否加粗
    :param font_path: 指定字体路径；None 时按平台自动探测
    :return: ImageFont 实例
    """
    candidates = []
    if font_path:
        candidates.append(font_path)
    # Windows 优先微软雅黑；Mac 苹方；Linux Noto CJK
    if bold:
        candidates += [FONT_BOLD, "/System/Library/Fonts/PingFang.ttc",
                       "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"]
    else:
        candidates += [FONT_REG, "/System/Library/Fonts/PingFang.ttc",
                       "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"]
    for p in candidates:
        if Path(p).exists():
            return ImageFont.truetype(p, size)
    raise RuntimeError("未找到中文字体，请传 font_path 指定 .ttc/.ttf 路径")


def _wrap(text: str, font, max_w: int) -> list[str]:
    """按像素宽度把中文文本折行，保证不溢出边框。

    :param text: 原始文本
    :param font: 测量用字体
    :param max_w: 最大可用宽度（像素）
    :return: 行列表
    """
    lines, cur = [], ""
    for ch in text:
        # 逐字累加，超宽即换行（中文无空格分词，逐字折行最稳）
        if font.getlength(cur + ch) <= max_w:
            cur += ch
        else:
            lines.append(cur)
            cur = ch
    if cur:
        lines.append(cur)
    return lines


def _trunc(text: str, font, max_w: int) -> str:
    """超宽文本截断加省略号，用于单行标题。"""
    if font.getlength(text) <= max_w:
        return text
    # 逐字删减直到放得下省略号
    while text and font.getlength(text + "…") > max_w:
        text = text[:-1]
    return text + "…"


def draw_cover(title: str, subtitle: str, steps: list[str], out: Path | str,
               bg=(250, 204, 21), fg=(30, 30, 30), accent=(30, 91, 255)) -> Path:
    """封面流程总览图：大标题 + 副标题 + 步骤横条总览。

    :param title: 主标题（自动截断防溢出）
    :param subtitle: 副标题
    :param steps: 步骤短语列表（最多 6 条）
    :param out: 输出 PNG 路径
    :param bg/fg/accent: 背景黄 / 前景黑 / 强调蓝（豆包蓝）
    :return: 输出路径
    """
    H = 675  # 逻辑高：1200x675 ≈ 16:9，公众号正文友好
    img = Image.new("RGB", (BASE_W, H), bg)
    d = ImageDraw.Draw(img)
    f_title = load_fonts(72, bold=True)
    f_sub = load_fonts(40)
    f_step = load_fonts(30, bold=True)

    # 主标题：居中 + 自动截断
    t = _trunc(title, f_title, BASE_W - 120)
    d.text((BASE_W / 2 - f_title.getlength(t) / 2, 90), t, font=f_title, fill=fg)
    # 副标题
    s = _trunc(subtitle, f_sub, BASE_W - 160)
    d.text((BASE_W / 2 - f_sub.getlength(s) / 2, 200), s, font=f_sub, fill=fg)

    # 步骤横条：N 条等宽排布，编号圆圈 + 短语 + 箭头衔接
    n = min(len(steps), 6)
    if n:
        gap, pad = 20, 24
        box_w = (BASE_W - 80 - gap * (n - 1)) / n
        x = 40
        for i in range(n):
            # 白色圆角步骤条
            d.rounded_rectangle((x, 380, x + box_w, 560), radius=18, fill=(255, 255, 255))
            # 蓝色编号圆
            cy = 420
            d.ellipse((x + pad, cy, x + pad + 56, cy + 56), fill=accent)
            f_num = load_fonts(32, bold=True)
            d.text((x + pad + 28 - f_num.getlength(str(i + 1)) / 2, cy + 10),
                   str(i + 1), font=f_num, fill=(255, 255, 255))
            # 步骤短语：编号圆下方折行
            f_txt = load_fonts(26)
            lines = _wrap(steps[i], f_txt, box_w - pad * 2)
            y = cy + 76
            for ln in lines[:3]:  # 最多 3 行，防溢出
                d.text((x + pad, y), ln, font=f_txt, fill=fg)
                y += 36
            # 箭头衔接（最后一条不加）
            if i < n - 1:
                ax = x + box_w + gap / 2
                d.text((ax - 12, 455), "→", font=f_step, fill=fg)
            x += box_w + gap
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    img.save(out)
    log.info("cover saved: %s", out)
    return out


def draw_steps(steps: list[tuple[str, str]], out: Path | str,
               accent=(30, 91, 255)) -> Path:
    """步骤分解图：纵向编号圆圈 + 箭头 + 操作说明，每步两行内。

    :param steps: [(步骤标题, 操作说明), ...]
    :param out: 输出 PNG 路径
    :return: 输出路径
    """
    f_t = load_fonts(36, bold=True)
    f_d = load_fonts(28)
    row_h, top, bottom_pad = 150, 70, 60
    H = top + row_h * len(steps) + bottom_pad
    img = Image.new("RGB", (BASE_W, int(H)), (245, 247, 250))
    d = ImageDraw.Draw(img)

    y = top
    for i, (t, desc) in enumerate(steps):
        # 编号圆圈（连续编号由调用顺序保证）
        d.ellipse((60, y, 130, y + 70), fill=accent)
        f_num = load_fonts(38, bold=True)
        d.text((95 - f_num.getlength(str(i + 1)) / 2, y + 12), str(i + 1),
               font=f_num, fill=(255, 255, 255))
        # 步骤标题 + 说明（各一行，超宽截断）
        d.text((160, y + 4), _trunc(t, f_t, BASE_W - 260), font=f_t, fill=(30, 30, 30))
        d.text((160, y + 58), _trunc(desc, f_d, BASE_W - 260), font=f_d, fill=(90, 95, 105))
        # 步骤间向下箭头
        if i < len(steps) - 1:
            d.text((80, y + 72), "↓", font=load_fonts(30), fill=(150, 155, 165))
        y += row_h

    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    img.save(out)
    log.info("steps saved: %s", out)
    return out


def draw_pitfalls(items: list[str], out: Path | str,
                  accent=(220, 60, 50)) -> Path:
    """避坑提示图：红色编号 + 提示文本卡片。

    :param items: 提示文本列表（建议 3 条）
    :param out: 输出 PNG 路径
    :return: 输出路径
    """
    f_t = load_fonts(44, bold=True)
    f_b = load_fonts(30)
    H = 140 + 130 * len(items) + 60
    img = Image.new("RGB", (BASE_W, int(H)), (255, 244, 242))
    d = ImageDraw.Draw(img)
    d.text((60, 46), "避坑提示", font=f_t, fill=accent)

    y = 140
    for i, txt in enumerate(items):
        # 白色卡片 + 红色编号圆
        d.rounded_rectangle((60, y, BASE_W - 60, y + 110), radius=16, fill=(255, 255, 255))
        d.ellipse((84, y + 26, 140, y + 82), fill=accent)
        f_num = load_fonts(30, bold=True)
        d.text((112 - f_num.getlength(str(i + 1)) / 2, y + 38), str(i + 1),
               font=f_num, fill=(255, 255, 255))
        # 提示文本：最多两行折行
        lines = _wrap(txt, f_b, BASE_W - 300)
        ty = y + 22
        for ln in lines[:2]:
            d.text((170, ty), ln, font=f_b, fill=(30, 30, 30))
            ty += 40
        y += 130

    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    img.save(out)
    log.info("pitfalls saved: %s", out)
    return out
