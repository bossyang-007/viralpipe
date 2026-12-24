# -*- coding: utf-8 -*-
"""口播节奏与配音段自检模块（阶段 14，backlog 落地）。

借鉴竞品共识，把「旁白听着别扭 / 配音像没念完」这类模糊感受翻译成脚本能拦的指标：
- xueren-wechat-article-video：口播强制 8–25 字短句节奏，长句拆开才跟得上字幕；
- article2media（v1.6/v2.4）：配音逐句质检自动重做——错字/截断/削波/音色漂移检测，
  「模型做判断，脚本做测量」；
- logamee-film-forge：生产与质检分离，正式音频生成后必须按实测音频复核；
- sweety-handdraw-video：声音先行，保留时间戳元数据便于局部重做。

本模块做两件事（全部本地、纯标准库 + 可选 ffmpeg、零模型零显卡）：
1. `check_script`：口播文案节奏——按句切分、有效字数统计，抓过短（<8 字）、
   过长（>25 字给拆句建议）、超硬上限（>40 字报错）、缺句末标点；
2. `check_audio`：配音段成品——逐段解码测时长/峰值/有效电平/削波占比/静音占比/
   首尾静音/尾部是否突断，可选逐段对齐文案查语速，输出需重做段清单（重试钩子）。

设计约束：禁用 os 库（文件操作走 pathlib、外部命令走 subprocess），密钥零涉及，
逐行注释 + 多日志输出，便于无人值守流水线排查。
"""
import array  # 16bit PCM 采样缓冲，标准库即可，免 numpy 依赖
import json  # 报告落盘序列化，ensure_ascii=False 保留中文可读
import logging  # 多日志输出，便于按时间戳排查
import math  # 电平分贝换算与均方根计算
import re  # 口播句切分与拆句标点正则
import subprocess  # 调 ffmpeg 解码任意音频为裸 PCM
import sys  # 判定字节序（大端机需 byteswap）
import wave  # ffmpeg 不可用时 wav 标准库兜底解码
from pathlib import Path  # 全部文件操作走 pathlib，禁用 os 库

# 复用 qc 的有效字数口径与语速阈值，保持「字/秒」单一事实源不漂移
from viralpipe.qc import METRICS, _eff_chars

# 统一日志格式：与各模块保持一致
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("viralpipe.narration")

# 报告结构版本：字段语义变化时递增，便于下游按版本解析
NARRATION_SCHEMA = "viralpipe.narration/1.0"

# 口播节奏指标集：来源见模块 docstring，可配置可测量
RHYTHM = {
    "min_chars": 8,          # 口播短句有效字数下限（xueren 规则 8–25 字）
    "max_chars": 25,         # 口播短句有效字数上限，超过给拆句建议
    "hard_max_chars": 40,    # 硬上限：一口气读不完必须拆，超此报错
    "end_punct": "。！？!?…",  # 认可的句末标点（缺了提示可能一句到底）
}

# 配音段音频成品指标集（阈值均可在调用方覆盖）
AUDIO_LIMITS = {
    "silence_dbfs": -50.0,         # 单帧电平低于此值记为静音帧（20ms 帧 RMS）
    "silent_rms_dbfs": -55.0,      # 整段有效电平低于此值直接判空音（合成失败）
    "min_rms_dbfs": -40.0,         # 整段有效电平低于此值警告过小声
    "max_clip_ratio": 0.001,       # 削波采样占比上限（超过判爆音）
    "clip_level": 0.999,           # |采样| >= 满幅的 99.9% 记为削波
    "max_silence_ratio": 0.60,     # 静音帧占比上限（超过提示空拍过长）
    "min_duration_sec": 0.4,       # 单段最短时长（过短提示可能合成不全）
    "max_trailing_for_abrupt": 0.03,  # 尾静音短于此值且尾部仍响 → 疑突断
    "tail_probe_sec": 0.08,        # 尾部探针窗口（秒）
    "abrupt_tail_rms_dbfs": -25.0, # 尾部探针电平高于此值视为仍在发声（突断）
}

# 解码统一目标采样率与帧长：16k 单声道足够做电平/静音测量
SAMPLE_RATE = 16000
FRAME_SEC = 0.02  # 20ms 静音检测帧

# 句末边界正则：按中文/英文句末与分号、换行切句，保留句末标点便于检查
_SENT_RE = re.compile(r"[^。！？!?；;…\n]+[。！？!?；;…]*")
# 子句边界正则：逗号/顿号/冒号后可作为拆句点
_CLAUSE_RE = re.compile(r"[^，,、：:]+[，,、：:]*")


def _dbfs(ratio: float) -> float:
    """线性幅度比转分贝（0 幅度按 -120dB 兜底，避免 log(0) 异常）。"""
    return 20.0 * math.log10(ratio) if ratio > 0 else -120.0  # 静音给极低电平


def split_sentences(text: str) -> list[str]:
    """把整段口播文案切成句子：按句末标点与分号、换行分句，去空白。

    :param text: 口播文案整段
    :return: 句子列表（保留句末标点；纯标点碎片被丢弃）
    """
    pieces = []  # 结果缓冲
    for raw in _SENT_RE.findall(str(text or "")):  # 正则找每句（含句末标点）
        sentence = raw.strip()  # 去掉首尾空白与换行
        if _eff_chars(sentence) > 0:  # 过滤纯标点碎片，避免空句误报
            pieces.append(sentence)
    return pieces


def _cut_hard(sentence: str, max_chars: int) -> list[str]:
    """无标点可拆时的硬切：按有效字数上限切块，尽量不切在数字/英文词中间。

    :param sentence: 待切句子
    :param max_chars: 每块有效字数上限
    :return: 切块列表（拼接后与原文一致）
    """
    chunks = []  # 结果缓冲
    start = 0  # 当前块起点下标
    while start < len(sentence):  # 逐块下标推进
        count, end = 0, start  # 当前块有效字数与扫描游标
        while end < len(sentence):  # 向后扫描到有效字数上限
            if _eff_chars(sentence[end]) > 0:  # 标点空白不计入有效字数
                if count == max_chars:  # 已攒满上限，当前位置即切点
                    break
                count += 1  # 有效字计数加一
            end += 1  # 游标后移
        # 若切点落在 ASCII 字母数字串中间，优先回退到本块内的词首，避免切断数字/英文词
        # （若整块都在同一条超长 ASCII 串里无边界可退，则按上限硬切，不做无限前移）
        if end < len(sentence) and end > start and sentence[end].isascii() \
                and sentence[end].isalnum() and sentence[end - 1].isascii() \
                and sentence[end - 1].isalnum():
            back = end  # 从切点向前找回词首
            while back > start and sentence[back - 1].isascii() and sentence[back - 1].isalnum():
                back -= 1  # 回退一个字符
            if back > start:  # 找到本块内的词首才调整切点，保证本块不空
                end = back
        if end == start:  # 兜底防御：极端输入至少前进一个字符防死循环
            end = start + 1
        chunks.append(sentence[start:end])  # 收入当前块
        start = end  # 下一块从切点开始
    return chunks


def split_long_sentence(sentence: str, max_chars: int = None) -> list[str]:
    """给过长口播句生成拆句建议：优先在逗号/顿号/冒号处拆，必要时按字数硬切。

    :param sentence: 过长句子
    :param max_chars: 每块有效字数上限，缺省取 RHYTHM["max_chars"]
    :return: 建议拆成的短句列表（拼接后保留全部原文，不丢字）
    """
    limit = RHYTHM["max_chars"] if max_chars is None else int(max_chars)  # 上限兜底
    if limit <= 0:  # 非法上限直接报错，不静默
        raise ValueError(f"max_chars 必须 > 0，实得 {max_chars}")
    if _eff_chars(sentence) <= limit:  # 本来就够短，原样返回
        return [sentence]
    clauses = _CLAUSE_RE.findall(sentence)  # 按子句标点切（原样保留空白，拼回不丢字）
    if not clauses:  # 理论不会走到，防御空输入
        return []
    chunks, buf = [], ""  # 结果与当前合并缓冲（贪心合并到接近上限）
    for clause in clauses:
        # 单个子句仍超上限：先把缓冲吐出，再对子句硬切
        if _eff_chars(clause) > limit:
            if buf:  # 缓冲非空先落块
                chunks.append(buf)
                buf = ""
            pieces = _cut_hard(clause, limit)  # 硬切成合规短块
            chunks.extend(pieces[:-1])  # 除最后一块外都可直接落
            buf = pieces[-1]  # 最后一块留作缓冲，尝试与后续子句合并
            continue
        # 合并后仍不超上限就继续攒，否则先落块再起新块
        if buf and _eff_chars(buf + clause) > limit:
            chunks.append(buf)
            buf = clause
        else:
            buf = buf + clause  # 合并子句（保留原有标点）
    if buf:  # 收尾缓冲落块
        chunks.append(buf)
    return chunks


def check_script(narration: str | list[str]) -> dict:
    """口播文案节奏质检：过短/过长/超硬上限/缺句末标点，超长句附拆句建议。

    :param narration: 整段口播文案（str，自动切句）或逐段文案列表（如视频分段旁白）
    :return: {"sentences", "stats", "errors", "warnings", "ok"}
    """
    errors, warnings = [], []  # 分级问题列表（错误=硬阻断，警告=soft）
    sentences = []  # 逐句记录
    is_str = isinstance(narration, str)  # 整段输入才检查句末标点
    # 统一成 [(段号或 None, 句子)] 便于逐句处理
    items = []
    if is_str:
        items = [(None, s) for s in split_sentences(narration)]
    else:
        for seg_no, seg_text in enumerate(list(narration or []), start=1):  # 逐段切句
            for s in split_sentences(str(seg_text or "")):
                items.append((seg_no, s))
    if not items:  # 空文案直接报错，不让空脚本蒙混过关
        raise ValueError("口播文案为空，无法做节奏质检")
    idx = 0  # 全局句序号
    for seg_no, sentence in items:
        idx += 1
        chars = _eff_chars(sentence)  # 有效朗读字数（剔标点空白）
        rec = {"index": idx, "text": sentence, "chars": chars}  # 记录本句
        if seg_no is not None:
            rec["segment"] = seg_no  # 列表输入保留段号便于定位
        sentences.append(rec)
        target = f"sentence_{idx}"  # 问题定位标签
        # 超硬上限：一口气读不完，报错并要求重写
        if chars > RHYTHM["hard_max_chars"]:
            sug = split_long_sentence(sentence)  # 给出可读拆句建议
            errors.append({"severity": "error", "code": "sentence_over_hard_max",
                           "target": target,
                           "detail": f"{chars} 字 > 硬上限 {RHYTHM['hard_max_chars']} 字，一口气读不完：{sentence[:20]}…",
                           "suggestion": sug})
            log.error("口播超硬上限：第 %d 句 %d 字（上限 %d）", idx, chars,
                      RHYTHM["hard_max_chars"])
        # 超建议上限：警告 + 拆句建议
        elif chars > RHYTHM["max_chars"]:
            sug = split_long_sentence(sentence)
            warnings.append({"severity": "warning", "code": "sentence_too_long",
                             "target": target,
                             "detail": f"{chars} 字 > {RHYTHM['max_chars']} 字，建议拆成 {len(sug)} 句",
                             "suggestion": sug})
            log.warning("口播句偏长：第 %d 句 %d 字（建议 <=%d）", idx, chars,
                        RHYTHM["max_chars"])
        # 过短：多句场景下才提示（单句成篇的短文案不苛责）
        elif chars < RHYTHM["min_chars"] and len(items) > 1:
            warnings.append({"severity": "warning", "code": "sentence_too_short",
                             "target": target,
                             "detail": f"{chars} 字 < {RHYTHM['min_chars']} 字，节奏偏碎，建议与相邻句合并"})
            log.warning("口播句偏碎：第 %d 句 %d 字（建议 >=%d）", idx, chars,
                        RHYTHM["min_chars"])
        # 整段输入时检查句末标点：避免一逗到底的长句逃过切句检测
        if is_str and sentence[-1] not in RHYTHM["end_punct"]:
            warnings.append({"severity": "warning", "code": "sentence_missing_end_punct",
                             "target": target,
                             "detail": f"句末缺少标点（应为 {RHYTHM['end_punct']} 之一）：{sentence[-10:]}"})
            log.warning("口播句缺句末标点：第 %d 句", idx)
    # 统计摘要：平均句长 / 最短 / 最长，便于报告一眼看节奏
    lengths = [s["chars"] for s in sentences]
    stats = {"count": len(sentences), "total_chars": sum(lengths),
             "avg_chars": round(sum(lengths) / len(lengths), 1),
             "min_chars": min(lengths), "max_chars": max(lengths)}
    result = {"sentences": sentences, "stats": stats, "errors": errors,
              "warnings": warnings, "ok": not errors}
    log.info("口播节奏质检：%d 句，平均 %.1f 字（%d–%d），错误 %d 警告 %d",
             stats["count"], stats["avg_chars"], stats["min_chars"],
             stats["max_chars"], len(errors), len(warnings))
    return result


def _ffmpeg_exe() -> str:
    """取 ffmpeg 可执行文件：优先复用 voice 模块已探测的 imageio-ffmpeg 路径。"""
    try:
        from viralpipe.voice import FFMPEG  # 与 voice 模块共用同一探测结果
        return FFMPEG
    except Exception:  # 极端环境兜底走系统 PATH
        return "ffmpeg"


def _decode_wav(path: Path) -> tuple[array.array, int]:
    """wav 标准库兜底解码：仅支持 16bit PCM，多声道混成单声道。

    :param path: wav 文件路径
    :return: (int16 采样数组, 采样率)
    """
    try:
        with wave.open(str(path), "rb") as w:  # 标准库读 wav 头与帧
            channels = w.getnchannels()  # 声道数
            width = w.getsampwidth()  # 字节宽
            rate = w.getframerate()  # 采样率
            raw = w.readframes(w.getnframes())  # 全部帧数据
    except Exception as e:  # 损坏文件/非 PCM 统一报解码失败
        raise ValueError(f"音频解码失败: {path.name} ({e})") from e
    if width != 2:  # 兜底路径只处理 16bit PCM，避免静默算出错电平
        raise ValueError(f"wav 兜底仅支持 16bit PCM: {path.name}（位宽 {width}）")
    arr = array.array("h")  # 16bit 有符号采样
    arr.frombytes(raw[: len(raw) // 2 * 2])  # 忽略可能的奇数字节尾巴
    if sys.byteorder == "big":  # 大端机需转小端解释
        arr.byteswap()
    if channels > 1:  # 多声道按帧平均混成单声道
        mono = array.array("h")  # 单声道缓冲
        for i in range(0, len(arr) - channels + 1, channels):  # 每帧取 channels 个采样
            mono.append(int(sum(arr[i:i + channels]) / channels))  # 帧均值
        arr = mono
    return arr, rate


def _decode_pcm(path: Path) -> tuple[array.array, int]:
    """解码任意音频为 16k 单声道 int16 采样：优先 ffmpeg（支持 wav/mp3/flac），wav 兜底。

    :param path: 音频文件路径
    :return: (int16 采样数组, 采样率)
    :raises ValueError: 文件无法解码或为空
    """
    cmd = [_ffmpeg_exe(), "-v", "error", "-i", str(path), "-f", "s16le",
           "-ac", "1", "-ar", str(SAMPLE_RATE), "-"]  # 裸 PCM 输出到 stdout
    try:
        proc = subprocess.run(cmd, capture_output=True, check=False)  # 同步解码
    except OSError:  # ffmpeg 不存在时 wav 走标准库兜底
        return _decode_wav(path)
    if proc.returncode != 0 or not proc.stdout:  # 空输出/非零退出均判解码失败
        lines = proc.stderr.decode("utf-8", "replace").strip().splitlines()
        reason = lines[-1] if lines else "空输出"  # 取 stderr 末行作原因
        raise ValueError(f"音频解码失败: {path.name} ({reason})")
    samples = array.array("h")  # 16bit 小端 PCM
    samples.frombytes(proc.stdout[: len(proc.stdout) // 2 * 2])  # 丢弃奇数字节
    if sys.byteorder == "big":  # 大端机转本机序
        samples.byteswap()
    return samples, SAMPLE_RATE


def _analyze_audio(samples: array.array, sr: int) -> dict:
    """逐段电平测量：时长/峰值/有效电平/削波占比/静音占比/首尾静音/尾部突断探针。

    :param samples: int16 单声道采样
    :param sr: 采样率
    :return: 指标 dict
    :raises ValueError: 采样为空
    """
    n = len(samples)  # 采样总数
    if n == 0:  # 空音频直接报错，不产出无意义指标
        raise ValueError("音频无采样数据")
    duration = n / float(sr)  # 时长（秒）
    peak_abs = 0  # 峰值绝对值
    sq_sum = 0.0  # 平方和（求 RMS）
    clip_thresh = int(round(AUDIO_LIMITS["clip_level"] * 32768))  # 削波判定阈值
    clip_count = 0  # 削波采样数
    for x in samples:  # 单趟同时算峰值/平方和/削波数
        ax = x if x >= 0 else -x  # 绝对值
        if ax > peak_abs:
            peak_abs = ax
        sq_sum += float(x) * float(x)
        if ax >= clip_thresh:
            clip_count += 1
    peak = peak_abs / 32768.0  # 峰值线性幅度
    rms = math.sqrt(sq_sum / n) / 32768.0  # 有效值线性幅度
    # 20ms 分帧求静音帧：逐帧 RMS 低于 silence_dbfs 记为静音
    frame_len = max(1, int(sr * FRAME_SEC))
    silent_amp = (10.0 ** (AUDIO_LIMITS["silence_dbfs"] / 20.0)) * 32768.0
    flags = []  # 逐帧是否静音
    for start in range(0, n - frame_len + 1, frame_len):  # 只统计完整帧
        frame = samples[start:start + frame_len]
        fr = math.sqrt(sum(float(v) * float(v) for v in frame) / len(frame))
        flags.append(fr < silent_amp)
    if not flags:  # 极短音频不足一帧时整段当一帧处理
        fr = math.sqrt(sq_sum / n)
        flags = [fr < silent_amp]
    silent_count = sum(1 for f in flags if f)  # 静音帧总数
    lead = 0  # 开头连续静音帧数
    while lead < len(flags) and flags[lead]:
        lead += 1
    trail = 0  # 结尾连续静音帧数
    while trail < len(flags) and flags[len(flags) - 1 - trail]:
        trail += 1
    # 尾部探针：末 80ms 电平是否仍高（高且尾静音极短 → 疑合成被截断）
    tail_len = max(1, int(sr * AUDIO_LIMITS["tail_probe_sec"]))
    tail = samples[-tail_len:]
    tail_rms = math.sqrt(sum(float(v) * float(v) for v in tail) / len(tail)) / 32768.0
    actual_frame = frame_len / float(sr)  # 实际帧长（秒）
    return {"duration_sec": round(duration, 3), "sample_rate": sr,
            "peak_dbfs": round(_dbfs(peak), 1), "rms_dbfs": round(_dbfs(rms), 1),
            "clip_ratio": round(clip_count / float(n), 5),
            "silence_ratio": round(silent_count / float(len(flags)), 3),
            "leading_silence_sec": round(lead * actual_frame, 2),
            "trailing_silence_sec": round(trail * actual_frame, 2),
            "tail_rms_dbfs": round(_dbfs(tail_rms), 1)}


def check_audio(files: list, texts: list = None) -> dict:
    """配音段成品自检：逐段测时长/电平/削波/空音/静音/突断，可选对齐文案查语速。

    :param files: 音频路径列表（wav/mp3 等 ffmpeg 可解码格式）
    :param texts: 可选逐段口播文本列表（与 files 等长，查语速超标）
    :return: {"records", "errors", "warnings", "checked", "retry_files", "ok"}
    """
    paths = [Path(f) for f in list(files or [])]  # 统一 Path
    if texts is not None:
        texts = list(texts)  # 拷贝避免改调用方
        if len(texts) != len(paths):  # 段数不齐无法逐段对齐，直接报错
            raise ValueError(f"音频段数与文案段数不一致：{len(paths)} vs {len(texts)}")
    errors, warnings, records, retry_files = [], [], [], []  # 汇总容器
    for i, p in enumerate(paths):
        label = p.name  # 报告标签用文件名
        target = f"audio_{i + 1}"  # 问题定位标签（带段号）
        file_errors = []  # 本段错误（决定是否进 retry_files）
        # 文件缺失/解码失败都归「不可读」错误，并进重做清单
        if not p.exists():
            item = {"severity": "error", "code": "audio_unreadable", "target": target,
                    "detail": f"{label} 文件不存在"}
            errors.append(item)
            file_errors.append(item)
            retry_files.append(str(p))
            records.append({"file": label, "path": str(p), "ok": False,
                            "error": "audio_unreadable"})  # 留占位记录便于逐段对照
            log.error("配音段缺失：%s", p)
            continue
        try:
            samples, sr = _decode_pcm(p)  # 解码为 16bit 单声道
            m = _analyze_audio(samples, sr)  # 测量电平指标
        except ValueError as e:  # 损坏/空文件统一记不可读
            item = {"severity": "error", "code": "audio_unreadable", "target": target,
                    "detail": f"{label}: {e}"}
            errors.append(item)
            file_errors.append(item)
            retry_files.append(str(p))
            records.append({"file": label, "path": str(p), "ok": False,
                            "error": "audio_unreadable"})  # 留占位记录便于逐段对照
            log.error("配音段不可读：%s (%s)", p, e)
            continue
        rec = {"file": label, "path": str(p), **m, "ok": True}  # 本段记录
        # 空音判定：整体静音帧占比极高或有效电平低于 -55dB，基本是合成失败
        if m["silence_ratio"] >= 0.95 or m["rms_dbfs"] <= AUDIO_LIMITS["silent_rms_dbfs"]:
            file_errors.append({"severity": "error", "code": "audio_silent",
                                "target": target,
                                "detail": f"{label} 几乎无声（rms {m['rms_dbfs']}dB，静音占比 {m['silence_ratio']}）"})
        else:
            # 过小声：有效电平低于下限但还没到空音
            if m["rms_dbfs"] < AUDIO_LIMITS["min_rms_dbfs"]:
                warnings.append({"severity": "warning", "code": "audio_too_quiet",
                                 "target": target,
                                 "detail": f"{label} 电平偏小（rms {m['rms_dbfs']}dB < {AUDIO_LIMITS['min_rms_dbfs']}dB）"})
            # 静音帧过多：停顿/空拍太长
            if m["silence_ratio"] > AUDIO_LIMITS["max_silence_ratio"]:
                warnings.append({"severity": "warning", "code": "audio_silence_ratio",
                                 "target": target,
                                 "detail": f"{label} 静音占比 {m['silence_ratio']} > {AUDIO_LIMITS['max_silence_ratio']}"})
            # 尾部突断：尾静音极短且尾部仍在响，疑似合成截断
            if m["trailing_silence_sec"] <= AUDIO_LIMITS["max_trailing_for_abrupt"] \
                    and m["tail_rms_dbfs"] > AUDIO_LIMITS["abrupt_tail_rms_dbfs"]:
                warnings.append({"severity": "warning", "code": "audio_abrupt_end",
                                 "target": target,
                                 "detail": f"{label} 尾部仍在发声（{m['tail_rms_dbfs']}dB）且尾静音仅 {m['trailing_silence_sec']}s，疑被截断"})
        # 削波/爆音：满幅采样占比超阈值
        if m["clip_ratio"] > AUDIO_LIMITS["max_clip_ratio"]:
            file_errors.append({"severity": "error", "code": "audio_clipped",
                                "target": target,
                                "detail": f"{label} 削波采样占比 {m['clip_ratio']} > {AUDIO_LIMITS['max_clip_ratio']}"})
        # 过短：不足 0.4s 提示可能合成不全
        if m["duration_sec"] < AUDIO_LIMITS["min_duration_sec"]:
            warnings.append({"severity": "warning", "code": "audio_too_short",
                             "target": target,
                             "detail": f"{label} 时长 {m['duration_sec']}s < {AUDIO_LIMITS['min_duration_sec']}s"})
        # 可选逐段语速：与 qc 同一口径（有效字数 / 实测时长 ≤ max_chars_per_sec）
        if texts is not None:
            chars = _eff_chars(texts[i])  # 对应文案有效字数
            cps = chars / m["duration_sec"] if m["duration_sec"] > 0 else 0.0
            rec["chars"] = chars  # 记录以便报告核对
            rec["chars_per_sec"] = round(cps, 2)
            if cps > METRICS["max_chars_per_sec"]:
                file_errors.append({"severity": "error", "code": "audio_pace_too_fast",
                                    "target": target,
                                    "detail": f"{label} 语速 {cps:.2f} 字/秒 > {METRICS['max_chars_per_sec']}（{chars} 字 / {m['duration_sec']}s）"})
        # 本段有错误则记入需重做清单，供调用方只重合成失败段
        if file_errors:
            rec["ok"] = False
            retry_files.append(str(p))
            errors.extend(file_errors)
        records.append(rec)
    result = {"records": records, "errors": errors, "warnings": warnings,
              "checked": len(records), "retry_files": retry_files,
              "ok": not errors}
    log.info("配音段自检：%d 段，错误 %d，警告 %d，需重做 %d 段",
             len(records), len(errors), len(warnings), len(retry_files))
    return result


def run_narration_qc(text=None, files=None, texts=None, strict: bool = False) -> dict:
    """口播质检总入口：文案节奏 + 配音段成品双检，汇总可证伪总开关。

    :param text: 口播文案（整段 str 或逐段列表），None 跳过文案检查
    :param files: 配音段音频路径列表，None 跳过音频检查
    :param texts: 与 files 逐段对应的文案（查语速，可选）
    :param strict: True 时警告也算失败（CLI --strict 硬门槛）
    :return: 结构化报告 dict（schema/checks/errors/warnings/strict/all_ok + script/audio）
    """
    if text is None and not files:  # 两样都没给无从质检，直接报错
        raise ValueError("至少提供口播文案或配音音频之一")
    errors, warnings, checks, report = [], [], {}, {"schema": NARRATION_SCHEMA}
    if text is not None:
        r = check_script(text)  # 文案节奏
        errors.extend(r["errors"])
        warnings.extend(r["warnings"])
        checks["script_ok"] = r["ok"]
        report["script"] = {k: v for k, v in r.items() if k not in ("errors", "warnings")}
    if files:
        a = check_audio(files, texts)  # 配音成品
        errors.extend(a["errors"])
        warnings.extend(a["warnings"])
        checks["audio_ok"] = a["ok"]
        report["audio"] = {k: v for k, v in a.items() if k not in ("errors", "warnings")}
    # 总开关：默认只卡错误；strict=True 时警告也一票否决
    blocking = errors + (warnings if strict else [])
    checks["all_ok"] = not blocking
    report.update({"checks": checks, "errors": errors, "warnings": warnings,
                   "strict": bool(strict), "all_ok": checks["all_ok"]})
    log.info("口播质检汇总：errors=%d warnings=%d strict=%s all_ok=%s",
             len(errors), len(warnings), strict, report["all_ok"])
    return report


def format_report(report: dict) -> str:
    """把口播质检报告渲染成人类可读纯文本（CLI 打印 / --report 落盘）。"""
    lines = ["viralpipe 口播质检报告", f"schema: {report.get('schema', NARRATION_SCHEMA)}"]
    for name, ok in report.get("checks", {}).items():  # 各维度开关
        lines.append(f"  {name}: {'OK' if ok else 'FAIL'}")
    script = report.get("script")  # 文案节奏摘要
    if isinstance(script, dict):
        s = script.get("stats", {})
        lines.append(f"口播文案: {s.get('count', 0)} 句，平均 {s.get('avg_chars', 0)} 字"
                     f"（{s.get('min_chars', 0)}–{s.get('max_chars', 0)} 字）")
    audio = report.get("audio")  # 配音段摘要
    if isinstance(audio, dict):
        lines.append(f"配音段: 检查 {audio.get('checked', 0)} 段，"
                     f"需重做 {len(audio.get('retry_files', []))} 段")
        for rec in audio.get("records", []):  # 逐段指标行
            if "duration_sec" not in rec:  # 不可读占位记录只打失败原因
                lines.append(f"  {rec['file']}: FAIL（{rec.get('error', 'unknown')}）")
                continue
            lines.append(f"  {rec['file']}: {rec['duration_sec']}s / "
                         f"rms {rec['rms_dbfs']}dB / 峰值 {rec['peak_dbfs']}dB / "
                         f"削波 {rec['clip_ratio']} / 静音 {rec['silence_ratio']} / "
                         f"{'OK' if rec.get('ok') else 'FAIL'}")
        for rf in audio.get("retry_files", []):  # 重做清单，便于断点续传只补失败段
            lines.append(f"  需重做: {rf}")
    lines.append(f"错误: {len(report.get('errors', []))}  "
                 f"警告: {len(report.get('warnings', []))}")
    for item in report.get("errors", []) + report.get("warnings", []):  # 逐条问题
        sug = item.get("suggestion")
        extra = f" → 建议拆句: {' / '.join(sug)}" if sug else ""
        lines.append(f"  [{item['severity'].upper()}] {item['code']} "
                     f"{item.get('target', '')}: {item['detail']}{extra}")
    lines.append(f"结论: {'PASS' if report.get('all_ok') else 'FAIL'}")
    return "\n".join(lines)


def dump_report(report: dict, out=None, print_report=None) -> None:
    """落盘可选 JSON 报告与文本报告（路径为 None 时跳过）。"""
    if out:  # JSON 报告：下游流水线消费
        p = Path(out)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        log.info("JSON 报告已落盘: %s", p)
    if print_report:  # 文本报告：人读/贴日志
        p = Path(print_report)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(format_report(report), encoding="utf-8")
        log.info("文本报告已落盘: %s", p)
