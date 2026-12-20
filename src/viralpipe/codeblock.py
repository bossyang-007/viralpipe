#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
render_code_block.py — 生成"公众号可粘贴、样式不丢、文字可复制"的高级代码块 HTML。

背景：微信公众号编辑器会过滤 class、外部 CSS、伪元素，并把 <div> 上的背景/圆角等
容器样式剥掉，还会折叠连续空格。因此代码块粘贴后常常退化成普通文字。

本脚本的解决方案（全部写死为内联样式，用公众号原生 <section> 标签）：
  1. 外层用 <section> 而非 <div>/<pre>/<code>（公众号对 section 支持最好）
  2. 所有样式写成全称内联：background-color / border-radius / padding / margin
  3. Mac 三色圆点用"带实心圆字符 ● 的彩色 <span>"（span 非空、不是伪元素），
     保证公众号清洗 HTML 时不会把空元素删掉，粘贴后圆点仍在
  4. 代码里的空格转 &nbsp;，防止公众号把连续空格折叠成一格
  5. 语法高亮用 <span style="color:...">（color 内联 reliably 保留）
  6. 代码是真实文本节点，读者可选中复制；行号带 user-select:none 尽量不被复制
  7. 显式设置背景色与前景色，避免读者开启深色模式后黑底黑字

两种用法：

  A) 片段模式：生成一段代码块 HTML 片段，由调用方插入文章
      python render_code_block.py --code 'pip install xxx' --lang bash
      echo "代码" | python render_code_block.py --lang python
      python render_code_block.py --file code.txt --lang python --theme light

  B) 整文替换模式：扫描文章 HTML 中的标记并就地替换为渲染好的代码块
      python render_code_block.py --html 成稿.html --inplace --theme dark
      标记格式（配对出现，lang 可省略）：
        <!--CODE:python-->
        ...代码原文...
        <!--/CODE-->

仅用 Python 标准库，无第三方依赖。
"""

import argparse
import html
import re
import sys

# ---------------------------------------------------------------------------
# 配色主题：所有颜色显式内联，避免公众号深色模式反转导致看不清
# ---------------------------------------------------------------------------
THEMES = {
    "dark": {
        "outer_bg": "#1e1e1e",     # 代码块主体背景
        "bar_bg": "#2d2d2d",       # 顶部标题栏背景
        "bar_border": "#3c3c3c",   # 标题栏下边框
        "text": "#d4d4d4",         # 代码默认前景
        "line_no": "#6e7681",      # 行号
        "lang": "#9d9d9d",         # 语言标签文字
        "keyword": "#569cd6",      # 关键字（蓝）
        "string": "#ce9178",       # 字符串（橙）
        "comment": "#6a9955",      # 注释（绿）
        "number": "#b5cea8",       # 数字（浅绿）
        "func": "#dcdcaa",         # 函数名（黄）
        "dots": ["#ff5f56", "#ffbd2e", "#27c93f"],  # Mac 三色圆点
    },
    "light": {
        "outer_bg": "#f6f8fa",
        "bar_bg": "#eaeef2",
        "bar_border": "#d0d7de",
        "text": "#24292f",
        "line_no": "#8c959f",
        "lang": "#57606a",
        "keyword": "#0550ae",
        "string": "#0a3069",
        "comment": "#6e7781",
        "number": "#0550ae",
        "func": "#8250df",
        "dots": ["#ff5f56", "#ffbd2e", "#27c93f"],
    },
}

# ---------------------------------------------------------------------------
# 语法高亮：通用关键字 + 常见命令，覆盖 AI 教程里最高频的 bash / python / js / sql
# ---------------------------------------------------------------------------
KEYWORDS = set("""
if else elif for while return break continue pass import from as class def lambda
yield try except finally raise with and or not in is None True False true false
null undefined function var let const new this self super async await void int str
float bool public private static print echo then fi do done esac case function
SELECT FROM WHERE INSERT INTO UPDATE DELETE CREATE TABLE VALUES ORDER BY GROUP BY
JOIN ON AS LIMIT DISTINCT AND OR NOT NULL default export require module
""".split())

SHELL_CMDS = set("""
npx pip pip3 install sudo apt apt-get git cd ls pwd echo export source npm yarn
pnpm node python python3 curl wget mkdir rm cp mv cat grep sed awk chmod chown
docker kubectl conda poetry uv nohup bash sh zlib
""".split())

# token 切分顺序：注释 > 字符串 > 数字 > 单词
TOKEN_RE = re.compile(
    r'(?P<comment>\#[^\n]*|//[^\n]*|/\*.*?\*/)'
    r'|(?P<string>"(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\'|`(?:[^`\\]|\\.)*`)'
    r'|(?P<number>\b\d+(?:\.\d+)?\b)'
    r'|(?P<word>[A-Za-z_][A-Za-z0-9_]*)'
)

# 整文替换模式用的代码块标记
BLOCK_RE = re.compile(
    r'<!--\s*CODE(?::([^\s>]+))?\s*-->(.*?)<!--\s*/CODE\s*-->',
    re.DOTALL,
)


def esc(text):
    """HTML 转义：& < > 双引号，防止代码里的尖括号被当成标签吃掉。"""
    return html.escape(text, quote=True)


def highlight_line(line, theme):
    """对单行代码做语法高亮，并把空格替换为 &nbsp; 防止公众号折叠空白。"""
    c = THEMES[theme]
    parts = []
    pos = 0
    for m in TOKEN_RE.finditer(line):
        # 普通文本（token 之前的段）
        parts.append(esc(line[pos:m.start()]))
        token = m.group()
        kind = m.lastgroup
        if kind == "comment":
            parts.append('<span style="color:%s;">%s</span>' % (c["comment"], esc(token)))
        elif kind == "string":
            parts.append('<span style="color:%s;">%s</span>' % (c["string"], esc(token)))
        elif kind == "number":
            parts.append('<span style="color:%s;">%s</span>' % (c["number"], esc(token)))
        elif kind == "word":
            nxt = line[m.end():m.end() + 1]
            if token in KEYWORDS or token in SHELL_CMDS:
                parts.append('<span style="color:%s;">%s</span>' % (c["keyword"], esc(token)))
            elif nxt == "(":
                parts.append('<span style="color:%s;">%s</span>' % (c["func"], esc(token)))
            else:
                parts.append(esc(token))
        pos = m.end()
    parts.append(esc(line[pos:]))
    # 关键：把空格转成 &nbsp;，否则公众号会把连续空格折叠成一格
    return "".join(parts).replace(" ", "&nbsp;")


def render_block(code, lang, theme, start=1):
    """把代码文本渲染成完整的、可直接粘贴的 section 代码块 HTML。"""
    c = THEMES[theme]
    lang = (lang or "code").strip()

    # 统一换行，去掉首尾空行
    code = code.replace("\r\n", "\n").replace("\r", "\n")
    lines = code.split("\n")
    while lines and lines[0].strip() == "":
        lines.pop(0)
    while lines and lines[-1].strip() == "":
        lines.pop()
    if not lines:
        lines = [""]

    # 标题栏：三个"实心圆字符"圆点 + 语言标签
    # 关键教训：公众号编辑器会删除空 <span></span>（标签内无字符），
    # 所以原来用 background-color + border-radius 画的空圆点粘贴后全没了。
    # 改用彩色实心圆字符 ●（U+25CF）+ color 着色：span 有真实内容不会被删，
    # 且字符本身就是圆点，不依赖 width/height/border-radius 这些被公众号剥掉的样式。
    dots = "".join(
        '<span style="color:%s;font-size:12px;line-height:1;vertical-align:middle;'
        'margin-right:5px;">●</span>' % d
        for d in c["dots"]
    )
    bar = (
        '<section style="margin:0;padding:9px 16px;background-color:%s;'
        'border-bottom:1px solid %s;border-radius:8px 8px 0 0;">'
        '%s<span style="font-family:-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif;'
        'font-size:12px;color:%s;vertical-align:middle;">%s</span>'
        '</section>'
        % (c["bar_bg"], c["bar_border"], dots, c["lang"], esc(lang))
    )

    # 代码区：每行一个 section，行号独立 span
    rows = []
    for i, line in enumerate(lines):
        no = start + i
        highlighted = highlight_line(line, theme) or "&nbsp;"
        rows.append(
            '<section style="margin:0;padding:0;font-family:Consolas,Monaco,Courier New,monospace;'
            'font-size:14px;line-height:1.75;color:%s;white-space:normal;">'
            '<span style="display:inline-block;width:30px;color:%s;'
            'user-select:none;-webkit-user-select:none;">%d</span>'
            '<span>%s</span>'
            '</section>'
            % (c["text"], c["line_no"], no, highlighted)
        )
    body = (
        '<section style="margin:0;padding:14px 16px 16px;background-color:%s;">%s</section>'
        % (c["outer_bg"], "".join(rows))
    )

    return (
        '<section style="margin:18px 0;background-color:%s;border:1px solid %s;'
        'border-radius:8px;overflow:hidden;">%s%s</section>'
        % (c["outer_bg"], c["bar_border"], bar, body)
    )


def read_code(args):
    """按参数来源读取代码文本。"""
    if args.file:
        with open(args.file, "r", encoding="utf-8") as f:
            return f.read()
    if args.code is not None:
        return args.code
    if not sys.stdin.isatty():
        return sys.stdin.read()
    return None


def main():
    ap = argparse.ArgumentParser(description="生成公众号可粘贴、可复制的高级代码块 HTML")
    ap.add_argument("--code", help="代码文本（片段模式）")
    ap.add_argument("--file", help="代码文件路径（片段模式）")
    ap.add_argument("--lang", default="code", help="语言标签，如 bash/python（默认 code）")
    ap.add_argument("--theme", choices=["dark", "light"], default="dark", help="配色主题（默认 dark）")
    ap.add_argument("--html", help="整文替换模式：待处理的文章 HTML 文件")
    ap.add_argument("--inplace", action="store_true", help="配合 --html，原地覆盖文件")
    ap.add_argument("--output", help="输出文件路径（不指定则打印到 stdout）")
    args = ap.parse_args()

    # 整文替换模式
    if args.html:
        with open(args.html, "r", encoding="utf-8") as f:
            doc = f.read()
        counter = [0]

        def repl(m):
            lang = m.group(1) or "code"
            raw = html.unescape(m.group(2))
            counter[0] += 1
            return render_block(raw, lang, args.theme)

        out = BLOCK_RE.sub(repl, doc)
        if args.inplace:
            with open(args.html, "w", encoding="utf-8") as f:
                f.write(out)
            print("已替换 %d 个代码块：%s" % (counter[0], args.html))
        elif args.output:
            with open(args.output, "w", encoding="utf-8") as f:
                f.write(out)
            print("已替换 %d 个代码块，输出：%s" % (counter[0], args.output))
        else:
            sys.stdout.write(out)
        return

    # 片段模式
    code = read_code(args)
    if code is None:
        ap.error("请用 --code / --file / stdin 提供代码，或用 --html 进入整文替换模式")
    result = render_block(code, args.lang, args.theme)
    if args.output:
        with open(args.output, "w", encoding="utf-8") as f:
            f.write(result)
        print("已输出代码块片段：%s" % args.output)
    else:
        sys.stdout.write(result)


if __name__ == "__main__":
    main()
