# -*- coding: utf-8 -*-
"""最终成片音轨门禁：把「有没有声音」从默认假设变成可证伪的实测检查。

背景（2026-12-31 缺陷回流）：
video.build / lipsync.overlay_lipsync / avatar.overlay_avatar 都会把音轨
「原样复制」并在回执里写死 audio_copied=True，但没有任何一道环节实测成片
音轨是否真的存在、是否非静音、是否与画面同步。一旦上游音频段丢失或合成出
静音，所有回执、发布包、文章仍会照常标注「老杨配音」，无声成片直接流出。

本模块用 ffmpeg 单次解码实测四项，输出可审计回执：
1. 音轨是否存在（codec / 采样率 / 声道 / 码率）；
2. 音频流时长与视频时长是否同步（容差 0.5s）；
3. 整体电平（mean_volume / max_volume，识别静音与过小音量）；
4. 静音区间与占比（识别整段无声或长时间断音）。

设计约束：逐行注释、多日志、禁用 os 库做文件操作（仅 pathlib/subprocess）、
零新增依赖（复用 imageio-ffmpeg 自带 ffmpeg，不要求 ffprobe 在 PATH）。
"""
from __future__ import annotations

import logging
import math
import re
import subprocess
from pathlib import Path

# 日志双份输出，方便无人值守任务排查
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("viralpipe.audio_check")

# 回执协议版本（可证伪审计）
AUDIO_CHECK_SCHEMA = "viralpipe.audio_check/1.0"

# 判定阈值：正常中文口播 mean 约 -25~-18 dB、max 约 -3~-1 dB
AUDIO_LIMITS = {
    "min_mean_db": -42.0,          # 整体均电平低于此值判 audio_too_quiet
    "min_max_db": -28.0,           # 峰值低于此值判 audio_silent（几乎无语音）
    "clipping_max_db": -0.1,       # 峰值高于此值判 audio_clipped（削波）
    "silence_noise_db": -45.0,     # 静音探针噪声门限
    "silence_min_sec": 1.0,        # 静音探针最短持续
    "long_silence_sec": 5.0,       # 单段长静音警告线
    "max_silence_ratio": 0.85,     # 静音占比超线判 audio_mostly_silent
    "max_sync_delta_sec": 0.5,     # 音视频时长偏差超线判 audio_duration_mismatch
}

# ffmpeg 时间格式 HH:MM:SS.xx（或 out_time 的 HH:MM:SS.microseconds）
_TIME_RE = re.compile(r"(\d+):(\d{2}):(\d{2}(?:\.\d+)?)")
# 音轨流行：Stream #0:1[0x2](und): Audio: aac (LC) ..., 48000 Hz, stereo, fltp, 122 kb/s
_AUDIO_STREAM_RE = re.compile(r"^Stream #\d+:\d+.*?: Audio:\s*([^\s,]+)", re.M)
# 容器时长行：Duration: 00:01:25.68, start: ...
_DURATION_RE = re.compile(r"Duration:\s*(\d+:\d{2}:\d{2}(?:\.\d+)?)")


def _ffmpeg_exe() -> str:
    """取 ffmpeg 可执行路径：优先 imageio-ffmpeg 内置，兜底系统 PATH。"""
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:  # 未装 imageio-ffmpeg 时退回系统 ffmpeg
        log.warning("imageio-ffmpeg 不可用，回退系统 PATH 的 ffmpeg")
        return "ffmpeg"


def _parse_time(text: str) -> float | None:
    """把 HH:MM:SS.xx 解析为秒；解析失败返回 None。"""
    m = _TIME_RE.search(text)
    if not m:
        return None
    h, mi, s = int(m.group(1)), int(m.group(2)), float(m.group(3))
    return h * 3600 + mi * 60 + s


def _probe_stream(video: Path) -> dict:
    """读 ffmpeg -i 头信息，拿容器时长与音轨编码/采样率/声道。"""
    p = subprocess.run([_ffmpeg_exe(), "-hide_banner", "-i", str(video)],
                       capture_output=True, text=True, errors="replace", check=False)
    info = p.stderr or ""
    # duration 来自容器头
    dm = _DURATION_RE.search(info)
    duration = _parse_time(dm.group(1)) if dm else None
    # 逐行筛音轨 Stream 行，排除 "Stream #0:1 -> #0:1" 映射日志
    audio_line = ""
    for line in info.splitlines():
        if "Audio:" in line and "->" not in line and "Stream #" in line:
            audio_line = line.strip()
            break
    out = {"codec": None, "sample_rate": None, "channels": None,
           "bitrate": None, "audio_line": audio_line, "container_duration_sec": duration}
    if not audio_line:
        return out
    am = _AUDIO_STREAM_RE.search(audio_line)
    if am:
        out["codec"] = am.group(1)
    sr = re.search(r"(\d+)\s*Hz", audio_line)
    if sr:
        out["sample_rate"] = int(sr.group(1))
    for ch, label in (("mono", 1), ("stereo", 2), ("5.1", 6)):
        if ch in audio_line:
            out["channels"] = label
            break
    br = re.search(r"(\d+)\s*kb/s", audio_line)
    if br:
        out["bitrate"] = int(br.group(1))
    return out


def _audio_out_time(video: Path) -> float | None:
    """用 -map 0:a:0 -c copy -progress pipe:1 取音轨实际时长（不解码、秒级）。"""
    cmd = [_ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-nostats",
           "-i", str(video), "-map", "0:a:0", "-c", "copy", "-f", "null", "-",
           "-progress", "pipe:1"]
    p = subprocess.run(cmd, capture_output=True, text=True, errors="replace", check=False)
    if p.returncode != 0:
        return None
    last = None
    for line in (p.stdout or "").splitlines():
        if line.startswith("out_time="):
            val = _parse_time(line.split("=", 1)[1])
            if val is not None:
                last = val
    return last


def _decode_levels(video: Path, noise_db: float, min_sec: float) -> dict:
    """单次解码同时跑 volumedetect 与 silencedetect，返回电平与静音区间。"""
    af = f"volumedetect,silencedetect=noise={noise_db:.1f}dB:d={min_sec:.2f}"
    cmd = [_ffmpeg_exe(), "-hide_banner", "-nostats", "-i", str(video),
           "-vn", "-af", af, "-f", "null", "-"]
    p = subprocess.run(cmd, capture_output=True, text=True, errors="replace", check=False)
    if p.returncode != 0:
        raise ValueError(f"音轨解码失败：{(p.stderr or '')[-400:]}")
    stderr = p.stderr or ""
    mean_db = max_db = None
    mean_m = re.search(r"mean_volume:\s*(-?\d+(?:\.\d+)?|-inf)\s*dB", stderr)
    max_m = re.search(r"max_volume:\s*(-?\d+(?:\.\d+)?|-inf)\s*dB", stderr)
    if mean_m:
        mean_db = -math.inf if mean_m.group(1) == "-inf" else float(mean_m.group(1))
    if max_m:
        max_db = -math.inf if max_m.group(1) == "-inf" else float(max_m.group(1))
    # 解析静音区间：silence_start / silence_end，末尾未闭合按容器时长补齐
    ranges, start = [], None
    for line in stderr.splitlines():
        if "silence_start:" in line:
            try:
                start = float(line.split("silence_start:", 1)[1].strip().split()[0])
            except ValueError:
                start = None
        elif "silence_end:" in line and start is not None:
            try:
                end = float(line.split("silence_end:", 1)[1].strip().split()[0])
                ranges.append((round(start, 3), round(end, 3)))
            except ValueError:
                pass
            finally:
                start = None
    return {"mean_db": mean_db, "max_db": max_db, "ranges": ranges, "open_start": start}


def resolve_limits(limits: dict | None = None) -> dict:
    """合并阈值，逐键校验数值合理性。"""
    out = dict(AUDIO_LIMITS)
    if limits:
        unknown = set(limits) - set(out)
        if unknown:
            raise ValueError(f"未知音轨阈值键：{sorted(unknown)}")
        out.update(limits)
    if out["min_mean_db"] >= out["min_max_db"]:
        raise ValueError("min_mean_db 必须小于 min_max_db")
    if out["max_silence_ratio"] <= 0 or out["max_silence_ratio"] > 1:
        raise ValueError("max_silence_ratio 必须在 (0, 1]")
    if out["max_sync_delta_sec"] < 0:
        raise ValueError("max_sync_delta_sec 不能为负")
    return out


def check_video_audio(video, *, limits: dict | None = None, strict: bool = False) -> dict:
    """实测最终成片音轨并把判定写成结构化回执。

    :param video: 成片 mp4/m4a 等容器路径
    :param limits: 覆盖 AUDIO_LIMITS 的阈值字典
    :param strict: True 时警告也算不通过（用于交付硬门槛）
    :return: 含 ok / errors / warnings / stream / level / silence / sync 的回执
    """
    v = Path(video)
    if not v.exists():
        raise ValueError(f"成片不存在：{v}")
    lim = resolve_limits(limits)
    probe = _probe_stream(v)
    errors, warnings = [], []
    level = {"mean_db": None, "max_db": None}
    silence = {"noise_db": lim["silence_noise_db"], "min_sec": lim["silence_min_sec"],
               "total_sec": 0.0, "ratio": 0.0, "ranges": [], "longest_sec": 0.0}
    audio_dur = None
    sync_delta = None
    if not probe["codec"]:
        errors.append({"code": "audio_track_missing", "severity": "error",
                       "detail": "成片没有音轨流（既无 AAC 也无其他音频编码）"})
        log.error("音轨门禁 FAIL：%s 缺少音轨", v.name)
    else:
        audio_dur = _audio_out_time(v)
        video_dur = probe["container_duration_sec"]
        if audio_dur is not None and video_dur is not None:
            sync_delta = round(abs(audio_dur - video_dur), 3)
            if sync_delta > lim["max_sync_delta_sec"]:
                errors.append({"code": "audio_duration_mismatch", "severity": "error",
                               "detail": f"音轨 {audio_dur:.2f}s 与视频 {video_dur:.2f}s 偏差 {sync_delta:.2f}s"})
        lv = _decode_levels(v, lim["silence_noise_db"], lim["silence_min_sec"])
        mean_db, max_db = lv["mean_db"], lv["max_db"]
        level = {"mean_db": round(mean_db, 2) if mean_db is not None and math.isfinite(mean_db) else None,
                 "max_db": round(max_db, 2) if max_db is not None and math.isfinite(max_db) else None}
        # 静音判定：volumedetect 的 -inf 或峰值低于硬线
        if mean_db is None or max_db is None or not math.isfinite(mean_db) or not math.isfinite(max_db) \
                or max_db < lim["min_max_db"]:
            errors.append({"code": "audio_silent", "severity": "error",
                           "detail": f"音轨实测静音或几乎无语音：mean={level['mean_db']}dB max={level['max_db']}dB"})
        elif mean_db < lim["min_mean_db"]:
            errors.append({"code": "audio_too_quiet", "severity": "error",
                           "detail": f"整体均电平 {level['mean_db']}dB 低于 {lim['min_mean_db']}dB"})
        elif max_db > lim["clipping_max_db"]:
            errors.append({"code": "audio_clipped", "severity": "error",
                           "detail": f"峰值 {level['max_db']}dB 超过削波线 {lim['clipping_max_db']}dB"})
        # 静音区间统计（排除探针误报：区间与容器时长取交集）
        denom = video_dur or audio_dur or 0.0
        ranges = list(lv["ranges"])
        if lv["open_start"] is not None and denom > lv["open_start"]:
            ranges.append((round(lv["open_start"], 3), round(denom, 3)))
        total = sum(max(0.0, e - s) for s, e in ranges)
        longest = max((e - s for s, e in ranges), default=0.0)
        ratio = (total / denom) if denom > 0 else 0.0
        silence = {"noise_db": lim["silence_noise_db"], "min_sec": lim["silence_min_sec"],
                   "total_sec": round(total, 3), "ratio": round(ratio, 4),
                   "ranges": ranges[:50], "longest_sec": round(longest, 3)}
        if not any(e["code"] == "audio_silent" for e in errors) and ratio > lim["max_silence_ratio"]:
            errors.append({"code": "audio_mostly_silent", "severity": "error",
                           "detail": f"静音占比 {ratio:.1%} 超过上限 {lim['max_silence_ratio']:.1%}"})
        if longest > lim["long_silence_sec"]:
            warnings.append({"code": "audio_long_silence", "severity": "warning",
                             "detail": f"存在 {longest:.2f}s 连续静音（阈值 {lim['long_silence_sec']}s）"})
        log.info("音轨门禁实测：%s codec=%s mean=%sdB max=%sdB 静音占比=%.1f%% sync=%.3fs",
                 v.name, probe["codec"], level["mean_db"], level["max_db"], ratio * 100, sync_delta or 0.0)
    ok = not errors and (not strict or not warnings)
    rec = {
        "schema": AUDIO_CHECK_SCHEMA,
        "check": "成片音轨实测门禁",
        "src": str(v),
        "ok": ok,
        "strict": strict,
        "limits": lim,
        "stream": {k: probe[k] for k in ("codec", "sample_rate", "channels", "bitrate")},
        "duration_sec": round(probe["container_duration_sec"], 3) if probe["container_duration_sec"] is not None else None,
        "audio_duration_sec": round(audio_dur, 3) if audio_dur is not None else None,
        "sync_delta_sec": sync_delta,
        "level": level,
        "silence": silence,
        "errors": errors,
        "warnings": warnings,
    }
    return rec


def assert_audio_ok(video, *, limits: dict | None = None, strict: bool = False) -> dict:
    """门禁断言：不合格直接抛 ValueError，拦住无声成片流出。"""
    rec = check_video_audio(video, limits=limits, strict=strict)
    if not rec["ok"]:
        codes = [e["code"] for e in rec["errors"]] + ([w["code"] for w in rec["warnings"]] if strict else [])
        raise ValueError(f"成片音轨门禁未通过（{','.join(codes)}）：{format_report(rec)}")
    return rec


def format_report(rec: dict) -> str:
    """把音轨回执渲染成人类可读纯文本。"""
    lv, st, sil = rec["level"], rec["stream"], rec["silence"]
    vdur = f"{rec['duration_sec']}s" if rec["duration_sec"] is not None else "N/A"
    adur = f"{rec['audio_duration_sec']}s" if rec["audio_duration_sec"] is not None else "N/A"
    delta = f"{rec['sync_delta_sec']}s" if rec["sync_delta_sec"] is not None else "N/A"
    mean = f"{lv['mean_db']}dB" if lv["mean_db"] is not None else "N/A"
    peak = f"{lv['max_db']}dB" if lv["max_db"] is not None else "N/A"
    lines = [
        "viralpipe 成片音轨门禁回执",
        f"schema: {rec.get('schema', AUDIO_CHECK_SCHEMA)}",
        f"  文件: {rec['src']}",
        f"  结论: {'PASS' if rec['ok'] else 'FAIL'}（strict={rec.get('strict')}）",
        f"  音轨: {st.get('codec')} / {st.get('sample_rate')}Hz / {st.get('channels')} / {st.get('bitrate')}kbps",
        f"  时长: 视频 {vdur} / 音频 {adur} / 偏差 {delta}",
        f"  电平: mean={mean} max={peak}",
        f"  静音: 占比 {sil['ratio']:.2%} / 最长 {sil['longest_sec']}s / 区间 {len(sil['ranges'])}",
    ]
    for e in rec.get("errors", []):
        lines.append(f"  [ERROR] {e['code']}: {e['detail']}")
    for w in rec.get("warnings", []):
        lines.append(f"  [WARN] {w['code']}: {w['detail']}")
    return "\n".join(lines)


def dump_report(rec: dict, out, *, as_json: bool = False) -> Path:
    """把回执落盘（.json 或可读 .txt）。"""
    import json
    p = Path(out)
    p.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(rec, ensure_ascii=False, indent=2) if as_json or p.suffix.lower() == ".json" else format_report(rec)
    p.write_text(content, encoding="utf-8")
    log.info("音轨门禁回执已落盘：%s", p)
    return p
