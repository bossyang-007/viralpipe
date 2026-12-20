#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
render_card_diagram.py — 生成"公众号可粘贴、卡片贴合内容、下方不留白"的多列示意图 HTML。

问题背景：
  常见的三列/多列卡片示意图（如"认准这三个入口"）用 table 或 flex 做等高布局，
  每张卡片的背景铺满整列高度。当各列内容行数不同时，内容少的列下方会出现大片空白，
  非常难看。公众号编辑器里 flex/grid 样式还会被剥离，问题更严重。

解决思路（关键技巧）：
  1. 仍用 <table> 做列容器（公众号对 table 支持最好，不用 flex/grid）。
  2. <td> 本身透明、vertical-align:top、padding:0 —— td 虽然等高，但透明不可见。
  3. 卡片的背景色/边框/圆角全部放在 td 内部的 <section> 上，section 高度=内容自然高度。
     内容少的列卡片就短，下方不再留白；各列顶对齐，视觉整齐。
  4. 列间箭头用单独的窄 <td>，箭头是真实字符"→"（文本节点，公众号不会删）。
  5. 所有样式写全称内联（background-color 不用 background），圆角/边框写全，防公众号剥离。
  6. 卡片不设 height/min-height，不撑高。

用法（数据驱动，JSON 文件）：
  python render_card_diagram.py --json data.json --output 卡片图.html

  JSON 格式：
  {
    "title": "界面示意：认准这三个入口",
    "subtitle": "据官方页与实测绘制，按钮名以当前系统为准",
    "theme": "blue",
    "columns": [
      {"icon": "①", "heading": "Siri",
       "items": ["双击底部打字节或键盘", "选中 PDF/照片让它整理"],
       "button": "问答与文档梳理"},
      {"icon": "②", "heading": "写作工具",
       "items": ["全选文本选中文", "点 Apple 智能图标"],
       "button": "选中文字即改"}
    ],
    "footer": "路径：设置 → Apple 智能与 Siri → 扩展 → 千问 → 登录 → 三个入口并用"
  }

  theme 可选 blue（默认）/ green / purple / orange。
  仅用 Python 标准库，无第三方依赖。
"""

import argparse
import html
import json
import sys

# ---------------------------------------------------------------------------
# 配色主题：所有颜色显式内联，避免公众号深色模式反转导致看不清
# ---------------------------------------------------------------------------
THEMES = {
    "blue": {
        "accent": "#1E5BFF",       # 主色：标题栏/按钮/图标
        "accent2": "#1747CC",      # 主色加深（描边）
        "title": "#1E5BFF",        # 大标题
        "subtitle": "#8A94A6",     # 副标题
        "card_bg": "#F4F7FF",      # 卡片内容区背景（浅）
        "card_border": "#D9E3FF",  # 卡片边框
        "item_text": "#4A5568",    # 条目文字
        "bar_text": "#FFFFFF",     # 标题栏文字
        "btn_text": "#FFFFFF",     # 按钮文字
        "arrow": "#1E5BFF",        # 箭头
        "footer_bg": "#1E5BFF",    # 底部说明栏背景
        "footer_text": "#FFFFFF",  # 底部说明栏文字
    },
    "green": {
        "accent": "#12A594", "accent2": "#0E8577", "title": "#0E8577",
        "subtitle": "#8A94A6", "card_bg": "#EFFAF8", "card_border": "#C7EDE7",
        "item_text": "#4A5568", "bar_text": "#FFFFFF", "btn_text": "#FFFFFF",
        "arrow": "#12A594", "footer_bg": "#12A594", "footer_text": "#FFFFFF",
    },
    "purple": {
        "accent": "#7C4DFF", "accent2": "#6438E0", "title": "#6438E0",
        "subtitle": "#8A94A6", "card_bg": "#F6F1FF", "card_border": "#E0D3FF",
        "item_text": "#4A5568", "bar_text": "#FFFFFF", "btn_text": "#FFFFFF",
        "arrow": "#7C4DFF", "footer_bg": "#7C4DFF", "footer_text": "#FFFFFF",
    },
    "orange": {
        "accent": "#F07C1E", "accent2": "#C96412", "title": "#C96412",
        "subtitle": "#8A94A6", "card_bg": "#FFF6EE", "card_border": "#FFDFC2",
        "item_text": "#4A5568", "bar_text": "#FFFFFF", "btn_text": "#FFFFFF",
        "arrow": "#F07C1E", "footer_bg": "#F07C1E", "footer_text": "#FFFFFF",
    },
}


def esc(text):
    """HTML 转义：& < > 双引号，防止文案里的特殊字符破坏结构。"""
    return html.escape(str(text), quote=True)


def render_card(col, c):
    """渲染单张卡片：蓝色标题栏 + 内容条目 + 底部按钮，全部包在一个 section 里。

    关键：section 不设 height/min-height，高度完全由内容撑开 → 下方不留白。
    """
    icon = esc(col.get("icon", ""))
    heading = esc(col.get("heading", ""))
    # 标题栏：图标 + 标题，同一行
    bar_text = (icon + ("&nbsp;" if icon and heading else "") + heading)
    parts = []
    parts.append(
        '<section style="margin:0;padding:10px 12px;background-color:%s;'
        'border-radius:8px 8px 0 0;border:1px solid %s;border-bottom:none;'
        'font-family:-apple-system,BlinkMacSystemFont,Segoe UI,PingFang SC,sans-serif;'
        'font-size:15px;font-weight:bold;color:%s;line-height:1.4;">%s</section>'
        % (c["accent"], c["accent2"], c["bar_text"], bar_text)
    )
    # 内容区：每条一行，行距舒适；整块有浅色背景和左右下边框
    items = col.get("items", [])
    item_html = "".join(
        '<section style="margin:0;padding:5px 0;font-family:-apple-system,BlinkMacSystemFont,'
        'Segoe UI,PingFang SC,sans-serif;font-size:13px;line-height:1.75;color:%s;">%s</section>'
        % (c["item_text"], esc(it))
        for it in items
    )
    parts.append(
        '<section style="margin:0;padding:12px;background-color:%s;'
        'border-left:1px solid %s;border-right:1px solid %s;">%s</section>'
        % (c["card_bg"], c["card_border"], c["card_border"], item_html)
    )
    # 底部按钮：紧跟内容区下方，无需撑高
    btn = col.get("button", "")
    if btn:
        parts.append(
            '<section style="margin:0;padding:10px 12px;background-color:%s;'
            'border-radius:0 0 8px 8px;border:1px solid %s;border-top:none;text-align:center;'
            'font-family:-apple-system,BlinkMacSystemFont,Segoe UI,PingFang SC,sans-serif;'
            'font-size:13px;font-weight:bold;color:%s;line-height:1.4;">%s</section>'
            % (c["accent"], c["accent2"], c["btn_text"], esc(btn))
        )
    return "".join(parts)


def render_arrow(c):
    """渲染列间箭头单元格：真实字符 →，垂直居中于卡片顶部区域。"""
    return (
        '<td style="width:26px;padding:0;vertical-align:top;text-align:center;">'
        '<section style="margin:0;padding:34px 0 0;font-family:-apple-system,sans-serif;'
        'font-size:20px;font-weight:bold;color:%s;line-height:1;">→</section>'
        '</td>' % c["arrow"]
    )


def render_diagram(data):
    """把 JSON 数据渲染成完整的卡片示意图 HTML。"""
    theme = data.get("theme", "blue")
    c = THEMES.get(theme, THEMES["blue"])
    title = esc(data.get("title", ""))
    subtitle = esc(data.get("subtitle", ""))
    columns = data.get("columns", [])
    footer = esc(data.get("footer", ""))

    parts = []
    # 外层容器：宽度 100%，公众号正文自适应
    parts.append('<section style="margin:18px 0;font-family:-apple-system,BlinkMacSystemFont,Segoe UI,PingFang SC,sans-serif;">')
    # 大标题
    if title:
        parts.append(
            '<section style="margin:0 0 4px;padding:0 2px;font-size:20px;font-weight:bold;'
            'color:%s;line-height:1.4;">%s</section>' % (c["title"], title)
        )
    # 副标题
    if subtitle:
        parts.append(
            '<section style="margin:0 0 14px;padding:0 2px;font-size:12px;'
            'color:%s;line-height:1.6;">%s</section>' % (c["subtitle"], subtitle)
        )

    # 卡片行：table 布局（不用 flex/grid）。td 透明 + top 对齐，卡片视觉由内部 section 承载。
    parts.append('<table style="width:100%;border-collapse:separate;border-spacing:0;margin:0;">')
    parts.append('<tr>')
    for i, col in enumerate(columns):
        if i > 0:
            parts.append(render_arrow(c))
        # td 透明、顶对齐、无内边距 → 等高也不显形；卡片 section 自然高度
        parts.append(
            '<td style="width:%.4f%%;padding:0;vertical-align:top;background-color:transparent;">%s</td>'
            % (100.0 / len(columns), render_card(col, c))
        )
    parts.append('</tr>')
    parts.append('</table>')

    # 底部说明栏
    if footer:
        parts.append(
            '<section style="margin:14px 0 0;padding:11px 14px;background-color:%s;'
            'border-radius:8px;font-size:13px;line-height:1.6;color:%s;text-align:center;">%s</section>'
            % (c["footer_bg"], c["footer_text"], footer)
        )
    parts.append('</section>')
    return "".join(parts)


def main():
    ap = argparse.ArgumentParser(description="生成卡片贴合内容、下方不留白的公众号示意图 HTML")
    ap.add_argument("--json", help="数据 JSON 文件路径")
    ap.add_argument("--output", help="输出 HTML 文件路径（不指定则打印到 stdout）")
    args = ap.parse_args()

    if args.json:
        with open(args.json, "r", encoding="utf-8") as f:
            data = json.load(f)
    elif not sys.stdin.isatty():
        data = json.load(sys.stdin)
    else:
        ap.error("请用 --json 提供数据文件，或从 stdin 传入 JSON")

    result = render_diagram(data)
    if args.output:
        with open(args.output, "w", encoding="utf-8") as f:
            f.write(result)
        print("已输出卡片示意图：%s" % args.output)
    else:
        sys.stdout.write(result)


if __name__ == "__main__":
    main()
