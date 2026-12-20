#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
embed_images.py —— 把本地图片转成 base64 内嵌进 HTML，并注入"复制正文（含图）"按钮，
生成"图随文走"的自包含单文件 HTML。

用途：公众号/小红书等爆文成稿配图。生成的 HTML：
  1) 图片以 data URI 内嵌，用浏览器打开即图文并茂，不依赖外部图床；
  2) 页面带一个悬浮"复制正文（含图）"按钮，用浏览器的选区复制
     （document.createRange + execCommand('copy')）把【渲染后的图文】放进剪贴板，
     到微信公众号编辑器粘贴时，图片会随正文一起被收进去（图随文走）。

为什么这样能带上图：公众号编辑器收下的是剪贴板里的"渲染结果"，不是被改写过的
HTML 源码字符串。所以必须走真实选区复制；不要让用户去"查看网页源代码→全选复制"，
那样剪贴板里只有 data URI 字符串，图片带不过去。

依赖：仅 Python 标准库（无第三方依赖）。

用法：
    # 标准用法：内嵌图片 + 注入复制按钮 + 原地覆盖（推荐）
    python embed_images.py --html article.html --inplace

    # 用占位标记插图 + 指定输出
    python embed_images.py --html article.html --output out.html \
        --place "IMG1=images/cover.png" --place "IMG2=images/s1.png"

    # 不注入复制按钮（仅内嵌图片）
    python embed_images.py --html article.html --inplace --no-copy-button

参数说明：
    - --place "标记名=图片路径"：把 HTML 中的 {{标记名}} 替换为内嵌图片，可重复。
    - 未用 --place 时：自动扫描所有 <img src="本地路径"> 转成 base64。
    - --copy-button：注入复制按钮（默认开启）；--no-copy-button 关闭。
    - base64 会让 HTML 体积增大约 1/3，属正常现象。

交付给用户的操作指引（自动生成在页面按钮上）：
    浏览器打开 HTML → 点右上"复制正文（含图）"→ 到公众号编辑器正文区 Ctrl+V 粘贴。
    标题单独填入标题框；封面图在后台单独上传。
"""

import argparse
import base64
import mimetypes
import os
import re
import sys

MIME_MAP = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".svg": "image/svg+xml",
}

IMG_STYLE = (
    "display:block;max-width:100%;height:auto;margin:16px auto;"
    "border-radius:4px;"
)

COPY_BAR_HTML = """
<div id="wx-copy-bar" style="position:fixed;top:16px;right:16px;z-index:99999;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;">
  <button id="wx-copy-btn" type="button" style="cursor:pointer;border:none;border-radius:22px;padding:10px 18px;font-size:14px;font-weight:600;color:#fff;background:#1e5bff;box-shadow:0 4px 14px rgba(30,91,255,.35);">📋 复制正文（含图）</button>
</div>
<script>
(function () {
  var btn = document.getElementById('wx-copy-btn');
  if (!btn) return;
  function reset() { btn.textContent = '📋 复制正文（含图）'; }
  btn.addEventListener('click', function () {
    var node = document.getElementById('wx-body') || document.querySelector('section') || document.body;
    var ok = false;
    // 主路径：真实选区复制 —— 浏览器把渲染后的图文（含图）放进剪贴板
    try {
      var range = document.createRange();
      range.selectNodeContents(node);
      var sel = window.getSelection();
      if (sel) { sel.removeAllRanges(); sel.addRange(range); }
      ok = document.execCommand('copy');
      if (sel) sel.removeAllRanges();
    } catch (e) { ok = false; }
    // 回退路径：部分浏览器用 ClipboardItem 写 text/html
    if (!ok && navigator.clipboard && window.ClipboardItem) {
      try {
        var item = new ClipboardItem({'text/html': new Blob([node.innerHTML], {type: 'text/html'})});
        navigator.clipboard.write([item]);
        ok = true;
      } catch (e) { ok = false; }
    }
    btn.textContent = ok ? '✓ 已复制，去公众号正文粘贴' : '✗ 复制失败，请手动全选正文';
    setTimeout(reset, 3000);
  });
})();
</script>
"""


def to_data_uri(path):
    """把本地图片文件读成 data URI 字符串；失败返回 None。"""
    if not os.path.isfile(path):
        print("[WARN] 图片不存在，跳过：%s" % path, file=sys.stderr)
        return None
    ext = os.path.splitext(path)[1].lower()
    mime = MIME_MAP.get(ext) or mimetypes.guess_type(path)[0] or "image/png"
    with open(path, "rb") as f:
        raw = f.read()
    b64 = base64.b64encode(raw).decode("ascii")
    return "data:%s;base64,%s" % (mime, b64)


def build_img_tag(data_uri, alt=""):
    """构造居中的内嵌图片标签。"""
    return '<img src="%s" alt="%s" style="%s"/>' % (data_uri, alt, IMG_STYLE)


def inline_existing_imgs(html, base_dir):
    """扫描已有 <img src="本地路径">，替换为 base64。返回 (新html, 替换数)。"""
    count = [0]

    def repl(match):
        tag = match.group(0)
        m = re.search(r'(src\s*=\s*)(["\'])(.*?)\2', tag, re.IGNORECASE)
        if not m:
            return tag
        src = m.group(3).strip()
        if src.startswith(("data:", "http://", "https://", "//")):
            return tag
        local = src if os.path.isabs(src) else os.path.join(base_dir, src)
        data_uri = to_data_uri(local)
        if not data_uri:
            return tag
        count[0] += 1
        new_tag = tag[:m.start(3)] + data_uri + tag[m.end(3):]
        if not re.search(r"\bstyle\s*=", new_tag, re.IGNORECASE):
            new_tag = new_tag[:-1].rstrip() + ' style="%s"/>' % IMG_STYLE
        return new_tag

    new_html = re.sub(r"<img\b[^>]*?/?>", repl, html, flags=re.IGNORECASE)
    return new_html, count[0]


def place_images(html, base_dir, places):
    """把 {{标记名}} 占位符替换为内嵌图片。返回 (新html, 替换数)。"""
    count = [0]
    for item in places:
        if "=" not in item:
            print("[WARN] --place 格式应为 标记名=图片路径，收到：%s" % item, file=sys.stderr)
            continue
        token, img_path = item.split("=", 1)
        token, img_path = token.strip(), img_path.strip()
        local = img_path if os.path.isabs(img_path) else os.path.join(base_dir, img_path)
        data_uri = to_data_uri(local)
        if not data_uri:
            continue
        placeholder = "{{%s}}" % token
        if placeholder not in html:
            print("[WARN] HTML 中未找到占位符：%s" % placeholder, file=sys.stderr)
            continue
        html = html.replace(placeholder, build_img_tag(data_uri, alt=token))
        count[0] += 1
    return html, count[0]


def ensure_body_id(html):
    """给正文 <section> 加 id=wx-body，让复制按钮只选正文、不带入按钮本身。"""
    if re.search(r'id\s*=\s*["\']wx-body["\']', html, re.IGNORECASE):
        return html
    m = re.search(r"<section\b", html, re.IGNORECASE)
    if not m:
        return html  # 无 section 时 JS 回退用 body / querySelector('section')
    opening_end = html.find(">", m.start())
    if opening_end == -1:
        return html
    tag = html[m.start():opening_end + 1]
    if re.search(r"\bid\s*=", tag, re.IGNORECASE):
        return html  # 已有其它 id，交给 JS 的 querySelector 兜底
    return html[:opening_end] + ' id="wx-body"' + html[opening_end:]


def inject_copy_button(html):
    """在 </body> 前注入悬浮复制按钮；无 body 则追加到末尾。"""
    html = ensure_body_id(html)
    if re.search(r"</body\s*>", html, re.IGNORECASE):
        return re.sub(r"</body\s*>", COPY_BAR_HTML + "\n</body>", html, count=1, flags=re.IGNORECASE)
    return html + "\n" + COPY_BAR_HTML


def main():
    parser = argparse.ArgumentParser(description="把 HTML 中的本地图片转为 base64 内嵌，并注入复制正文按钮")
    parser.add_argument("--html", required=True, help="输入 HTML 文件路径")
    parser.add_argument("--output", help="输出 HTML 路径；不填则打印到 stdout")
    parser.add_argument("--inplace", action="store_true", help="原地覆盖输入 HTML")
    parser.add_argument("--base-dir", help="本地图片相对路径的基准目录，默认 HTML 所在目录")
    parser.add_argument("--place", action="append", default=[],
                        help='占位符映射，格式 标记名=图片路径，可重复多次；对应 HTML 中的 {{标记名}}')
    parser.add_argument("--no-copy-button", action="store_true",
                        help="不注入复制正文按钮（默认注入，用于图随文走）")
    args = parser.parse_args()

    if not os.path.isfile(args.html):
        print("[ERROR] HTML 文件不存在：%s" % args.html, file=sys.stderr)
        sys.exit(1)

    with open(args.html, "r", encoding="utf-8") as f:
        html = f.read()

    base_dir = args.base_dir or os.path.dirname(os.path.abspath(args.html))

    total = 0
    if args.place:
        html, n = place_images(html, base_dir, args.place)
        total += n
    html, n = inline_existing_imgs(html, base_dir)
    total += n

    if not args.no_copy_button:
        html = inject_copy_button(html)

    if args.inplace:
        out_path = args.html
        with open(out_path, "w", encoding="utf-8") as f:
            f.write(html)
        print("[OK] 已内联 %d 张图片%s，原地写回：%s" %
              (total, "并注入复制按钮" if not args.no_copy_button else "", out_path))
    elif args.output:
        out_path = args.output
        with open(out_path, "w", encoding="utf-8") as f:
            f.write(html)
        print("[OK] 已内联 %d 张图片%s，输出到：%s" %
              (total, "并注入复制按钮" if not args.no_copy_button else "", out_path))
    else:
        sys.stdout.write(html)


if __name__ == "__main__":
    main()
