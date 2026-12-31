# -*- coding: utf-8 -*-
"""面部细节增强模块（阶段 24）：GFPGAN 1.4 ONNX 后处理，提升口唇/牙齿细节。

为什么需要：
- Wav2Lip 输出 96×96 重绘脸，即使放大到 512 整头画布，唇缘/牙齿仍是「生成出的粗像素」，
  放大后发糊、发平；GFPGAN 是盲人脸修复网络，能在不改变构图的前提下补回唇纹/牙齿/皮肤细节。
- 对比过的另一条路 Wav2Lip-HQ：权重是 PyTorch (.pth) 且依赖 torch + 多套检测/分割模型，
  本机零 torch、纯 CPU 环境编译成本高；GFPGAN 1.4 有官方 ONNX 转换，本机 onnxruntime 直接跑。
- 关键设计：实拍口型帧对照表明 GFPGAN 会跟随输入嘴形重绘（不会把张嘴修成闭嘴），
  故默认 `blend` 模式在口周椭圆内直接融入 GFPGAN 结果（唇色/牙齿/唇纹最自然，无紫黑与接缝）；
  可选 `detail` 模式只叠加 GFPGAN 高频细节层（更保守、几乎不改观感，仅在担心身份漂移时使用）。

模型与许可（务必如实告知）：
- 权重 gfpgan_1.4.onnx（约 340 MB，FaceFusion 官方资产转换）外置在
  ~/viralpipe_models/lipsync/ 或环境变量 VP_ENHANCE_MODEL，不打包进软件/库。
- GFPGAN 代码与权重 Apache-2.0（TencentARC），但训练集 FFHQ 为非商业许可，商用需自行评估。
- 输入约定：BGR 图 → 内部转 RGB、[-1,1]、NCHW [1,3,512,512]；输出反变换回 BGR uint8。

代码规范：逐行注释、多日志输出、禁用 os 做文件操作（文件走 pathlib、外部命令走 subprocess）。
"""
import logging  # 多日志输出，便于无人值守排查
import math  # 均匀采样索引四舍五入（half up，避免 banker's rounding 不对称）
import statistics  # 中位数决策（确定性抗单帧抖动，不引入随机性）
from pathlib import Path  # 全部文件操作走 pathlib

import cv2  # 图像缩放、高斯模糊与椭圆蒙版
import numpy as np  # 张量归一化与数组运算
import onnxruntime as ort  # CPU 推理 GFPGAN ONNX

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("viralpipe.enhance")

ENHANCE_SCHEMA = "viralpipe.enhance/1.0"  # 回执结构版本
GFPGAN_SIZE = 512  # GFPGAN 固定输入/输出边长（必须与 ONNX 模型一致）
ENHANCE_DEFAULTS = {
    "backend": "auto",     # auto=权重在就用 gfpgan / gfpgan=强制（缺失报错）/ none=关闭
    "mode": "blend",       # blend=口周椭圆内融入 GFPGAN（默认，唇色/牙齿最自然）/ detail=只叠高频细节
    "strength": 1.0,       # 增强强度 0~1（blend 为椭圆内替换权重，1.0=羽化边内全用增强结果）
    "sigma": 2.4,          # detail 模式高频分解的高斯半径（像素，基于 512 画布）
}
# 候选权重的固定查找顺序（先 fp32 官方转换，再 int8 量化版，保证确定性）
_MODEL_CANDIDATES = ("gfpgan_1.4.onnx", "gfpgan-v1.4-int8.onnx")


def model_dir() -> Path:
    """模型目录：复用口型模型目录（环境变量 VP_LIPSYNC_MODEL_DIR 优先）。"""
    import os  # 仅读取环境变量，符合「禁用 os 做文件操作」规范
    env = os.environ.get("VP_LIPSYNC_MODEL_DIR")
    return Path(env) if env else Path.home() / "viralpipe_models" / "lipsync"


def resolve_model_path(model=None) -> Path:
    """按 显式路径 → 环境变量 VP_ENHANCE_MODEL → 目录候选顺序 解析 GFPGAN 权重路径。"""
    if model:
        return Path(model)
    import os  # 仅读取环境变量
    env = os.environ.get("VP_ENHANCE_MODEL")
    if env:
        return Path(env)
    for name in _MODEL_CANDIDATES:
        cand = model_dir() / name
        if cand.exists():
            return cand
    # 都没找到也返回首选名，交给调用方给出明确报错/降级
    return model_dir() / _MODEL_CANDIDATES[0]


def check_env(model=None) -> dict:
    """体检：GFPGAN 权重是否就位、onnxruntime 是否可用、体积与族别。"""
    mp = resolve_model_path(model)
    res = {
        "onnxruntime": bool(ort),
        "model_file": mp.exists(),
        "model_path": str(mp),
        "model_mb": round(mp.stat().st_size / 1024 / 1024, 1) if mp.exists() else 0.0,
        "quantized": "int8" in mp.name,  # int8 量化版体积小、CPU 更快，精度略低
    }
    res["ready"] = res["onnxruntime"] and res["model_file"]
    log.info("面部增强环境体检：%s", res)
    return res


def load_session(model=None, providers=None):
    """加载 GFPGAN ONNX 推理会话（默认 CPUExecutionProvider，全优化级别）。"""
    mp = resolve_model_path(model)
    if not mp.exists():
        raise ValueError(f"GFPGAN 权重不存在：{mp}（请设置 VP_ENHANCE_MODEL 或下载到 {model_dir()}）")
    so = ort.SessionOptions()
    so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    sess = ort.InferenceSession(str(mp), sess_options=so, providers=providers or ["CPUExecutionProvider"])
    log.info("GFPGAN ONNX 已加载：%s / 输入 %s", mp.name, [(i.name, i.shape) for i in sess.get_inputs()])
    return sess


def _to_tensor(img_bgr: np.ndarray, size: int = GFPGAN_SIZE) -> np.ndarray:
    """BGR uint8 → RGB 归一化 [-1,1] 的 NCHW 张量 (1,3,size,size)。"""
    if img_bgr.shape[0] != size or img_bgr.shape[1] != size:
        img_bgr = cv2.resize(img_bgr, (size, size), interpolation=cv2.INTER_LANCZOS4)
    rgb = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2RGB).astype(np.float32)
    norm = rgb / 127.5 - 1.0  # GFPGAN/FFHQ 约定：[-1,1]
    return np.transpose(norm, (2, 0, 1))[None, ...].astype(np.float32)


def _from_tensor(out: np.ndarray) -> np.ndarray:
    """模型输出 (1,3,size,size) → BGR uint8。"""
    arr = out[0] if out.ndim == 4 else out
    arr = np.transpose(arr, (1, 2, 0)) * 127.5 + 127.5  # 反归一化回 [0,255]
    arr = np.clip(arr, 0, 255).astype(np.uint8)  # 颜色通道为 RGB
    return cv2.cvtColor(arr, cv2.COLOR_RGB2BGR)


def run_gfpgan(session, img_bgr: np.ndarray) -> np.ndarray:
    """单张人脸图过 GFPGAN 得到增强后的 BGR 图（输出尺寸与输入相同）。"""
    h, w = img_bgr.shape[:2]
    feeds = {i.name: _to_tensor(img_bgr) for i in session.get_inputs()[:1]}  # 兼容不同导出输入名
    pred = session.run(None, feeds)[0]  # (1,3,512,512)
    out = _from_tensor(pred)
    if (h, w) != (GFPGAN_SIZE, GFPGAN_SIZE):
        out = cv2.resize(out, (w, h), interpolation=cv2.INTER_AREA)  # 还原到调用方原尺寸
    return out


def mouth_mask(shape, cx: float = 0.50, cy: float = 0.69, rx: float = 0.36,
               ry: float = 0.26, soft: float = 0.22) -> np.ndarray:
    """口周椭圆软边权重（0~1，形状 h×w×1）：detail 叠加与 blend 融合的公共作用域。"""
    hh, ww = shape[:2]
    yy, xx = np.mgrid[0:hh, 0:ww].astype(np.float32)
    yy /= hh
    xx /= ww
    d = np.sqrt(((xx - cx) / rx) ** 2 + ((yy - cy) / ry) ** 2)
    a = np.clip((1.0 + soft - d) / (2.0 * soft), 0.0, 1.0)
    return a.astype(np.float32)[:, :, None]


def merge_detail(base_bgr: np.ndarray, enhanced_bgr: np.ndarray, alpha: np.ndarray,
                 strength: float = 0.65, sigma: float = 2.4) -> np.ndarray:
    """细节叠加：只取 GFPGAN 的高频层（原图 - 高斯低通）按 alpha/strength 加回原帧。

    这样唇形、嘴部开合 100% 保留 Wav2Lip 输出，仅补回唇纹/牙齿/唇缘细节，且天然无偏色。
    """
    e = enhanced_bgr.astype(np.float32)
    low = cv2.GaussianBlur(e, (0, 0), sigma)
    detail = e - low  # 高频细节（正负对称）
    base = base_bgr.astype(np.float32)
    out = base + detail * (alpha * float(strength))
    return np.clip(out, 0, 255).astype(np.uint8)


def merge_blend(base_bgr: np.ndarray, enhanced_bgr: np.ndarray, alpha: np.ndarray,
                strength: float = 0.65) -> np.ndarray:
    """区域融合：口周椭圆内按 alpha×strength 直接混入 GFPGAN 增强结果。"""
    a = alpha * float(strength)
    out = base_bgr.astype(np.float32) * (1.0 - a) + enhanced_bgr.astype(np.float32) * a
    return np.clip(out, 0, 255).astype(np.uint8)


def resolve_enhance_options(overrides: dict = None) -> dict:
    """校验增强参数：非法枚举/越界/未知键报 ValueError，不静默回退。"""
    opts = dict(ENHANCE_DEFAULTS)
    for key, value in (overrides or {}).items():
        if value is None:
            continue
        if key not in opts:
            raise ValueError(f"未知增强参数 {key!r}，可选：{', '.join(opts)}")
        if key == "backend":
            if value not in ("auto", "gfpgan", "none"):
                raise ValueError(f"增强后端须为 auto/gfpgan/none，实得 {value!r}")
            opts[key] = value
        elif key == "mode":
            if value not in ("detail", "blend"):
                raise ValueError(f"增强模式须为 detail/blend，实得 {value!r}")
            opts[key] = value
        elif key in ("strength", "sigma"):
            num = float(value)
            lo, hi = (0.0, 1.0) if key == "strength" else (0.8, 6.0)
            if not (lo <= num <= hi):
                raise ValueError(f"增强参数 {key}={value!r} 超出合法区间 [{lo}, {hi}]")
            opts[key] = num
    return opts


# 阶段 27：增强自适应门控（按真实渲染帧清晰度 / 脸框分辨率决定是否启用 GFPGAN 与强度）
# 动机：GFPGAN 1.4 ONNX 纯 CPU 约 5.4 秒/帧，327 帧要 31 分钟；源图本就清晰时
# 逐帧增强既浪费算力，还可能引入身份漂移。借鉴 WebRTC video/adaptation 的
# 「统一信号 → 降级优先序 → 三重去抖」与 CineLogic「拉普拉斯方差清晰度门」，
# 用确定性数值阈值 + 多样本中位数做一次全片决策，天然不会出现逐帧开关抖动。
ADAPTIVE_SCHEMA = "viralpipe.adaptive/1.0"  # 门控回执结构版本
ADAPTIVE_DEFAULTS = {
    "enabled": False,       # 默认关（逐帧与阶段24一致）；CLI --adaptive / options 显式开启
    "low": 120.0,           # 拉普拉斯方差低阈值：<= 此值判源图偏糊，给最大增强强度
    "high": 900.0,          # 高阈值：>= 此值判源图已足够清晰，跳过 GFPGAN 省算力
    "min_strength": 0.55,   # 中档保底强度（避免插值到接近 0 等于没增强）
    "min_face_px": 80.0,    # 脸框短边像素下限：太小则 512 放大无收益，跳过并给原因
    "samples": 5,           # 均匀采样帧数（中位数决策，抗单帧抖动）
}


def resolve_adaptive_options(overrides: dict = None) -> dict:
    """校验自适应门控参数：非法枚举/越界/未知键直接报 ValueError，不静默回退。"""
    opts = dict(ADAPTIVE_DEFAULTS)
    for key, value in (overrides or {}).items():
        if value is None:
            continue
        if key not in opts:
            raise ValueError(f"未知自适应门控参数 {key!r}，可选：{', '.join(opts)}")
        if key == "enabled":
            if not isinstance(value, bool):
                raise ValueError(f"enabled 须为布尔值，实得 {value!r}")
            opts[key] = value
        elif key in ("samples", "min_face_px"):
            num = int(value) if key == "samples" else float(value)
            lo, hi = (1, 15) if key == "samples" else (20.0, 1000.0)
            if not (lo <= num <= hi):
                raise ValueError(f"门控参数 {key}={value!r} 超出合法区间 [{lo}, {hi}]")
            opts[key] = num
        else:
            num = float(value)
            lo, hi = (0.0, 10000.0) if key in ("low", "high") else (0.0, 1.0)
            if not (lo <= num <= hi):
                raise ValueError(f"门控参数 {key}={value!r} 超出合法区间 [{lo}, {hi}]")
            opts[key] = num
    if opts["high"] <= opts["low"]:
        raise ValueError(f"门控高阈值须大于低阈值，实得 low={opts['low']} high={opts['high']}")
    return opts


def frame_sharpness(frame_bgr: np.ndarray, roi=None) -> dict:
    """单帧清晰度实测：灰度拉普拉斯方差（CineLogic 同口径）+ 平均亮度 + 有效像素数。

    只对真实渲染帧测量，不另写近似渲染路径；roi=(x1,y1,x2,y2) 时只测口周区域，
    避免背景/头发纹理掩盖唇部清晰度变化。
    """
    if frame_bgr is None or getattr(frame_bgr, "size", 0) == 0:
        raise ValueError("清晰度测量收到空帧")
    gray = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2GRAY) if frame_bgr.ndim == 3 else frame_bgr
    if roi is not None:
        x1, y1, x2, y2 = (int(v) for v in roi)
        h, w = gray.shape[:2]
        x1, y1 = max(0, min(x1, w - 1)), max(0, min(y1, h - 1))
        x2, y2 = max(x1 + 1, min(x2, w)), max(y1 + 1, min(y2, h))
        gray = gray[y1:y2, x1:x2]
    lap = cv2.Laplacian(gray, cv2.CV_64F)
    return {"laplacian_var": round(float(lap.var()), 2),
            "luma": round(float(gray.mean()), 2),
            "pixels": int(gray.size)}


def sample_indices(total: int, count: int) -> list:
    """确定性均匀采样索引（首尾必含，count=1 只取首帧），无随机性。"""
    if total <= 0 or count <= 0:
        return []
    n = min(max(1, int(count)), total)
    if n == 1:
        return [0]
    return sorted({int(math.floor(i * (total - 1) / (n - 1) + 0.5)) for i in range(n)})


def decide_enhance(scores, options: dict = None, *, base_strength: float = 1.0,
                   backend: str = "auto", face_px: float = None) -> dict:
    """按多样本清晰度中位数做一次全片门控决策（输出可证伪 numerical 回执）。

    - scores：float 列表或 frame_sharpness 返回的字典列表（取 laplacian_var）。
    - backend="gfpgan" 表示用户强制启用：只记观测与建议强度，不擅自关闭后端。
    - backend="none" 或门控判 skip：enabled=False，调用方直接跳过 GFPGAN 加载与推理。
    """
    gate = resolve_adaptive_options(options)
    vals = [float(s["laplacian_var"]) if isinstance(s, dict) else float(s) for s in (scores or [])]
    if not vals:
        raise ValueError("门控决策至少需要 1 个清晰度样本")
    median = round(statistics.median(vals), 2)  # 中位数抗单帧抖动，杜绝「糊一下清一下」
    base = max(0.0, min(1.0, float(base_strength)))
    band, reason, strength = "full", "source_blurry", base
    if face_px is not None and face_px < gate["min_face_px"]:
        band, reason, strength = "skip", "face_too_small", 0.0
    elif median >= gate["high"]:
        band, reason, strength = "skip", "already_sharp", 0.0
    elif median > gate["low"]:
        # 中档线性插值：越清晰增强越轻，但保底 min_strength 避免增强失效
        t = (median - gate["low"]) / (gate["high"] - gate["low"])
        band, reason = "partial", "moderate"
        strength = round(base - (base - gate["min_strength"]) * t, 3)
    suggested = strength
    enabled = gate["enabled"] and backend != "none" and band != "skip"
    forced = backend == "gfpgan"  # 强制后端语义优先：不关闭、不改用户指定强度
    if forced:
        enabled = True
        strength = base
    elif backend == "none":
        enabled = False
        strength = 0.0  # 后端关闭时强度归零，避免回执出现「关闭但仍 1.0」的矛盾
    res = {"schema": ADAPTIVE_SCHEMA, "enabled": enabled, "band": band, "reason": reason,
           "scores": vals, "median": median, "low": gate["low"], "high": gate["high"],
           "face_px": round(float(face_px), 1) if face_px is not None else None,
           "strength": strength, "suggested_strength": suggested, "forced": forced,
           "samples": len(vals)}
    log.info("自适应增强门控决策：%s / 中位数=%.2f [%.0f,%.0f] / 建议强度=%.3f / 启用=%s",
             reason, median, gate["low"], gate["high"], suggested, enabled)
    return res


def enhance_frame(frame_bgr: np.ndarray, session, mode: str = "detail",
                  strength: float = 0.65, sigma: float = 2.4, mask=None) -> np.ndarray:
    """单帧增强：GFPGAN 前向 → 按 mode 合并（detail 保口型 / blend 融脸）。"""
    h, w = frame_bgr.shape[:2]
    enhanced = run_gfpgan(session, frame_bgr)  # 内部自动缩放到 512 再还原
    if mask is None:
        mask = mouth_mask(frame_bgr.shape)
    if mode == "blend":
        return merge_blend(frame_bgr, enhanced, mask, strength)
    return merge_detail(frame_bgr, enhanced, mask, strength, sigma)


def format_report(info: dict) -> str:
    """把增强回执渲染成人类可读纯文本。"""
    return "\n".join([
        "viralpipe 面部细节增强回执（GFPGAN 1.4 ONNX）",
        f"schema: {info.get('schema', ENHANCE_SCHEMA)}",
        f"  后端: {info.get('backend')} / 模式: {info.get('mode')} / 强度: {info.get('strength')}",
        f"  权重: {info.get('model')}",
        f"  帧数: {info.get('frames')} / 单帧耗时: {info.get('sec_per_frame')}s",
        f"  说明: {info.get('note')}",
    ])
