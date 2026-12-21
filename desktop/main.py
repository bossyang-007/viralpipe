# -*- coding: utf-8 -*-
"""教程视频制作神器 · 桌面软件入口（双击 exe 运行的就是这个文件）。

职责：
- 起本地 HTTP 服务（server.serve），自动打开浏览器；
- 命令行参数 --port / --no-browser 便于调试与无人值守；
- 逐行注释、多日志、禁用 os 做文件操作。
"""
from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

# 日志：双击 exe 时控制台可能不可见，仍写 logger 便于重定向排查
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("viralpipe.desktop.main")


def main(argv: list[str] | None = None) -> int:
    """主入口：解析参数 → 起服务。"""
    # 参数解析
    p = argparse.ArgumentParser(prog="教程视频制作神器",
                                description="本地桌面软件：浏览器界面操作 viralpipe 流水线")
    p.add_argument("--port", type=int, default=8765, help="本地服务端口（默认 8765）")
    p.add_argument("--no-browser", action="store_true", help="不自动打开浏览器（调试用）")
    args = p.parse_args(argv)
    # 确保 desktop 目录在 sys.path（打包后 server.py 与 main.py 同级）
    here = Path(__file__).resolve().parent
    if str(here) not in sys.path:
        sys.path.insert(0, str(here))
    # 导入并启动服务
    try:
        from server import serve  # 同级模块
        log.info("启动教程视频制作神器，端口 %s", args.port)
        serve(host="127.0.0.1", port=args.port, open_browser=not args.no_browser)
        return 0
    except Exception as e:  # 启动失败给出明确日志
        log.exception("启动失败：%s", e)
        return 1


if __name__ == "__main__":
    sys.exit(main())
