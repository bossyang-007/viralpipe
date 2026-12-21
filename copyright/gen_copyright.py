# -*- coding: utf-8 -*-
"""软著申请材料生成器 —— 教程类干货内容确定性生产流水线软件 V1.0。

职责（确定性、零网络、可复现）：
- 生成「源代码」docx：源程序前 30 页 + 后 30 页，每页 50 行，页眉含软件名称/版本/页码。
- 生成「用户说明书」docx：功能说明 + 操作流程 + 界面截图。
- 生成「界面截图」PNG：软件主界面示意（PIL 绘制，零浏览器依赖）。

代码规范：逐行注释、多日志输出、禁用 os 做文件操作（用 pathlib）、密钥零硬编码。
"""
from __future__ import annotations

import logging
from pathlib import Path

# Word 文档生成（python-docx）
from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_BREAK
from docx.oxml.ns import qn
from docx.shared import Pt, RGBColor, Cm

# 图片绘制（PIL）
from PIL import Image, ImageDraw, ImageFont

# ---------- 日志配置：多日志便于调试 ----------
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("viralpipe.copyright.gen")

# ---------- 常量：软件元信息（软著客体名 2026-12-20 用户定案） ----------
SOFT_NAME = "教程类干货内容确定性生产流水线软件"
SOFT_VERSION = "V1.0"
SOFT_FULL = f"{SOFT_NAME} {SOFT_VERSION}"
COPYRIGHT_OWNER = "杨珍源"
DEVELOP_DATE = "2026年12月20日"

# ---------- 路径：全部基于本文件所在目录，用 pathlib ----------
HERE = Path(__file__).resolve().parent          # copyright/ 目录
ROOT = HERE.parent                             # 仓库根 viralpipe/
OUT_DIR = HERE                                 # 产物输出目录
SRC_DIR = ROOT / "src" / "viralpipe"           # 核心源码目录
DESKTOP_DIR = ROOT / "desktop"                 # 桌面软件源码目录

# 源程序页规格：每页 50 行，前 30 页 + 后 30 页
LINES_PER_PAGE = 50
PAGES_PER_HALF = 30
HALF_LINES = LINES_PER_PAGE * PAGES_PER_HALF   # 1500 行

# 字体路径（Windows 微软雅黑，与 draw.py 一致）
FONT_REG = "C:/Windows/Fonts/msyh.ttc"
FONT_BOLD = "C:/Windows/Fonts/msyhbd.ttc"


def load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    """加载中文字体：优先微软雅黑，失败回退默认（逐行注释）。"""
    # 候选路径列表：粗体/常规分别探测
    candidates = [FONT_BOLD if bold else FONT_REG]
    # 逐个尝试，返回第一个可用字体
    for path in candidates:
        try:
            log.info("加载字体：%s size=%s", path, size)
            return ImageFont.truetype(path, size)
        # 字体不存在时尝试下一个候选
        except OSError:
            log.warning("字体不可用：%s", path)
    # 全部失败回退 PIL 默认字体（可能无中文，但保证不崩）
    log.warning("回退默认字体（中文可能显示为方块）")
    return ImageFont.load_default()


# ============================================================
# 一、源代码 docx
# ============================================================
def collect_source_lines() -> list[str]:
    """按稳定顺序拼接核心源码与桌面源码，返回带行号标注的行列表。"""
    # 源文件清单：src/viralpipe/*.py（排除 vendored _moss）+ desktop/*.py
    files: list[Path] = []
    # 收集核心库 .py，按文件名排序保证确定性
    for p in sorted(SRC_DIR.glob("*.py")):
        files.append(p)
    # 收集桌面软件 .py（main/server），按文件名排序
    for p in sorted(DESKTOP_DIR.glob("*.py")):
        files.append(p)

    # 拼接：每个文件前插入分隔标题行（软著排版惯例）
    lines: list[str] = []
    for p in files:
        # 文件分隔标题：路径相对仓库根
        rel = p.relative_to(ROOT).as_posix()
        lines.append(f"# ============ 源文件：{rel} ============")
        # 逐行读取源码正文（去掉末尾连续空行，避免尾部 1500 行以空行收尾）
        text = p.read_text(encoding="utf-8")
        body_lines = text.splitlines()
        while body_lines and body_lines[-1].strip() == "":
            body_lines.pop()
        for line in body_lines:
            lines.append(line)
        # 文件之间空一行（下一个文件的分隔标题会紧跟其后）
        lines.append("")
        log.info("采集源码：%s（%d 行）", rel, len(body_lines))

    log.info("源码合计 %d 行（文件数 %d）", len(lines), len(files))
    return lines


def set_cell_font(run, name: str = "Consolas", size: int = 9):
    """统一设置 run 的字体（英文等宽 Consolas + 中文宋体回退）。"""
    # 设置西文等宽字体，保证代码对齐
    run.font.name = name
    run.font.size = Pt(size)
    # 设置东亚文字字体为宋体（软著提交通用）
    rpr = run._element.get_or_add_rPr()
    rfonts = rpr.find(qn("w:rFonts"))
    if rfonts is None:
        from docx.oxml import OxmlElement
        rfonts = OxmlElement("w:rFonts")
        rpr.append(rfonts)
    rfonts.set(qn("w:eastAsia"), "宋体")


def add_page_number(paragraph):
    """在段落中插入 PAGE 域（Word 自动页码），用于页眉。"""
    # 插入域代码开始
    run = paragraph.add_run()
    fld_char1 = _make_fld_char("begin")
    instr = _make_instr_text("PAGE")
    fld_char2 = _make_fld_char("end")
    # 组装域：begin → instrText → end
    run._r.append(fld_char1)
    run._r.append(instr)
    run._r.append(fld_char2)


def _make_fld_char(kind: str):
    """构造 w:fldChar 元素（begin/end）。"""
    from docx.oxml import OxmlElement
    el = OxmlElement("w:fldChar")
    el.set(qn("w:fldCharType"), kind)
    return el


def _make_instr_text(instr: str):
    """构造 w:instrText 元素（域指令，如 PAGE）。"""
    from docx.oxml import OxmlElement
    el = OxmlElement("w:instrText")
    el.set(qn("xml:space"), "preserve")
    el.text = instr
    return el


def build_source_docx(lines: list[str], out_path: Path):
    """生成源代码 docx：前 1500 行 + 后 1500 行，每页 50 行，共 60 页。"""
    log.info("开始生成源代码 docx：%s", out_path)
    # 截取前 1500 行与后 1500 行（软著「前 30 页 + 后 30 页」规范）
    head = lines[:HALF_LINES]
    if len(lines) > HALF_LINES:
        # 尾部从「最后一个非空行」往前取 1500 行：既保证恰好 1500 行，
        # 又让末页以有效代码收尾（软著提交惯例，避免末尾空白页）
        last_nonempty = len(lines)
        while last_nonempty > 0 and lines[last_nonempty - 1].strip() == "":
            last_nonempty -= 1
        tail = lines[max(0, last_nonempty - HALF_LINES):last_nonempty]
    else:
        tail = []
    log.info("前段 %d 行 / 后段 %d 行", len(head), len(tail))

    # 新建文档
    doc = Document()

    # 设置正文默认字体（等宽 9pt，适合代码排版）
    style = doc.styles["Normal"]
    style.font.name = "Consolas"
    style.font.size = Pt(9)
    style.element.rPr.rFonts.set(qn("w:eastAsia"), "宋体")

    # 设置页边距（上下 2.0cm / 左右 1.8cm，留出页眉空间）
    for section in doc.sections:
        section.top_margin = Cm(2.0)
        section.bottom_margin = Cm(2.0)
        section.left_margin = Cm(1.8)
        section.right_margin = Cm(1.8)
        # 页眉：软件名称 + 版本 + 页码
        header = section.header
        hp = header.paragraphs[0]
        hp.alignment = WD_ALIGN_PARAGRAPH.CENTER
        hr = hp.add_run(f"{SOFT_FULL}    源代码    第 ")
        set_cell_font(hr, name="宋体", size=9)
        add_page_number(hp)
        hr2 = hp.add_run(" 页")
        set_cell_font(hr2, name="宋体", size=9)

    # 分段写入：head 段与 tail 段各占 30 页
    for seg_name, seg in (("前30页", head), ("后30页", tail)):
        if not seg:
            continue
        log.info("写入 %s（%d 行）", seg_name, len(seg))
        # 每 50 行一页，页间插入分页符
        for page_idx in range(0, len(seg), LINES_PER_PAGE):
            chunk = seg[page_idx:page_idx + LINES_PER_PAGE]
            # 逐行写入，左侧加 6 位行号（软著惯例）
            for line_no, raw in enumerate(chunk, start=1):
                p = doc.add_paragraph()
                # 段前段后间距设为 0，行距固定，保证每页 50 行
                pf = p.paragraph_format
                pf.space_before = Pt(0)
                pf.space_after = Pt(0)
                pf.line_spacing = 1.0
                # 行号 + 代码正文
                run = p.add_run(f"{line_no:>3}  {raw}")
                set_cell_font(run)
            # 页间分页（最后一段不插）
            if page_idx + LINES_PER_PAGE < len(seg):
                pb = doc.add_paragraph()
                pb.add_run().add_break(WD_BREAK.PAGE)

    # 保存文档
    doc.save(out_path)
    log.info("源代码 docx 已保存：%s（%d bytes）", out_path, out_path.stat().st_size)


# ============================================================
# 二、界面截图（PIL 绘制主界面示意，零浏览器依赖）
# ============================================================
def build_ui_screenshot(out_path: Path):
    """绘制软件主界面示意图：还原 header + 五大功能卡片布局。"""
    log.info("开始绘制界面截图：%s", out_path)
    # 画布尺寸 1200×1600，浅灰背景（与 web/index.html 一致）
    W, H = 1200, 1600
    img = Image.new("RGB", (W, H), "#f5f6f8")
    d = ImageDraw.Draw(img)

    # 字体：标题 34 / 卡片标题 26 / 正文 20 / 小字 16
    f_title = load_font(34, bold=True)
    f_card = load_font(26, bold=True)
    f_body = load_font(20)
    f_small = load_font(16)
    blue = "#2b6cb0"
    dark = "#222222"
    gray = "#718096"

    # ---- 顶部蓝色 header ----
    d.rectangle([0, 0, W, 100], fill=blue)
    d.text((36, 22), "教程视频制作神器", font=f_title, fill="#ffffff")
    d.text((38, 66), "本地运行 · 零 API 费 · 数据不出本机 · 基于 viralpipe 内核",
           font=f_small, fill="#e6f0fa")

    # ---- 五大功能卡片 ----
    cards = [
        ("① 出步骤图", ["步骤列表（标题 + 说明，编号自动连续）",
                     "尺寸：16:9 横版 / 9:16 竖版 / 3:4 方版",
                     "按钮：生成步骤图"]),
        ("② 音色库（选一个用于合成与视频）", ["内置晓晓（联网零配置）与老杨（本地克隆）",
                                       "可录入自己的声音生成新音色",
                                       "每个音色参数可单独调整"]),
        ("③ 合成试听", ["输入要念的文本", "用选中音色合成", "内嵌播放器试听结果"]),
        ("④ 录入声音 · 一键生成克隆音色", ["点录音说 10-20 秒，停下，起名字",
                                     "勾选本人声音合规声明",
                                     "一键生成自定义克隆音色"]),
        ("⑤ 生成视频（选音色）", ["标题 + 旁白 + 选定音色", "带配音字幕 mp4 一键出片",
                             "克隆音频自动转 mp3 命中本地复用"]),
    ]
    # 卡片起始 y 与高度
    y = 124
    card_h = 262
    for title, bullets in cards:
        # 卡片白底圆角（用矩形近似）
        d.rounded_rectangle([36, y, W - 36, y + card_h - 18], radius=12,
                            fill="#ffffff", outline="#e2e8f0", width=2)
        # 卡片标题
        d.text((64, y + 22), title, font=f_card, fill=blue)
        # 卡片条目：逐条绘制
        by = y + 74
        for b in bullets:
            d.text((68, by), "• " + b, font=f_body, fill=dark)
            by += 42
        # 卡片底部提示：模拟按钮
        d.rounded_rectangle([64, y + card_h - 78, 210, y + card_h - 34], radius=6, fill=blue)
        d.text((92, y + card_h - 70), "操作", font=f_body, fill="#ffffff")
        # 下移卡片
        y += card_h

    # 保存 PNG
    img.save(out_path)
    log.info("界面截图已保存：%s（%dx%d）", out_path, W, H)


# ============================================================
# 三、用户说明书 docx
# ============================================================
def build_manual_docx(screenshot: Path, out_path: Path):
    """生成用户说明书 docx：概述 + 环境 + 安装 + 功能 + 操作 + FAQ。"""
    log.info("开始生成用户说明书 docx：%s", out_path)
    doc = Document()

    # 正文默认字体：宋体 11pt
    style = doc.styles["Normal"]
    style.font.name = "宋体"
    style.font.size = Pt(11)
    style.element.rPr.rFonts.set(qn("w:eastAsia"), "宋体")

    # ---------- 封面 ----------
    # 标题居中
    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    r = p.add_run(f"\n\n\n{SOFT_NAME}")
    r.font.size = Pt(26)
    r.bold = True
    r.font.color.rgb = RGBColor(0x2b, 0x6c, 0xb0)
    r.font.name = "微软雅黑"
    r._element.get_or_add_rPr().rFonts.set(qn("w:eastAsia"), "微软雅黑")
    # 版本行
    p2 = doc.add_paragraph()
    p2.alignment = WD_ALIGN_PARAGRAPH.CENTER
    r2 = p2.add_run(SOFT_VERSION)
    r2.font.size = Pt(20)
    r2.font.color.rgb = RGBColor(0x2b, 0x6c, 0xb0)
    # 元信息行
    for label, value in (("著作权人：", COPYRIGHT_OWNER),
                         ("开发完成日期：", DEVELOP_DATE),
                         ("版本号：", SOFT_VERSION)):
        pm = doc.add_paragraph()
        pm.alignment = WD_ALIGN_PARAGRAPH.CENTER
        rm = pm.add_run(f"\n{label}{value}")
        rm.font.size = Pt(14)
    doc.add_page_break()

    # ---------- 目录（文字版） ----------
    doc.add_heading("目录", level=1)
    for item in [
        "1 软件概述", "2 运行环境", "3 安装与启动", "4 功能模块详解",
        "5 命令行与库接口", "6 常见问题", "7 合规声明",
    ]:
        doc.add_paragraph(item)
    doc.add_page_break()

    # ---------- 1 软件概述 ----------
    doc.add_heading("1 软件概述", level=1)
    doc.add_paragraph(
        "本软件是一套「教程类干货内容的确定性生产流水线」，把一份操作步骤数据，"
        "一次产出中文步骤图、带神经语音与打字机字幕的演示视频，以及可直接粘贴发布的图文一体 HTML。")
    doc.add_paragraph(
        "核心特性：确定性（PIL 步骤图编号必连续、文字必准确）、"
        "零成本（PIL / edge-tts / 本地 ONNX，零 API 费、零积分）、"
        "可克隆音色（用本人 15 秒录音零样本克隆，CPU 实时推理）。")
    doc.add_paragraph(
        "软件以本地桌面应用形态提供：双击 exe 启动本地服务，浏览器打开操作界面，"
        "数据不出本机；内核为 pip 可安装的 viralpipe Python 库，可嵌入其它自动化流程。")

    # ---------- 2 运行环境 ----------
    doc.add_heading("2 运行环境", level=1)
    for line in [
        "操作系统：Windows 10 / 11（64 位），亦支持 macOS / Linux 开发态运行。",
        "处理器：x86-64 双核及以上；老杨音色 CPU 实时推理无需独立显卡。",
        "内存：建议 8GB 及以上；磁盘预留 500MB（不含外置克隆模型）。",
        "浏览器：Chrome / Edge / QQ 浏览器等现代浏览器（本地界面）。",
        "网络：晓晓音色与 LLM 写稿需联网；出图、本地克隆、视频合成可离线。",
    ]:
        doc.add_paragraph(line, style="List Bullet")

    # ---------- 3 安装与启动 ----------
    doc.add_heading("3 安装与启动", level=1)
    doc.add_paragraph("方式一（推荐）：双击「教程视频制作神器.exe」，软件自动在本机 8765 端口启动服务并打开浏览器。")
    doc.add_paragraph("方式二（命令行）： viralpipe-desktop --port 8765 ，加 --no-browser 可不自动开浏览器。")
    doc.add_paragraph("库安装： pip install viralpipe ；启用老杨音色： pip install \"viralpipe[voiceclone]\" 。")
    doc.add_paragraph("老杨音色模型（约 730MB）不随软件打包，按 README 单独下载并配置环境变量 VP_LAOYANG_MODEL_DIR / VP_LAOYANG_PROMPT。")

    # ---------- 4 功能模块详解 ----------
    doc.add_heading("4 功能模块详解", level=1)
    doc.add_paragraph("软件主界面如下，五大功能自上而下排列：")
    # 插入界面截图
    pic_p = doc.add_paragraph()
    pic_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    pic_p.add_run().add_picture(str(screenshot), width=Cm(15))
    doc.add_paragraph("图 1  软件主界面（五大功能分区）")

    # 各功能小节
    sections = [
        ("4.1 出步骤图", [
            "在「步骤列表」逐行填写步骤标题与说明，编号自动连续。",
            "尺寸下拉选择 16:9 横版 / 9:16 竖版 / 3:4 方版，同一份数据一次出多版式。",
            "点击「生成步骤图」，PIL 确定性绘制封面、步骤分解、避坑卡三类图片。",
        ]),
        ("4.2 音色库", [
            "内置晓晓（联网零配置）与老杨（本地克隆），可录入自己的声音生成新音色。",
            "每个音色带可调参数：语速 rate、帧上限 max_frames、采样模式 sample_mode。",
            "音色档案持久化到用户目录，重启软件后仍然保留。",
        ]),
        ("4.3 合成试听", [
            "输入要念的文本，选择音色后点击「用选中音色合成」。",
            "晓晓走 edge-tts 神经语音，断点续传、失败段自动重试；老杨走本地零样本克隆。",
            "结果内嵌播放器可直接试听，用于出片前确认配音质量。",
        ]),
        ("4.4 录入声音建音色", [
            "点击「开始录音」，说 10-20 秒后停止，填写音色名字。",
            "勾选「本人声音或已获授权」合规声明后，一键生成克隆音色。",
            "克隆模型与参考音频只存本机，不打包进软件、不上传。",
        ]),
        ("4.5 生成视频", [
            "填写标题与旁白，从音色库任选一个音色。",
            "一键合成带配音字幕的 mp4；克隆音频自动转 mp3 命中本地复用，避免重复在线合成。",
            "字级时间戳可用时字幕按真实发音进度显形，否则自动降级为打字机效果。",
        ]),
    ]
    for heading, paras in sections:
        doc.add_heading(heading, level=2)
        for line in paras:
            doc.add_paragraph(line, style="List Bullet")

    # ---------- 5 命令行与库接口 ----------
    doc.add_heading("5 命令行与库接口", level=1)
    doc.add_paragraph("命令行子命令： draw（出图）/ verify（校验成稿）/ plain（纯文本）/ write（LLM 写稿）/ voice-clone（老杨音色）。")
    doc.add_paragraph("库接口示例： from viralpipe import voice, draw, article ；"
                      "voice.synth_batch(配置, prefix=前缀) 批量合成；"
                      "draw.draw_steps(步骤, 输出, size=尺寸) 出图；"
                      "article.verify_html(成稿) 校验。")
    doc.add_paragraph("产物命名规则：标题清理非法字符后取前 30 字，加 -YYYYMMDD-HHMM 时间戳，避免并行场次互相覆盖。")

    # ---------- 6 常见问题 ----------
    doc.add_heading("6 常见问题", level=1)
    faqs = [
        ("晓晓合成时通时断？", "edge-tts WebSocket 不稳定，模块内置 18 秒探活与 8 轮重试、断点续传，已成功的段不会重合成。"),
        ("老杨音色用不了？", "先用 voice-clone check 五项自检；模型目录须为纯 ASCII 路径，缺 VC++ 运行库时按 README 补齐 DLL。"),
        ("克隆音色有口音？", "零样本克隆会迁移参考音频的发音习惯，属机制特性；用字正腔圆的干净录音重录样本即可改善。"),
        ("字幕对不上配音？", "晓晓引擎有字级时间戳可精准对齐；老杨等引擎无时间戳，自动降级打字机，不影响成片。"),
        ("公众号草稿箱直发报 40164？", "多为宽带重拨后 IP 变化，重新在公众号后台加白名单即可；凭据走环境变量，不入库。"),
    ]
    for q, a in faqs:
        doc.add_heading(q, level=2)
        doc.add_paragraph(a)

    # ---------- 7 合规声明 ----------
    doc.add_heading("7 合规声明", level=1)
    doc.add_paragraph(
        "本软件的声音克隆功能仅用于克隆本人声音或持有书面授权的样本。"
        "《民法典》第 1023 条将声音保护参照肖像权，未经同意克隆他人声音可能构成侵权。"
        "用户使用录音建档功能时须勾选本人声音或已获授权声明，软件不收集、不上传任何声纹数据。")

    # 保存文档
    doc.save(out_path)
    log.info("用户说明书 docx 已保存：%s（%d bytes）", out_path, out_path.stat().st_size)


def main():
    """主入口：采集源码 → 生成源代码 docx → 绘制截图 → 生成说明书 docx。"""
    log.info("=== 软著材料生成开始 ===")
    log.info("软件：%s", SOFT_FULL)

    # 1) 采集源码行
    lines = collect_source_lines()

    # 2) 源代码 docx
    src_docx = OUT_DIR / f"源代码-{SOFT_NAME}{SOFT_VERSION}.docx"
    build_source_docx(lines, src_docx)

    # 3) 界面截图
    screenshot = OUT_DIR / "界面截图-主界面.png"
    build_ui_screenshot(screenshot)

    # 4) 用户说明书 docx
    manual_docx = OUT_DIR / f"用户说明书-{SOFT_NAME}{SOFT_VERSION}.docx"
    build_manual_docx(screenshot, manual_docx)

    # 5) 汇总日志
    log.info("=== 软著材料生成完成 ===")
    for p in (src_docx, screenshot, manual_docx):
        log.info("产物：%s（%d bytes）", p.name, p.stat().st_size)


if __name__ == "__main__":
    main()
