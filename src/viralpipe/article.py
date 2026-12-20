# -*- coding: utf-8 -*-
"""公众号 HTML 交付模块：结构校验、纯文本版提取、产物命名规则。

踩坑经验（来自爆文工厂实战）：
- 成稿必须含 data:image（图内嵌）、wx-copy-btn（图随文走按钮）、17px/行高2.0/两端对齐；
- 纯文本版须零 markdown 符号、段落空行分隔，且跳过深色代码块（代码单独成段）；
- 产物命名 = 标题清理非法字符前 30 字 + -YYYYMMDD-HHMM，防重复运行覆盖。
"""
import logging
import re
from datetime import datetime
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("viralpipe.article")

# 产物命名常量：标题截断长度
TITLE_MAX = 30


def verify_html(html_path: Path | str) -> dict:
    """结构校验：返回 {检查项: bool}，全部通过才算可交付。

    :param html_path: 成稿 HTML 路径
    :return: 校验结果字典
    """
    h = Path(html_path).read_text(encoding="utf-8")
    checks = {
        "data:image 内嵌图": "data:image" in h,
        "复制按钮 wx-copy-btn": "wx-copy-btn" in h,
        "视频标签 <video>": "<video" in h,
        "GIF base64": "data:image/gif;base64" in h,
        "正文 17px": h.count("font-size:17px") >= 20,
        "行高 2.0": h.count("line-height:2.0") >= 20,
        "两端对齐": h.count("text-align:justify") >= 20,
        "无残留本地路径": "images/" not in h and "{{IMG" not in h,
    }
    # 汇总打印，便于无人值守快速定位
    for k, v in checks.items():
        log.info("%s: %s", "PASS" if v else "FAIL", k)
    return checks


def gen_filename(title: str, ts: datetime | None = None) -> str:
    """按「标题-时间」规则生成产物文件名（不含扩展名）。

    规则：去掉文件系统非法字符与引号，超 30 字截断，拼 -YYYYMMDD-HHMM。

    :param title: 文章标题
    :param ts: 时间戳；None 取当前时刻
    :return: 形如「同事3小时干的活我用豆包这-20261220-0942」
    """
    ts = ts or datetime.now()
    # 非法字符：\/:*?"<>| 与空白归一
    cleaned = re.sub(r'[\\/:*?"<>|\'"\s（）()，,。.！!？?～~—-]+', "", title)
    name = cleaned[:TITLE_MAX] or "untitled"
    return f"{name}-{ts:%Y%m%d-%H%M}"


def extract_plain_text(html_path: Path | str) -> str:
    """从成稿 HTML 提取纯文本版（零 markdown、段落空行分隔）。

    深色代码块（background-color:#1e1e1e）整块保留文本行，其余标签剥除。

    :param html_path: 成稿 HTML 路径
    :return: 纯文本（已按段落分块、去空行）
    """
    raw = Path(html_path).read_text(encoding="utf-8")
    # 1) 截取 wx-body 正文区
    start = raw.index('id="wx-body"')
    start = raw.rindex("<section", 0, start)
    end = raw.index("</body>")
    seg = raw[start:end]

    # 2) 按 section 配平逐块扫描：识别深色代码块并保留其中文本
    CODE_KEY = "background-color:#1e1e1e"
    out = []
    i = 0
    pat = re.compile(r"<section[^>]*>|</section>")
    while True:
        m = pat.search(seg, i)
        if not m:
            out.append(seg[i:])
            break
        s = m.start()
        out.append(seg[i:s])
        # 从 <section 起配平到对应 </section>，整块判定是否代码块
        depth, j = 0, s
        while True:
            m2 = pat.search(seg, j)
            j2 = m2.end()
            depth += 1 if m2.group(0).startswith("<section") else -1
            j = j2
            if depth == 0:
                break
        block = seg[s:j]
        if CODE_KEY not in block:
            # 非代码块：剥标签留文本
            out.append(re.sub(r"<[^>]+>", "\n", block))
        else:
            # 代码块：剥标签后保留全部行（含 &nbsp; 还原为空格）
            txt = re.sub(r"<[^>]+>", "\n", block)
            out.append(txt.replace("&nbsp;", " "))
        i = j

    # 3) 清理实体与空行：段落间恰好一个空行
    text = "".join(out)
    text = text.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"')
    lines = [ln.strip() for ln in text.splitlines()]
    paras, buf = [], []
    for ln in lines:
        if ln:
            buf.append(ln)      # 空行切段
        elif buf:
            paras.append("\n".join(buf))
            buf = []
    if buf:
        paras.append("\n".join(buf))
    return "\n\n".join(paras)
