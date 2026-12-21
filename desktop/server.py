# -*- coding: utf-8 -*-
"""桌面软件后端：标准库 http.server 提供本地 Web UI 的 API（零外部依赖）。

设计要点：
- 只用标准库 http.server / json / pathlib，不装 FastAPI/uvicorn，规避网络超时与打包体积；
- 封装 viralpipe 库三个 MVP 能力：出步骤图 / 老杨音色自检 / 老杨音色合成；
- 逐行注释、多日志、禁用 os 做文件操作（仅 os.environ 读环境变量）；
- 前端单页从 web/index.html 读取并内嵌，产物写到用户 downloads 下的 desktop_out/。
"""
from __future__ import annotations

import json
import logging
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

# 日志：控制台 + logger，便于双击 exe 时排查
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("viralpipe.desktop.server")

# 目录：本文件所在目录（打包后是 exe 解包目录或 exe 同级）
APP_DIR = Path(__file__).resolve().parent
WEB_DIR = APP_DIR / "web"
# 产物目录：用户目录下 desktop_out（不写 exe 同级，避免只读/权限问题）
OUT_DIR = Path.home() / "desktop_out"


def _ensure_viralpipe() -> None:
    """确保 viralpipe 库可导入：开发态把 src 加进 sys.path，打包态已在 bundle 里。"""
    # 开发态：src 目录存在时加入路径
    src = APP_DIR.parent / "src"
    if src.exists() and str(src) not in sys.path:
        sys.path.insert(0, str(src))
        log.info("开发态：已加入 src 路径 %s", src)
    # 打包态：库随 exe 打包，import 直接可用（这里只验证导入）
    try:
        import viralpipe  # noqa: F401
        log.info("viralpipe 可导入，版本 %s", getattr(viralpipe, "__version__", "?"))
    except ImportError as e:  # 缺库时给出明确提示
        log.error("viralpipe 导入失败：%s", e)
        raise


def _open_browser(url: str) -> None:
    """跨平台打开浏览器（Windows 用 start，Mac 用 open，Linux 用 xdg-open）。"""
    try:
        # Windows：start 通过 cmd 调用；其余平台用对应命令
        if sys.platform == "win32":
            subprocess.Popen(["cmd", "/c", "start", "", url], shell=False)
        elif sys.platform == "darwin":
            subprocess.Popen(["open", url])
        else:
            subprocess.Popen(["xdg-open", url])
        log.info("已请求浏览器打开：%s", url)
    except Exception as e:  # 打不开不阻塞服务，用户可手动复制地址
        log.warning("打开浏览器失败（可手动访问 %s）：%s", url, e)


class Handler(BaseHTTPRequestHandler):
    """HTTP 请求处理器：GET 返回页面，POST 分发 API。"""

    def log_message(self, fmt, *args):
        """重写：把访问日志接到统一 logger，便于无人值守排查。"""
        log.debug("HTTP %s - %s", self.address_string(), fmt % args)

    def _send(self, code: int, body: bytes, content_type: str) -> None:
        """统一响应：写状态码 + Content-Type + Content-Length + body。"""
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, obj: dict, code: int = 200) -> None:
        """JSON 响应：序列化为 UTF-8 字节。"""
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send(code, data, "application/json; charset=utf-8")

    def do_GET(self) -> None:
        """GET：/ 返回单页 UI，/api/health 返回健康状态。"""
        path = urlparse(self.path).path
        # 健康检查：供启动脚本判断服务是否就绪
        if path == "/api/health":
            self._send_json({"ok": True, "app": "教程视频制作神器"})
            return
        # 首页：读 web/index.html
        if path in ("/", "/index.html"):
            page = WEB_DIR / "index.html"
            if not page.exists():
                self._send(404, "页面缺失".encode("utf-8"), "text/plain; charset=utf-8")
                return
            self._send(200, page.read_bytes(), "text/html; charset=utf-8")
            return
        # 其它路径：404
        self._send(404, b"Not Found", "text/plain; charset=utf-8")

    def do_POST(self) -> None:
        """POST：解析 JSON body，分发到三个 MVP API。"""
        path = urlparse(self.path).path
        # 读请求体（按 Content-Length）
        length = int(self.headers.get("Content-Length", 0))
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
        except Exception as e:  # JSON 解析失败
            self._send_json({"ok": False, "error": f"JSON 解析失败: {e}"}, 400)
            return
        # 路由分发
        try:
            if path == "/api/draw":
                result = self._api_draw(body)
            elif path == "/api/voice-check":
                result = self._api_voice_check()
            elif path == "/api/voice-synth":
                result = self._api_voice_synth(body)
            else:
                self._send_json({"ok": False, "error": "未知接口"}, 404)
                return
            self._send_json(result)
        except Exception as e:  # 业务异常统一返回，不崩服务
            log.exception("API %s 异常", path)
            self._send_json({"ok": False, "error": str(e)}, 500)

    def _api_draw(self, body: dict) -> dict:
        """出步骤图：steps 列表 + size 预设 → PNG。"""
        from viralpipe.draw import draw_steps  # 延迟导入：用到才加载 PIL
        # 解析步骤：前端传 [{"title":..., "desc":...}, ...]
        steps = []
        for item in body.get("steps", []):
            title = str(item.get("title", "")).strip()
            desc = str(item.get("desc", "")).strip()
            if title:
                steps.append((title, desc))
        if not steps:
            return {"ok": False, "error": "至少填一个步骤标题"}
        # 尺寸：默认 16:9
        size = body.get("size", "16:9")
        # 输出路径：用户目录 desktop_out，按时间戳命名
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        from datetime import datetime
        stamp = datetime.now().strftime("%Y%m%d-%H%M")
        out = OUT_DIR / f"步骤图-{stamp}.png"
        # 调库出图
        draw_steps(steps, out, size=size)
        log.info("出图成功：%s", out)
        # 返回相对路径供前端预览（用 /files/ 路由，这里简化为绝对路径文本）
        return {"ok": True, "file": str(out), "size": size, "steps": len(steps)}

    def _api_voice_check(self) -> dict:
        """老杨音色自检：调 voice_clone.check_env 返回五项。"""
        from viralpipe.voice_clone import check_env  # 延迟导入：用到才加载 onnxruntime
        result = check_env()
        return {"ok": True, "checks": result}

    def _api_voice_synth(self, body: dict) -> dict:
        """语音合成：按引擎选晓晓（联网零配置）或老杨（本地需自检）。

        :param body.engine: "xiaoxiao"（默认）/ "laoyang"
        """
        # 文本校验（两引擎共用）
        text = str(body.get("text", "")).strip()
        if not text:
            return {"ok": False, "error": "文本不能为空"}
        # 引擎：默认晓晓，老杨需模型外置且自检通过
        engine = str(body.get("engine", "xiaoxiao")).strip()
        if engine not in ("xiaoxiao", "laoyang"):
            return {"ok": False, "error": f"未知语音引擎：{engine}"}
        # 输出路径（时间戳命名，避开只读 exe 目录）
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        from datetime import datetime
        stamp = datetime.now().strftime("%Y%m%d-%H%M")
        if engine == "laoyang":
            # 老杨：本地克隆，模型外置不打包；输出 wav
            from viralpipe.voice_clone import synth  # 延迟导入
            frames = int(body.get("max_frames", 1000))
            out = OUT_DIR / f"老杨音色-{stamp}.wav"
            synth(text, out, max_frames=frames)
            log.info("老杨音色合成成功：%s", out)
        else:
            # 晓晓：edge-tts 联网神经语音，默认零配置；输出 mp3
            from viralpipe.voice import synth_text  # 延迟导入
            out = OUT_DIR / f"晓晓音色-{stamp}.mp3"
            synth_text(text, out)
            log.info("晓晓音色合成成功：%s", out)
        return {"ok": True, "engine": engine, "file": str(out), "text_len": len(text)}


def serve(host: str = "127.0.0.1", port: int = 8765, open_browser: bool = True) -> None:
    """启动本地服务并打开浏览器。

    :param host: 监听地址（默认仅本机，安全）
    :param port: 端口（默认 8765）
    :param open_browser: 是否自动打开浏览器
    """
    # 确保库可导入
    _ensure_viralpipe()
    # 起服务（ThreadingHTTPServer 支持并发请求）
    server = ThreadingHTTPServer((host, port), Handler)
    url = f"http://{host}:{port}/"
    log.info("服务已启动：%s", url)
    log.info("产物目录：%s", OUT_DIR)
    # 自动打开浏览器
    if open_browser:
        _open_browser(url)
    # 阻塞运行，Ctrl+C 退出
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("收到退出信号，关闭服务")
    finally:
        server.server_close()


if __name__ == "__main__":
    serve()
