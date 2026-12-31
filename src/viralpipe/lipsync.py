# -*- coding: utf-8 -*-
"""照片真口型出镜模块（阶段 21）：Wav2Lip ONNX 音频驱动真实唇形 + 角落叠加。

与 avatar.py（能量包络驱动的确定性节奏动画）的区别：
- avatar.py：零模型，从音轨 RMS 能量驱动嘴部开合/点头/声波，只保证「节奏一致」，不是真唇形；
- lipsync.py：Wav2Lip ONNX 逐帧从音频梅尔谱预测真实嘴唇形状（音素/发音相关，语言无关，
  中文老杨克隆音色同样适用），不需要字级时间戳，输出的是真正随发音变化的嘴部重绘。

模型与许可（务必如实告知）：
- 权重 wav2lip.onnx（约 145 MB）外置在用户目录 ~/viralpipe_models/lipsync/，
  或环境变量 VP_LIPSYNC_MODEL_DIR 指定；不打包进软件/库。
- Wav2Lip 原始权重基于 LRS2 训练，仅研究与非商业用途；Haar 人脸检测随 opencv 分发（BSD）。
- 预留 provider 接口：替换 ONNX 会话即可接入其他可商用口型模型。

代码规范：逐行注释、多日志输出、禁用 os 做文件操作（文件走 pathlib、外部命令走 subprocess）。
"""
import logging  # 多日志输出，便于无人值守排查
import math  # 日志与阈值计算
import subprocess  # ffmpeg 音频解码与视频封装
import tempfile  # 中间帧与临时视频放临时目录
from pathlib import Path  # 全部文件操作走 pathlib

import cv2  # 静态照片一次性人脸框检测与逐帧缩放
import numpy as np  # 梅尔谱、ONNX 张量拼接与图像合成
import onnxruntime as ort  # CPU 推理 Wav2Lip ONNX
from PIL import Image, ImageDraw  # 生成圆角/圆形 alpha 蒙版

from viralpipe.narration import _ffmpeg_exe  # 复用 ffmpeg 二进制探测

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("viralpipe.lipsync")

LIPSYNC_SCHEMA = "viralpipe.lipsync/1.0"  # 回执结构版本
LIPSYNC_DEFAULTS = {
    "fps": 24,                 # 角落头像帧率（24fps 口型动作更顺滑；原版 25fps）
    "img_size": 96,            # Wav2Lip 输入人脸边长（必须与 ONNX 模型一致）
    "mel_step": 16,            # 每次推理的 mel 窗口帧数（Wav2Lip 固定 16）
    "pad_bottom": 10,          # 非紧致框时的人脸框下扩像素，保证包含下巴
    "tight_box": True,         # YuNet 5 点关键点紧致脸框，提升 96×96 内唇部像素占比
    "blend_mode": "ellipse",   # 贴合羽化：ellipse=口周椭圆软边（无接缝）/ linear=旧水平渐变
    "color_match": True,       # Lab 色度匹配，抑制 Wav2Lip 重绘唇部紫黑偏色
    "sharpness": 0.35,         # 轻度 unsharp mask，提升口唇边缘清晰度（0~1）
    "full_head": True,         # 整头保留：输出完整头像（发型/耳朵/下巴/肩部），不再只裁脸框
    "shape": "rounded",        # 头像外框形状 rounded / circle
    "corner": "top_right",     # 角落位置，与 avatar.py 一致
    "size_ratio": 0.30,        # 头像卡片边长占主视频短边比例
    "margin_ratio": 0.025,     # 距边缘留白占主视频短边比例
    "box": None,               # 可选手工人脸框 (x1,y1,x2,y2)，检测失败时兜底
    "enhance": "auto",         # 面部细节增强：auto=权重在就用 GFPGAN / gfpgan=强制 / none=关
    "enhance_mode": "blend",   # blend=口周椭圆内融入 GFPGAN（默认）/ detail=只叠高频细节
    "enhance_strength": 1.0,   # 增强强度 0~1（blend 1.0=椭圆羽化边内全用增强结果）
    "enhance_model": None,     # 可选 GFPGAN 权重路径（缺省按候选顺序在模型目录找）
    # 阶段 27：增强自适应门控（默认关保持历史行为；--adaptive 开启按真实渲染帧清晰度决策）
    "adaptive": False,             # 是否启用清晰度/脸框分辨率门控
    "adaptive_low": 120.0,         # 拉普拉斯方差低阈值（<=全力增强）
    "adaptive_high": 900.0,        # 高阈值（>=跳过 GFPGAN 省 5.4s/帧）
    "adaptive_min_strength": 0.55, # 中档保底强度
    "adaptive_min_face_px": 80.0,  # 脸框短边下限（像素）
    "adaptive_samples": 5,         # 均匀采样帧数（中位数防抖）
    "recurrent": False,        # 递推参考默认关：长片实测会让模型偏离参考照并提前 5 帧（仅留实验开关）
    "temporal_smooth": 0.45,   # 零相位双向时域平滑强度 0~1（0=关，无额外延迟；长片平衡最优）
    "mel_interp": True,        # mel 浮点插值取窗，消除 int(i*80/fps) 的 3/3/4 帧阶梯跳变
}

# Wav2Lip ONNX 音频超参（与 instant-high/wav2lip-onnx/hparams.py 逐项一致）
HP = {
    "sample_rate": 16000, "n_fft": 800, "hop_size": 200, "win_size": 800,
    "num_mels": 80, "fmin": 55.0, "fmax": 7600.0, "preemphasis": 0.97,
    "min_level_db": -100.0, "ref_level_db": 20.0,
    "max_abs_value": 4.0,
}


HEAD_CANVAS_SIZE = 512  # 整头保留模式的画布边长（像素，供角落卡片缩放与圆角蒙版使用）


def default_model_dir() -> Path:
    """模型目录：环境变量优先，缺省用户目录 ~/viralpipe_models/lipsync（不打包）。"""
    import os  # 仅读取环境变量，符合「禁用 os 做文件操作」规范
    env = os.environ.get("VP_LIPSYNC_MODEL_DIR")
    return Path(env) if env else Path.home() / "viralpipe_models" / "lipsync"


def resolve_lipsync_options(overrides: dict = None) -> dict:
    """校验并组装口型参数：非法枚举/越界/未知键直接报 ValueError，不静默回退。"""
    opts = dict(LIPSYNC_DEFAULTS)
    for key, value in (overrides or {}).items():
        if value is None:
            continue
        if key not in opts:
            raise ValueError(f"未知口型参数 {key!r}，可选：{', '.join(opts)}")
        if key == "shape":
            if value not in ("rounded", "circle"):
                raise ValueError(f"形状须为 rounded/circle，实得 {value!r}")
            opts[key] = value
        elif key == "corner":
            if value not in ("top_left", "top_right", "bottom_left", "bottom_right"):
                raise ValueError(f"角落须为四角之一，实得 {value!r}")
            opts[key] = value
        elif key == "box":
            if len(value) != 4 or any(int(v) < 0 for v in value) or value[2] <= value[0] or value[3] <= value[1]:
                raise ValueError(f"人脸框须为 (x1,y1,x2,y2) 且 x2>x1,y2>y1，实得 {value!r}")
            opts[key] = tuple(int(v) for v in value)
        elif key == "fps":
            if not (6 <= int(value) <= 30):
                raise ValueError(f"fps 须在 [6,30]，实得 {value!r}")
            opts[key] = int(value)
        elif key == "img_size":
            if int(value) != 96:
                raise ValueError("当前 wav2lip.onnx 仅支持 img_size=96")
            opts[key] = 96
        elif key == "mel_step":
            if int(value) != 16:
                raise ValueError("Wav2Lip mel 窗口固定为 16 帧")
            opts[key] = 16
        elif key == "pad_bottom":
            if not (0 <= int(value) <= 60):
                raise ValueError(f"pad_bottom 须在 [0,60]，实得 {value!r}")
            opts[key] = int(value)
        elif key in ("tight_box", "color_match", "full_head", "recurrent", "mel_interp"):
            if not isinstance(value, bool):
                raise ValueError(f"{key} 须为布尔值，实得 {value!r}")
            opts[key] = value
        elif key == "temporal_smooth":
            num = float(value)
            if not (0.0 <= num <= 1.0):
                raise ValueError(f"temporal_smooth 须在 [0,1]，实得 {value!r}")
            opts[key] = num
        elif key == "blend_mode":
            if value not in ("ellipse", "linear"):
                raise ValueError(f"blend_mode 须为 ellipse/linear，实得 {value!r}")
            opts[key] = value
        elif key == "sharpness":
            num = float(value)
            if not (0.0 <= num <= 1.0):
                raise ValueError(f"sharpness 须在 [0,1]，实得 {value!r}")
            opts[key] = num
        elif key == "enhance":
            if value not in ("auto", "gfpgan", "none"):
                raise ValueError(f"enhance 须为 auto/gfpgan/none，实得 {value!r}")
            opts[key] = value
        elif key == "enhance_mode":
            if value not in ("detail", "blend"):
                raise ValueError(f"enhance_mode 须为 detail/blend，实得 {value!r}")
            opts[key] = value
        elif key == "enhance_strength":
            num = float(value)
            if not (0.0 <= num <= 1.0):
                raise ValueError(f"enhance_strength 须在 [0,1]，实得 {value!r}")
            opts[key] = num
        elif key == "enhance_model":
            opts[key] = None if value in (None, "") else str(value)
        elif key == "adaptive":
            if not isinstance(value, bool):
                raise ValueError(f"adaptive 须为布尔值，实得 {value!r}")
            opts[key] = value
        elif key == "adaptive_samples":
            num = int(value)
            if not (1 <= num <= 15):
                raise ValueError(f"adaptive_samples 须在 [1,15]，实得 {value!r}")
            opts[key] = num
        elif key.startswith("adaptive_"):
            num = float(value)
            lo, hi = (0.0, 10000.0) if key in ("adaptive_low", "adaptive_high") else (
                (0.0, 1.0) if key == "adaptive_min_strength" else (20.0, 1000.0))
            if not (lo <= num <= hi):
                raise ValueError(f"口型参数 {key}={value!r} 超出合法区间 [{lo}, {hi}]")
            opts[key] = num
        else:
            lo, hi = (0.10, 0.40) if key == "size_ratio" else (0.005, 0.15)
            num = float(value)
            if not (lo <= num <= hi):
                raise ValueError(f"口型参数 {key}={value!r} 超出合法区间 [{lo}, {hi}]")
            opts[key] = num
    if opts["adaptive_high"] <= opts["adaptive_low"]:
        raise ValueError(f"adaptive_high 须大于 adaptive_low，实得 {opts['adaptive_low']}/{opts['adaptive_high']}")
    return opts


def check_env(model_path=None) -> dict:
    """环境体检：onnxruntime / opencv / 口型权重 / 人脸检测权重是否就位。"""
    base = Path(model_path).parent if model_path else default_model_dir()
    mp = Path(model_path) if model_path else base / "wav2lip.onnx"
    det = base / "face_detection_yunet_2023mar.onnx"
    res = {
        "onnxruntime": bool(ort),
        "opencv": bool(cv2),
        "model_file": mp.exists(),
        "model_path": str(mp),
        "model_mb": round(mp.stat().st_size / 1024 / 1024, 1) if mp.exists() else 0.0,
        "detector_file": det.exists(),
        "detector_path": str(det),
    }
    res["ready"] = res["onnxruntime"] and res["opencv"] and res["model_file"]
    log.info("口型环境体检：%s", res)
    return res


def _hz_to_mel(hz: np.ndarray) -> np.ndarray:
    """赫兹转梅尔（HTK 公式，与 librosa.filters.mel 默认 htk=True 一致）。"""
    return 2595.0 * np.log10(1.0 + hz / 700.0)


def _mel_to_hz(mel: np.ndarray) -> np.ndarray:
    """梅尔转赫兹。"""
    return 700.0 * (10.0 ** (mel / 2595.0) - 1.0)


def _mel_filterbank() -> np.ndarray:
    """构造 80×401 三角梅尔滤波器组（零 librosa 依赖）。"""
    n_fft, n_mels = HP["n_fft"], HP["num_mels"]
    freqs = np.fft.rfftfreq(n_fft, 1.0 / HP["sample_rate"])  # (401,)
    mel_pts = np.linspace(_hz_to_mel(HP["fmin"]), _hz_to_mel(HP["fmax"]), n_mels + 2)
    hz_pts = _mel_to_hz(mel_pts)
    fb = np.zeros((n_mels, len(freqs)), dtype=np.float32)
    for m in range(n_mels):
        left, center, right = hz_pts[m], hz_pts[m + 1], hz_pts[m + 2]
        up = (freqs - left) / max(center - left, 1e-6)
        down = (right - freqs) / max(right - center, 1e-6)
        fb[m] = np.maximum(0.0, np.minimum(up, down))
    return fb


_MEL_FILTERBANK = None  # 懒加载缓存
_HANN = np.hanning(HP["win_size"]).astype(np.float32)  # STFT 窗


def melspectrogram(wav: np.ndarray) -> np.ndarray:
    """计算 Wav2Lip 规范梅尔谱 (80, T)：预加重 → STFT → 梅尔滤波 → dB → 对称归一化。"""
    global _MEL_FILTERBANK
    if _MEL_FILTERBANK is None:
        _MEL_FILTERBANK = _mel_filterbank()
    # 预加重 y[k] = x[k] - 0.97*x[k-1]，压低低频噪声
    pre = np.empty_like(wav, dtype=np.float32)
    pre[0] = wav[0]
    pre[1:] = wav[1:] - HP["preemphasis"] * wav[:-1]
    # 与 librosa.stft(center=True, mode='constant') 一致的零填充分帧
    half = HP["n_fft"] // 2
    padded = np.pad(pre, (half, half), mode="constant")
    hop = HP["hop_size"]
    n_frames = 1 + (len(padded) - HP["n_fft"]) // hop
    idx = np.arange(n_frames)[:, None] * hop + np.arange(HP["n_fft"])[None, :]
    spec = np.abs(np.fft.rfft(padded[idx] * _HANN, axis=1)).T  # (401, T)
    mel = np.dot(_MEL_FILTERBANK, spec)  # (80, T) 线性幅度
    min_amp = math.exp(HP["min_level_db"] / 20.0 * math.log(10.0))
    db = 20.0 * np.log10(np.maximum(min_amp, mel)) - HP["ref_level_db"]
    # 对称归一化到 [-max_abs_value, +max_abs_value]（Tacotron/Wav2Lip 约定）
    norm = np.clip(
        2.0 * HP["max_abs_value"] * ((db - HP["min_level_db"]) / (-HP["min_level_db"]))
        - HP["max_abs_value"],
        -HP["max_abs_value"], HP["max_abs_value"],
    ).astype(np.float32)
    log.info("梅尔谱已提取：%d 帧 × %d 维", norm.shape[1], norm.shape[0])
    return norm


def load_wav(path, sr: int = 16000) -> np.ndarray:
    """ffmpeg 解码任意音频到 16kHz 单声道 float32（不依赖 librosa/soundfile）。"""
    cmd = [_ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-i", str(path),
           "-ac", "1", "-ar", str(sr), "-f", "f32le", "-"]
    proc = subprocess.run(cmd, capture_output=True, check=False)
    if proc.returncode != 0 or not proc.stdout:
        raise ValueError(f"音频解码失败：{path}")
    wav = np.frombuffer(proc.stdout, dtype=np.float32).copy()
    if len(wav) == 0:
        raise ValueError(f"音频为空：{path}")
    return wav


def mel_windows(mel: np.ndarray, fps: int, step: int = 16, interp: bool = True) -> list[np.ndarray]:
    """按 Wav2Lip 约定（每视频帧 80/fps 个 mel 帧）切出 16 帧窗口。

    interp=True 时按浮点起点线性插值，消除 int(i*80/fps) 在 3/3/4 帧间跳变
    带来的输入阶梯；窗口相对时间位置与官方 datagen 一致（不改口型提前/滞后）。
    """
    total = mel.shape[1]
    mult = 80.0 / fps
    if total < step:
        raise ValueError("音频过短，无法提取口型 mel 窗口")
    count = max(1, int(math.floor((total - step) / mult)) + 1)
    starts = np.arange(count, dtype=np.float32) * mult
    starts = np.minimum(starts, total - step)  # 尾部窗口对齐到音频末尾
    out = []
    for s in starts:
        if interp:
            base = int(math.floor(s))
            frac = np.float32(s - base)
            b1 = min(base + 1, total - 1)
            out.append(mel[:, base:base + step] * (1.0 - frac) + mel[:, b1:b1 + step] * frac)
        else:
            base = int(s)
            out.append(mel[:, base:base + step])
    return out


def _zero_phase_smooth(roi: np.ndarray, strength: float) -> np.ndarray:
    """零相位双向时域平滑（shape: T×H×W×3）：抑制逐帧唇形抖动且不引入延迟。

    先做对称三帧核，再做前向/后向 EMA 平均；两次滤波均双向对称，
    因此峰值时刻与原始音频严格对齐，不会让口型慢半拍。
    """
    if strength <= 0.0 or roi.shape[0] < 3:
        return roi
    w = 0.25 * strength  # 最大 0.25，保证中心权重 >=0.5
    padded = np.concatenate((roi[:1], roi, roi[-1:]), axis=0)
    sm = w * padded[:-2] + (1.0 - 2.0 * w) * padded[1:-1] + w * padded[2:]
    beta = 0.35 * strength
    fwd = np.empty_like(sm)
    fwd[0] = sm[0]
    for i in range(1, len(sm)):
        fwd[i] = beta * fwd[i - 1] + (1.0 - beta) * sm[i]
    bwd = np.empty_like(sm)
    bwd[-1] = sm[-1]
    for i in range(len(sm) - 2, -1, -1):
        bwd[i] = beta * bwd[i + 1] + (1.0 - beta) * sm[i]
    return 0.5 * (fwd + bwd)


def mouth_sync_metrics(video, audio, mouth_box=None, fps: int = 24) -> dict:
    """客观实测唇部动作与音频包络：相关性、最佳延迟(帧)、帧间抖动。

    mouth_box=(x1,y1,x2,y2) 为 512×512 画布中的嘴部 ROI；缺省用整头画布口周比例。
    仅作观测与自检回执，不因代理指标误杀正常成片。
    """
    import subprocess  # 仅在调用指标时解码，避免导入开销
    v, a = Path(video), Path(audio)
    if not v.exists() or not a.exists():
        return {"ok": False, "corr": None, "lag_frames": None, "motion": None}
    if mouth_box is None:
        x1, y1, x2, y2 = int(512 * 0.43), int(512 * 0.60), int(512 * 0.60), int(512 * 0.76)
    else:
        x1, y1, x2, y2 = [int(v) for v in mouth_box]
    x1, y1 = max(0, x1), max(0, y1)
    cw, ch = max(8, x2 - x1), max(8, y2 - y1)
    cmd = [_ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-i", str(v),
           "-vf", f"crop={cw}:{ch}:{x1}:{y1},scale=48:48",
           "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    p = subprocess.run(cmd, capture_output=True, check=False)
    if p.returncode != 0 or len(p.stdout) < 48 * 48 * 3:
        return {"ok": False, "corr": None, "lag_frames": None, "motion": None}
    frames = np.frombuffer(p.stdout, dtype=np.uint8).reshape(-1, 48, 48, 3).astype(np.float32)
    cmd = [_ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-i", str(a),
           "-vn", "-ac", "1", "-ar", "16000", "-f", "f32le", "-"]
    p = subprocess.run(cmd, capture_output=True, check=False)
    if p.returncode != 0 or not p.stdout:
        return {"ok": False, "corr": None, "lag_frames": None, "motion": None}
    wav = np.frombuffer(p.stdout, dtype=np.float32)
    n = min(len(frames), int(len(wav) / 16000 * fps))
    hop = 16000 // fps
    rms = np.array([np.sqrt(np.mean(wav[i * hop:(i + 1) * hop] ** 2)) for i in range(n)])
    dark = np.mean(255.0 - frames[:n], axis=(1, 2, 3))
    signal = np.abs(np.diff(dark))
    motion = float(np.mean(np.abs(np.diff(frames[:n], axis=0))))
    if len(signal) < 8 or signal.std() < 1e-6 or rms.std() < 1e-6:
        return {"ok": True, "corr": 0.0, "lag_frames": 0, "motion": round(motion, 3)}
    s = (signal - signal.mean()) / signal.std()
    r = (rms[1:] - rms[1:].mean()) / (rms[1:].std() + 1e-9)
    best = (-9.0, 0)
    lim = min(int(2 * fps), len(s) - 1)
    for lag in range(-lim, lim + 1):
        if lag >= 0:
            aa, bb = s[lag:], r[:len(r) - lag]
        else:
            aa, bb = s[:len(s) + lag], r[-lag:]
        if len(aa) < 8:
            continue
        c = float(np.mean(aa * bb))
        if c > best[0]:
            best = (c, lag)
    return {"ok": True, "corr": round(best[0], 4), "lag_frames": best[1],
            "lag_sec": round(best[1] / fps, 3), "motion": round(motion, 3)}


def _tight_box_from_landmarks(lm, w: int, h: int):
    """按 YuNet 5 点关键点构造紧致正脸方框（眼距为尺度单位，含下巴不含过多头发）。"""
    # YuNet 关键点顺序：右眼、左眼、鼻尖、右嘴角、左嘴角，与 Wav2Lip/InsightFace 一致
    eye_c = (lm[0] + lm[1]) / 2.0
    mouth_c = (lm[3] + lm[4]) / 2.0
    eye_dist = float(np.linalg.norm(lm[1] - lm[0]))
    side = int(round(2.80 * eye_dist))  # 眼上 0.90 + 眼下 1.90，兼顾头顶留白与下巴留白
    cx = (eye_c[0] + mouth_c[0]) / 2.0
    y1 = int(round(eye_c[1] - 0.90 * eye_dist))
    x1 = int(round(cx - side / 2.0))
    x1 = max(0, min(x1, w - side)) if side < w else 0
    y1 = max(0, min(y1, h - side)) if side < h else 0
    side = min(side, w - x1, h - y1)
    return (x1, y1, x1 + side, y1 + side)


def find_face_box(photo, box=None, pad_bottom: int = 10, tight: bool = True):
    """静态照片一次性检测人脸；tight=True 时用 YuNet 5 点关键点取紧致正脸方框。"""
    # Windows 中文路径兼容：cv2.imread 不支持非 ASCII 路径，改走 imdecode
    buf = np.fromfile(str(photo), dtype=np.uint8)
    im = cv2.imdecode(buf, cv2.IMREAD_COLOR) if buf.size else None
    if im is None:
        raise ValueError(f"照片无法解析（请上传 PNG/JPG/WebP）：{photo}")
    h, w = im.shape[:2]
    landmarks = None
    if box is not None:
        x1, y1, x2, y2 = [int(v) for v in box]
    else:
        det = default_model_dir() / "face_detection_yunet_2023mar.onnx"
        if det.exists():
            # 固定长边 ≤640 再检测，坐标按比例映射回原图；结果按照片内容 sha256 缓存，
            # 保证同一张照片跨进程永远使用同一人脸框/关键点（确定性，不受 ONNX 线程调度影响）
            import hashlib, json
            cache = default_model_dir() / "face_boxes.json"
            key = hashlib.sha256(Path(photo).read_bytes()).hexdigest()[:20] + f"_{pad_bottom}_tight{int(tight)}v2"
            cached = {}
            if cache.exists():
                try:
                    cached = json.loads(cache.read_text(encoding="utf-8"))
                except Exception:
                    cached = {}
            entry = cached.get(key)
            if entry and len(entry) in (4, 14):
                x1, y1, x2, y2 = [int(v) for v in entry[:4]]
                if len(entry) == 14:
                    landmarks = np.array(entry[4:], dtype=np.float32).reshape(5, 2)
                log.info("命中人脸框缓存：%s（tight=%s）", (x1, y1, x2, y2), tight)
            else:
                scale = min(1.0, 640.0 / max(w, h))
                small = cv2.resize(im, (int(w * scale), int(h * scale))) if scale < 1.0 else im
                detector = cv2.FaceDetectorYN_create(str(det), "", (small.shape[1], small.shape[0]),
                                                     score_threshold=0.45, nms_threshold=0.3, top_k=5000)
                _, faces = detector.detect(small)
                if faces is None or len(faces) == 0:
                    raise ValueError("未检测到正面人脸，请换一张清晰正面照或用 box 参数手工指定人脸框")
                best = max(faces, key=lambda r: r[2] * r[3])
                x, y, fw, fh = [float(v) / scale for v in best[:4]]
                x1, y1, x2, y2 = int(x), int(y), int(x + fw), int(y + fh)
                landmarks = (best[4:14].reshape(5, 2) / scale).astype(np.float32)
                entry = [x1, y1, x2, y2] + [round(float(v), 2) for v in landmarks.reshape(-1)]
                cached[key] = entry
                try:
                    cache.write_text(json.dumps(cached, ensure_ascii=False, indent=2), encoding="utf-8")
                except OSError:
                    log.warning("人脸框缓存目录只读，跳过落盘")
            if tight and landmarks is not None:
                raw_box = (x1, y1, x2, y2)
                x1, y1, x2, y2 = _tight_box_from_landmarks(landmarks, w, h)
                log.info("YuNet 5 点紧致正脸框：%s / 原检测框 %s", (x1, y1, x2, y2), raw_box)
        else:
            # 无检测权重时的确定性兜底：正面照中央偏上取 56% 宽度方框
            log.warning("YuNet 人脸检测权重缺失，改用正面照中心框")
            side = int(min(w, h) * 0.56)
            x1, y1 = (w - side) // 2, int(h * 0.12)
            x2, y2 = x1 + side, y1 + side
    # 手工框或非紧致模式：小幅下扩并横向居中扩成正方形，保住下巴
    if box is not None or not tight or landmarks is None:
        fh = y2 - y1
        y2 = min(h, y2 + pad_bottom + int(fh * 0.05))
        cx = (x1 + x2) / 2.0
        side = max(y2 - y1, int((x2 - x1) * 1.10))
        x1 = max(0, int(cx - side / 2))
        x2 = min(w, x1 + side)
        x1 = max(0, x2 - side)
        side = min(x2 - x1, y2 - y1)
        y2 = y1 + side
        x2 = x1 + side
    else:
        side = min(x2 - x1, y2 - y1)
    if side < 32:
        raise ValueError("人脸区域过小，请上传更清晰的正面照片")
    log.info("人脸框已定位：(%d,%d,%d,%d) / 照片 %dx%d", x1, y1, x2, y2, w, h)
    return im, (x1, y1, x2, y2)


def load_session(model_path=None, providers=None):
    """加载 ONNX 推理会话（默认 CPUExecutionProvider）。"""
    mp = Path(model_path) if model_path else default_model_dir() / "wav2lip.onnx"
    if not mp.exists():
        raise ValueError(f"Wav2Lip 模型不存在：{mp}（请设置 VP_LIPSYNC_MODEL_DIR 或下载到用户目录）")
    so = ort.SessionOptions()
    so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    session = ort.InferenceSession(str(mp), sess_options=so, providers=providers or ["CPUExecutionProvider"])
    log.info("Wav2Lip ONNX 已加载：%s / 输入 %s", mp.name, [i.name for i in session.get_inputs()])
    return session


def ellipse_alpha(shape, cx: float = 0.5, cy: float = 0.73,
                  rx: float = 0.34, ry: float = 0.24, soft: float = 0.10):
    """以嘴为中心的椭圆软边羽化：只替换口周，保住脸颊与下颌轮廓，消除水平接缝。"""
    hh, ww = shape[:2]
    yy, xx = np.mgrid[0:hh, 0:ww].astype(np.float32)
    yy /= hh
    xx /= ww
    d = np.sqrt(((xx - cx) / rx) ** 2 + ((yy - cy) / ry) ** 2)
    a = np.clip((1.0 + soft - d) / (2.0 * soft), 0.0, 1.0)
    return a.astype(np.float32)[:, :, None]


def _match_color(face, pred, alpha):
    """Lab 色度匹配：把重绘区域 a/b 均值拉向原图，抑制 Wav2Lip 唇部紫黑偏色。"""
    f_lab = cv2.cvtColor(face, cv2.COLOR_BGR2LAB).astype(np.float32)
    p_lab = cv2.cvtColor(pred, cv2.COLOR_BGR2LAB).astype(np.float32)
    mask = alpha[:, :, 0] > 0.05
    if int(mask.sum()) < 10:
        return pred
    for ch, strength in ((1, 0.70), (2, 0.70)):
        delta = float(f_lab[:, :, ch][mask].mean() - p_lab[:, :, ch][mask].mean())
        p_lab[:, :, ch] = np.clip(p_lab[:, :, ch] + delta * strength, 0, 255)
    # 亮度只校正 25%，保留牙齿/唇缘对比度
    delta_l = float(f_lab[:, :, 0][mask].mean() - p_lab[:, :, 0][mask].mean())
    p_lab[:, :, 0] = np.clip(p_lab[:, :, 0] + delta_l * 0.25, 0, 255)
    return cv2.cvtColor(p_lab.astype(np.uint8), cv2.COLOR_LAB2BGR)


def _sharpen(img, amount: float = 0.35, sigma: float = 1.2):
    """轻量 unsharp mask，提升口唇边缘清晰度（避免过度锐化产生噪点）。"""
    blur = cv2.GaussianBlur(img, (0, 0), sigma)
    return cv2.addWeighted(img, 1.0 + amount, blur, -amount, 0)


def _compose_frame(pred, face, alpha, o, base_canvas, face_out, paste_x, paste_y, out_w, out_h):
    """把 Wav2Lip 96×96 预测还原并贴回整头画布，得到实际写入的 BGR 帧。

    阶段 27：自适应门控评分与主循环共用这一条渲染路径，确保「量的是真正要增强的帧」，
    不另写近似公式（避免校验与渲染走不同代码路径导致门控失真）。
    """
    pred = cv2.resize(pred, (face.shape[1], face.shape[0]), interpolation=cv2.INTER_CUBIC)
    # 画质修复：先 Lab 色度匹配抑制紫黑，再轻度锐化提升口唇边缘清晰度
    if o["color_match"]:
        pred = _match_color(face, pred, alpha)
    if o["sharpness"] > 0:
        pred = _sharpen(pred, o["sharpness"])
    # 羽化混合：只替换口周区域，保真眼睛眼镜与脸颊下颌轮廓
    frame = (face.astype(np.float32) * (1.0 - alpha) + pred.astype(np.float32) * alpha).astype(np.uint8)
    if base_canvas is not None:
        # 整头保留：原头像底图 + 贴回重绘后的脸部（脸框边缘 alpha=0，等于原像素，无缝）
        canvas = base_canvas.copy()
        rf = cv2.resize(frame, face_out, interpolation=cv2.INTER_AREA)
        ey, ex = min(out_h, paste_y + rf.shape[0]), min(out_w, paste_x + rf.shape[1])
        canvas[paste_y:ey, paste_x:ex] = rf[:ey - paste_y, :ex - paste_x]
        return canvas
    return frame


def synth_talking_head(photo, audio, dst, options: dict = None, *, session=None, model_path=None) -> dict:
    """照片 + 老杨音频 → 真口型说话人视频（整脸，音频原样合入）。

    逐帧把 96×96 下半脸遮罩的参考帧与 16 帧 mel 窗口送进 Wav2Lip，
    把网络重绘的 96×96 嘴部贴回原照片，合成无声视频后与音频封装。
    """
    o = resolve_lipsync_options(options)
    photo_p, audio_p, out = Path(photo), Path(audio), Path(dst)
    if not photo_p.exists():
        raise ValueError(f"照片不存在：{photo_p}")
    if not audio_p.exists():
        raise ValueError(f"音频不存在：{audio_p}")
    if out.suffix.lower() != ".mp4":
        raise ValueError("口型视频仅支持 mp4 输出")
    out.parent.mkdir(parents=True, exist_ok=True)
    im, (x1, y1, x2, y2) = find_face_box(photo_p, o["box"], o["pad_bottom"], o["tight_box"])
    face = im[y1:y2, x1:x2]
    face_resized = cv2.resize(face, (o["img_size"], o["img_size"]), interpolation=cv2.INTER_AREA)
    # 构造 Wav2Lip 6 通道输入：下半遮罩 3 通道 + 完整 3 通道
    masked = face_resized.copy()
    masked[o["img_size"] // 2:, :] = 0
    img6 = np.concatenate((masked, face_resized), axis=2) / 255.0
    img_batch = np.transpose(img6[None, ...], (0, 3, 1, 2)).astype(np.float32)  # (1,6,96,96)
    # 贴合羽化：ellipse 只替换口周软边（无下颌接缝），linear 保留旧水平渐变
    if o["blend_mode"] == "ellipse":
        alpha = ellipse_alpha(face.shape)
    else:
        # 注意变量名不可与人脸框 y1 重名，否则回执 face_box 会被污染
        fy0, fy1 = int(face.shape[0] * 0.48), int(face.shape[0] * 0.56)
        alpha = np.zeros((face.shape[0], 1, 1), dtype=np.float32)
        alpha[fy0:fy1, :, :] = np.linspace(0.0, 1.0, fy1 - fy0, dtype=np.float32)[:, None, None]
        alpha[fy1:, :, :] = 1.0
    log.info("画质参数：羽化=%s / Lab色度匹配=%s / 锐化=%.2f",
             o["blend_mode"], o["color_match"], o["sharpness"])
    # 整头保留：以紧致脸框为中心外扩到 4.0×眼距（约 1.43×脸框），完整容纳发型/耳朵/下巴/肩部；
    # 口型推理仍用紧致框（96×96 内唇部像素充足），重绘结果贴回整头画布对应位置
    img_h, img_w = im.shape[:2]
    if o["full_head"]:
        head_side = min(int(round((x2 - x1) * 4.0 / 2.80)), img_w, img_h)
        hcx, hcy = (x1 + x2) // 2, (y1 + y2) // 2
        hx1 = max(0, min(hcx - head_side // 2, img_w - head_side))
        hy1 = max(0, min(hcy - head_side // 2, img_h - head_side))
        head = im[hy1:hy1 + head_side, hx1:hx1 + head_side]
        base_canvas = cv2.resize(head, (HEAD_CANVAS_SIZE, HEAD_CANVAS_SIZE), interpolation=cv2.INTER_AREA)
        k = HEAD_CANVAS_SIZE / float(head_side)
        face_out = (max(1, int(round((x2 - x1) * k))), max(1, int(round((y2 - y1) * k))))
        paste_x, paste_y = int(round((x1 - hx1) * k)), int(round((y1 - hy1) * k))
        out_w = out_h = HEAD_CANVAS_SIZE
        head_box = (hx1, hy1, hx1 + head_side, hy1 + head_side)
        log.info("整头画布：head_box=%s / 输出 %d×%d / 脸部贴回 %s @ (%d,%d)",
                 head_box, out_w, out_h, face_out, paste_x, paste_y)
    else:
        base_canvas = None
        face_out = None
        paste_x = paste_y = 0
        out_w, out_h = face.shape[1], face.shape[0]
        head_box = (x1, y1, x2, y2)

    # 面部细节增强延后在 preds 生成后决策（阶段 27）：先拿到真实渲染帧，再做清晰度门控
    wav = load_wav(audio_p, HP["sample_rate"])
    mel = melspectrogram(wav)
    fps = o["fps"]
    mel_chunks = mel_windows(mel, fps, o["mel_step"], o["mel_interp"])
    log.info("口型 mel 窗口：%d 帧 / 浮点插值=%s / 递推参考=%s / 时域平滑=%.2f",
             len(mel_chunks), o["mel_interp"], o["recurrent"], o["temporal_smooth"])
    sess = session if session is not None else load_session(model_path)
    tmp = out.with_name(f".{out.stem}.lipsync-tmp.mp4")
    silent = out.with_name(f".{out.stem}.silent-tmp.mp4")
    # 阶段26：先收集全部 96×96 预测再做零相位平滑，避免逐帧独立重绘导致的唇部抽动
    preds = []
    in_names = [i.name for i in sess.get_inputs()]
    half = o["img_size"] // 2
    prev_smooth = None
    for idx, chunk in enumerate(mel_chunks):
        if o["recurrent"] and prev_smooth is not None:
            # 递推参考：上半脸锁定原照片（保眼睛/眼镜/发型），下半脸承接上帧平滑后的预测
            ref_dyn = face_resized.copy()
            ref_dyn[half:, :] = prev_smooth[half:, :]
        else:
            ref_dyn = face_resized
        masked = ref_dyn.copy()
        masked[half:, :] = 0
        img6 = np.concatenate((masked, ref_dyn), axis=2) / 255.0
        img_batch = np.transpose(img6[None, ...], (0, 3, 1, 2)).astype(np.float32)  # (1,6,96,96)
        mel_batch = chunk[None, None, :, :].astype(np.float32)  # (1,1,80,16)，与 ONNX mel 签名一致
        pred = sess.run(None, {in_names[0]: mel_batch, in_names[1]: img_batch})[0][0]  # (3,96,96)
        pred = np.clip(pred.transpose(1, 2, 0) * 255.0, 0, 255).astype(np.uint8)
        preds.append(pred)  # 原始预测留待序列级零相位平滑（无延迟输出）
        if o["recurrent"]:
            # 仅递推参考做因果 EMA，防止抖动在自回归链路里滚雪球
            pf = pred.astype(np.float32)
            prev_smooth = (0.55 * prev_smooth + 0.45 * pf) if prev_smooth is not None else pf
        if idx % 50 == 0:
            log.info("口型推理进度：%d / %d 帧", idx + 1, len(mel_chunks))
    # 零相位双向平滑只作用于下半脸（口周），上半脸逐帧保持原照片像素
    if o["temporal_smooth"] > 0 and len(preds) >= 3:
        roi = np.stack([p[half:] for p in preds]).astype(np.float32)
        sm = _zero_phase_smooth(roi, o["temporal_smooth"])
        preds = [np.concatenate((preds[i][:half], np.clip(sm[i], 0, 255).astype(np.uint8)), axis=0)
                 for i in range(len(preds))]
        log.info("零相位时域平滑完成：%d 帧 / 强度 %.2f", len(preds), o["temporal_smooth"])
    # 面部细节增强（阶段 24 + 阶段 27 自适应门控）：在真实渲染帧上决策，再决定是否加载 GFPGAN
    from viralpipe import enhance as _enh  # 延迟导入，未启用增强时不增加内存占用
    enh_session = None
    enh_mask = None
    enh_info = {"backend": "none", "mode": o["enhance_mode"], "strength": o["enhance_strength"],
                "model": None, "sec_per_frame": 0.0, "adaptive": None}
    if o["enhance"] != "none":
        enh_model_path = _enh.resolve_model_path(o["enhance_model"])
        # 口周 ROI / 椭圆作用域按脸部贴回区域换算到输出坐标（整头模式脸不居中满幅）
        if base_canvas is not None:
            mcx = (paste_x + face_out[0] * 0.51) / out_w
            mcy = (paste_y + face_out[1] * 0.706) / out_h
            mrx = face_out[0] * 0.38 / out_w
            mry = face_out[1] * 0.26 / out_h
        else:
            mcx, mcy, mrx, mry = 0.50, 0.69, 0.36, 0.26
        mouth_roi = (int((mcx - mrx) * out_w), int((mcy - mry) * out_h),
                     int((mcx + mrx) * out_w), int((mcy + mry) * out_h))
        if o["adaptive"]:
            gate = {k[len("adaptive_"):]: o[k] for k in o if k.startswith("adaptive_")}
            idxs = _enh.sample_indices(len(preds), o["adaptive_samples"])
            # 走同一条 _compose_frame 渲染路径取样评分，确保门控量的是真正要增强的帧
            sample_scores = [_enh.frame_sharpness(
                _compose_frame(preds[i], face, alpha, o, base_canvas, face_out,
                               paste_x, paste_y, out_w, out_h), roi=mouth_roi) for i in idxs]
            decision = _enh.decide_enhance(sample_scores, gate, base_strength=o["enhance_strength"],
                                           backend=o["enhance"], face_px=min(face.shape[:2]))
            decision["sampled_frames"] = len(idxs)
            decision["roi"] = list(mouth_roi)
            enh_info["adaptive"] = decision
            enh_info["strength"] = decision["strength"]
            log.info("自适应增强门控：采样 %d 帧 / 启用=%s / 理由=%s / 强度=%.3f",
                     len(idxs), decision["enabled"], decision["reason"], decision["strength"])
        else:
            decision = {"enabled": True, "reason": "adaptive_disabled", "forced": o["enhance"] == "gfpgan"}
        if decision["enabled"]:
            if enh_model_path.exists():
                enh_session = _enh.load_session(o["enhance_model"])
                enh_info.update(backend="gfpgan", model=enh_model_path.name)
                enh_mask = _enh.mouth_mask((out_h, out_w), mcx, mcy, mrx, mry, 0.25)
                log.info("面部细节增强已启用：GFPGAN %s / 模式=%s / 强度=%.2f",
                         enh_model_path.name, o["enhance_mode"], enh_info["strength"])
            elif o["enhance"] == "gfpgan":
                raise ValueError(f"GFPGAN 权重不存在：{enh_model_path}（可设 enhance=none 关闭或 VP_ENHANCE_MODEL 指定）")
            else:
                log.warning("未找到 GFPGAN 权重（%s），auto 模式降级为不增强", enh_model_path)
    fourcc = cv2.VideoWriter_fourcc(*"mp4v")
    writer = cv2.VideoWriter(str(silent), fourcc, fps, (out_w, out_h))
    if not writer.isOpened():
        raise ValueError("无法初始化临时视频写入器")
    try:
        enh_secs = 0.0  # 仅统计增强耗时，写进回执便于评估 CPU 成本
        for idx, pred in enumerate(preds):
            # 与自适应门控评分共用同一条渲染路径，确保决策与实际帧完全一致
            final = _compose_frame(pred, face, alpha, o, base_canvas, face_out,
                                   paste_x, paste_y, out_w, out_h)
            if enh_session is not None:
                # GFPGAN 增强每帧输出：detail 只叠高频细节不动唇形（默认），blend 口周融脸
                import time  # 仅用于统计增强耗时
                t_enh = time.perf_counter()
                final = _enh.enhance_frame(final, enh_session, mode=o["enhance_mode"],
                                           strength=enh_info["strength"], mask=enh_mask)
                enh_secs += time.perf_counter() - t_enh
            writer.write(final)
        if enh_session is not None:
            enh_info["sec_per_frame"] = round(enh_secs / max(1, len(preds)), 3)
            enh_info["frames"] = len(preds)
            log.info("面部增强完成：%d 帧 / 平均 %.3fs 每帧", len(preds), enh_info["sec_per_frame"])
    finally:
        writer.release()  # 异常路径也必须释放句柄，否则 Windows 临时目录删不掉
    # 把原音频按视频长度截齐并封装为 H.264 + AAC
    cmd = [_ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y",
           "-i", str(silent), "-i", str(audio_p), "-map", "0:v:0", "-map", "1:a:0",
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
           "-c:a", "aac", "-shortest", "-movflags", "+faststart", str(tmp)]
    try:
        proc = subprocess.run(cmd, capture_output=True, check=False)
    finally:
        silent.unlink(missing_ok=True)
    if proc.returncode != 0 or not tmp.exists():
        tmp.unlink(missing_ok=True)
        raise ValueError(f"口型视频封装失败：{proc.stderr.decode('utf-8', 'replace')[-300:]}")
    from viralpipe.mastering import duration_of
    dur = duration_of(tmp)
    tmp.replace(out)
    # 唇部客观自检：输出嘴部 ROI 与音频包络的相关性、最佳延迟、帧间抖动（阶段26 缺陷回流）
    if base_canvas is not None:
        mx1 = paste_x + int(face_out[0] * 0.40)
        my1 = paste_y + int(face_out[1] * 0.60)
        mx2 = paste_x + int(face_out[0] * 0.62)
        my2 = paste_y + int(face_out[1] * 0.78)
        mouth_box = (mx1, my1, mx2, my2)
    else:
        mouth_box = (int(out_w * 0.38), int(out_h * 0.60), int(out_w * 0.62), int(out_h * 0.78))
    sync = mouth_sync_metrics(out, audio_p, mouth_box=mouth_box, fps=fps)
    log.info("真口型说话人视频完成：%s（%d 帧 / %.2fs / 唇音相关=%s 延迟=%s帧 抖动=%s）",
             out.name, len(mel_chunks), dur, sync.get("corr"), sync.get("lag_frames"), sync.get("motion"))
    return {"schema": LIPSYNC_SCHEMA, "kind": "lipsync", "frames": len(mel_chunks),
            "duration_sec": dur, "face_box": [x1, y1, x2, y2], "head_box": list(head_box),
            "out_size": [out_w, out_h], "fps": fps, "enhance": enh_info, "mouth_sync": sync,
            "options": o, "model": "wav2lip.onnx", "output": str(out), "ok": True}


def _mask_png(path: Path, size: int, shape: str) -> None:
    """生成圆角/圆形 alpha 蒙版（白=可见，透明=裁掉）。"""
    mask = Image.new("L", (size, size), 0)
    d = ImageDraw.Draw(mask)
    if shape == "circle":
        d.ellipse((0, 0, size - 1, size - 1), fill=255)
    else:
        d.rounded_rectangle((0, 0, size - 1, size - 1), radius=int(size * 0.16), fill=255)
    mask.save(path)


def overlay_lipsync(video, photo, dst=None, options: dict = None, *,
                    audio=None, model_path=None, session=None) -> dict:
    """把真口型说话人视频按角落叠加到主视频（保留主视频字幕与原音轨）。

    :param video: 已成片 mp4（底部字幕 + 旁白，音轨即老杨说话音频）
    :param photo: 用户正面照片
    :param dst: 输出 mp4；None 时覆盖原视频（临时件验收后替换）
    :param audio: 可选独立音频路径（缺省从 video 抽音轨，与字幕严格同源）
    """
    o = resolve_lipsync_options(options)
    v, ph = Path(video), Path(photo)
    if not v.exists() or not ph.exists():
        raise ValueError(f"视频或照片不存在：{v} / {ph}")
    out = Path(dst) if dst else v
    if out.suffix.lower() != ".mp4":
        raise ValueError("仅支持 mp4 输出")
    from viralpipe.mastering import duration_of
    dur = duration_of(v)
    with tempfile.TemporaryDirectory(prefix="vplipsync_") as td:
        td = Path(td)
        # 1) 从主视频抽 16kHz 单声道 wav 作为口型驱动（与字幕/旁白同源）
        wav = td / "drive.wav"
        src_audio = Path(audio) if audio else v
        subprocess.run([_ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y",
                        "-i", str(src_audio), "-vn", "-ac", "1", "-ar", "16000", str(wav)],
                       check=True, capture_output=True)
        # 2) 生成真口型说话人视频
        talk = td / "talk.mp4"
        info = synth_talking_head(ph, wav, talk, options=o, model_path=model_path, session=session)
        # 3) 圆角蒙版 + 角落叠加，音频原样拷贝
        # 读取主视频分辨率，卡片边长按短边比例算精确像素（确定性，规避滤镜表达式兼容差异）
        cap = cv2.VideoCapture(str(v))
        main_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
        main_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        cap.release()
        if main_w <= 0 or main_h <= 0:
            raise ValueError(f"无法读取主视频分辨率：{v}")
        edge = int(round(min(main_w, main_h) * o["size_ratio"]))
        edge -= edge % 2  # yuv420p 要求偶数边长
        edge = max(16, min(edge, min(main_w, main_h) - 4))
        margin = int(round(min(main_w, main_h) * o["margin_ratio"]))
        size = 512
        mask = td / "mask.png"
        _mask_png(mask, size, o["shape"])
        x = max(0, margin if "left" in o["corner"] else main_w - edge - margin)
        y = max(0, margin if "top" in o["corner"] else main_h - edge - margin)
        log.info("头像卡片：%d×%d @ (%d,%d) / 主视频 %dx%d", edge, edge, x, y, main_w, main_h)
        tmp = out.with_name(f".{out.stem}.lipsync-overlay-tmp.mp4")
        cmd = [_ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y",
               "-i", str(v), "-i", str(talk), "-i", str(mask),
               "-filter_complex",
               f"[1:v]scale={size}:{size}:flags=lanczos[t];"
               f"[t][2:v]alphamerge[rgba];"
               f"[rgba]scale={edge}:{edge}:flags=lanczos[av];"
               f"[0:v][av]overlay={x}:{y}:shortest=0:eof_action=repeat:format=auto[v]",
               "-map", "[v]", "-map", "0:a:0", "-c:v", "libx264", "-preset", "veryfast",
               "-crf", "18", "-c:a", "copy", "-movflags", "+faststart", str(tmp)]
        proc = subprocess.run(cmd, capture_output=True, check=False)
        if proc.returncode != 0 or not tmp.exists() or tmp.stat().st_size == 0:
            tmp.unlink(missing_ok=True)
            raise ValueError(f"真口型角落叠加失败：{proc.stderr.decode('utf-8', 'replace')[-300:]}")
        out_dur = duration_of(tmp)
        if abs(out_dur - dur) > 0.3:
            tmp.unlink(missing_ok=True)
            raise ValueError(f"成品时长 {out_dur}s 与原片 {dur}s 偏差超过 0.3s")
        # 成片音轨门禁（2026-12-31 缺陷回流）：不再把 -c:a copy 当成「一定有声音」，实测通过后才替换成品
        from viralpipe.audio_check import assert_audio_ok
        audio_qc = assert_audio_ok(tmp)
        tmp.replace(out)
    rec = {"schema": LIPSYNC_SCHEMA, "kind": "lipsync_overlay", "check": "照片真口型角落出镜",
           "audio_qc": {"ok": audio_qc["ok"], "codec": audio_qc["stream"]["codec"],
                        "mean_db": audio_qc["level"]["mean_db"], "max_db": audio_qc["level"]["max_db"],
                        "silence_ratio": audio_qc["silence"]["ratio"],
                        "sync_delta_sec": audio_qc["sync_delta_sec"]},
           "src": str(v), "photo": str(ph), "dst": str(out), "options": o,
           "duration_sec": dur, "frames": info["frames"], "fps": o["fps"],
           "model": info["model"], "face_box": info["face_box"],
           "head_box": info.get("head_box"), "out_size": info.get("out_size"),
           "enhance": info.get("enhance"), "mouth_sync": info.get("mouth_sync"),
           "card": {"size": edge, "x": x, "y": y, "main": [main_w, main_h]},
           "checks": {"face_detected": True, "mel_aligned": True, "audio_copied": True,
                      "duration_ok": True}, "errors": [], "warnings": [], "ok": True}
    log.info("真口型角落叠加完成：%s（%d 帧 / 音轨原样 / PASS）", out.name, info["frames"])
    return rec


def format_report(report: dict) -> str:
    """把真口型回执渲染成人类可读纯文本。"""
    o = report.get("options", {})
    ad = (report.get("enhance") or {}).get("adaptive")  # 阶段 27 自适应门控决策（可选）
    return "\n".join([
        "viralpipe 照片真口型角落出镜回执",
        f"schema: {report.get('schema', LIPSYNC_SCHEMA)}",
        f"  模型: {report.get('model')}（音频梅尔谱驱动，非能量包络）",
        f"  原视频: {report.get('src')}（{report.get('duration_sec')}s）",
        f"  照片: {report.get('photo')}",
        f"  成品: {report.get('dst')}",
        f"  角落/形状/帧率: {o.get('corner')} / {o.get('shape')} / {report.get('fps')}fps",
        f"  头像卡片: {report.get('card', {}).get('size')}px @ ({report.get('card', {}).get('x')},{report.get('card', {}).get('y')}) / 主视频 {report.get('card', {}).get('main')}",
        f"  画质: 羽化={o.get('blend_mode')} / Lab色度匹配={o.get('color_match')} / 锐化={o.get('sharpness')} / 紧致框={o.get('tight_box')} / 整头保留={o.get('full_head')}",
        f"  面部增强: {report.get('enhance', {}).get('backend')} / 模式={report.get('enhance', {}).get('mode')} / 强度={report.get('enhance', {}).get('strength')} / 权重={report.get('enhance', {}).get('model')} / 单帧={report.get('enhance', {}).get('sec_per_frame')}s",
        *([f"  自适应门控: 理由={ad.get('reason')} / 清晰度中位数={ad.get('median')} / 启用={ad.get('enabled')} / 采样={ad.get('samples')}帧"] if ad else []),
        f"  人脸框: {report.get('face_box')} / 整头框: {report.get('head_box')} / 口型帧数: {report.get('frames')}",
        f"  时序稳定: 递推参考={o.get('recurrent')} / 零相位平滑={o.get('temporal_smooth')} / mel插值={o.get('mel_interp')}",
        f"  唇音实测: 相关性={report.get('mouth_sync', {}).get('corr')} / 延迟={report.get('mouth_sync', {}).get('lag_frames')}帧 / 抖动={report.get('mouth_sync', {}).get('motion')}",
        *[f"  {k}: {'OK' if val else 'FAIL'}" for k, val in report.get("checks", {}).items()],
        "结论: PASS" if report.get("ok") else "结论: FAIL",
    ])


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
