# -*- coding: utf-8 -*-
"""分场响度与底噪保护门（阶段 30，backlog 落地）：把「整片 -14 LUFS 合格但某一镜突然炸耳 / 底噪被拉爆」变成可测量、可拦截、可补救的指标。

背景（2026-12-31/2027-01-01 雷达二十一查、二十二查）：
- 三层质量门禁第二层 qc.py 除集成响度外，还测**每场响度与 2–5kHz 刺耳度**；
  整片 -14 LUFS 是平均值，会掩盖单场过响、相邻镜头忽大忽小的问题。
- sdf-short-drama 逐镜响度对齐把「相邻镜头最大跳变」压到 8.9dB，并明确取舍：
  **宁可保留一点音量差，也不把环境底噪拉爆 30dB**。

本模块提供四项实测 + 一项受限增益规划：
1. 逐场 EBU R128 实测（ffmpeg loudnorm 只测不渲，取 input_i / input_tp / input_lra / input_thresh）；
2. 2–5kHz 频段相对能量（numpy rfft 逐 20ms 帧加权求和，抓齿音刺耳度）；
3. 底噪估计（相对发声参考 -20dB 的非发声帧 RMS 中位数 dBFS，防为拉齐响度把底噪推高）；
4. 相邻场次响度跳变门（warn 5.0dB / error 8.9dB）与单场偏离目标门；
5. plan_scene_gains：按目标响度给每场增益建议，同时被「上限 max_gain_up_db」与
   「底噪保护线 max_noise_floor_db」双重截断，写清 clamped_by 与调整后预测值。

输入支持两种形态（统一归一成 {name, path, start, end}）：
- 多段音频文件列表（如 seg_00.mp3 … seg_09.mp3，每段即一场）；
- 单个成片/音频文件 + scenes 时间窗（时长列表 / [start, end] 列表 / dict 列表）。

设计约束：逐行注释、多日志输出、禁用 os 库（全走 pathlib/subprocess）、
零新增第三方依赖（numpy 已在 lipsync/readcheck 链路使用，缺失时自动降级不崩）。
"""
from __future__ import annotations

import json  # 时间窗参数可内联 JSON 解析
import logging  # 多日志输出，便于无人值守排查
import math  # dB/线性幅值换算与分位数插值
import re  # loudnorm 输出 JSON 块抽取
import subprocess  # 调 ffmpeg 测量响度与解码 PCM
import sys  # 大小端字节序判断
from array import array  # 16k 单声道 int16 PCM 容器
from datetime import datetime  # 回执审计时间
from pathlib import Path  # 全部文件操作走 pathlib，禁用 os 库

# 复用 narration 的 ffmpeg 探测（内置二进制优先，兜底系统 PATH）
from viralpipe.narration import _ffmpeg_exe

# 统一日志格式：与各模块保持一致
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("viralpipe.scene_audio")

# 回执协议版本（可证伪审计）
SCENE_AUDIO_SCHEMA = "viralpipe.scene_audio/1.0"

# 分场响度、刺耳度、底噪与跳变的阈值集（社区惯例参考值，非平台官方强制标准）
SCENE_LIMITS = {
    "target_lufs": -14.0,              # 单场目标集成响度（LUFS，与 mastering 对齐）
    "warn_scene_deviation_lu": 2.0,    # 单场偏离目标超过此值报警告
    "max_scene_deviation_lu": 4.0,     # 单场偏离目标超过此值报错误
    "warn_jump_db": 5.0,               # 相邻场次响度跳变警告线（dB）
    "max_jump_db": 8.9,                # 相邻场次响度跳变硬线（dB，借鉴 sdf-short-drama）
    "warn_harsh_ratio_db": -11.0,      # 2–5kHz 相对全频能量警告线（dB）
    "max_harsh_ratio_db": -8.0,        # 2–5kHz 相对全频能量硬线（dB）
    "warn_noise_floor_db": -48.0,      # 底噪中位数警告线（dBFS）
    "max_noise_floor_db": -42.0,       # 底噪中位数硬线（dBFS）
    "max_gain_up_db": 6.0,             # 单场最大上调增益（dB，底噪保护）
    "min_gain_down_db": -12.0,         # 单场最大下调增益（dB）
    "noise_margin_db": 1.0,            # 增益规划给底噪留的安全余量（dB）
    "min_scene_sec": 0.4,              # 单场最短时长（秒，短于此时 loudnorm 测不准）
    "frame_ms": 20.0,                  # 频谱/底噪分析帧长（毫秒）
    "harsh_low_hz": 2000.0,            # 刺耳度频带下界（Hz）
    "harsh_high_hz": 5000.0,           # 刺耳度频带上界（Hz）
}

# 每个阈值键的合法区间（下界, 上界）；越界/未知键直接 ValueError，不静默回退
_LIMIT_RANGES = {
    "target_lufs": (-40.0, 0.0),
    "warn_scene_deviation_lu": (0.1, 15.0),
    "max_scene_deviation_lu": (0.1, 20.0),
    "warn_jump_db": (0.5, 30.0),
    "max_jump_db": (1.0, 40.0),
    "warn_harsh_ratio_db": (-40.0, 0.0),
    "max_harsh_ratio_db": (-40.0, 0.0),
    "warn_noise_floor_db": (-90.0, -10.0),
    "max_noise_floor_db": (-90.0, -10.0),
    "max_gain_up_db": (0.0, 20.0),
    "min_gain_down_db": (-30.0, 0.0),
    "noise_margin_db": (0.0, 6.0),
    "min_scene_sec": (0.05, 10.0),
    "frame_ms": (5.0, 100.0),
    "harsh_low_hz": (100.0, 7000.0),
    "harsh_high_hz": (200.0, 7900.0),
}

# loudnorm 输出 JSON：形如 "input_i" : "-14.79"，末尾大括号块
_JSON_BLOCK_RE = re.compile(r"\{[^{}]*\"input_i\"[^{}]*\}", re.S)
_NUM_RE = re.compile(r"\"(input_i|input_tp|input_lra|input_thresh)\"\s*:\s*\"?(-?\d+(?:\.\d+)?|-inf|inf)\"?")
_SAMPLE_RATE = 16000  # 与 narration._decode_pcm 一致的 16k 单声道口径


def resolve_limits(overrides: dict | None = None) -> dict:
    """合并默认阈值与显式覆盖，逐键做类型与区间校验。"""
    lim = dict(SCENE_LIMITS)  # 拷贝默认值避免调用方污染全局
    if not overrides:
        return lim
    if not isinstance(overrides, dict):
        raise ValueError("分场响度阈值覆盖必须是 dict")
    for key, val in overrides.items():
        if key not in lim:
            raise ValueError(f"未知分场响度阈值键：{key}")
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            raise ValueError(f"阈值 {key} 必须是数值，收到 {type(val).__name__}")
        num = float(val)
        low, high = _LIMIT_RANGES[key]
        if not math.isfinite(num) or not (low <= num <= high):
            raise ValueError(f"阈值 {key}={num} 超出合法区间 [{low}, {high}]")
        lim[key] = num
    if lim["warn_scene_deviation_lu"] >= lim["max_scene_deviation_lu"]:
        raise ValueError("warn_scene_deviation_lu 必须小于 max_scene_deviation_lu")
    if lim["warn_jump_db"] >= lim["max_jump_db"]:
        raise ValueError("warn_jump_db 必须小于 max_jump_db")
    if lim["warn_harsh_ratio_db"] >= lim["max_harsh_ratio_db"]:
        raise ValueError("warn_harsh_ratio_db 必须小于 max_harsh_ratio_db")
    if lim["warn_noise_floor_db"] >= lim["max_noise_floor_db"]:
        raise ValueError("warn_noise_floor_db 必须小于 max_noise_floor_db")
    if lim["harsh_low_hz"] >= lim["harsh_high_hz"]:
        raise ValueError("harsh_low_hz 必须小于 harsh_high_hz")
    return lim


def _to_db(rms: float) -> float:
    """线性 RMS 转 dBFS；零幅值返回 -120dB 防止 log10(0)。"""
    if rms <= 0.0:
        return -120.0
    return 20.0 * math.log10(rms)


def _parse_loudnorm(stderr: str) -> dict:
    """从 ffmpeg loudnorm print_format=json 输出解析实测输入指标。"""
    m = _JSON_BLOCK_RE.search(stderr or "")
    if not m:
        return {}
    out = {}
    for key, val in _NUM_RE.findall(m.group(0)):
        out[key] = None if val in ("-inf", "inf") else float(val)
    return out


def _measure_loudness(path: Path, start: float | None, end: float | None,
                      limits: dict) -> dict:
    """对单场做一次只测不渲的 EBU R128 loudnorm，取 input_i/tp/lra/thresh。"""
    cmd = [_ffmpeg_exe(), "-hide_banner", "-nostats"]
    if start is not None:
        cmd += ["-ss", f"{start:.3f}"]  # 输入侧快进到场次起点
    cmd += ["-i", str(path), "-vn"]     # 忽略视频流只测音频
    if end is not None and start is not None:
        cmd += ["-t", f"{max(0.01, end - start):.3f}"]  # 截齐场次时长
    af = "loudnorm=I={:.1f}:TP={:.1f}:LRA={:.1f}:print_format=json".format(
        limits["target_lufs"], -1.5, 11.0)
    cmd += ["-af", af, "-f", "null", "-"]  # 只测不产出文件
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, errors="replace", check=False)
    except OSError as e:  # ffmpeg 不存在
        raise ValueError(f"ffmpeg 调用失败：{e}") from e
    if proc.returncode != 0:
        raise ValueError(f"loudnorm 测量失败：{(proc.stderr or '')[-300:]}")
    parsed = _parse_loudnorm(proc.stderr or "")
    return {
        "lufs": parsed.get("input_i"),
        "true_peak_dbtp": parsed.get("input_tp"),
        "lra_lu": parsed.get("input_lra"),
        "threshold_lufs": parsed.get("input_thresh"),
    }


def _decode_scene_pcm(path: Path, start: float | None, end: float | None) -> tuple[array, int]:
    """解码单场为 16k 单声道 int16 PCM（复用 narration 的解码口径）。"""
    cmd = [_ffmpeg_exe(), "-v", "error"]
    if start is not None:
        cmd += ["-ss", f"{start:.3f}"]
    cmd += ["-i", str(path), "-vn"]
    if end is not None and start is not None:
        cmd += ["-t", f"{max(0.01, end - start):.3f}"]
    cmd += ["-ac", "1", "-ar", str(_SAMPLE_RATE), "-f", "s16le", "-"]
    try:
        proc = subprocess.run(cmd, capture_output=True, check=False)  # 裸 PCM 输出
    except OSError as e:
        raise ValueError(f"ffmpeg PCM 解码失败：{e}") from e
    if proc.returncode != 0 or not proc.stdout:
        raise ValueError(f"场次音频无法解码：{path.name}")
    samples = array("h")
    samples.frombytes(proc.stdout[: len(proc.stdout) // 2 * 2])  # 丢弃奇数字节
    if sys.byteorder == "big":  # 大端机转本机序
        samples.byteswap()
    return samples, _SAMPLE_RATE


def _analyze_band_and_floor(samples: array, sr: int, limits: dict) -> dict:
    """逐帧算 2–5kHz 相对能量与底噪；底噪只从静音帧统计，无静音段显式标不可测。

    关键取舍（借鉴 ffmpeg-skill「量不出来就写没量出来」）：若直接对全部帧取 RMS
    10 分位，连续语音/纯音会被误当成底噪（把 -17dB 信号报成底噪过高）。因此用
    **相对门**：取帧 RMS 90 分位作发声参考，低于它 20dB 的帧判为非发声帧，
    取这些帧的中位数作底噪；固定 -50dBFS 绝对门会漏掉被抬高的 -48~-42dBFS 底噪，
    相对门可同时覆盖干净 TTS 与带噪录音。非发声帧不足 5% 时写 None，绝不用语音
    电平伪造底噪，也不据此截断增益。
    """
    n = len(samples)
    hop = max(1, int(round(sr * limits["frame_ms"] / 1000.0)))  # 20ms 帧长
    frame_rms = []
    # 先按帧算 RMS（纯标准库，保证底噪估计不依赖 numpy）
    for i in range(0, n - hop + 1, hop):
        acc = 0
        for v in samples[i:i + hop]:
            acc += v * v
        frame_rms.append(math.sqrt(acc / float(hop)) / 32768.0)
    if not frame_rms:
        return {"noise_floor_db": None, "noise_floor_status": "no_frames",
                "harsh_ratio_db": None, "active_frames": 0}
    ordered = sorted(frame_rms)
    p90 = ordered[min(len(ordered) - 1, int(math.floor(0.90 * (len(ordered) - 1) + 0.5)))]
    quiet_gate = max(1e-6, p90 * 0.1)     # 相对 90 分位 -20dB：非发声帧
    active_gate = max(1e-6, p90 / 3.1623)  # 相对 90 分位 -10dB：用于刺耳度的真发声帧
    quiet = [r for r in frame_rms if r < quiet_gate]  # 仅非发声帧参与底噪统计
    if len(quiet) >= max(2, int(0.05 * len(frame_rms))):
        qs = sorted(quiet)
        mid = len(qs) // 2
        floor = qs[mid] if len(qs) % 2 else (qs[mid - 1] + qs[mid]) / 2.0
        noise_floor_db = round(_to_db(floor), 2)
        noise_status = "measured"
    else:
        noise_floor_db = None
        noise_status = "no_silence"  # 无静音段，底噪不可测，不伪造数值
    try:
        import numpy as np  # 仅在频谱分析时导入，缺依赖时只降级刺耳度
    except ImportError:
        log.warning("numpy 不可用，2–5kHz 刺耳度跳过（底噪门仍有效）")
        return {"noise_floor_db": noise_floor_db, "noise_floor_status": noise_status,
                "harsh_ratio_db": None,
                "active_frames": sum(1 for r in frame_rms if r > active_gate)}
    # 仅用发声帧加权，避免安静段白噪声主导频带比
    active_e, active_h = 0.0, 0.0
    win = np.hanning(hop)
    freqs = np.fft.rfftfreq(hop, 1.0 / float(sr))
    band = (freqs >= limits["harsh_low_hz"]) & (freqs <= limits["harsh_high_hz"])
    for i in range(0, n - hop + 1, hop):
        rms = frame_rms[i // hop]
        if rms <= active_gate:  # 静音/底噪帧跳过频带比
            continue
        spec = np.fft.rfft(np.asarray(samples[i:i + hop], dtype=np.float64) / 32768.0 * win)
        power = float(np.sum(np.abs(spec) ** 2))
        if power <= 0.0:
            continue
        active_e += power
        active_h += float(np.sum(np.abs(spec[band]) ** 2))
    harsh_ratio_db = round(10.0 * math.log10(active_h / active_e), 2) if active_e > 0 else None
    return {"noise_floor_db": noise_floor_db, "noise_floor_status": noise_status,
            "harsh_ratio_db": harsh_ratio_db,
            "active_frames": sum(1 for r in frame_rms if r > active_gate)}


def normalize_scenes(scenes, *, single_file=None) -> list[dict]:
    """把多形态输入归一成 [{name, path, start, end}]，显式校验时间窗合法性。

    支持：① 路径列表（每段一文件）；② dict 列表（path/file + start/end/duration）；
    ③ single_file + 时长列表 / [start,end] 列表 / 仅含 start/end 的 dict 列表。
    """
    if scenes is None or (isinstance(scenes, (list, tuple)) and len(scenes) == 0):
        raise ValueError("分场列表不能为空")
    if isinstance(scenes, (str, Path)):
        scenes = [scenes]
    if not isinstance(scenes, (list, tuple)):
        raise ValueError("scenes 必须是列表或单个路径")
    single = Path(single_file).resolve() if single_file is not None else None
    if single is not None and not single.exists():
        raise ValueError(f"分场源文件不存在：{single}")
    out = []
    for idx, item in enumerate(scenes):
        if isinstance(item, dict):
            raw = item.get("path") or item.get("file") or item.get("audio")
            p = Path(raw if raw else single) if (raw or single) else None
            name = str(item.get("name") or (p.name if p else f"scene_{idx:02d}"))
            start = item.get("start")
            end = item.get("end")
            dur = item.get("duration") or item.get("duration_sec")
        elif isinstance(item, (list, tuple)) and len(item) == 2 and single is not None:
            p, name = single, f"{single.stem}_{idx:02d}"
            start, end, dur = float(item[0]), float(item[1]), None
        elif isinstance(item, (int, float)) and not isinstance(item, bool) and single is not None:
            p, name = single, f"{single.stem}_{idx:02d}"
            start = out[-1]["end"] if out else 0.0
            dur, end = float(item), start + float(item)
        elif isinstance(item, (str, Path)):
            p = Path(item)
            name = p.name
            start = end = dur = None
        else:
            raise ValueError(f"第 {idx} 个分场描述无法识别：{item!r}")
        if p is None or not p.exists():
            raise ValueError(f"第 {idx} 个分场音频不存在：{p}")
        p = p.resolve()
        if dur is not None:
            if start is None:
                start = out[-1]["end"] if out else 0.0
            end = float(start) + float(dur)
        if start is not None:
            start = float(start)
            if start < 0:
                raise ValueError(f"分场 {name} 起点为负：{start}")
        if end is not None:
            end = float(end)
            if start is None:
                raise ValueError(f"分场 {name} 给了 end 但缺 start")
            if end <= start:
                raise ValueError(f"分场 {name} 时间窗非法：[{start}, {end}]")
        if out and start is not None and out[-1]["end"] is not None and start < out[-1]["end"] - 1e-6:
            raise ValueError(f"分场 {name} 与上一场时间窗重叠：{start} < {out[-1]['end']}")
        out.append({"name": name, "path": p, "start": start, "end": end})
    return out


def _measure_one(scene: dict, limits: dict) -> dict:
    """对单场跑响度 + 频谱底噪测量，返回结构化指标行。"""
    path, start, end = scene["path"], scene["start"], scene["end"]
    lv = _measure_loudness(path, start, end, limits)
    samples, sr = _decode_scene_pcm(path, start, end)
    if not samples:
        raise ValueError(f"分场无采样数据：{scene['name']}")
    band = _analyze_band_and_floor(samples, sr, limits)
    duration = round(len(samples) / float(sr), 3)
    row = {
        "name": scene["name"],
        "source": str(path),
        "start": start,
        "end": end,
        "duration_sec": duration,
        "lufs": lv["lufs"],
        "true_peak_dbtp": lv["true_peak_dbtp"],
        "lra_lu": lv["lra_lu"],
        "threshold_lufs": lv["threshold_lufs"],
        "noise_floor_db": band["noise_floor_db"],
        "noise_floor_status": band["noise_floor_status"],
        "harsh_ratio_db": band["harsh_ratio_db"],
        "active_frames": band["active_frames"],
    }
    log.info("分场实测 %s: %.2fs LUFS=%s TP=%s 底噪=%s 2-5k=%s",
             row["name"], duration, row["lufs"], row["true_peak_dbtp"],
             row["noise_floor_db"], row["harsh_ratio_db"])
    return row


def plan_scene_gains(rows: list[dict], limits: dict | None = None) -> list[dict]:
    """按目标响度算每场增益，同时受「底噪保护线」与「最大上调」双重截断。

    核心取舍（借鉴 sdf-short-drama）：宁可保留一点音量差，也不把底噪拉爆。
    """
    lim = resolve_limits(limits)
    plan = []
    for row in rows:
        lufs = row.get("lufs")
        floor = row.get("noise_floor_db")
        if lufs is None:
            plan.append({"name": row["name"], "planned_gain_db": 0.0,
                         "projected_lufs": None, "projected_noise_floor_db": floor,
                         "clamped_by": "loudness_unmeasurable"})
            continue
        gain = lim["target_lufs"] - float(lufs)  # 需要的增益（正=提亮，负=压低）
        clamped_by = None
        if gain > lim["max_gain_up_db"]:
            gain = lim["max_gain_up_db"]
            clamped_by = "max_gain_up_db"
        if gain < lim["min_gain_down_db"]:
            gain = lim["min_gain_down_db"]
            clamped_by = "min_gain_down_db"
        if floor is not None and gain > 0:
            # 提增益会同等抬高底噪；越过保护线则截断，保住底噪宁留音量差
            ceiling = lim["max_noise_floor_db"] - lim["noise_margin_db"] - float(floor)
            if ceiling < gain:
                gain = max(0.0, ceiling)
                clamped_by = "noise_floor_protection"
        gain = round(gain, 2)
        plan.append({
            "name": row["name"],
            "planned_gain_db": gain,
            "projected_lufs": round(float(lufs) + gain, 2),
            "projected_noise_floor_db": (None if floor is None else round(float(floor) + gain, 2)),
            "clamped_by": clamped_by,
        })
    return plan


def _findings(rows: list[dict], jumps: list[dict], gain_plan: list[dict],
              limits: dict) -> tuple[list[dict], list[dict]]:
    """把实测行转成硬错误与警告两级问题清单（含跳变、刺耳度、底噪、增益受限）。"""
    errors, warnings = [], []
    by_name = {p["name"]: p for p in gain_plan}
    for row in rows:
        name = row["name"]
        if row["duration_sec"] < limits["min_scene_sec"]:
            errors.append({"code": "scene_too_short", "severity": "error",
                           "detail": f"{name} 时长 {row['duration_sec']:.2f}s 低于 {limits['min_scene_sec']:.2f}s，响度测量不可靠"})
            continue
        lufs = row["lufs"]
        if lufs is None:
            errors.append({"code": "scene_loudness_unmeasurable", "severity": "error",
                           "detail": f"{name} loudnorm 未测出 LUFS（可能过短或接近纯静音）"})
            continue
        dev = abs(float(lufs) - limits["target_lufs"])
        if dev > limits["max_scene_deviation_lu"]:
            errors.append({"code": "scene_deviation_high", "severity": "error",
                           "detail": f"{name} 响度 {lufs:.2f} LUFS 偏离目标 {limits['target_lufs']:.1f} 达 {dev:.2f} LU"})
        elif dev > limits["warn_scene_deviation_lu"]:
            warnings.append({"code": "scene_deviation_warn", "severity": "warning",
                             "detail": f"{name} 响度 {lufs:.2f} LUFS 偏离目标 {dev:.2f} LU"})
        harsh = row["harsh_ratio_db"]
        if harsh is not None:
            if harsh > limits["max_harsh_ratio_db"]:
                errors.append({"code": "scene_harsh_high", "severity": "error",
                               "detail": f"{name} 2–5kHz 相对能量 {harsh:.2f}dB 超硬线 {limits['max_harsh_ratio_db']:.1f}dB（齿音刺耳）"})
            elif harsh > limits["warn_harsh_ratio_db"]:
                warnings.append({"code": "scene_harsh_warn", "severity": "warning",
                                 "detail": f"{name} 2–5kHz 相对能量 {harsh:.2f}dB 超警告线 {limits['warn_harsh_ratio_db']:.1f}dB"})
        floor = row["noise_floor_db"]
        if floor is not None:
            if floor > limits["max_noise_floor_db"]:
                errors.append({"code": "scene_noise_floor_high", "severity": "error",
                               "detail": f"{name} 底噪中位数 {floor:.2f}dBFS 超硬线 {limits['max_noise_floor_db']:.1f}dBFS"})
            elif floor > limits["warn_noise_floor_db"]:
                warnings.append({"code": "scene_noise_floor_warn", "severity": "warning",
                                 "detail": f"{name} 底噪中位数 {floor:.2f}dBFS 超警告线 {limits['warn_noise_floor_db']:.1f}dBFS"})
        plan = by_name.get(name, {})
        if plan.get("clamped_by") == "noise_floor_protection":
            warnings.append({"code": "scene_gain_limited_by_noise", "severity": "warning",
                             "detail": f"{name} 为保底噪把增益截断到 {plan['planned_gain_db']:+.2f}dB，宁留音量差不拉爆底噪"})
        elif plan.get("clamped_by") == "max_gain_up_db":
            warnings.append({"code": "scene_gain_capped", "severity": "warning",
                             "detail": f"{name} 上调增益达 {limits['max_gain_up_db']:.1f}dB 上限，需先降底噪再归一"})
    for jump in jumps:
        j = jump["jump_db"]
        if j > limits["max_jump_db"]:
            errors.append({"code": "scene_jump_high", "severity": "error",
                           "detail": f"{jump['from']} → {jump['to']} 相邻响度跳变 {j:.2f}dB 超硬线 {limits['max_jump_db']:.1f}dB"})
        elif j > limits["warn_jump_db"]:
            warnings.append({"code": "scene_jump_warn", "severity": "warning",
                             "detail": f"{jump['from']} → {jump['to']} 相邻响度跳变 {j:.2f}dB 超警告线 {limits['warn_jump_db']:.1f}dB"})
    return errors, warnings


def check_scene_audio(scenes, *, single_file=None, limits: dict | None = None,
                      strict: bool = False) -> dict:
    """分场响度与底噪保护总入口：实测每场 → 算跳变 → 规划受限增益 → 出结构化回执。"""
    lim = resolve_limits(limits)
    norm = normalize_scenes(scenes, single_file=single_file)
    log.info("分场响度质检开始：%d 场，目标 %.1f LUFS", len(norm), lim["target_lufs"])
    rows, bad = [], []
    for i, sc in enumerate(norm):
        try:
            rows.append(_measure_one(sc, lim))
        except ValueError as e:  # 单场解码失败留占位，不丢场次
            log.error("分场 %d 测量失败：%s", i, e)
            bad.append({"code": "scene_unreadable", "severity": "error",
                        "detail": f"{sc['name']}：{e}"})
    jumps = []
    for a, b in zip(rows, rows[1:]):
        if a["lufs"] is None or b["lufs"] is None:
            continue
        j = round(abs(float(b["lufs"]) - float(a["lufs"])), 2)
        jumps.append({"from": a["name"], "to": b["name"], "jump_db": j})
    gain_plan = plan_scene_gains(rows, lim)
    errors, warnings = _findings(rows, jumps, gain_plan, lim)
    errors = bad + errors
    ok = not errors and (not strict or not warnings)
    rec = {
        "schema": SCENE_AUDIO_SCHEMA,
        "check": "分场响度与底噪保护",
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "tool_version": "viralpipe",
        "limits": lim,
        "strict": bool(strict),
        "scene_count": len(norm),
        "measured_count": len(rows),
        "scenes": rows,
        "jumps": jumps,
        "gain_plan": gain_plan,
        "errors": errors,
        "warnings": warnings,
        "ok": ok,
        "all_ok": ok,
        "summary": {
            "scene_count": len(norm),
            "error_count": len(errors),
            "warning_count": len(warnings),
            "max_jump_db": max((j["jump_db"] for j in jumps), default=None),
            "min_noise_floor_db": min((r["noise_floor_db"] for r in rows
                                       if r["noise_floor_db"] is not None), default=None),
            "gain_limited_count": sum(1 for p in gain_plan if p["clamped_by"] == "noise_floor_protection"),
        },
    }
    log.info("分场响度质检结论：%s（错误 %d / 警告 %d / 最大跳变 %s dB）",
             "PASS" if ok else "FAIL", len(errors), len(warnings), rec["summary"]["max_jump_db"])
    return rec


def format_report(rec: dict) -> str:
    """把分场响度回执渲染成可读纯文本（含逐场指标、跳变与受限增益规划）。"""
    lim = rec["limits"]
    lines = [
        "分场响度与底噪保护报告",
        "结论: " + ("PASS" if rec["ok"] else "FAIL"),
        "场次: %d（实测 %d） | 目标: %.1f LUFS | 跳变硬线: %.1f dB | 底噪硬线: %.1f dBFS" % (
            rec["scene_count"], rec["measured_count"], lim["target_lufs"],
            lim["max_jump_db"], lim["max_noise_floor_db"]),
        "逐场实测:",
    ]
    plan_map = {p["name"]: p for p in rec.get("gain_plan", [])}
    for r in rec["scenes"]:
        lufs = "N/A" if r["lufs"] is None else f"{r['lufs']:.2f}"
        harsh = "N/A" if r["harsh_ratio_db"] is None else f"{r['harsh_ratio_db']:.2f}"
        p = plan_map.get(r["name"], {})
        g = p.get("planned_gain_db", 0.0)
        note = f" [增益截断:{p['clamped_by']}]" if p.get("clamped_by") else ""
        floor = "N/A(无静音段)" if r["noise_floor_db"] is None else "%.2f dBFS" % r["noise_floor_db"]
        lines.append("  - %s: %.2fs | LUFS %s | 底噪 %s | 2-5k %s dB | 建议增益 %+.2f dB%s" % (
            r["name"], r["duration_sec"], lufs, floor, harsh, g, note))
    if rec["jumps"]:
        lines.append("相邻跳变: " + ", ".join(
            "%s→%s %.2fdB" % (j["from"], j["to"], j["jump_db"]) for j in rec["jumps"]))
    for sev, bucket in (("错误", "errors"), ("警告", "warnings")):
        items = rec.get(bucket) or []
        lines.append(f"{sev} ({len(items)}):")
        for it in items:
            lines.append("  - [%s] %s" % (it["code"], it["detail"]))
    return "\n".join(lines)


def dump_report(rec: dict, out, *, as_json: bool = False) -> Path:
    """把回执落盘：.json 写结构化数据，其余写可读文本报告。"""
    p = Path(out)
    p.parent.mkdir(parents=True, exist_ok=True)
    if as_json or p.suffix.lower() == ".json":
        p.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
    else:
        p.write_text(format_report(rec) + "\n", encoding="utf-8")
    log.info("分场响度报告已写入：%s", p)
    return p


def run_scene_audio_qc(files=None, *, single_file=None, scenes=None,
                       limits: dict | None = None, strict: bool = False) -> dict:
    """CLI/流水线友好入口：files 多段文件 或 single_file+scenes 时间窗二选一。"""
    if files is not None:
        if isinstance(files, (str, Path)):
            files = [files]
        if not isinstance(files, (list, tuple)) or not files:
            raise ValueError("files 必须是非空路径列表")
        return check_scene_audio(list(files), limits=limits, strict=strict)
    if single_file is None:
        raise ValueError("须提供 files（多段音频）或 single_file + scenes（单文件时间窗）")
    spec = scenes if scenes is not None else []
    if isinstance(spec, str):
        try:
            spec = json.loads(spec)
        except ValueError as e:
            raise ValueError(f"scenes JSON 解析失败：{e}") from e
    return check_scene_audio(spec, single_file=single_file, limits=limits, strict=strict)
