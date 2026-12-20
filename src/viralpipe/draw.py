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

# 多尺寸预设（P0-B 一稿多尺寸）：逻辑画布（宽, 高），三种目标平台版式
SIZE_PRESETS = {
    "16:9": (1200, 675),  # 横版：公众号正文配图（与历史默认完全一致，向后兼容）
    "9:16": (720, 1280),  # 竖版：视频号 / 抖音封面
    "3:4": (900, 1200),   # 竖版：小红书 / 个人主页分享卡片
}


def _resolve_size(size):
    """把 size 参数解析成逻辑画布 (宽, 高)。

    :param size: 预设名 "16:9"/"9:16"/"3:4"，或 (宽, 高) 自定义元组（最小 320×320）
    :return: (w, h) 元组
    """
    # 自定义元组：直接校验下限后返回（转 int 防浮点传入）
    if isinstance(size, (tuple, list)):
        w, h = int(size[0]), int(size[1])
        if w < 320 or h < 320:
            raise ValueError(f"自定义画布过小：{w}x{h}（最小 320×320）")
        return (w, h)
    # 预设名：查表返回；未知名字直接报错避免静默出废图
    if size not in SIZE_PRESETS:
        raise ValueError(f"未知尺寸预设 {size!r}，可选：{list(SIZE_PRESETS)}")
    return SIZE_PRESETS[size]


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
               bg=(250, 204, 21), fg=(30, 30, 30), accent=(30, 91, 255),
               size="16:9") -> Path:
    """封面流程总览图：大标题 + 副标题 + 步骤总览（多尺寸版式自适应）。

    横版（16:9）：步骤横条一行排布，公众号正文友好；
    竖版（9:16 / 3:4）：标题折行居中 + 步骤卡片纵向列表，视频号/小红书友好。

    :param title: 主标题（横版自动截断、竖版自动折行，均防溢出）
    :param subtitle: 副标题
    :param steps: 步骤短语列表（横版最多 6 条，竖版按画布高度自适应）
    :param out: 输出 PNG 路径
    :param bg/fg/accent: 背景黄 / 前景黑 / 强调蓝（豆包蓝）
    :param size: 尺寸预设 "16:9"/"9:16"/"3:4" 或 (宽, 高) 自定义元组
    :return: 输出路径
    """
    w, h = _resolve_size(size)
    img = Image.new("RGB", (w, h), bg)
    d = ImageDraw.Draw(img)

    if w >= h:
        # ===== 横版：沿用 16:9 经典布局，坐标/字号按画布比例缩放 =====
        scale = w / 1200  # 字号与间距的等比缩放系数（1200 宽基准）
        yk = h / 675      # 纵向坐标缩放系数（675 高基准）
        f_title = load_fonts(int(72 * scale), bold=True)
        f_sub = load_fonts(int(40 * scale))
        f_step = load_fonts(int(30 * scale), bold=True)
        # 主标题：居中 + 自动截断
        t = _trunc(title, f_title, w - 120)
        d.text((w / 2 - f_title.getlength(t) / 2, 90 * yk), t, font=f_title, fill=fg)
        # 副标题：居中 + 自动截断
        s = _trunc(subtitle, f_sub, w - 160)
        d.text((w / 2 - f_sub.getlength(s) / 2, 200 * yk), s, font=f_sub, fill=fg)
        # 步骤横条：N 条等宽排布，编号圆圈 + 短语 + 箭头衔接
        n = min(len(steps), 6)
        if n:
            gap, pad = 20, 24
            box_w = (w - 80 - gap * (n - 1)) / n
            x = 40
            box_top, box_bot = 380 * yk, 560 * yk  # 卡片条上下缘按高比例缩放
            for i in range(n):
                # 白色圆角步骤条
                d.rounded_rectangle((x, box_top, x + box_w, box_bot), radius=18, fill=(255, 255, 255))
                # 蓝色编号圆
                cy = box_top + 40 * yk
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
                    d.text((ax - 12, (box_top + box_bot) / 2 - 20), "→", font=f_step, fill=fg)
                x += box_w + gap
    else:
        # ===== 竖版（9:16 / 3:4）：标题折行 + 步骤纵向卡片列表 =====
        # 字号按画布宽度分档：900+ 宽（3:4）用大字号，窄竖屏（9:16）用小字号
        big = w >= 900
        f_title = load_fonts(56 if big else 46, bold=True)
        f_sub = load_fonts(32 if big else 26)
        # 主标题折行（最多 3 行）后逐行居中绘制
        title_lines = _wrap(title, f_title, w - 100)[:3]
        ty = int(h * 0.10)
        for ln in title_lines:
            d.text((w / 2 - f_title.getlength(ln) / 2, ty), ln, font=f_title, fill=fg)
            ty += 72 if big else 58  # 行高跟随字号档位
        # 副标题居中（单行截断）
        s = _trunc(subtitle, f_sub, w - 120)
        d.text((w / 2 - f_sub.getlength(s) / 2, ty + 16), s, font=f_sub, fill=fg)
        # 步骤纵向卡片：先按标准高度算总需求，放不下先压缩卡高，仍不够再截断条数
        n = len(steps)
        if n:
            card_h = 110 if big else 96  # 标准卡片高（随字号档位）
            card_gap = 16
            top_min = ty + 70            # 卡片区最上缘（副标题下方留 70px）
            avail = h - top_min - 60     # 可用高度（底部留 60px 呼吸空间）
            need = n * card_h + (n - 1) * card_gap
            if need > avail:
                # 优先压缩卡片高度（最低 72px 保文字可读），压缩后仍不够再截断条数
                card_h = max(72, int((avail - (n - 1) * card_gap) / n))
                fit = int((avail + card_gap) // (card_h + card_gap))
                if fit < n:
                    log.warning("竖版封面空间不足：%d 条步骤只画得下 %d 条，已截断", n, fit)
                    n = fit
                need = n * card_h + (n - 1) * card_gap
            # 步骤少时卡片整体在可用区垂直居中，避免下半部大片留白（分享封面主体居中）
            top0 = top_min + max(0, (avail - need) // 2)
            pad = 20
            card_w = w - 80
            x0 = 40
            y = top0
            for i in range(n):
                # 白色圆角卡片
                d.rounded_rectangle((x0, y, x0 + card_w, y + card_h), radius=16, fill=(255, 255, 255))
                # 蓝色编号圆：垂直居中于卡片左侧
                dia = 52 if big else 46
                cy = y + (card_h - dia) / 2
                d.ellipse((x0 + pad, cy, x0 + pad + dia, cy + dia), fill=accent)
                f_num = load_fonts(28 if big else 24, bold=True)
                d.text((x0 + pad + dia / 2 - f_num.getlength(str(i + 1)) / 2, cy + dia / 3),
                       str(i + 1), font=f_num, fill=(255, 255, 255))
                # 步骤短语：编号圆右侧折行（最多 2 行），整块垂直居中
                f_txt = load_fonts(26 if big else 22)
                tw_x = x0 + pad + dia + 16
                lines = _wrap(steps[i], f_txt, x0 + card_w - pad - tw_x)[:2]
                ly = y + (card_h - len(lines) * 34) / 2
                for ln in lines:
                    d.text((tw_x, ly), ln, font=f_txt, fill=fg)
                    ly += 34
                y += card_h + card_gap
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    img.save(out)
    log.info("cover saved: %s (%dx%d, size=%s)", out, w, h, size)
    return out


def draw_steps(steps: list[tuple[str, str]], out: Path | str,
               accent=(30, 91, 255), size="16:9") -> Path:
    """步骤分解图：纵向编号圆圈 + 箭头 + 操作说明（多尺寸版式自适应）。

    横版：说明单行截断（沿用历史行为，固定行高 150）；
    竖版：说明折行最多 2 行，行高按行数自适应扩展。
    注：封面图高 = 预设高；步骤图/避坑图高度随内容伸缩（预设仅约束宽度与版式），
    步骤多时图会自然加长，不会硬塞导致文字挤压。

    :param steps: [(步骤标题, 操作说明), ...]
    :param out: 输出 PNG 路径
    :param accent: 强调色
    :param size: 尺寸预设 "16:9"/"9:16"/"3:4" 或 (宽, 高) 自定义元组
    :return: 输出路径
    """
    w, h = _resolve_size(size)
    big = w >= 900  # 900+ 宽沿用大字号；窄竖屏降字号防溢出
    f_t = load_fonts(36 if big else 30, bold=True)
    f_d = load_fonts(28 if big else 24)
    # 文本区左缘：宽画布 160，窄竖屏压缩到 110（编号圆同步缩小让位）
    txt_x = 160 if big else 110
    max_txt_w = w - txt_x - 60
    # 先逐行算出每步实际行数与行高，总高确定后再建画布（避免两次绘制）
    layout = []  # [(标题行, 说明行列表, 该步行高)]
    for t, desc in steps:
        title_line = _trunc(t, f_t, max_txt_w)
        if w >= h:
            # 横版保持旧行为：说明单行截断，固定行高 150（与历史产物一致）
            desc_lines = [_trunc(desc, f_d, max_txt_w)]
            row_h = 150
        else:
            # 竖版：说明折行最多 2 行（超出截断），行高按行数扩展
            desc_lines = _wrap(desc, f_d, max_txt_w)[:2]
            row_h = 70 + len(desc_lines) * 38 + 20
        layout.append((title_line, desc_lines, row_h))
    top, bottom_pad = 70, 60
    H = top + sum(rh for _, _, rh in layout) + bottom_pad
    img = Image.new("RGB", (w, int(H)), (245, 247, 250))
    d = ImageDraw.Draw(img)

    dia = 70 if big else 56  # 编号圆直径随档位
    cx = 60 if big else 40   # 编号圆左缘
    y = top
    for i, (title_line, desc_lines, row_h) in enumerate(layout):
        # 编号圆圈（连续编号由调用顺序保证）
        d.ellipse((cx, y, cx + dia, y + dia), fill=accent)
        f_num = load_fonts(38 if big else 30, bold=True)
        d.text((cx + dia / 2 - f_num.getlength(str(i + 1)) / 2, y + 12), str(i + 1),
               font=f_num, fill=(255, 255, 255))
        # 步骤标题一行（超宽截断）
        d.text((txt_x, y + 4), title_line, font=f_t, fill=(30, 30, 30))
        # 说明：横版 1 行 / 竖版最多 2 行折行
        dy = y + 58
        for ln in desc_lines:
            d.text((txt_x, dy), ln, font=f_d, fill=(90, 95, 105))
            dy += 38
        # 步骤间向下箭头（最后一步不加）
        if i < len(steps) - 1:
            d.text((cx + 8, y + row_h - 38), "↓", font=load_fonts(30), fill=(150, 155, 165))
        y += row_h

    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    img.save(out)
    log.info("steps saved: %s (%dx%d, size=%s)", out, w, int(H), size)
    return out


def draw_pitfalls(items: list[str], out: Path | str,
                  accent=(220, 60, 50), size="16:9") -> Path:
    """避坑提示图：红色编号 + 提示文本卡片（多尺寸版式自适应）。

    横版：每卡最多 2 行折行；竖版：放宽到 3 行，卡片高度随行数自适应。

    :param items: 提示文本列表（建议 3 条）
    :param out: 输出 PNG 路径
    :param accent: 强调色
    :param size: 尺寸预设 "16:9"/"9:16"/"3:4" 或 (宽, 高) 自定义元组
    :return: 输出路径
    """
    w, h = _resolve_size(size)
    big = w >= 900  # 900+ 宽沿用大字号；窄竖屏降字号防溢出
    f_t = load_fonts(44 if big else 34, bold=True)
    f_b = load_fonts(30 if big else 24)
    # 文本可用宽度：宽画布左右各 300 边距，窄竖屏压缩到 220（腾出正文宽度）
    txt_w = w - (300 if big else 220)
    max_lines = 2 if w >= h else 3  # 横版每卡最多 2 行，竖版放宽到 3 行
    # 先算每条实际行数 → 卡片高度自适应 → 总高确定后再建画布
    layout = []  # [(行列表, 卡片高)]
    flow = 0
    for txt in items:
        lines = _wrap(txt, f_b, txt_w)[:max_lines]
        card_h = max(110 if big else 90, 56 + len(lines) * (40 if big else 32))
        layout.append((lines, card_h))
        flow += card_h + 20  # 卡片高 + 卡间距 20
    head = 140 if big else 100  # 顶部标题区高度
    H = head + flow + 60
    img = Image.new("RGB", (w, int(H)), (255, 244, 242))
    d = ImageDraw.Draw(img)
    d.text((60, 40), "避坑提示", font=f_t, fill=accent)

    dia = 56 if big else 44  # 编号圆直径随档位
    y = head
    for i, (lines, card_h) in enumerate(layout):
        # 白色卡片 + 红色编号圆
        d.rounded_rectangle((60, y, w - 60, y + card_h), radius=16, fill=(255, 255, 255))
        d.ellipse((84, y + 26, 84 + dia, y + 26 + dia), fill=accent)
        f_num = load_fonts(30 if big else 24, bold=True)
        d.text((84 + dia / 2 - f_num.getlength(str(i + 1)) / 2, y + 26 + dia / 3),
               str(i + 1), font=f_num, fill=(255, 255, 255))
        # 提示文本折行绘制（行数已在 layout 阶段确定）
        tx = 170 if big else 130
        ty = y + 22
        line_h = 40 if big else 32
        for ln in lines:
            d.text((tx, ty), ln, font=f_b, fill=(30, 30, 30))
            ty += line_h
        y += card_h + 20

    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    img.save(out)
    log.info("pitfalls saved: %s (%dx%d, size=%s)", out, w, int(H), size)
    return out


def draw_all_sizes(cover_title: str, cover_subtitle: str, cover_steps: list[str],
                   steps: list[tuple[str, str]], pitfalls: list[str], out_base: Path | str,
                   sizes=("16:9", "9:16", "3:4")) -> list[Path]:
    """一稿多尺寸核心入口（P0-B）：同一份步骤数据三种版式一次出图。

    每种尺寸各产出「封面 / 步骤 / 避坑」三张图，文件名自动带尺寸标签：
    <基名>_16x9_cover.png / <基名>_9x16_steps.png / <基名>_3x4_pitfalls.png 等。

    :param cover_title/cover_subtitle/cover_steps: 封面图的主标题/副标题/步骤短语列表
    :param steps: 步骤分解图的 (标题, 说明) 列表
    :param pitfalls: 避坑提示文本列表
    :param out_base: 输出基名（如 images/tutorial.png），按尺寸派生实际文件名
    :param sizes: 要产出的尺寸预设列表，默认三种全出
    :return: 生成文件路径列表（顺序 = 各尺寸的 封面/步骤/避坑）
    """
    base = Path(out_base)
    suffix = base.suffix or ".png"  # 未写后缀时补 .png
    outs = []
    for sz in sizes:
        tag = sz.replace(":", "x")  # "16:9" → "16x9"，避免文件名含冒号非法字符
        # 同一份数据 × 同一尺寸派生三个类型文件名，批量落盘
        outs.append(draw_cover(cover_title, cover_subtitle, cover_steps,
                               base.with_name(f"{base.stem}_{tag}_cover{suffix}"), size=sz))
        outs.append(draw_steps(steps,
                               base.with_name(f"{base.stem}_{tag}_steps{suffix}"), size=sz))
        outs.append(draw_pitfalls(pitfalls,
                                  base.with_name(f"{base.stem}_{tag}_pitfalls{suffix}"), size=sz))
    log.info("all sizes done: %d 张图（%d 尺寸 × 3 类型）", len(outs), len(sizes))
    return outs
