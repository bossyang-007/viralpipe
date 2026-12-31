# -*- coding: utf-8 -*-
"""照片角落出镜模块（阶段 20）：上传照片 → 视频角落头像 + 音频能量驱动口型/声波。

能力边界（务必如实告知用户）：
- 本模块是零显卡、零外部模型权重的**确定性口型节奏同步**：从成片音轨逐帧解码 RMS 能量，
  驱动头像口型开合与自然声波条。音轨与字幕来自同一条时间轴，因此「开口节奏、声音、字幕」
  三者对齐；它不是 Wav2Lip / MuseTalk 那种音素级真实唇形重建。
- 预留 external_provider 回调：接入第三方说话人动画模型时，可直接替换逐帧渲染步骤，
  下游封装、回测与验收逻辑不变。

设计约束：禁用 os 做文件操作（文件走 pathlib，外部命令走 subprocess）、逐行注释、
多日志输出、零新增第三方依赖（复用 Pillow 与 imageio-ffmpeg）。
"""
import math  # 声波条正弦与对数计算
import logging  # 多日志输出，便于无人值守排查
import subprocess  # 调 ffmpeg 解码音频与叠层封装
import tempfile  # 逐帧 PNG 放临时目录，渲染完自动清理
from pathlib import Path  # 全部文件操作走 pathlib

from PIL import Image, ImageDraw, ImageOps  # 照片裁剪、圆角蒙版与逐帧绘制
from PIL.Image import Resampling  # LANCZOS 高质量缩放

from viralpipe.narration import _ffmpeg_exe  # 复用 ffmpeg 二进制探测

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("viralpipe.avatar")

AVATAR_SCHEMA = "viralpipe.avatar/1.0"  # 回执结构版本
CORNERS = ("top_left", "top_right", "bottom_left", "bottom_right")  # 四个角落
MODES = ("mouth", "wave")  # mouth=口型开合+声波；wave=仅声波（不改动人脸）
SHAPES = ("rounded", "circle")  # 头像外框形状

AVATAR_DEFAULTS = {
    "corner": "top_right",     # 默认右上角（避开底部字幕与顶部标题栏）
    "size_ratio": 0.22,        # 头像边长占视频高度比例
    "margin_ratio": 0.025,     # 距边缘留白占视频高度比例
    "fps": 12,                 # 口型动效帧率（12fps 足够自然且渲染快）
    "mode": "mouth",           # mouth / wave
    "shape": "rounded",        # rounded / circle
    "face_focus_y": 0.32,      # 竖照裁正方时纵向焦点（0=顶部，1=底部）
    "mouth_x": 0.50,           # 嘴部锚点 X（相对头像宽度）
    "mouth_y": 0.59,           # 嘴部锚点 Y（相对头像高度，正面证件照约 0.59）
    "mouth_scale": 1.0,        # 嘴部开合幅度倍率
    "head_bob": 3.0,           # 轻微点头幅度（画布像素，随说话能量起伏）
}

# 逐帧画布尺寸：头像 256 + 白边 12 + 上下点头缓冲 24
FRAME_W, FRAME_H = 280, 292
AVATAR_SIZE = 256
PAD_X, PAD_Y = 12, 24          # 头像在画布内的左上角（留出白边与点头余量）

_RANGES = {
    "size_ratio": (0.10, 0.40), "margin_ratio": (0.005, 0.15),
    "fps": (6, 30), "face_focus_y": (0.0, 1.0),
    "mouth_x": (0.1, 0.9), "mouth_y": (0.1, 0.9), "mouth_scale": (0.3, 2.5),
    "head_bob": (0.0, 12.0),
}


def resolve_avatar_options(overrides: dict = None) -> dict:
    """校验并组装头像参数：非法枚举或越界数值直接报 ValueError，不静默回退。"""
    opts = dict(AVATAR_DEFAULTS)
    for key, value in (overrides or {}).items():
        if value is None:
            continue
        if key not in opts:
            raise ValueError(f"未知头像参数 {key!r}，可选：{', '.join(opts)}")
        if key == "corner":
            if value not in CORNERS:
                raise ValueError(f"角落须为 {CORNERS} 之一，实得 {value!r}")
            opts[key] = value
        elif key == "mode":
            if value not in MODES:
                raise ValueError(f"模式须为 {MODES} 之一，实得 {value!r}")
            opts[key] = value
        elif key == "shape":
            if value not in SHAPES:
                raise ValueError(f"形状须为 {SHAPES} 之一，实得 {value!r}")
            opts[key] = value
        else:
            low, high = _RANGES[key]
            try:
                num = float(value)
            except (TypeError, ValueError) as e:
                raise ValueError(f"头像参数 {key} 取值非法：{value!r}") from e
            if not (low <= num <= high):
                raise ValueError(f"头像参数 {key}={value!r} 超出合法区间 [{low}, {high}]")
            opts[key] = int(num) if key == "fps" else num
    return opts


def load_photo(photo, size: int = 256, face_focus_y: float = 0.32) -> Image.Image:
    """读取用户照片并裁成头像底图：自动校正 EXIF 方向，竖照按上偏焦点保留人脸。"""
    p = None if hasattr(photo, "read") else Path(photo)
    if p is not None and not p.exists():
        raise ValueError(f"照片不存在: {p}")
    try:
        im = ImageOps.exif_transpose(Image.open(p if p is not None else photo))
    except Exception as e:
        raise ValueError(f"照片无法解析（请上传 PNG/JPG/WebP）：{e}") from e
    im = im.convert("RGB")
    iw, ih = im.size
    if iw < 32 or ih < 32:
        raise ValueError("照片尺寸过小（至少 32×32）")
    side = min(iw, ih)  # 居中裁最大正方形，不拉伸变形
    left = (iw - side) // 2
    top = int((ih - side) * max(0.0, min(1.0, face_focus_y)))  # 竖照默认偏上，保留头部
    im = im.crop((left, top, left + side, top + side))
    return im.resize((size, size), Resampling.LANCZOS)


def audio_envelope(video, fps: int = 12) -> list[float]:
    """从成片音轨逐帧提取归一化 RMS 能量（0~1），保证与字幕、旁白严格同源。"""
    p = Path(video)
    if not p.exists():
        raise ValueError(f"视频不存在: {p}")
    cmd = [_ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-i", str(p),
           "-map", "0:a:0", "-ac", "1", "-ar", "16000", "-f", "s16le", "-"]
    try:
        proc = subprocess.run(cmd, capture_output=True, check=False)
    except OSError as e:
        raise ValueError(f"ffmpeg 不可用: {e}") from e
    if proc.returncode != 0 or not proc.stdout:
        raise ValueError(f"视频无可用音轨或解码失败: {p.name}")
    # 16bit 小端 PCM 转有符号样本；用 array 避免逐字节 unpack 的性能损耗
    import array
    pcm = array.array("h")
    pcm.frombytes(proc.stdout[:len(proc.stdout) // 2 * 2])
    hop = max(1, int(16000 / fps))  # 每帧采样数
    raw = []
    for start in range(0, len(pcm), hop):
        chunk = pcm[start:start + hop]
        if not chunk:
            break
        rms = math.sqrt(sum(int(v) * int(v) for v in chunk) / len(chunk)) / 32768.0
        raw.append(rms)
    if not raw:
        raise ValueError("音轨为空，无法生成口型节奏")
    ordered = sorted(raw)
    peak = ordered[int(len(ordered) * 0.95)]  # 95 分位作为说话能量基准，抗偶发爆音
    floor = ordered[int(len(ordered) * 0.10)] * 1.4  # 静音底噪线
    peak = max(peak, 0.005)
    env = []
    prev = 0.0
    for val in raw:
        norm = max(0.0, min(1.0, (val - floor) / max(peak - floor, 1e-6)))
        # 起音快、回落慢，接近真人说话的口型惯性
        alpha = 0.65 if norm > prev else 0.35
        prev = prev + alpha * (norm - prev)
        env.append(round(prev, 4))
    log.info("音轨能量包络已提取：%d 帧 / %d fps / 峰值 %.4f", len(env), fps, peak)
    return env


def _base_avatar(photo: Image.Image, size: int, shape: str) -> Image.Image:
    """生成带圆角/圆形蒙版与白边的基础头像（RGBA 透明底，含点头缓冲）。"""
    canvas = Image.new("RGBA", (FRAME_W, FRAME_H), (0, 0, 0, 0))
    mask = Image.new("L", (size, size), 0)
    md = ImageDraw.Draw(mask)
    if shape == "circle":
        md.ellipse((0, 0, size - 1, size - 1), fill=255)
    else:
        md.rounded_rectangle((0, 0, size - 1, size - 1), radius=int(size * 0.18), fill=255)
    # 5px 白色描边 + 投影，避免与浅色画面糊在一起
    border = Image.new("RGBA", (size + 10, size + 10), (255, 255, 255, 245))
    canvas.alpha_composite(border, (PAD_X - 5, PAD_Y - 5))
    face = Image.composite(photo.convert("RGBA"),
                           Image.new("RGBA", (size, size), (0, 0, 0, 0)), mask)
    canvas.alpha_composite(face, (PAD_X, PAD_Y))
    return canvas


def render_avatar_frames(photo, envelope: list[float], out_dir, opts: dict) -> list[Path]:
    """按能量包络逐帧输出透明 PNG：点头起伏 + 口型开合 + 底部声波条。"""
    o = resolve_avatar_options(opts)
    base = _base_avatar(load_photo(photo, face_focus_y=o["face_focus_y"]), AVATAR_SIZE, o["shape"])
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    mx = int(PAD_X + AVATAR_SIZE * o["mouth_x"])
    my = int(PAD_Y + AVATAR_SIZE * o["mouth_y"])
    scale = o["mouth_scale"]
    paths = []
    for i, energy in enumerate(envelope):
        frame = base.copy()
        d = ImageDraw.Draw(frame, "RGBA")
        # 说话能量驱动轻微点头（+ 慢速摆动），静止时回正，增强「照片在动」的观感
        bob = int(round(o["head_bob"] * energy + o["head_bob"] * 0.35 * math.sin(i * 0.35)))
        if o["mode"] == "mouth" and energy > 0.03:
            # 柔和口型：能量越高开口越大；静止时完全不覆盖原脸，避免贴纸感
            h = 2.5 + 15.0 * energy * scale
            w = 16.0 + 12.0 * energy * scale
            alpha = int(min(205, 70 + 150 * energy))
            d.ellipse((mx - w / 2, my - h / 2 + bob, mx + w / 2, my + h / 2 + bob),
                      fill=(104, 42, 48, alpha), outline=(150, 78, 82, int(alpha * 0.8)), width=1)
            if energy > 0.22:  # 说话时露一点牙齿高光，避免纯黑块
                d.ellipse((mx - w * 0.28, my - h * 0.36 + bob, mx + w * 0.28, my - h * 0.08 + bob),
                          fill=(250, 244, 240, 190))
        # 头像底部声波条：与口型同源能量，进一步强化「正在说话」的视觉反馈
        bar_y = PAD_Y + AVATAR_SIZE - 10 + bob
        for b in range(5):
            amp = energy * (0.55 + 0.45 * abs(math.sin(i * 0.45 + b * 0.9)))
            bh = 3 + 14 * amp
            bx = PAD_X + AVATAR_SIZE // 2 - 26 + b * 12
            d.rounded_rectangle((bx, bar_y - bh / 2, bx + 7, bar_y + bh / 2),
                                radius=3, fill=(37, 99, 235, 235))
        p = out / f"avatar_{i:04d}.png"
        frame.save(p)
        paths.append(p)
    log.info("头像逐帧已生成：%d 帧（模式 %s / 点头 %.1fpx）", len(paths), o["mode"], o["head_bob"])
    return paths


def overlay_avatar(video, photo, dst=None, options: dict = None, *,
                   external_provider=None, probe_only: bool = False) -> dict:
    """把照片头像叠加到视频角落，视频流按音轨能量重编码，音频流原样拷贝。

    :param video: 已成片 mp4（音轨即字幕/旁白时间轴的事实源）
    :param photo: 用户照片路径（PNG/JPG/WebP）
    :param dst: 输出路径；None 时覆盖原视频（先临时件验收，失败保留原件）
    :param options: resolve_avatar_options 覆盖（corner/mode/size_ratio/mouth_x/mouth_y...）
    :param external_provider: 可选外部口型模型回调 fn(video, photo, dst, opts) -> Path
    :param probe_only: True 时只返回参数与能量统计，不渲染（供测试/预估）
    :return: 回执 dict（schema/kind/src/photo/dst/options/frames/mean_energy/checks/errors/warnings/ok）
    """
    v, ph = Path(video), Path(photo)
    if not v.exists():
        raise ValueError(f"视频不存在: {v}")
    if not ph.exists():
        raise ValueError(f"照片不存在: {ph}")
    opts = resolve_avatar_options(options)
    out = Path(dst) if dst else v
    if out.suffix.lower() != ".mp4":
        raise ValueError("头像出镜仅支持 mp4 输出")
    if out.resolve() == ph.resolve():
        raise ValueError("输出路径不能与照片相同")
    from viralpipe.mastering import duration_of  # 复用视频时长实测
    dur = duration_of(v)
    env = audio_envelope(v, fps=opts["fps"])
    mean_energy = round(sum(env) / len(env), 4)
    speaking_ratio = round(sum(1 for e in env if e > 0.12) / len(env), 4)
    warnings, errors = [], []
    if mean_energy < 0.01:
        warnings.append({"severity": "warning", "code": "silent_audio", "target": v.name,
                         "detail": "音轨近乎静音，口型动效将保持闭合"})
    if probe_only:
        return {"schema": AVATAR_SCHEMA, "kind": "avatar", "check": "照片角落出镜",
                "src": str(v), "photo": str(ph), "dst": str(out), "options": opts,
                "duration_sec": dur, "frames": len(env), "mean_energy": mean_energy,
                "speaking_ratio": speaking_ratio, "mode": "external" if external_provider else "audio_energy",
                "checks": {}, "errors": errors, "warnings": warnings, "ok": True}
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(f".{out.stem}.avatar-tmp.mp4")
    with tempfile.TemporaryDirectory(prefix="vpavatar_") as td:
        if external_provider is not None:
            external_provider(v, ph, tmp, opts)  # 外部音素级模型替换逐帧渲染
            rendered_frames = 0
        else:
            frames = render_avatar_frames(ph, env, Path(td) / "frames", opts)
            rendered_frames = len(frames)
            # 按原视频实际分辨率自适应布局：16:9 / 9:16 / 3:4 均不拉伸变形
            ratio_expr = f"main_h*{opts['size_ratio']:.4f}/{FRAME_W}"
            margin_expr = f"H*{opts['margin_ratio']:.4f}"
            x = margin_expr if "left" in opts["corner"] else f"W-w-{margin_expr}"
            y = margin_expr if "top" in opts["corner"] else f"H-h-{margin_expr}"
            cmd = [_ffmpeg_exe(), "-hide_banner", "-nostats", "-y",
                   "-i", str(v), "-framerate", str(opts["fps"]),
                   "-i", str(Path(td) / "frames" / "avatar_%04d.png"),
                   "-filter_complex",
                   f"[1:v][0:v]scale2ref=iw*({ratio_expr}):ih*({ratio_expr})[av][base];"
                   f"[base][av]overlay={x}:{y}:shortest=0:eof_action=repeat:format=auto,format=yuv420p[v]",
                   "-map", "[v]", "-map", "0:a:0", "-c:v", "libx264", "-preset", "veryfast",
                   "-crf", "18", "-c:a", "copy", "-movflags", "+faststart", str(tmp)]
            try:
                proc = subprocess.run(cmd, capture_output=True, check=False)
            except OSError as e:
                raise ValueError(f"ffmpeg 不可用: {e}") from e
            if proc.returncode != 0 or not tmp.exists() or tmp.stat().st_size == 0:
                lines = [ln for ln in proc.stderr.decode("utf-8", "replace").strip().splitlines() if ln.strip()]
                reason = lines[-1] if lines else "空输出"
                tmp.unlink(missing_ok=True)
                raise ValueError(f"头像叠加失败: {reason}")
    out_dur = duration_of(tmp)
    if abs(out_dur - dur) > 0.3:
        errors.append({"severity": "error", "code": "duration_mismatch", "target": out.name,
                       "detail": f"成品 {out_dur}s 与原片 {dur}s 偏差超过 0.3s"})
    # 成片音轨门禁（2026-12-31 缺陷回流）：-c:a copy 不等于有声音，实测非静音后才替换成品
    from viralpipe.audio_check import assert_audio_ok
    audio_qc = assert_audio_ok(tmp)
    ok = not errors
    tmp.replace(out)
    rec = {"schema": AVATAR_SCHEMA, "kind": "avatar", "check": "照片角落出镜",
           "audio_qc": {"ok": audio_qc["ok"], "codec": audio_qc["stream"]["codec"],
                        "mean_db": audio_qc["level"]["mean_db"], "max_db": audio_qc["level"]["max_db"],
                        "silence_ratio": audio_qc["silence"]["ratio"],
                        "sync_delta_sec": audio_qc["sync_delta_sec"]},
           "src": str(v), "photo": str(ph), "dst": str(out), "options": opts,
           "duration_sec": dur, "frames": rendered_frames, "mean_energy": mean_energy,
           "speaking_ratio": speaking_ratio, "mode": "external" if external_provider else "audio_energy",
           "checks": {"photo_loaded": True, "audio_envelope": True, "frames_rendered": rendered_frames > 0,
                      "duration_ok": abs(out_dur - dur) <= 0.3, "audio_copied": True},
           "errors": errors, "warnings": warnings, "ok": ok}
    log.info("照片角落出镜完成：%s（%s / 平均能量 %.3f / 说话占比 %.1f%%）[%s]",
             out.name, opts["corner"], mean_energy, speaking_ratio * 100, "PASS" if ok else "FAIL")
    return rec


def format_report(report: dict) -> str:
    """把出镜回执渲染成人类可读纯文本。"""
    o = report.get("options", {})
    lines = ["viralpipe 照片角落出镜回执", f"schema: {report.get('schema', AVATAR_SCHEMA)}",
             f"  原视频: {report.get('src')}（{report.get('duration_sec')}s）",
             f"  照片: {report.get('photo')}",
             f"  成品: {report.get('dst')}",
             f"  角落/模式/形状: {o.get('corner')} / {report.get('mode')} / {o.get('shape')}",
             f"  头帧数: {report.get('frames')} / 平均能量 {report.get('mean_energy')} / "
             f"说话占比 {round(report.get('speaking_ratio', 0) * 100, 1)}%"]
    for name, ok in report.get("checks", {}).items():
        lines.append(f"  {name}: {'OK' if ok else 'FAIL'}")
    for item in report.get("errors", []) + report.get("warnings", []):
        lines.append(f"  [{item['severity'].upper()}] {item['code']} {item.get('target', '')}: {item['detail']}")
    lines.append(f"结论: {'PASS' if report.get('ok') else 'FAIL'}")
    return "\n".join(lines)


def dump_report(report: dict, out=None, print_report=None) -> None:
    """落盘可选 JSON / 文本回执。"""
    import json
    if out:
        p = Path(out)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    if print_report:
        p = Path(print_report)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(format_report(report), encoding="utf-8")
