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
# 用户上传的照片头像目录（放产物目录下，预览走同一安全文件路由）
AVATAR_DIR = OUT_DIR / "avatars"


def datetime_now_stamp() -> str:
    """当前时间戳字符串（文件名用，精确到秒避免并发覆盖）。"""
    from datetime import datetime
    return datetime.now().strftime("%Y%m%d-%H%M%S")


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
        # 音色库列表：供前端下拉框渲染
        if path == "/api/voices":
            self._send_json(self._api_voices())
            return
        # 已上传照片头像列表：供视频生成时下拉选择
        if path == "/api/avatars":
            self._send_json(self._api_avatars())
            return
        # 本地文件播放：/file?path=...（仅允许 desktop_out 目录，防越权读文件）
        if path == "/file":
            self._serve_file()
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
            elif path == "/api/voices/create":
                result = self._api_voices_create(body)
            elif path == "/api/voices/update":
                result = self._api_voices_update(body)
            elif path == "/api/voices/delete":
                result = self._api_voices_delete(body)
            elif path == "/api/voices/enroll":
                result = self._api_voices_enroll(body)
            elif path == "/api/avatars/upload":
                result = self._api_avatar_upload(body)
            elif path == "/api/video":
                result = self._api_video(body)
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
        """语音合成：按音色 ID 从音色库取档案，参数随音色走。

        :param body.voice_id: 音色 ID（缺省 xiaoxiao），兼容旧 body.engine 字段
        """
        # 文本校验（所有音色共用）
        text = str(body.get("text", "")).strip()
        if not text:
            return {"ok": False, "error": "文本不能为空"}
        # 音色 ID：新字段优先，兼容旧前端传的 engine
        vid = str(body.get("voice_id") or body.get("engine") or "xiaoxiao").strip()
        try:
            from viralpipe.voice_profile import get_profile, synthesize
            profile = get_profile(vid)
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        # 输出路径：音色名 + 时间戳，避开只读 exe 目录
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        from datetime import datetime
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        ext = ".mp3" if profile["kind"] == "builtin_xiaoxiao" else ".wav"
        out = OUT_DIR / f"{profile['name']}-{stamp}{ext}"
        synthesize(vid, text, out)
        log.info("音色合成成功：%s（%s）", profile["name"], out)
        return {"ok": True, "voice_id": vid, "voice_name": profile["name"],
                "file": str(out), "text_len": len(text)}

    def _api_voices(self) -> dict:
        """音色库列表：返回全部音色档案（含内置 + 自定义）。"""
        from viralpipe.voice_profile import load_profiles
        profiles = load_profiles()
        # 前端只需要展示字段，参考音频绝对路径不外泄（避免暴露用户目录）
        safe = [{k: p.get(k) for k in ("id", "name", "kind", "params", "builtin", "created")}
                for p in profiles]
        return {"ok": True, "voices": safe}

    def _api_voices_create(self, body: dict) -> dict:
        """录入声音建克隆音色：接收已上传到服务器的音频路径 + 命名。"""
        from viralpipe.voice_profile import create_clone_profile
        name = str(body.get("name", "")).strip()
        audio = str(body.get("audio_path", "")).strip()
        if not audio:
            return {"ok": False, "error": "缺少参考音频路径"}
        try:
            # consent 默认 False，必须前端显式勾选；这里读 body.consent
            p = create_clone_profile(name, audio, consent=bool(body.get("consent", False)),
                                     params=body.get("params") or None)
        except (ValueError, RuntimeError) as e:
            log.warning("建音色失败：%s", e)
            return {"ok": False, "error": str(e)}
        return {"ok": True, "voice": {"id": p["id"], "name": p["name"],
                                      "kind": p["kind"], "params": p["params"]}}

    def _api_voices_update(self, body: dict) -> dict:
        """改音色名 / 调参数。"""
        from viralpipe.voice_profile import update_profile
        vid = str(body.get("id", "")).strip()
        try:
            p = update_profile(vid, name=body.get("name"), params=body.get("params"))
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        return {"ok": True, "voice": {"id": p["id"], "name": p["name"],
                                      "kind": p["kind"], "params": p["params"]}}

    def _api_voices_delete(self, body: dict) -> dict:
        """删除自定义音色（内置不可删）。"""
        from viralpipe.voice_profile import delete_profile
        vid = str(body.get("id", "")).strip()
        try:
            delete_profile(vid)
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        return {"ok": True, "id": vid}

    def _api_voices_enroll(self, body: dict) -> dict:
        """录音建档一步到位：接收 base64 音频数据 + 命名 + 同意声明。

        前端 MediaRecorder 录完转 base64 传来，后端落盘为临时 wav 后建档。
        这样用户不用手动选文件，浏览器点录音→停→命名→一键生成音色。
        """
        import base64
        import tempfile
        name = str(body.get("name", "")).strip()
        b64 = str(body.get("audio_base64", "")).strip()
        if not b64:
            return {"ok": False, "error": "没有录音数据"}
        # 兼容 data:audio/webm;base64,xxx 前缀：只取逗号后部分
        if "," in b64 and b64.startswith("data:"):
            b64 = b64.split(",", 1)[1]
        try:
            raw = base64.b64decode(b64)
        except Exception as e:
            return {"ok": False, "error": f"音频数据解码失败：{e}"}
        if len(raw) < 2000:
            return {"ok": False, "error": f"录音太短（{len(raw)} B），请录 10 秒以上"}
        # 临时文件落盘（ASCII 路径），交给建档流程转 wav
        tmp = Path(tempfile.gettempdir()) / f"vp_enroll_{datetime_now_stamp()}.webm"
        tmp.write_bytes(raw)
        log.info("录音已落盘：%s（%d B）", tmp.name, len(raw))
        # 调建档逻辑；失败时清理临时文件
        try:
            from viralpipe.voice_profile import create_clone_profile
            p = create_clone_profile(name, tmp, consent=bool(body.get("consent", False)),
                                     params=body.get("params") or None)
        except (ValueError, RuntimeError) as e:
            tmp.unlink(missing_ok=True)
            return {"ok": False, "error": str(e)}
        return {"ok": True, "voice": {"id": p["id"], "name": p["name"],
                                      "kind": p["kind"], "params": p["params"]}}

    def _serve_file(self) -> None:
        """播放产物文件：仅允许 desktop_out 目录，防路径穿越越权读文件。"""
        from urllib.parse import parse_qs
        params = parse_qs(urlparse(self.path).query)
        raw = params.get("path", [""])[0]
        if not raw:
            self._send(400, b"missing path", "text/plain; charset=utf-8")
            return
        target = Path(raw).resolve()
        # 安全校验：必须在 OUT_DIR 下
        if not str(target).startswith(str(OUT_DIR.resolve())) or not target.exists():
            self._send(403, b"forbidden", "text/plain; charset=utf-8")
            return
        # 按后缀给 Content-Type
        ext = target.suffix.lower()
        ctype = {".mp3": "audio/mpeg", ".wav": "audio/wav",
                 ".mp4": "video/mp4", ".png": "image/png"}.get(ext, "application/octet-stream")
        self._send(200, target.read_bytes(), ctype)

    def _api_avatars(self) -> dict:
        """列出已上传的照片头像（按修改时间倒序，供前端下拉框渲染）。"""
        AVATAR_DIR.mkdir(parents=True, exist_ok=True)
        files = sorted(AVATAR_DIR.glob("*.png"), key=lambda p: p.stat().st_mtime, reverse=True)
        return {"ok": True, "avatars": [{"id": p.stem, "name": p.stem, "file": str(p)} for p in files]}

    def _api_avatar_upload(self, body: dict) -> dict:
        """上传照片：接收 data URL base64，校验图片与合规声明后落盘 PNG。"""
        import base64
        from viralpipe.avatar import load_photo
        raw = str(body.get("image_base64", "")).strip()
        if not raw or "base64," not in raw:
            return {"ok": False, "error": "请先选择照片"}
        if not body.get("consent"):
            return {"ok": False, "error": "请勾选合规声明（仅使用本人照片或已获授权的照片）"}
        name = str(body.get("name", "")).strip() or "照片头像"
        try:
            data = base64.b64decode(raw.split("base64,", 1)[1], validate=True)
            if len(data) > 8 * 1024 * 1024:
                return {"ok": False, "error": "照片不能超过 8MB"}
            AVATAR_DIR.mkdir(parents=True, exist_ok=True)
            import io
            photo = load_photo(io.BytesIO(data), face_focus_y=float(body.get("face_focus_y", 0.32)))
            safe = "".join(c for c in name if c.isalnum() or c in "-_")[:24] or "avatar"
            out = AVATAR_DIR / f"{safe}-{datetime_now_stamp()}.png"
            photo.save(out)
        except Exception as e:
            return {"ok": False, "error": f"照片解析失败：{e}"}
        log.info("照片头像已保存：%s", out)
        return {"ok": True, "avatar": {"id": out.stem, "name": out.stem, "file": str(out)}}

    def _api_video(self, body: dict) -> dict:
        """生成视频：标题 + 旁白段落 + 音色 ID → 带配音字幕 mp4。"""
        from viralpipe.quick_video import build_video
        from viralpipe.voice_profile import get_profile
        title = str(body.get("title", "")).strip()
        narrations = [str(x).strip() for x in body.get("narrations", []) if str(x).strip()]
        vid = str(body.get("voice_id") or "xiaoxiao").strip()
        if not title or not narrations:
            return {"ok": False, "error": "标题和旁白不能为空"}
        try:
            profile = get_profile(vid)
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        log.info("生成视频：%s（%d 段，音色 %s）", title, len(narrations), profile["name"])
        try:
            OUT_DIR.mkdir(parents=True, exist_ok=True)
            # 可选照片角落出镜：avatar_id 或 avatar_path 二选一
            avatar = body.get("avatar_path") or None
            if body.get("avatar_id"):
                avatar = AVATAR_DIR / f"{body['avatar_id']}.png"
            mp4 = build_video(title, narrations, vid, OUT_DIR,
                              avatar=str(avatar) if avatar else None,
                              avatar_options=body.get("avatar_options") or None,
                              avatar_mode=body.get("avatar_mode") or "energy")
        except Exception as e:  # 视频链路长，任何异常都明确回传，不崩服务
            log.exception("视频生成失败")
            return {"ok": False, "error": f"视频生成失败：{e}"}
        # 出片后实测音轨（2026-12-31 缺陷回流）：无声成片绝不交付给桌面端
        from viralpipe.audio_check import assert_audio_ok
        qc = assert_audio_ok(mp4)
        return {"ok": True, "file": str(mp4), "voice_id": vid,
                "voice_name": profile["name"], "segments": len(narrations),
                "audio_qc": {"codec": qc["stream"]["codec"], "mean_db": qc["level"]["mean_db"],
                             "max_db": qc["level"]["max_db"], "silence_ratio": qc["silence"]["ratio"]}}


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
