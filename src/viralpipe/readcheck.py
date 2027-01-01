# -*- coding: utf-8 -*-
"""帧级 readcheck 门禁：双画幅文字框碰撞/边缘越界 + 空白/冻结/闪烁/重复帧检测（阶段 29）。

借鉴 2026-12 竞品雷达二十二查的可证伪硬阈值：
- doorlessai/explainer-video `core/render/readcheck.mjs`：双画幅强制闸门，文字距边 ≥14px、
  任意两文字框交叠占较小框面积 ≤32%、灰度标准差 ≥4.5、帧间运动差 ≥1.2；
  且「文字必须走受控绘制 API 才会被投影纳入检查」——绕过 API 即放弃 QA 保护。
- yqyq-ai/takecheck：冻结帧（pHash 汉明距离 ≤3 持续超 200ms）、空白帧（平均亮度 <16 或 >240）、
  5 帧窗口闪烁（亮度峰峰值 >35%）、重复帧 >1%、验收即代码（exit 0/1/2）。
- zz8011/beiming-engine `qa.intentional`：意图豁免台账（freeze/blank/flash + 起止 + 理由），
  让「有意为之的静止/黑场」合法化，而不是靠调宽阈值糊过去；缺理由的豁免一律不生效。
- 社区实操教训：烧录字幕时先裁掉字幕带再做冻结帧检测，否则字幕变化会掩盖画面冻结。

本模块与 draw 的受控绘制 API 配合：draw_cover/draw_steps/draw_pitfalls 接受 `boxes` 收集器，
用真实 d.textbbox 记录每个文字框，readcheck 再对这些框做双画幅越界/碰撞几何判定；
对成片则经 ffmpeg 解码灰度缩略帧做流式/抽样帧级测量，零浏览器零显卡零新增依赖。

设计约束：逐行注释、多日志、禁用 os 库做文件操作（仅 pathlib/subprocess）、零密钥。
"""
from __future__ import annotations

import json  # 报告与豁免台账序列化
import logging  # 多日志输出，便于无人值守排查
import re  # 解析 ffmpeg -i 头信息（无需 ffprobe）
import subprocess  # 调用 ffmpeg 解码帧与探测规格
from pathlib import Path  # 全部文件操作走 pathlib，禁用 os 库

# 统一日志格式：与各模块保持一致
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("viralpipe.readcheck")

# 回执协议版本（字段语义变化时递增，便于下游按版本解析）
READCHECK_SCHEMA = "viralpipe.readcheck/1.0"

# 可证伪帧级阈值集：全部来自公开项目实测口径，可显式覆盖且逐键校验
READCHECK_METRICS = {
    "min_edge_margin": 14.0,          # 文字框距画布边缘最小像素（explainer-video）
    "max_text_overlap_ratio": 0.32,   # 两文字框交叠面积 / 较小框面积上限（explainer-video）
    "min_pixel_std": 4.5,             # 灰度标准差下限，低于判空白屏（explainer-video）
    "min_luma": 16.0,                 # 平均亮度下限（takecheck）
    "max_luma": 240.0,                # 平均亮度上限（takecheck）
    "min_motion_diff": 1.2,           # 相邻帧平均绝对差下限，低于判冻结（explainer-video）
    "frozen_max_ms": 200.0,           # 冻结允许最长毫秒数，超过判失败（takecheck 默认 200ms）
    "blank_max_frames": 0,            # 允许空白帧数上限（takecheck 默认 0）
    "flicker_max_ratio": 0.35,        # 5 帧窗口亮度峰峰值 / 255 上限（takecheck）
    "flicker_window": 5,              # 闪烁检测滑动窗口帧数（takecheck）
    "duplicate_max_ratio": 0.01,      # 非相邻重复帧占比上限（takecheck）
    "phash_hamming": 3,               # 8x8 pHash 汉明距离 ≤3 视作重复帧（takecheck）
    "analysis_width": 160,            # 帧级解码缩略宽度（保持长宽比，控制内存与耗时）
    "max_frames": 600,                # 长片最大抽样帧数（超出自动按比例降采样 fps）
    "subtitle_band_ratio": 0.0,       # 冻结检测前裁掉底部字幕带比例（0=不裁）
}

# 豁免台账允许的 kind（与 beiming-engine 对齐，语义明确不靠调宽阈值）
_EXEMPT_KINDS = frozenset({"overlap", "edge", "out_of_canvas", "freeze", "blank", "flicker", "duplicate"})
# 死帧判据：相邻帧平均绝对差 ≤1e-4（解码后像素实质不变，区别于低运动静态讲解页）
_DEAD_MOTION_EPS = 1e-4
# 运动阈值参考分辨率：explainer-video 的 min_motion_diff=1.2 是 1920 宽实测口径，
# 缩略分析必须按宽度线性折算，否则 160 宽下字幕变化会被误判为冻结
_MOTION_REF_WIDTH = 1920.0
# 阈值键的合法区间（None 表示仅要求 >0）
# 元组 (下界, 上界)：下界 None 表示必须 >0；数值下界表示含 0（如允许 0 帧空白）
_METRIC_RANGES = {
    "min_edge_margin": (None, None),
    "max_text_overlap_ratio": (0.0, 1.0),
    "min_pixel_std": (None, None),
    "min_luma": (0.0, 255.0),
    "max_luma": (0.0, 255.0),
    "min_motion_diff": (None, None),
    "frozen_max_ms": (None, None),
    "blank_max_frames": (0.0, None),
    "flicker_max_ratio": (0.0, 1.0),
    "flicker_window": (2.0, None),
    "duplicate_max_ratio": (0.0, 1.0),
    "phash_hamming": (0.0, 64.0),
    "analysis_width": (16.0, 2048.0),
    "max_frames": (10.0, 100000.0),
    "subtitle_band_ratio": (0.0, 0.5),
}


def _log_issue(errors: list, warnings: list, severity: str, code: str,
               subject: str, detail: str) -> None:
    """统一登记问题并打对应级别日志（错误 ERROR / 警告 WARNING）。"""
    item = {"severity": severity, "code": code, "subject": subject, "detail": detail}
    (errors if severity == "error" else warnings).append(item)
    if severity == "error":
        log.error("READCHECK FAIL [%s] %s: %s", code, subject, detail)
    else:
        log.warning("READCHECK WARN [%s] %s: %s", code, subject, detail)


def resolve_metrics(overrides: dict | None = None) -> dict:
    """合并阈值覆盖并逐键校验，非法键/越界一律 ValueError 不静默回退。"""
    metrics = dict(READCHECK_METRICS)  # 默认阈值打底
    for key, val in (overrides or {}).items():
        if key not in _METRIC_RANGES:
            raise ValueError(f"未知帧级阈值键：{key}")
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            raise ValueError(f"阈值必须为数值：{key}={val!r}")
        num = float(val)
        lo, hi = _METRIC_RANGES[key]
        if (lo is None and num <= 0) or (lo is not None and num < lo) \
                or (hi is not None and num > hi):
            raise ValueError(f"阈值越界：{key}={num}，允许 [{'0' if lo == 0 else '>0'}, {hi}]")
        metrics[key] = num
    if metrics["min_luma"] >= metrics["max_luma"]:
        raise ValueError("min_luma 必须小于 max_luma")
    if metrics["flicker_window"] != int(metrics["flicker_window"]):
        raise ValueError("flicker_window 必须为整数")
    return metrics


def normalize_intentional(intentional) -> list[dict]:
    """归一化意图豁免台账：每条必须有合法 kind、非空 reason，否则拒绝生效。"""
    if not intentional:
        return []
    items = intentional if isinstance(intentional, list) else [intentional]
    out = []
    for raw in items:
        if not isinstance(raw, dict):
            raise ValueError(f"豁免条目必须是 dict：{raw!r}")
        kind = str(raw.get("kind", "")).strip()
        if kind not in _EXEMPT_KINDS:
            raise ValueError(f"未知豁免类型 kind={kind!r}，允许 {sorted(_EXEMPT_KINDS)}")
        reason = str(raw.get("reason", "")).strip()
        if not reason:
            raise ValueError("意图豁免必须写明非空 reason，禁止无理由调宽阈值")
        item = {"kind": kind, "reason": reason}
        for key in ("names", "name", "from", "to"):
            if key in raw and raw[key] is not None:
                item[key] = raw[key]
        out.append(item)
    return out


def _exempted(exemptions: list[dict], kind: str, *, names: tuple = (), t: float = 0.0) -> bool:
    """判断当前问题是否被意图豁免台账精确覆盖（按名称对或时间区间）。"""
    for ex in exemptions:
        if ex["kind"] != kind:
            continue
        if kind in ("overlap", "edge", "out_of_canvas"):
            want = set(ex.get("names") or ([ex["name"]] if ex.get("name") else []))
            if want and want.issubset(set(names)):
                return True
        else:
            lo = float(ex.get("from", 0.0))
            hi = float(ex.get("to", float("inf")))
            if lo <= t <= hi:
                return True
    return False


def normalize_boxes(boxes) -> list[dict]:
    """把受控绘制 API 收集的文字框归一成 {name,x0,y0,x1,y1} 列表并校验坐标。

    支持三种输入：
    - [{"name": "cover_title", "x0": .., "y0": .., "x1": .., "y1": ..}, ...]
    - {"cover_title": (x0, y0, x1, y1), ...}
    - [("cover_title", (x0, y0, x1, y1)), ...]
    """
    if isinstance(boxes, dict):
        raw = [{"name": k, "bbox": v} for k, v in boxes.items()]
    else:
        raw = list(boxes or [])
    out = []
    for item in raw:
        if isinstance(item, dict) and "name" in item and "x0" in item:
            name = str(item["name"])
            if not all(k in item for k in ("y0", "x1", "y1")):
                raise ValueError(f"文字框缺少必需坐标键：{item!r}")
            coords = (item["x0"], item["y0"], item["x1"], item["y1"])
        elif isinstance(item, dict) and "name" in item and "bbox" in item:
            name = str(item["name"])
            coords = tuple(item["bbox"])
        elif isinstance(item, (tuple, list)) and len(item) == 2:
            name, coords = str(item[0]), tuple(item[1])
        else:
            raise ValueError(f"文字框格式不支持：{item!r}")
        if len(coords) != 4:
            raise ValueError(f"文字框必须含 4 个坐标：{name}={coords!r}")
        nums = tuple(float(v) for v in coords)
        if all(v == v for v in nums) and nums[2] > nums[0] and nums[3] > nums[1]:
            out.append({"name": name, "x0": nums[0], "y0": nums[1],
                        "x1": nums[2], "y1": nums[3]})
        else:
            raise ValueError(f"文字框坐标非法（需 x1>x0 且 y1>y0）：{name}={coords!r}")
    return out


def _overlap_ratio(a: dict, b: dict) -> float:
    """计算两框交叠面积占较小框面积的比例（explainer-video 口径）。"""
    iw = max(0.0, min(a["x1"], b["x1"]) - max(a["x0"], b["x0"]))
    ih = max(0.0, min(a["y1"], b["y1"]) - max(a["y0"], b["y0"]))
    if iw <= 0 or ih <= 0:
        return 0.0
    area_a = (a["x1"] - a["x0"]) * (a["y1"] - a["y0"])
    area_b = (b["x1"] - b["x0"]) * (b["y1"] - b["y0"])
    return (iw * ih) / min(area_a, area_b)


def check_text_boxes(boxes, width: int, height: int, metrics: dict | None = None,
                     intentional=None) -> dict:
    """双画幅文字框几何检查：边缘安全距离、出画布、两两碰撞（含意图豁免台账）。"""
    m = resolve_metrics(metrics)
    ex = normalize_intentional(intentional)
    norm = normalize_boxes(boxes)
    errors, warnings, overlaps = [], [], []
    for b in norm:
        margin = min(b["x0"], b["y0"], width - b["x1"], height - b["y1"])
        out_canvas = b["x0"] < 0 or b["y0"] < 0 or b["x1"] > width or b["y1"] > height
        # 出画布先判（更严重），再判距边不足
        if out_canvas:
            if not _exempted(ex, "out_of_canvas", names=(b["name"],)):
                _log_issue(errors, warnings, "error", "text_box_out_of_canvas", b["name"],
                           f"文字框越出 {width}x{height} 画布："
                           f"({b['x0']:.1f},{b['y0']:.1f},{b['x1']:.1f},{b['y1']:.1f})")
        elif margin < m["min_edge_margin"] - 1e-6:
            if not _exempted(ex, "edge", names=(b["name"],)):
                _log_issue(errors, warnings, "error", "text_edge_margin", b["name"],
                           f"文字距边 {margin:.1f}px < {m['min_edge_margin']:.1f}px"
                           f"（{width}x{height} 画幅）")
    # 两两碰撞：以较小框面积为分母，超过比例上限判失败
    for i in range(len(norm)):
        for j in range(i + 1, len(norm)):
            ratio = _overlap_ratio(norm[i], norm[j])
            if ratio <= 0:
                continue
            pair = (norm[i]["name"], norm[j]["name"])
            overlaps.append({"names": list(pair), "ratio": round(ratio, 4)})
            if ratio > m["max_text_overlap_ratio"] + 1e-9:
                if not _exempted(ex, "overlap", names=pair):
                    _log_issue(errors, warnings, "error", "text_box_overlap",
                               f"{pair[0]} vs {pair[1]}",
                               f"交叠占比 {ratio:.3f} > {m['max_text_overlap_ratio']:.3f}"
                               f"（{width}x{height} 画幅）")
    log.info("文字框 readcheck：%dx%d 框数=%d 错误=%d 警告=%d",
             width, height, len(norm), len(errors), len(warnings))
    return {"errors": errors, "warnings": warnings, "checked": len(norm),
            "overlap_pairs": overlaps, "size": [width, height],
            "checks": {"text_boxes_ok": not errors},
            "all_ok": not errors}


def _phash(gray) -> int:
    """8x8 DCT 感知哈希（纯 numpy，无 scipy 依赖）：返回 64 位整数。"""
    import numpy as np  # 延迟导入，仅帧级检查需要

    small = np.asarray(gray, dtype=np.float32).reshape(8, 8)  # 调用方已缩到 8x8
    # 构造 8x8 DCT-II 基矩阵，取低频 8x8 系数
    k = np.arange(8, dtype=np.float32)[:, None]
    n = np.arange(8, dtype=np.float32)[None, :]
    basis = np.cos(np.pi * (2 * n + 1) * k / 16.0)
    basis[0] *= 1.0 / np.sqrt(2.0)
    coeff = basis @ small @ basis.T
    med = float(np.median(coeff[1:]))  # 排除 DC 分量取中位数做二值化
    bits = (coeff > med).flatten()
    val = 0
    for bit in bits:
        val = (val << 1) | (1 if bit else 0)
    return val


def _resize_gray(gray, w: int, h: int):
    """把灰度帧缩放到指定尺寸（优先 PIL，缺 Pillow 时 numpy 最近邻兜底）。"""
    import numpy as np  # 延迟导入，仅帧级检查需要
    try:
        from PIL import Image
        return np.asarray(Image.fromarray(gray).resize((w, h), Image.Resampling.BILINEAR),
                          dtype=np.uint8)
    except ImportError:  # 理论不会触发（Pillow 是核心依赖），保留兜底
        import numpy as np
        ys = (np.arange(h) * gray.shape[0] // h).clip(0, gray.shape[0] - 1)
        xs = (np.arange(w) * gray.shape[1] // w).clip(0, gray.shape[1] - 1)
        return gray[np.ix_(ys, xs)]


def frame_stats(frame) -> dict:
    """单帧灰度统计：平均亮度、灰度标准差、8x8 pHash。"""
    import numpy as np  # 延迟导入

    gray = frame.convert("L") if hasattr(frame, "convert") else np.asarray(frame)
    arr = np.asarray(gray, dtype=np.uint8)
    if arr.ndim == 3:  # 兼容 RGB 输入
        arr = arr.mean(axis=2).astype(np.uint8)
    return {"mean_luma": round(float(arr.mean()), 3),
            "pixel_std": round(float(arr.std()), 3),
            "phash": _phash(_resize_gray(arr, 8, 8))}


def _stretch_ranges(flags: list[bool]) -> list[tuple[int, int]]:
    """把逐帧布尔标记合并成连续区间 [start, end]（闭区间下标）。"""
    spans, start = [], None
    for i, flag in enumerate(flags + [False]):
        if flag and start is None:
            start = i
        elif not flag and start is not None:
            spans.append((start, i - 1))
            start = None
    return spans


def analyze_frames(frames, fps: float = 24.0, metrics: dict | None = None,
                   intentional=None) -> dict:
    """帧序列质检：空白帧 / 冻结段 / 闪烁窗口 / 重复帧，全部给实测数字。

    :param frames: 灰度 uint8 二维数组（或 PIL Image）的可迭代序列
    :param fps: 帧序列采样帧率（用于把帧数折算成秒）
    :param metrics: resolve_metrics 兼容的阈值覆盖
    :param intentional: 意图豁免台账（kind=freeze/blank/flicker/duplicate + from/to + reason）
    """
    import numpy as np  # 延迟导入

    m = resolve_metrics(metrics)
    ex = normalize_intentional(intentional)
    if fps <= 0:
        raise ValueError(f"fps 必须 > 0：{fps}")
    errors, warnings = [], []
    stats = []
    for raw in frames:
        gray = raw.convert("L") if hasattr(raw, "convert") else np.asarray(raw)
        arr = np.asarray(gray, dtype=np.uint8)
        if arr.ndim == 3:
            arr = arr.mean(axis=2).astype(np.uint8)
        stats.append({"mean_luma": round(float(arr.mean()), 3),
                      "pixel_std": round(float(arr.std()), 3),
                      "phash": _phash(_resize_gray(arr, 8, 8))})
    n = len(stats)
    if n == 0:
        _log_issue(errors, warnings, "error", "frame_readcheck_no_frames", "video",
                   "未解码到任何可检查帧")
        return {"errors": errors, "warnings": warnings, "frame_count": 0,
                "duration_sec": 0.0, "checks": {"frames_ok": False}, "all_ok": False,
                "stats": {"blank_frames": 0, "frozen_stretches": 0, "flicker_windows": 0,
                          "duplicate_ratio": 0.0}}

    # 1) 空白帧：灰度标准差过低，或亮度贴黑/贴白且画面近乎无纹理（白底黑字教程封面不误判）
    reason_flags = []
    for s in stats:
        low_std = s["pixel_std"] < m["min_pixel_std"]
        dark = s["mean_luma"] < m["min_luma"] and s["pixel_std"] < 10.0
        bright = s["mean_luma"] > m["max_luma"] and s["pixel_std"] < 10.0
        reason_flags.append(low_std or dark or bright)
    blank_flags = reason_flags
    blank_count = sum(blank_flags)
    if blank_count > m["blank_max_frames"]:
        spans = _stretch_ranges(blank_flags)
        for a, b in spans:
            t = (a + b) / 2 / fps  # 区间中点时刻（用于时间区间豁免）
            if _exempted(ex, "blank", t=t):
                continue
            s0 = stats[a]
            _log_issue(errors, warnings, "error", "frame_blank",
                       f"frames[{a}-{b}]",
                       f"空白帧 {b - a + 1} 帧（{a / fps:.2f}-{b / fps:.2f}s）："
                       f"std={s0['pixel_std']:.2f}（下限 {m['min_pixel_std']:.2f}）"
                       f" mean_luma={s0['mean_luma']:.2f}（允许 {m['min_luma']:.0f}-{m['max_luma']:.0f}）")

    # 2) 冻结段：帧间差按分析宽度折算到 1920 基准，死帧硬错、低运动静态讲解页警告
    diffs = [float(np.mean(np.abs(np.asarray(frames[i + 1], dtype=np.float32)
                                  - np.asarray(frames[i], dtype=np.float32))))
             if not hasattr(frames[i], "convert") else
             float(np.mean(np.abs(np.asarray(frames[i + 1].convert("L"), dtype=np.float32)
                                  - np.asarray(frames[i].convert("L"), dtype=np.float32))))
             for i in range(n - 1)]
    first_arr = frames[0].convert("L") if hasattr(frames[0], "convert") else np.asarray(frames[0])
    eff_motion = max(0.01, m["min_motion_diff"] * (np.asarray(first_arr).shape[1] / _MOTION_REF_WIDTH))
    freeze_flags = [d < eff_motion for d in diffs]
    frozen_spans = _stretch_ranges(freeze_flags)
    frozen_reported, static_reported = 0, 0
    for a, b in frozen_spans:
        # 连续 k 个低差意味着 k+1 帧内容几乎相同，持续时间 = (k+1)/fps
        dur_ms = (b - a + 2) / fps * 1000.0
        if dur_ms <= m["frozen_max_ms"]:
            continue
        t = (a + b + 1) / 2 / fps
        if _exempted(ex, "freeze", t=t):
            log.info("冻结/静态段被意图豁免：%.2f-%.2fs", a / fps, (b + 1) / fps)
            continue
        lo_diff = min(diffs[a:b + 1])
        detail = (f"持续 {dur_ms:.0f}ms（{a / fps:.2f}-{(b + 1) / fps:.2f}s）"
                  f" > {m['frozen_max_ms']:.0f}ms，帧间差={lo_diff:.4f}"
                  f" < 折算阈值 {eff_motion:.4f}（{m['min_motion_diff']:.2f}@1920px）")
        if lo_diff <= _DEAD_MOTION_EPS:
            frozen_reported += 1
            _log_issue(errors, warnings, "error", "frame_frozen",
                       f"frames[{a}-{b + 1}]", "画面死帧：" + detail)
        else:
            # 确定性教程常见形态：静态步骤页 + 打字机字幕，字幕像素变化非零但全画幅占比小
            static_reported += 1
            _log_issue(errors, warnings, "warning", "frame_static_long",
                       f"frames[{a}-{b + 1}]", "低运动静态讲解页（字幕仍有变化）：" + detail)

    # 3) 闪烁：窗口内亮度峰峰值 / 255 超过阈值
    win = int(m["flicker_window"])
    lumas = [s["mean_luma"] for s in stats]
    flicker_flags = [(max(lumas[i:i + win]) - min(lumas[i:i + win])) / 255.0
                     > m["flicker_max_ratio"] for i in range(max(0, n - win + 1))]
    flicker_reported = 0
    for a, b in _stretch_ranges(flicker_flags):
        t = (a + b) / 2 / fps
        if _exempted(ex, "flicker", t=t):
            continue
        flicker_reported += 1
        worst = max((max(lumas[i:i + win]) - min(lumas[i:i + win])) / 255.0
                    for i in range(a, b + 1))
        _log_issue(errors, warnings, "error", "frame_flicker",
                   f"frames[{a}-{b + win - 1}]",
                   f"亮度闪烁 {worst:.3f} > {m['flicker_max_ratio']:.3f}"
                   f"（{a / fps:.2f}-{(b + win - 1) / fps:.2f}s）")

    # 4) 重复帧：忽略相邻帧与空白帧后，pHash 汉明距离 ≤3 的重复占比
    dup = 0
    for i in range(n):
        if blank_flags[i]:
            continue
        for j in range(i + 2, n):
            if blank_flags[j]:
                continue
            ham = (stats[i]["phash"] ^ stats[j]["phash"]).bit_count()
            if ham <= m["phash_hamming"]:
                dup += 1
                break
    dup_ratio = dup / max(1, n)
    if dup_ratio > m["duplicate_max_ratio"]:
        if not _exempted(ex, "duplicate", t=0.0):
            _log_issue(errors, warnings, "warning", "frame_duplicate", "video",
                       f"重复帧占比 {dup_ratio:.3f} > {m['duplicate_max_ratio']:.3f}"
                       f"（pHash 汉明 ≤{m['phash_hamming']:.0f}）")

    summary = {
        "frame_count": n, "duration_sec": round(n / fps, 3), "fps": round(fps, 3),
        "blank_frames": blank_count, "frozen_stretches": frozen_reported,
        "static_stretches": static_reported, "effective_motion_threshold": round(eff_motion, 4),
        "flicker_windows": flicker_reported, "duplicate_ratio": round(dup_ratio, 4),
        "min_pixel_std": round(min(s["pixel_std"] for s in stats), 3),
        "mean_motion_diff": round(sum(diffs) / len(diffs), 3) if diffs else 0.0,
        "min_motion_diff": round(min(diffs), 3) if diffs else 0.0,
        "max_motion_diff": round(max(diffs), 3) if diffs else 0.0,
    }
    log.info("帧级 readcheck：帧=%d 空白=%d 死帧段=%d 静态段=%d 闪烁=%d 重复率=%.3f 错误=%d 警告=%d",
             n, blank_count, frozen_reported, static_reported, flicker_reported, dup_ratio,
             len(errors), len(warnings))
    return {"errors": errors, "warnings": warnings, "stats": summary,
            "checks": {"frames_ok": not errors}, "all_ok": not errors}


def _ffmpeg_exe() -> str:
    """取 ffmpeg 可执行路径：优先 imageio-ffmpeg 内置，兜底系统 PATH。"""
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:  # 未装 imageio-ffmpeg 时退回系统 ffmpeg
        log.warning("imageio-ffmpeg 不可用，回退系统 PATH 的 ffmpeg")
        return "ffmpeg"


def _probe_video(video: Path) -> dict:
    """用 ffmpeg -i 头信息探测视频宽高、帧率、时长（无需 ffprobe，异常归 ValueError）。"""
    p = subprocess.run([_ffmpeg_exe(), "-hide_banner", "-i", str(video)],
                       capture_output=True, text=True, errors="replace", check=False)
    info = p.stderr or ""
    line = ""
    for raw in info.splitlines():
        if "Video:" in raw and "Stream #" in raw and "->" not in raw:
            line = raw.strip()
            break
    if not line:
        raise ValueError(f"视频无可用画面流：{video}")
    wh = re.search(r"Video:.*?\b(\d{2,5})x(\d{2,5})\b", line)
    if not wh:
        raise ValueError(f"无法解析视频分辨率：{line}")
    w, h = int(wh.group(1)), int(wh.group(2))
    fr = re.search(r"\b(\d+(?:\.\d+)?)\s*fps\b", line)
    fps = float(fr.group(1)) if fr else 24.0
    if fps <= 0 or fps > 240:
        fps = 24.0
    dm = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", info)
    dur = (int(dm.group(1)) * 3600 + int(dm.group(2)) * 60 + float(dm.group(3))) if dm else 0.0
    return {"width": w, "height": h, "fps": fps, "duration": dur}


def check_video(video, metrics: dict | None = None, intentional=None,
                crop_subtitle_band: float | None = None) -> dict:
    """成片帧级 readcheck：ffmpeg 解码灰度缩略帧后逐项测量（零浏览器零显卡）。

    :param video: 成片 mp4 路径
    :param metrics: resolve_metrics 兼容的阈值覆盖
    :param intentional: 意图豁免台账
    :param crop_subtitle_band: 冻结检测前裁掉底部字幕带比例；None 取 metrics 设定
    """
    m = resolve_metrics(metrics)
    p = Path(video)
    if not p.exists():
        raise ValueError(f"视频文件不存在：{p}")
    info = _probe_video(p)
    # 长片按 max_frames 降采样 fps，保证内存与耗时可控；同时用实际采样 fps 做时间折算
    dur = info["duration"]
    sample_fps = min(info["fps"], m["max_frames"] / dur) if dur > 0 else info["fps"]
    sample_fps = max(1.0, min(sample_fps, info["fps"]))
    band = m["subtitle_band_ratio"] if crop_subtitle_band is None else float(crop_subtitle_band)
    if not 0 <= band < 0.5:
        raise ValueError(f"字幕带裁切比例必须在 [0, 0.5)：{band}")
    aw = min(int(m["analysis_width"]), info["width"])
    ah = max(2, round(info["height"] * aw / info["width"]) // 2 * 2)
    ch = max(2, int(ah * (1 - band)) // 2 * 2)
    # 滤镜链：先按宽度缩放、裁掉底部字幕带（若有）、转灰度、按采样 fps 抽帧
    vf = f"scale={aw}:{ah}"
    if ch < ah:
        vf += f",crop={aw}:{ch}:0:0"
    vf += f",format=gray,fps={sample_fps:.4f}"
    cmd = [_ffmpeg_exe(), "-v", "error", "-i", str(p), "-vf", vf, "-f", "rawvideo", "-"]
    try:
        out = subprocess.run(cmd, capture_output=True, check=True)
    except (OSError, subprocess.CalledProcessError) as e:
        raise ValueError(f"ffmpeg 帧解码失败：{p} ({e})") from e
    import numpy as np  # 延迟导入

    frame_bytes = aw * ch
    raw = out.stdout
    count = len(raw) // frame_bytes
    frames = [np.frombuffer(raw[i * frame_bytes:(i + 1) * frame_bytes],
                            dtype=np.uint8).reshape(ch, aw) for i in range(count)]
    log.info("帧级解码完成：%s 原=%dx%d@%.2ffps 分析=%dx%d@%.2ffps 帧=%d",
             p.name, info["width"], info["height"], info["fps"], aw, ch, sample_fps, count)
    rep = analyze_frames(frames, fps=sample_fps, metrics=m, intentional=intentional)
    rep["video"] = p.name
    rep["source"] = {**info, "analysis_size": [aw, ch], "analysis_fps": round(sample_fps, 3),
                     "subtitle_band_cropped": ch < ah}
    return rep


def run_readcheck(*, video=None, boxes=None, size="16:9", intentional=None,
                  metrics: dict | None = None, strict: bool = False,
                  crop_subtitle_band: float | None = None) -> dict:
    """readcheck 总入口：文字框几何检查 + 成片帧级检查，输出统一结构化回执。"""
    errors, warnings, checks, details = [], [], {}, {}
    ex = normalize_intentional(intentional)
    if boxes is not None:
        from viralpipe.draw import _resolve_size  # 复用尺寸预设解析（16:9/9:16/3:4/自定义）
        sizes = size if isinstance(size, (list, tuple)) and size and isinstance(size[0], (str, tuple)) else [size]
        for one in sizes:
            w, h = _resolve_size(one)
            rep = check_text_boxes(boxes, w, h, metrics=metrics, intentional=ex)
            errors.extend(rep["errors"])
            warnings.extend(rep["warnings"])
            key = f"{str(one).replace(':', 'x')}_text_boxes"
            checks[key] = rep["checks"]["text_boxes_ok"]
            details[key] = {"checked": rep["checked"], "size": rep["size"],
                            "overlap_pairs": rep["overlap_pairs"]}
    if video is not None:
        rep = check_video(video, metrics=metrics, intentional=ex,
                          crop_subtitle_band=crop_subtitle_band)
        errors.extend(rep["errors"])
        warnings.extend(rep["warnings"])
        checks["frames_ok"] = rep["checks"]["frames_ok"]
        details["frames"] = rep["stats"]
        details["source"] = rep["source"]
    blocking = errors + (warnings if strict else [])
    checks["all_ok"] = not blocking
    rep = {"schema": READCHECK_SCHEMA, "check": "帧级 readcheck 门禁",
           "checks": checks, "errors": errors, "warnings": warnings,
           "metrics": resolve_metrics(metrics), "details": details,
           "intentional_count": len(ex), "strict": bool(strict),
           "all_ok": checks["all_ok"]}
    log.info("readcheck 汇总：错误=%d 警告=%d strict=%s all_ok=%s",
             len(errors), len(warnings), strict, rep["all_ok"])
    return rep


def format_report(rep: dict) -> str:
    """把结构化回执渲染成可读纯文本（CLI 打印 / --report 落盘）。"""
    lines = ["viralpipe 帧级 readcheck 回执", f"schema: {rep.get('schema', READCHECK_SCHEMA)}"]
    for name, ok in rep.get("checks", {}).items():
        lines.append(f"  {name}: {'OK' if ok else 'FAIL'}")
    details = rep.get("details", {}).get("frames") or {}
    if details:
        lines.append(f"  帧统计: {details.get('frame_count', 0)} 帧 / "
                     f"空白={details.get('blank_frames', 0)} / 死帧段={details.get('frozen_stretches', 0)} / "
                     f"静态段={details.get('static_stretches', 0)} / 运动阈值={details.get('effective_motion_threshold', 0)} / "
                     f"闪烁={details.get('flicker_windows', 0)} / 重复率={details.get('duplicate_ratio', 0)}")
    lines.append(f"错误: {len(rep.get('errors', []))}  警告: {len(rep.get('warnings', []))}"
                 f"  豁免台账: {rep.get('intentional_count', 0)}")
    for item in rep.get("errors", []) + rep.get("warnings", []):
        lines.append(f"  [{item['severity'].upper()}] {item['code']} "
                     f"{item['subject']}: {item['detail']}")
    lines.append(f"结论: {'PASS' if rep.get('all_ok') else 'FAIL'}")
    return "\n".join(lines)


def dump_report(rep: dict, out, *, as_json: bool = False) -> Path:
    """把回执落盘（.json 或可读 .txt）。"""
    p = Path(out)
    p.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(rep, ensure_ascii=False, indent=2) if as_json or p.suffix.lower() == ".json" \
        else format_report(rep)
    p.write_text(text, encoding="utf-8")
    log.info("帧级 readcheck 回执已落盘：%s", p)
    return p
