# -*- coding: utf-8 -*-
"""软著材料自检脚本：验证源代码 docx / 用户说明书 docx / 界面截图 PNG 的完整性。

检查项：
- 源代码 docx：段落数=3000（60页×50行）、分页符数=58、页眉含软件名+页码域、首末行正确。
- 用户说明书 docx：含全部章节标题、内嵌 1 张图片。
- 界面截图 PNG：尺寸 1200×1600、非空白。

代码规范：逐行注释、多日志、禁用 os。
"""
from __future__ import annotations

import logging
from pathlib import Path

from docx import Document
from docx.oxml.ns import qn
from PIL import Image

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("viralpipe.copyright.verify")

HERE = Path(__file__).resolve().parent
SOFT = "教程类干货内容确定性生产流水线软件V1.0"

src_docx = HERE / f"源代码-{SOFT}.docx"
manual_docx = HERE / f"用户说明书-{SOFT}.docx"
screenshot = HERE / "界面截图-主界面.png"

errors: list[str] = []


def check(cond: bool, msg: str):
    """断言辅助：失败记入 errors 并打日志。"""
    # 通过/失败都打日志，便于调试
    log.info("%s %s", "PASS" if cond else "FAIL", msg)
    # 失败累积到 errors
    if not cond:
        errors.append(msg)


# ---------- 1. 源代码 docx ----------
log.info("=== 校验源代码 docx ===")
doc = Document(src_docx)
# 段落数：60 页 × 50 行 = 3000 行段落，另有 58 个分页段落
paras = doc.paragraphs
code_paras = [p for p in paras if p.text.strip() and not p.text.strip().startswith("")]
# 统计真正的代码行（含行号前缀 "  1  " 格式）——用正则更稳
import re
code_lines = [p for p in paras if re.match(r"^\s*\d{1,3}\s", p.text)]
check(len(code_lines) == 3000, f"源代码行数=3000（实际 {len(code_lines)}）")
# 分页符数：页面之间 58 个（60 页 → 59 段间？实际每段 50 行，1500/50=30 页/段，段间 29 个分页）
page_breaks = 0
for p in paras:
    for r in p.runs:
        # 统计 w:br type=page
        page_breaks += len(r._r.findall(qn("w:br"))) if False else 0
# 用 XML 统计分页符
br_count = len(doc.element.body.findall(".//" + qn("w:br")))
page_breaks = sum(1 for b in doc.element.body.findall(".//" + qn("w:br"))
                  if b.get(qn("w:type")) == "page")
check(page_breaks == 58, f"分页符数=58（实际 {page_breaks}）")
# 页眉含软件名
header_text = "".join(p.text for s in doc.sections for p in s.header.paragraphs)
check("教程类干货内容确定性生产流水线软件" in header_text, "页眉含软件名称")
check("源代码" in header_text, "页眉含「源代码」字样")
# 页眉含 PAGE 域：页码域位于 header 部件（非 body），逐个 section 的 header 查找 instrText
has_page_field = False
for s in doc.sections:
    # 在 header 的 XML 里找域指令
    if s.header._element.findall(".//" + qn("w:instrText")):
        has_page_field = True
        break
check(has_page_field, "页眉含页码域(PAGE)")
# 首行是 __init__.py 分隔标题
check("源文件：src/viralpipe/__init__.py" in paras[0].text or
      any("__init__.py" in p.text for p in paras[:5]), "首段含 __init__.py 源文件标识")
log.info("源代码首行：%s", paras[0].text[:60])
log.info("源代码末行：%s", paras[-1].text[:60])

# ---------- 2. 用户说明书 docx ----------
log.info("=== 校验用户说明书 docx ===")
man = Document(manual_docx)
all_text = "\n".join(p.text for p in man.paragraphs)
for chapter in ["软件概述", "运行环境", "安装与启动", "功能模块详解",
                "命令行与库接口", "常见问题", "合规声明"]:
    check(chapter in all_text, f"说明书含章节「{chapter}」")
# 内嵌图片：body 中的 drawing 数
drawings = man.element.body.findall(".//" + qn("w:drawing"))
check(len(drawings) >= 1, f"说明书内嵌图片≥1（实际 {len(drawings)}）")
check(COPYRIGHT_OWNER if (COPYRIGHT_OWNER := "杨珍源") in all_text else False, "说明书含著作权人")

# ---------- 3. 界面截图 PNG ----------
log.info("=== 校验界面截图 PNG ===")
check(screenshot.exists(), "界面截图文件存在")
img = Image.open(screenshot)
check(img.size == (1200, 1600), f"截图尺寸=1200×1600（实际 {img.size}）")
# 非空白：颜色种类 > 10
check(len(img.convert("RGB").getcolors(maxcolors=100000) or []) > 10, "截图非空白（颜色种类>10）")

# ---------- 汇总 ----------
log.info("=== 汇总：%d 项失败 ===", len(errors))
for e in errors:
    log.error("FAIL: %s", e)
if errors:
    raise SystemExit(1)
log.info("全部自检通过 ✅")
