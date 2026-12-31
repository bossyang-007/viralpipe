# -*- coding: utf-8 -*-
"""
操作演示视频一键生成器（配置驱动，零积分）
=====================================================
把「步骤干货文章」配一段服务内容的操作演示视频：
  PIL 逐帧绘制 → LANCZOS 放大到 1080p → ffmpeg 合成 mp4
  → 采样导出 GIF（公众号正文可用）→ 神经TTS 中文配音按时间轴混音

语音引擎（配置 voice_engine，按优先级）：
  xiaoxiao（默认，最佳）→ edge-tts 晓晓 zh-CN-XiaoxiaoNeural，WaveNet 神经女声有真实韵律，rate=+8%
  neural（备选）        → Google TTS HTTPS 端点，播报腔偏僵硬
  sapi（末选降级）      → Windows SAPI 机械音，断网时用
注意：先探活晓晓 WebSocket（时通时断），通了立刻把语音锁定本地；混音阶段零网络依赖。

用法：
  python build_demo_video.py --config video_config.json

依赖：PIL、imageio_ffmpeg；晓晓需 edge-tts，Google 用标准库 urllib，SAPI 降级需 win32com(pywin32)
系统字体 msyh.ttc / msyhbd.ttc。关键原则见 references/video-subtitle-voice.md。
"""
import argparse
import json
import math
import os  # 仅用于 os.environ 读环境变量（规范禁的是 os 文件操作，文件操作全部 pathlib）
import platform
import subprocess
import wave
from pathlib import Path  # 文件路径操作统一用 pathlib（代码规范）

import imageio_ffmpeg
from PIL import Image, ImageDraw, ImageFont

FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()


def _detect_font():
    """跨平台探测中文字体：优先配置/环境变量，再按平台候选，最后 PIL 默认。"""
    system = platform.system()
    candidates = {
        "Windows": [
            ("C:/Windows/Fonts/msyh.ttc", "C:/Windows/Fonts/msyhbd.ttc"),
            ("C:/Windows/Fonts/simhei.ttf", "C:/Windows/Fonts/simhei.ttf"),
            ("C:/Windows/Fonts/simsun.ttc", "C:/Windows/Fonts/simsun.ttc"),
        ],
        "Darwin": [
            ("/System/Library/Fonts/PingFang.ttc", "/System/Library/Fonts/PingFang.ttc"),
            ("/System/Library/Fonts/Hiragino Sans GB.ttc", "/System/Library/Fonts/Hiragino Sans GB.ttc"),
            ("/Library/Fonts/Arial Unicode.ttf", "/Library/Fonts/Arial Unicode.ttf"),
        ],
        "Linux": [
            ("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"),
            ("/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc", "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc"),
            ("/usr/share/fonts/truetype/wqy/wqy-microhei.ttc", "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc"),
        ],
    }.get(system, [])
    custom = os.environ.get("VIDEO_CN_FONT")
    if custom:
        candidates.insert(0, (custom, custom))
    for reg, bold in candidates:
        if Path(reg).exists():  # 字体存在性判断用 pathlib
            return reg, bold if Path(bold).exists() else reg
    return None, None  # None -> ImageFont.load_default()


def _load_font(path, size):
    """字体加载：有路径用 truetype，无路径用 PIL 默认（保证不崩）。"""
    if path:
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            pass
    return ImageFont.load_default()


FONT_R, FONT_B = _detect_font()

# 逻辑画布（H 必须偶数，yuv420p 要求）；输出分辨率 LANCZOS 放大
W, H = 1200, 676
_fc = {}


def font(size, bold=False):
    key = (size, bold)
    if key not in _fc:
        _fc[key] = _load_font(FONT_B if bold else FONT_R, size)
    return _fc[key]


def hexrgb(h):
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def ease(t):
    t = max(0.0, min(1.0, t))
    return t * t * (3 - 2 * t)


def speech_bounds(path, sr=16000, win_ms=20):
    """实测音频有效发声起止（秒）：按峰值 8% 阈值取第一个/最后一个发声窗。

    老杨克隆音色无字级时间戳，用实测发声区间驱动打字机字幕起止，
    比经验 delay/fill 更贴合真实语速与停顿（阶段26 缺陷回流）。
    """
    import subprocess  # 本地 ffmpeg 解码，零网络依赖
    import numpy as np
    cmd = [FFMPEG, "-hide_banner", "-loglevel", "error", "-i", str(path),
           "-vn", "-ac", "1", "-ar", str(sr), "-f", "f32le", "-"]
    r = subprocess.run(cmd, capture_output=True)
    if r.returncode != 0 or not r.stdout:
        return None
    wav = np.frombuffer(r.stdout, dtype=np.float32)
    hop = max(1, int(sr * win_ms / 1000))
    n = len(wav) // hop
    if n < 2:
        return None
    rms = np.sqrt(np.mean(wav[:n * hop].reshape(n, hop) ** 2, axis=1))
    peak = float(rms.max())
    if peak < 1e-5:
        return None
    thr = max(0.004, peak * 0.08)
    active = np.flatnonzero(rms >= thr)
    if len(active) == 0:
        return None
    return (round(float(active[0] * hop / sr), 3),
            round(float((active[-1] + 1) * hop / sr), 3))


def type_k(t, a, b, text, delay=0.3, fill=0.72, speech=None):
    """打字机字数：优先按实测发声区间起止，否则退回段长自适应 delay/fill"""
    if speech:
        s0, s1 = speech
        span = max(0.1, s1 - s0)
        return int(max(0, min(len(text), (t - a - s0) / span * len(text))))
    span = max(0.1, (b - a) * fill)
    return int(max(0, min(len(text), (t - a - delay) / span * len(text))))


def text_w(draw, s, f):
    return draw.textbbox((0, 0), s, font=f)[2]


def center_text(draw, y, s, f, fill):
    draw.text(((W - text_w(draw, s, f)) / 2, y), s, font=f, fill=fill)


def wrap_cn(draw, s, f, maxw):
    lines, cur = [], ""
    for ch in s:
        if ch == "\n":
            lines.append(cur); cur = ""; continue
        if text_w(draw, cur + ch, f) <= maxw:
            cur += ch
        else:
            lines.append(cur); cur = ch
    if cur:
        lines.append(cur)
    return lines


def paste_fit(base, img, box):
    x0, y0, x1, y1 = box
    bw, bh = x1 - x0, y1 - y0
    iw, ih = img.size
    scale = min(bw / iw, bh / ih)
    rs = img.resize((int(iw * scale), int(ih * scale)), Image.Resampling.LANCZOS)
    if rs.mode == "RGBA":
        bg = Image.new("RGB", rs.size, hexrgb("#FFFFFF"))
        bg.paste(rs, mask=rs.split()[3]); rs = bg
    base.paste(rs, (x0 + (bw - rs.width) // 2, y0 + (bh - rs.height) // 2))


# ---------- 全局状态（由配置注入） ----------
CFG = None
C = {}          # 颜色
IMG = {}        # 图片缓存
SEGS = []       # [(name, a, b, segcfg)]
TOTAL = 0.0


def init(cfg):
    global CFG, C, IMG, SEGS, TOTAL
    CFG = cfg
    C = cfg.get("colors", {})
    defaults = {
        "blue": "#2B6DEB", "blue_d": "#1B4FB8", "orange": "#FF8A3D",
        "ink": "#1F2733", "gray": "#6B7684", "bg": "#F4F7FC",
        "white": "#FFFFFF", "card": "#1F2733",
    }
    for k, v in defaults.items():
        C.setdefault(k, v)
    root = cfg["root"]
    for key, rel in cfg.get("images", {}).items():
        IMG[key] = Image.open(Path(cfg["root"]) / rel).convert("RGB")  # pathlib 拼路径
    # 字级时间戳注入：voice.synth_batch 产出的 .words.json 有则挂到段落上，
    # 字幕按真实发音进度显形；没有（旧产物/单脚本内联合成）就保持打字机降级
    _audiodir = (Path(cfg["audio_dir"]) if cfg.get("audio_dir")
                 else Path(cfg["root"]) / cfg.get("output_dir", "videos") / "audio")
    _prefix = cfg.get("audio_prefix", "")
    _ni = 0  # 有旁白段落的过滤下标（与 voice.synth_batch 的编号规则一致）
    for seg in cfg["segments"]:
        if seg.get("narration"):
            wt = load_word_times(_audiodir, _ni, _prefix)
            if wt:
                seg["_word_times"] = wt  # 内部键：下划线开头，写回配置时无副作用
            _ni += 1
    # 镜头停留参数化（阶段 13）：显式配置 tail_hold_sec / min_tail_hold_sec
    # 或 timeline_auto_pad 时，按末元素停留阈值自动补足每镜时长；
    # 缺省不改动历史配置，保证旧视频配置逐帧一致（确定性向后兼容）
    if (cfg.get("tail_hold_sec") is not None
            or cfg.get("min_tail_hold_sec") is not None
            or cfg.get("timeline_auto_pad", False)):
        from viralpipe.timeline import plan_timeline
        cfg, tl_report = plan_timeline(cfg, in_place=True,
                                       mode=cfg.get("timeline_mode", "pad"))
        print(f"[timeline] 模式={tl_report['mode']} 末元素停留>="
              f"{tl_report['metrics']['min_tail_hold_sec']:.2f}s，"
              f"调整 {tl_report['adjusted_count']} 镜（重排 {tl_report['retimed_count']}），"
              f"总时长 {tl_report['total_before']:.1f}s -> {tl_report['total_after']:.1f}s")
    # 时间轴：按每段旁白时长 + 缓冲自动累加
    t = 0.0
    SEGS = []
    for i, seg in enumerate(cfg["segments"]):
        dur = seg.get("duration")
        if not dur:
            dur = seg["narration_sec"] + cfg.get("buffer_sec", 0.8)
        a = t
        t = a + dur
        SEGS.append((f"seg{i}", a, t, seg))
    TOTAL = t


def which_seg(t):
    for i, (name, a, b, seg) in enumerate(SEGS):
        if a <= t < b:
            return i, name, a, b, seg
    name, a, b, seg = SEGS[-1]
    return len(SEGS) - 1, name, a, b, seg


def chrome(d, progress, seg_label):
    d.rectangle([0, 0, W, 58], fill=hexrgb(C["white"]))
    d.rectangle([0, 56, W, 58], fill="#E3EAF6")
    d.text((30, 13), CFG["header"], font=font(22, True), fill=hexrgb(C["blue_d"]))
    d.text((W - 210, 17), CFG.get("header_tag", "步骤演示"), font=font(17), fill=hexrgb(C["gray"]))
    d.rectangle([0, H - 8, W, H], fill="#E3EAF6")
    d.rectangle([0, H - 8, int(W * progress), H], fill=hexrgb(C["blue"]))
    for i in range(len(SEGS)):
        cx = 34 + i * 26
        cy = H - 26
        if i == int(seg_label):
            d.ellipse([cx - 5, cy - 5, cx + 5, cy + 5], fill=hexrgb(C["orange"]))
        else:
            d.ellipse([cx - 4, cy - 4, cx + 4, cy + 4], fill="#B9C6DA")


def make_bg():
    im = Image.new("RGB", (W, H), hexrgb(C["bg"]))
    d = ImageDraw.Draw(im)
    d.ellipse([W - 260, -120, W + 60, 160], fill="#E8EFFB")
    d.ellipse([-100, H - 220, 140, H + 40], fill="#EAF1FC")
    return im


def draw_segment(t, a, b, idx, seg):
    """按段类型绘制一帧。类型：cover / step / image / case / pit / end"""
    im = make_bg(); d = ImageDraw.Draw(im)
    chrome(d, t / TOTAL, idx)
    typ = seg["type"]
    if typ == "cover":
        p = ease((t - a) / 0.7)
        lines = seg.get("lines", [])
        ys = seg.get("line_y", [120, 186, 276, 330])
        sizes = seg.get("line_size", [50, 50, 32, 22])
        bolds = seg.get("line_bold", [True, True, True, False])
        colors = [C["ink"], C["ink"], C["blue"], C["gray"]]
        for i, ln in enumerate(lines):
            d.text((70, ys[i]), ln, font=font(sizes[i], bolds[i]), fill=hexrgb(colors[i]))
        if seg.get("image"):
            paste_fit(im, IMG[seg["image"]], (600, 110, 1160, 470))
        if seg.get("subtitle"):  # 口播字幕区
            sub = seg["subtitle"]
            wt = seg.get("_word_times")  # 字级时间戳：有则按真实发音进度显形
            # 打字机节奏参数可由 timeline.plan_timeline(mode="retime") 按实测时长反推写回
            kk = (subtitle_k(wt, sub, t - a) if wt
                  else type_k(t, a, b, sub, delay=seg.get("typewriter_delay", 0.9),
                              fill=seg.get("typewriter_fill", 0.85),
                              speech=seg.get("_speech")))
            shown = sub[:kk]
            d.rounded_rectangle([72, 470, 1150, 566], radius=14, fill=hexrgb(C["card"]))
            for bi in range(5):
                hh = 7 + 13 * abs(math.sin((t - a) * 5 + bi * 0.9))
                d.rounded_rectangle([96 + bi * 13, 518 - hh / 2, 102 + bi * 13, 518 + hh / 2],
                                    radius=3, fill=hexrgb(C["orange"]))
            d.text((72, 540), "口播", font=font(13), fill="#9FB0C8")
            for li, ln in enumerate(wrap_cn(d, shown, font(20), 980)[:2]):
                d.text((180, 480 + li * 32), ln, font=font(20), fill=hexrgb(C["white"]))
        if p < 1:
            im = Image.blend(Image.new("RGB", (W, H), hexrgb(C["bg"])), im, p)
    elif typ == "step":
        d.text((44, 78), seg["title"], font=font(34, True), fill=hexrgb(C["blue_d"]))
        card = IMG[seg["image"]].crop(tuple(seg["crop"]))
        card = card.resize((1040, 180), Image.Resampling.LANCZOS)
        bw = int(3 + 3 * (0.5 + 0.5 * math.sin((t - a) * 4)))
        oc = Image.new("RGB", (1040 + 2 * bw, 180 + 2 * bw), hexrgb(C["orange"]))
        im.paste(oc, (80 - bw, 150 - bw)); im.paste(card, (80, 150))
        d = ImageDraw.Draw(im)
        sub = seg.get("subtitle", "")
        wt = seg.get("_word_times")  # 字级时间戳：有则按真实发音进度显形
        k = (subtitle_k(wt, sub, t - a) if wt
             else type_k(t, a, b, sub, delay=seg.get("typewriter_delay", 0.3),
                         fill=seg.get("typewriter_fill", 0.8),
                         speech=seg.get("_speech")))
        for li, ln in enumerate(wrap_cn(d, sub[:k], font(24), 1080)[:3]):
            d.text((84, 372 + li * 40), ln, font=font(24), fill=hexrgb(C["ink"]))
        d.text((84, 560), seg.get("tip", ""), font=font(18), fill=hexrgb(C["gray"]))
        d.text((W - 150, 470), seg.get("badge", ""), font=font(90, True), fill="#DCE6F7")
    elif typ == "image":
        d.text((44, 78), seg["title"], font=font(32, True), fill=hexrgb(C["blue_d"]))
        paste_fit(im, IMG[seg["image"]], tuple(seg.get("box", (50, 140, 1150, 560))))
    elif typ == "case":
        d.text((44, 78), seg["title"], font=font(32, True), fill=hexrgb(C["blue_d"]))
        paste_fit(im, IMG[seg["image"]], (50, 132, 700, 585))
        d.rounded_rectangle([720, 132, 1160, 585], radius=16, fill=hexrgb(C["card"]))
        d.text((744, 152), seg.get("cmd_title", "可直接复制的指令"), font=font(20, True), fill=hexrgb(C["orange"]))
        cmd = seg.get("cmd", "")
        k = type_k(t, a, b, cmd, delay=seg.get("typewriter_delay", 0.4),
                   fill=seg.get("typewriter_fill", 0.85),
                   speech=seg.get("_speech"))
        cnt = 0; yy = 196
        for ln in wrap_cn(d, cmd, font(18), 390):
            show = ""
            for ch in ln:
                if cnt >= k: break
                show += ch; cnt += 1
            d.text((744, yy), show, font=font(18), fill="#E8EDF5")
            yy += 30
    elif typ == "pit":
        d.text((44, 78), seg["title"], font=font(32, True), fill=hexrgb(C["blue_d"]))
        paste_fit(im, IMG[seg["image"]], (50, 132, 1150, 580))
        n = seg.get("highlight_count", 3)
        hi = min(int((t - a) / (b - a) * n), n - 1)
        hy = 300 + hi * 120
        d.rounded_rectangle([70, hy - 8, 1120, hy + 92], radius=14, outline=hexrgb(C["orange"]), width=4)
    elif typ == "end":
        sub = seg.get("text", "照着做就行")
        k = type_k(t, a, b, sub, delay=seg.get("typewriter_delay", 0.2),
                   fill=seg.get("typewriter_fill", 0.5))
        center_text(d, 120, sub[:k], font(38, True), hexrgb(C["blue_d"]))
        if seg.get("image"):
            paste_fit(im, IMG[seg["image"]], (180, 190, 1020, 560))
    return im


def frame_at(t):
    idx, name, a, b, seg = which_seg(t)
    return draw_segment(t, a, b, idx, seg)


def tts_xiaoxiao(text, path, retries=3, rate="+8%"):
    """【首选】edge-tts 晓晓神经语音，微软 WaveNet 女声，有真实韵律。WebSocket 会间歇被重置，务必重试。"""
    import asyncio, edge_tts  # 延迟导入：不用晓晓时不加载 edge_tts
    voice = CFG.get("voice_name", "zh-CN-XiaoxiaoNeural")
    path = Path(path)  # 统一为 pathlib 路径对象
    async def one():
        last = None
        for k in range(retries):
            try:
                c = edge_tts.Communicate(text, voice, rate=rate)
                await asyncio.wait_for(c.save(str(path)), timeout=25)
                if path.stat().st_size > 2000:  # 文件大小校验用 pathlib（替代 os.path.getsize）
                    return
                last = "small file"
            except Exception as e:
                last = f"{type(e).__name__}: {str(e)[:50]}"
        raise RuntimeError(f"晓晓TTS失败: {last}")
    asyncio.run(one())


def tts_neural(text, path, retries=3):
    """【备选】Google 神经 TTS，HTTPS 端点，播报腔偏僵硬；晓晓不通时才用。"""
    import urllib.request, urllib.parse
    params = urllib.parse.urlencode({
        "ie": "UTF-8", "q": text, "tl": "zh-CN", "client": "tw-ob"
    })
    req = urllib.request.Request(
        "https://translate.google.com/translate_tts?" + params,
        headers={"User-Agent": "Mozilla/5.0"})
    last = None
    for _ in range(retries):
        try:
            data = urllib.request.urlopen(req, timeout=30).read()
            if len(data) > 2000:
                Path(path).write_bytes(data)  # 写文件用 pathlib（替代 open/write）
                return
            last = f"bad payload {len(data)}"
        except Exception as e:
            last = f"{type(e).__name__}: {e}"
    raise RuntimeError(f"神经TTS失败: {last}")


def tts_wav(text, path, rate):
    """【降级】Windows SAPI 机械音，仅断网时用"""
    import win32com.client as wc
    sp = wc.Dispatch("SAPI.SPVoice")
    voices = sp.GetVoices()
    kw = CFG.get("voice_keyword", "Huihui")
    for i in range(voices.Count):
        if kw in voices.Item(i).GetDescription() or "Chinese" in voices.Item(i).GetDescription():
            sp.Voice = voices.Item(i); break
    sp.Rate = rate
    st = wc.Dispatch("SAPI.SpFileStream")
    st.Open(path, 3, False)
    sp.AudioOutputStream = st
    sp.Speak(text, 0)
    st.Close()


def wav_duration(path):
    with wave.open(path, "rb") as w:
        return w.getnframes() / float(w.getframerate())


def load_word_times(audiodir, index, prefix=""):
    """读取段音频旁的字级时间戳 sidecar（voice.synth_batch 产出的 .words.json）。

    :param audiodir: 音频目录
    :param index: 有旁白段落的过滤下标（与 voice.synth_batch 一致）
    :param prefix: 本期独立前缀
    :return: [{"t": 秒, "text": 词}, ...]；文件缺失/损坏返回 None（调用方降级打字机）
    """
    p = seg_audio_path(audiodir, index, prefix).with_suffix(".words.json")
    if not p.exists():
        return None  # 旧产物没 sidecar：正常降级
    try:
        return json.loads(p.read_text(encoding="utf-8")).get("words") or None
    except Exception:
        return None  # 损坏文件按无时间戳处理，绝不因辅助文件崩掉出片


def subtitle_k(word_times, subtitle, elapsed):
    """字级对齐进度：返回已念到的字符数（标点顺延到下一个词开口时显形）。

    :param word_times: 字级时间戳列表 [{"t": 秒, "text": 词}, ...]（须按时间升序）
    :param subtitle: 字幕全文（=旁白原文，含标点）
    :param elapsed: 本段内已播放秒数
    :return: 应显示的字符数（0..len(subtitle)，绝不越界）
    """
    pos = 0  # 上一个匹配词在字幕中的结束位置（顺序匹配，防重复命中）
    k = 0    # 已显示字符数
    for w in word_times:
        if w.get("t", 0) > elapsed:
            break  # 还没念到的词停止累计
        idx = subtitle.find(w.get("text", ""), pos)
        if idx < 0:
            continue  # 时间戳文字对不上字幕（罕见）就跳过该词，不阻塞
        pos = idx + len(w["text"])
        k = pos  # 该词开口后，连带它前面的标点一起显形
    return k


def seg_audio_path(audiodir, index, prefix="", ext=".mp3"):
    """段音频路径统一约定（缺陷修复：与 voice.synth_batch 命名对齐，防跨模块重新合成）。

    :param audiodir: 音频目录（Path 或字符串）
    :param index: 段序号（有旁白段落列表中的下标，两位数字补零）
    :param prefix: 本期独立前缀（voice.synth_batch 写出 seg_<prefix>_XX.mp3）
    :param ext: 音频扩展名（sapi 引擎 .wav，其余 .mp3）
    :return: Path 对象；带前缀用 seg_<prefix>_XX<ext>，无前缀回退旧命名 seg_XX<ext>
    """
    if prefix:
        return Path(audiodir) / f"seg_{prefix}_{index:02d}{ext}"
    return Path(audiodir) / f"seg_{index:02d}{ext}"


def media_duration(path):
    """通用时长解析：mp3 用 ffmpeg（wave 库读不了 mp3），wav 用 wave"""
    path = str(path)  # 兼容 pathlib 路径对象
    if path.lower().endswith(".mp3"):
        import re
        r = subprocess.run([FFMPEG, "-hide_banner", "-i", path],
                           capture_output=True, text=True)
        m = re.search(r"Duration: (\d+):(\d+):(\d+\.\d+)", r.stderr)
        if not m:
            raise RuntimeError(f"no duration: {path}")
        return int(m.group(1))*3600 + int(m.group(2))*60 + float(m.group(3))
    return wav_duration(path)


def build(cfg):
    init(cfg)
    root = Path(cfg["root"])  # 根目录统一 pathlib
    outdir = root / cfg.get("output_dir", "videos")
    outdir.mkdir(parents=True, exist_ok=True)  # 建输出目录（替代 os.makedirs）
    stem = cfg.get("name", "demo")
    fps = cfg.get("fps", 24)
    ow, oh = cfg.get("width", 1920), cfg.get("height", 1080)

    silent = outdir / f"{stem}_silent.mp4"
    gif_path = outdir / f"{stem}.gif"
    voice_path = outdir / f"{stem}.mp4"

    # 阶段26：先测每段音频有效发声区间，字幕打字机与真实说话起止严格对齐
    _audiodir = Path(cfg["audio_dir"]) if cfg.get("audio_dir") else outdir / "audio"
    _prefix = cfg.get("audio_prefix", "")
    for _idx, _seg in enumerate(cfg["segments"]):
        if not _seg.get("narration"):
            continue
        _cands = [seg_audio_path(_audiodir, _idx, _prefix, ".mp3")]
        if _prefix:
            _cands.append(seg_audio_path(_audiodir, _idx, "", ".mp3"))
        for _cand in _cands:
            if _cand.exists() and _cand.stat().st_size > 2000:
                _bounds = speech_bounds(_cand)
                if _bounds:
                    _seg["_speech"] = _bounds
                    print(f"[subtitle] seg{_idx:02d} 实测发声 {_bounds[0]:.2f}s..{_bounds[1]:.2f}s")
                break

    # 1) 合成无声 mp4
    writer = imageio_ffmpeg.write_frames(
        str(silent), (ow, oh), fps=fps, codec="libx264", macro_block_size=1,
        output_params=["-pix_fmt", "yuv420p", "-crf", "20", "-preset", "medium", "-movflags", "+faststart"],
        ffmpeg_log_level="error")
    writer.send(None)
    n = int(TOTAL * fps)
    print(f"[video] frames={n} duration={TOTAL:.1f}s size={ow}x{oh}")
    for i in range(n):
        im = frame_at(i / fps).resize((ow, oh), Image.Resampling.LANCZOS)
        writer.send(im.tobytes())
        if i % (fps * 10) == 0:
            print(f"  {i}/{n}")
    writer.close()
    print(f"[video] {silent}")

    # 2) GIF（无声，公众号正文可用）
    frames = []
    step = cfg.get("gif_sample_step", 18)
    for i in range(0, n, step):
        im = frame_at(i / fps).resize((ow, oh), Image.Resampling.LANCZOS)
        im = im.resize((560, 315), Image.Resampling.LANCZOS)
        frames.append(im.convert("P", palette=Image.ADAPTIVE, colors=128))
    frames[0].save(gif_path, save_all=True, append_images=frames[1:],
                   duration=int(1000 * step / fps), loop=0, optimize=True, disposal=2)
    print(f"[gif] {gif_path} frames={len(frames)}")

    # 3) 语音混音（若配置 narration）
    segs = [s for s in cfg["segments"] if s.get("narration")]
    if not segs:
        import shutil
        shutil.copy(silent, voice_path)  # 无旁白时直接交付无声版
        print(f"[voice] 警告：无旁白配置，直接交付无声版 -> {voice_path}")
        return
    rate = cfg.get("voice_rate", 2)
    engine = cfg.get("voice_engine", "xiaoxiao")  # xiaoxiao(默认最佳) / neural(Google备选) / sapi(降级机械音)
    ext = ".wav" if engine == "sapi" else ".mp3"
    # 音频目录：voice.synth_batch 已写回 audio_dir 就直接复用（跨模块零重复合成），
    # 否则回退到输出目录下的 audio/（单脚本跑法的默认位置）
    audiodir = Path(cfg["audio_dir"]) if cfg.get("audio_dir") else outdir / "audio"
    audiodir.mkdir(parents=True, exist_ok=True)
    # 本期独立前缀（voice.synth_batch 写回 audio_prefix），无则按旧命名兼容
    prefix = cfg.get("audio_prefix", "")
    inputs, filters, labels = [], [], []
    for i, seg in enumerate(segs):
        # 候选音频路径：优先带前缀新命名；开了复用时旧无前缀文件作兜底，避免重新在线合成
        candidates = [seg_audio_path(audiodir, i, prefix, ext)]
        if prefix:
            candidates.append(seg_audio_path(audiodir, i, "", ext))
        wav = candidates[0]   # 默认目标路径：未命中本地时在线合成写这里
        reused = False        # 是否命中了可复用的本地音频
        # 铁律：语音一旦锁定本地，混音阶段零网络依赖。
        # voice_reuse_local=true 时按候选顺序找「存在且非空(>2000B)」的本地音频直接复用。
        if cfg.get("voice_reuse_local", False):
            for cand in candidates:
                if cand.exists() and cand.stat().st_size > 2000:
                    wav, reused = cand, True
                    break
        if reused:
            print(f"[voice] seg{i:02d} 复用本地音频 {wav.stat().st_size}B {wav.name}，跳过在线TTS")
        else:
            if engine == "xiaoxiao":
                tts_xiaoxiao(seg["narration"], wav, rate=cfg.get("voice_xiaoxiao_rate", "+8%"))
            elif engine == "neural":
                tts_neural(seg["narration"], wav)
            else:
                tts_wav(seg["narration"], wav, rate)
        dur = media_duration(wav)
        # 段起始时间 = 该段在 SEGS 中的 a
        seg_idx = cfg["segments"].index(seg)
        start = SEGS[seg_idx][1]
        budget = SEGS[seg_idx][2] - start
        flag = "OK" if dur <= budget + 0.4 else "LONG!"
        print(f"[voice] seg{i:02d} start={start:.1f}s dur={dur:.2f}s budget={budget:.1f} {flag}")
        inputs += ["-i", wav]
        ms = int(start * 1000)
        filters.append(f"[{i}:a]adelay={ms}|{ms}[a{i}]")
        labels.append(f"[a{i}]")
    vid_idx = len(segs)
    mix = "".join(labels) + f"amix=inputs={len(labels)}:duration=longest:normalize=0[voice]"
    cmd = [FFMPEG, "-y"] + inputs + ["-i", silent]
    cmd += ["-filter_complex", ";".join(filters) + ";" + mix]
    cmd += ["-map", f"{vid_idx}:v", "-map", "[voice]",
            "-c:v", "copy", "-c:a", "aac", "-b:a", "128k",
            "-shortest", "-movflags", "+faststart", voice_path]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        print("FFMPEG ERR:", r.stderr[-1500:]); raise SystemExit(1)
    print(f"[voice] {voice_path} ({voice_path.stat().st_size/1024/1024:.2f} MB)")
    # 最终成片音轨门禁（2026-12-31 缺陷回流）：实测音轨存在、非静音、音画同步，拦住无声成片
    from viralpipe.audio_check import assert_audio_ok, format_report as audio_report
    audio_rec = assert_audio_ok(voice_path)
    print("[voice] 音轨门禁 PASS：", audio_report(audio_rec).replace("\n", " | "))
    print("[done] 交付：", voice_path, "（供本地HTML/视频号）", gif_path, "（供公众号正文）")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True, help="视频配置 JSON 路径")
    args = ap.parse_args()
    with open(args.config, encoding="utf-8") as f:
        build(json.load(f))


if __name__ == "__main__":
    main()
