# -*- coding: utf-8 -*-
"""音频母带处理模块（阶段 17，backlog 落地）：响度归一闭环 + 保调降速 + 成品回测回执。

把「旁白听着忽大忽小 / 语速太赶」这类只能靠耳朵判的问题，做成能测量、能闭环、能回执的脚本动作：
1. 响度归一 `normalize_file` / `normalize_batch`：两遍 EBU R128（ffmpeg loudnorm）先测后渲，
   渲完立刻回测成品（含 mp3 有损编码后的实际电平），没落进目标窗口就按残差加 `volume` 增益
   + `alimiter` 砖墙限幅做闭环修正，最多 max_rounds 轮，直到「集成响度在 ±tolerance 内 且
   真峰值不越天花板」才写 PASS 回执；已达标文件默认跳过不重编码（幂等、不产生世代损失）。
2. 语速保调降速 `plan_tempo` / `change_tempo` / `apply_tempo_batch`：字幕/口播偏快时，用
   ffmpeg `atempo`（WSOLA 时间伸缩，保持音高不变成花栗鼠）按规划倍率放慢；放慢幅度封顶
   max_tempo_slowdown（默认 15%，倍率下限 0.85），放不满 15% 就能达标才动手，否则不硬压，
   直接报 tempo_over_limit 并给出拆句建议（复用 narration 的标点优先拆句）。
3. 响度验收 `run_loudness_qc`：逐文件测 LUFS / 真峰值 / LRA，超窗（太小声/太大声）或真峰值
   越线都算错误，输出可机读 JSON + 可读文本报告，退出码 0/1/2 契约。

阈值来源（2026-12 雷达十五查，均为社区通行参考惯例，非平台官方强制值）：
- ffmpeg-lufs-voiceover-mastering：两遍 loudnorm 到 -14 LUFS / -1.5 dBTP，导出后回测验收；
- Sound Studio：交付前解码回测写回执，有损编码把峰值顶过上限要重做；
- audio-loudness-lufs-core：目标窗 ±1 LU、超限自动 clamp；
- article2media：旁白偏快用 atempo 保持音高放慢 ≤15%（floor 0.85）；
- Audio Studio Master：两遍渲染响度闭环 + 砖墙限幅；
- 实测 edge-tts 原始输出普遍在 -22 ~ -25 LUFS，所以「配音后响度修正」必须是流水线默认步骤。

设计约束：禁用 os 库（文件走 pathlib、外部命令走 subprocess），零第三方依赖（ffmpeg 复用
imageio-ffmpeg 自带二进制），逐行注释 + 多日志输出，便于无人值守流水线排查。
"""
import json  # 报告落盘序列化，ensure_ascii=False 保留中文可读
import logging  # 多日志输出，便于按时间戳排查
import math  # 倍率向下截断与限幅线性幅度换算
import re  # loudnorm 输出的 JSON 块抽取
import shutil  # 达标跳过时把成品原样拷贝到目标路径
import subprocess  # 调 ffmpeg 做测量 / 渲染 / 时间伸缩
from pathlib import Path  # 全部文件操作走 pathlib，禁用 os 库

# 复用 qc 的语速阈值（字/秒）作单一事实源，避免各模块各写一份漂移
from viralpipe.qc import METRICS, _eff_chars

# 复用 narration 的 ffmpeg 探测、PCM 解码（测时长）与拆句建议
from viralpipe.narration import _decode_pcm, _ffmpeg_exe, split_long_sentence

# 统一日志格式：与各模块保持一致
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("viralpipe.mastering")

# 报告结构版本：字段语义变化时递增，便于下游按版本解析
LOUDNESS_SCHEMA = "viralpipe.loudness/1.0"  # 响度验收报告 schema
TEMPO_SCHEMA = "viralpipe.tempo/1.0"        # 保调降速报告 schema

# 响度与降速的总指标集（全部可在调用方按需覆盖）
LOUDNESS_TARGETS = {
    "target_lufs": -14.0,         # 目标集成响度（LUFS，EBU R128 / ITU-R BS.1770 口径）
    "tolerance_lu": 1.0,          # 目标窗口 ±LU（短视频/播客通行惯例 ±1 LU）
    "max_true_peak_dbtp": -1.5,   # 真峰值天花板（dBTP），留余量防平台二次编码削波
    "lra": 11.0,                  # loudnorm 目标响度范围参数（LU）
    "max_rounds": 5,              # 闭环最多渲染轮数（测→渲→回测→按残差修正）
    "limiter_margin_db": 0.3,     # 限幅器相对天花板的余量（给采样间峰值留 headroom）
    "max_tempo_slowdown": 0.15,   # 保调降速最大放慢幅度（0.15 = 最多放慢 15%，倍率下限 0.85）
}

# 平台档位预设：一份配置切换验收口径（口径为社区惯例参考值，非平台官方强制标准）
PLATFORM_PRESETS = {
    "short_video": {"target_lufs": -14.0, "max_true_peak_dbtp": -1.5, "tolerance_lu": 1.0},   # 短视频/视频号
    "podcast": {"target_lufs": -16.0, "max_true_peak_dbtp": -1.5, "tolerance_lu": 1.0},       # 播客立体声
    "podcast_mono": {"target_lufs": -19.0, "max_true_peak_dbtp": -1.5, "tolerance_lu": 1.0},  # 播客单声道
    "broadcast": {"target_lufs": -23.0, "max_true_peak_dbtp": -1.0, "tolerance_lu": 0.5},     # 广播 EBU R128
}

# 每个指标键的合法区间（下界, 上界）：越界直接报 ValueError，不静默回退
_TARGET_RANGES = {
    "target_lufs": (-40.0, 0.0),
    "tolerance_lu": (0.1, 6.0),
    "max_true_peak_dbtp": (-10.0, 0.0),
    "lra": (1.0, 20.0),
    "max_rounds": (1, 8),
    "limiter_margin_db": (0.0, 2.0),
    "max_tempo_slowdown": (0.0, 0.5),
}

# 输出编码参数：按目标后缀选编码器（wav 无损 / mp3 192k / flac 无损压缩 / m4a AAC）
_ENCODERS = {
    ".wav": ["-c:a", "pcm_s16le"],
    ".mp3": ["-c:a", "libmp3lame", "-b:a", "192k"],
    ".flac": ["-c:a", "flac"],
    ".m4a": ["-c:a", "aac", "-b:a", "192k"],
}

# atempo 单节有效区间：超过该区间要拆成多节串联（老版本 ffmpeg 只认 0.5–2.0）
_ATEMPO_MIN = 0.5
_ATEMPO_MAX = 2.0

# 闭环步进增益：限幅器介入时会吃掉一部分 volume 增益（实测响应斜率约 0.4–0.6 dB/dB），
# 按残差放大 1.35 倍步进能把 4 轮收敛压到 2–3 轮；若超调则下一轮残差为负自动回调。
_GAIN_STEP_GAIN = 1.35

# 闭环内控瞄准线（LU）：验收窗口是 ±tolerance（默认 ±1 LU），但实测两遍 loudnorm 常落在窗口边缘
# （-14.9 之类），再补一轮把成品拉回目标附近，给平台侧二次处理留余量；aim 取 tolerance 与 0.3 的较小值。
_AIM_LU = 0.3


def resolve_targets(overrides: dict = None, preset: str = None) -> dict:
    """组装并校验响度/降速目标：先取默认值，叠加平台预设，再叠加显式覆盖。

    :param overrides: 显式覆盖 dict（键须在 LOUDNESS_TARGETS 内，值为 None 的键忽略）
    :param preset: 平台档位名（见 PLATFORM_PRESETS），None 表示不套预设
    :return: 完整目标 dict（含全部键）
    :raises ValueError: 预设名未知、覆盖键未知或取值越界
    """
    t = dict(LOUDNESS_TARGETS)  # 从默认目标起步，不改全局常量
    if preset:  # 套平台预设
        if preset not in PLATFORM_PRESETS:  # 未知档位不静默回退
            raise ValueError(f"未知响度档位 {preset!r}，可选：{', '.join(PLATFORM_PRESETS)}")
        t.update(PLATFORM_PRESETS[preset])  # 预设只覆盖它声明的那几个键
    for key, value in (overrides or {}).items():  # 显式覆盖优先级最高
        if value is None:  # CLI 未传的参数是 None，跳过
            continue
        if key not in _TARGET_RANGES:  # 拼错的键直接报错，不悄悄丢弃
            raise ValueError(f"未知目标键 {key!r}，可选：{', '.join(_TARGET_RANGES)}")
        low, high = _TARGET_RANGES[key]  # 合法区间
        try:
            num = float(value)  # 统一转数值再校验
        except (TypeError, ValueError) as e:
            raise ValueError(f"目标 {key} 取值非法：{value!r}") from e
        if key == "max_rounds":  # 轮数必须是正整数（否则循环语义不清）
            if num != int(num):
                raise ValueError(f"max_rounds 必须为整数，实得 {value!r}")
            num = int(num)
        if not (low <= num <= high):  # 越界报错
            raise ValueError(f"目标 {key}={value!r} 超出合法区间 [{low}, {high}]")
        t[key] = num  # 通过校验才落定
    return t


def _num(raw) -> float | None:
    """把 loudnorm JSON 里的字符串数值转 float；-inf / 非数字返回 None。"""
    try:
        val = float(raw)  # "−23.09" → -23.09
    except (TypeError, ValueError):
        return None  # 缺失字段按 None 处理
    return val if math.isfinite(val) else None  # -inf（静音）不算有效数值


def measure_loudness(path, targets: dict = None) -> dict:
    """用 ffmpeg loudnorm（EBU R128）实测一个音频文件的集成响度与真峰值。

    :param path: 音频路径（wav/mp3 等 ffmpeg 可解码格式）
    :param targets: 可选目标覆盖（只影响测量时 loudnorm 的目标参数，不影响读数口径）
    :return: {"file","path","lufs","true_peak","lra","threshold","target_offset","silent"}
             lufs 为 None 且 silent=True 表示整段近似无声（-inf），无法给响度读数
    :raises ValueError: 文件不存在、ffmpeg 不可用或输出无法解析
    """
    p = Path(path)  # 统一 pathlib
    if not p.exists():  # 提前拦缺失文件，报错信息更直白
        raise ValueError(f"音频文件不存在: {p}")
    t = resolve_targets(targets)  # 归一目标参数（也做范围校验）
    # 第一遍：只测不写，loudnorm 把实测统计量以 JSON 打到 stderr 末尾
    chain = (f"loudnorm=I={t['target_lufs']}:TP={t['max_true_peak_dbtp']}:"
             f"LRA={t['lra']}:print_format=json")
    cmd = [_ffmpeg_exe(), "-hide_banner", "-nostats", "-i", str(p),
           "-af", chain, "-f", "null", "-"]
    try:
        proc = subprocess.run(cmd, capture_output=True, check=False)  # 同步跑完
    except OSError as e:  # ffmpeg 不存在/不可执行
        raise ValueError(f"ffmpeg 不可用: {e}") from e
    stderr = proc.stderr.decode("utf-8", "replace")  # 统计 JSON 在 stderr
    blocks = [b for b in re.findall(r"\{[^{}]*\}", stderr) if "input_i" in b]  # 只取 loudnorm 的 JSON 块
    if proc.returncode != 0 or not blocks:  # 非零退出或没吐 JSON 都算测量失败
        lines = [ln for ln in stderr.strip().splitlines() if ln.strip()]
        reason = lines[-1] if lines else "空输出"
        raise ValueError(f"响度测量失败: {p.name} ({reason})")
    data = json.loads(blocks[-1])  # 末块即本次 loudnorm 的完整统计
    lufs = _num(data.get("input_i"))  # 集成响度 LUFS
    tp = _num(data.get("input_tp"))  # 真峰值 dBTP
    lra = _num(data.get("input_lra"))  # 响度范围 LU
    rec = {"file": p.name, "path": str(p),
           "lufs": round(lufs, 2) if lufs is not None else None,
           "true_peak": round(tp, 2) if tp is not None else None,
           "lra": round(lra, 2) if lra is not None else None,
           "threshold": _num(data.get("input_thresh")),  # 门限电平，二遍归一要用
           "target_offset": _num(data.get("target_offset")),  # 目标偏移，二遍归一要用
           "silent": lufs is None}  # -inf 即整段近似无声
    log.info("响度测量 %s: %s LUFS / %s dBTP / LRA %s",
             p.name, rec["lufs"], rec["true_peak"], rec["lra"])
    return rec


def _encode_args(dst: Path) -> list:
    """按目标后缀返回编码参数；不支持的后缀报 ValueError。"""
    args = _ENCODERS.get(dst.suffix.lower())  # 大小写不敏感
    if not args:  # 未知后缀不猜编码器
        raise ValueError(f"不支持的输出格式: {dst.suffix or '(无后缀)'}（支持 wav/mp3/flac/m4a）")
    return list(args)  # 拷贝一份避免调用方误改全局


def _render(src: Path, dst: Path, filter_chain: str, encoder: list) -> None:
    """跑一遍 ffmpeg 渲染：src 经 filter_chain 处理后按 encoder 编码写到 dst。"""
    dst.parent.mkdir(parents=True, exist_ok=True)  # 目标目录不存在就建
    cmd = [_ffmpeg_exe(), "-hide_banner", "-nostats", "-y", "-i", str(src),
           "-af", filter_chain, *encoder, str(dst)]
    try:
        proc = subprocess.run(cmd, capture_output=True, check=False)  # 同步渲染
    except OSError as e:  # ffmpeg 不可用
        raise ValueError(f"ffmpeg 不可用: {e}") from e
    if proc.returncode != 0 or not dst.exists() or dst.stat().st_size == 0:  # 失败或空文件都判渲染失败
        lines = [ln for ln in proc.stderr.decode("utf-8", "replace").strip().splitlines() if ln.strip()]
        reason = lines[-1] if lines else "空输出"
        if dst.exists() and dst.stat().st_size == 0:  # 清理半截空文件，防下游误当成品
            dst.unlink()
        raise ValueError(f"母带渲染失败: {reason}")


def _limiter_chain(max_tp: float, margin: float) -> str:
    """闭环修正用的后级链：volume 增益由调用方拼，这里给出砖墙限幅段。

    alimiter 的 limit 取线性幅度（10^(dB/20)）；level=disabled 关掉它自带的自动拉满，
    否则会把我们精心控的响度又推回 0dB。attack/release 用 5ms/50ms 兼顾人声瞬态与自然度。
    """
    limit_lin = 10.0 ** ((max_tp - margin) / 20.0)  # dBTP → 线性幅度（留 margin 余量）
    return (f"alimiter=limit={limit_lin:.4f}:level=disabled:attack=5:release=50")


def normalize_file(src, dst, targets: dict = None, skip_if_ok: bool = True) -> dict:
    """单文件响度归一：两遍 loudnorm 打底 + 残差闭环（volume+alimiter 修正）+ 成品回测回执。

    :param src: 源音频路径（wav/mp3/flac/m4a）
    :param dst: 目标音频路径（后缀决定编码格式；src==dst 时请改用 normalize_batch(in_place=True)）
    :param targets: 可选目标覆盖（见 resolve_targets）
    :param skip_if_ok: True 时源文件已在目标窗口内且峰值合规就直接跳过（已达标不重编码，幂等）
    :return: 回执 dict：src/dst/ok/skipped/rounds/gain_db/input/output/delta_lu/history/error
    :raises ValueError: 文件缺失、静音无法归一、格式不支持或渲染失败
    """
    src_p, dst_p = Path(src), Path(dst)  # 统一 pathlib
    t = resolve_targets(targets)  # 校验并拿全量目标
    if not src_p.exists():  # 缺失直接报错
        raise ValueError(f"音频文件不存在: {src_p}")
    if src_p.resolve() == dst_p.resolve():  # ffmpeg 不能原地读写同一路径
        raise ValueError("normalize_file 不支持 src 与 dst 同一路径，请用 normalize_batch(in_place=True)")
    m0 = measure_loudness(src_p, t)  # 第一遍：测输入
    if m0["silent"]:  # 静音没有可归一的响度
        raise ValueError(f"音频近似静音（无响度读数），无法归一: {src_p.name}")
    target, tol, max_tp = t["target_lufs"], t["tolerance_lu"], t["max_true_peak_dbtp"]
    input_view = {"lufs": m0["lufs"], "true_peak": m0["true_peak"], "lra": m0["lra"]}

    def _in_window(lufs: float, tp) -> bool:
        """判定读数是否落进「响度 ±tolerance 且 真峰值不越天花板」。"""
        tp_ok = tp is None or tp <= max_tp + 1e-9  # 测不到真峰值时只卡响度，不冤杀
        return abs(lufs - target) <= tol + 1e-9 and tp_ok

    # 已达标：跳过不重编码（避免有损世代损失），需要异路径交付时原样拷贝
    if skip_if_ok and _in_window(m0["lufs"], m0["true_peak"]):
        dst_p.parent.mkdir(parents=True, exist_ok=True)  # 保证目标目录存在
        shutil.copyfile(src_p, dst_p)  # 字节级拷贝，不改音频
        log.info("响度已达标，跳过重编码: %s（%.2f LUFS）", src_p.name, m0["lufs"])
        return {"src": str(src_p), "dst": str(dst_p), "ok": True, "skipped": True,
                "rounds": 0, "gain_db": 0.0, "target_lufs": target, "tolerance_lu": tol,
                "max_true_peak_dbtp": max_tp, "input": input_view,
                "output": dict(input_view), "delta_lu": round(m0["lufs"] - target, 2),
                "history": [], "error": None}

    encoder = _encode_args(dst_p)  # 目标格式校验（提前失败，别等渲染完才发现后缀不对）
    # 二遍 loudnorm 的实测参数：统计量齐全才走「线性优先」的双遍模式，缺了就退回单遍动态模式
    if None not in (m0["lufs"], m0["true_peak"], m0["lra"], m0["threshold"], m0["target_offset"]):
        base = (f"loudnorm=I={target}:TP={max_tp}:LRA={t['lra']}"
                f":measured_I={m0['lufs']}:measured_TP={m0['true_peak']}"
                f":measured_LRA={m0['lra']}:measured_thresh={m0['threshold']}"
                f":offset={m0['target_offset']}:linear=true")
    else:  # 统计量缺失（极端素材）：单遍 loudnorm，闭环修正照样能兜住
        base = f"loudnorm=I={target}:TP={max_tp}:LRA={t['lra']}"
    limiter = _limiter_chain(max_tp, t["limiter_margin_db"])  # 闭环后级限幅段
    aim = min(tol, _AIM_LU)  # 闭环内控瞄准线：比验收窗口更严，成品不贴边

    def _render_round(gain_db: float) -> dict:
        """按当前累计增益渲一轮到 dst，回测成品并返回读数。"""
        chain = base  # 第 1 轮 gain=0 只走 loudnorm
        if abs(gain_db) > 1e-9:  # 需要修正才拼 volume + 限幅
            chain = f"{base},volume={gain_db:.2f}dB,{limiter}"
        _render(src_p, dst_p, chain, encoder)  # 落盘成品
        m = measure_loudness(dst_p, t)  # 回测成品（有损编码后的真实电平）
        if m["silent"] or m["lufs"] is None:  # 渲出静音说明链路坏了，拿不到读数
            raise ValueError(f"归一输出无法测量: {dst_p.name}")
        return m

    gain_db = 0.0  # 累计修正增益（相对 loudnorm 输出的后级 volume）
    history = []  # 每轮实测留痕，便于复盘闭环轨迹
    best = None  # 最佳轮 (偏离分, 轮号, 增益, 读数)，不收敛时交付最接近目标的一轮
    final_m = None  # 最终交付轮的读数
    rounds = 0  # 实际渲染轮数
    for rnd in range(1, int(t["max_rounds"]) + 1):
        rounds = rnd  # 记录轮号
        m = _render_round(gain_db)  # 渲染 + 回测
        err = round(target - m["lufs"], 2)  # 响度残差（正=偏小要加，负=偏大要减）
        tp_over = (m["true_peak"] - max_tp) if m["true_peak"] is not None else 0.0  # 真峰值越线量
        ok = abs(err) <= aim + 1e-9 and tp_over <= 1e-9  # 本轮是否收敛到内控瞄准线
        history.append({"round": rnd, "gain_db": round(gain_db, 2), "lufs": m["lufs"],
                        "true_peak": m["true_peak"], "error_lu": err, "ok": ok,
                        "in_window": abs(err) <= tol + 1e-9})  # in_window=已进验收窗口（最终口径）
        log.info("响度归一 %s 第 %d 轮: gain %+.2fdB → %.2f LUFS / %.2f dBTP（残差 %+.2f LU）%s",
                 src_p.name, rnd, gain_db, m["lufs"], m["true_peak"] or 0.0, err,
                 " 达标" if ok else "")
        score = abs(err) + max(0.0, tp_over) * 2.0  # 评分：偏离 + 峰值越线双倍罚
        if best is None or score < best[0]:  # 记录更优轮
            best = (score, rnd, gain_db, m)
        if ok:  # 达标立刻停，不多做一轮
            final_m = m
            break
        # 没达标：算下一轮要加的增益——峰值越线优先降增益，否则按响度残差补
        if tp_over > 1e-9:  # 真峰值顶破天花板
            gain_db = round(gain_db - tp_over - t["limiter_margin_db"], 2)
        else:  # 响度没到窗口：按残差 × 步进增益补（限幅器会吃掉一部分，故放大步进逐轮逼近）
            gain_db = round(gain_db + err * _GAIN_STEP_GAIN, 2)
        gain_db = max(-30.0, min(30.0, gain_db))  # 增益封顶防极端素材把闭环推飞

    ok_final = history[-1]["ok"] if history else False  # 最后一轮是否达标
    if not ok_final and best is not None and best[1] != rounds:
        # 闭环到顶（max_rounds 用尽）仍未达标：把最接近目标的那轮重新渲成最终交付
        rounds += 1  # 这次补渲也算一轮
        final_m = _render_round(best[2])  # 用最佳增益重渲
        gain_db = best[2]  # 交付增益同步成最佳轮
        log.warning("响度闭环 %d 轮未进窗口，回退交付最接近目标的一轮（gain %+.2fdB）", rounds - 1, gain_db)
    elif final_m is None:  # 没达标且 best 就是最后一轮：直接用当前读数
        final_m = best[3] if best else m
    err_final = round(final_m["lufs"] - target, 2)  # 交付轮相对目标的偏差（LU）
    tp_final_ok = final_m["true_peak"] is None or final_m["true_peak"] <= max_tp + 1e-9  # 峰值是否合规
    lu_ok = abs(final_m["lufs"] - target) <= tol + 1e-9  # 响度是否合规
    ok = lu_ok and tp_final_ok  # 总开关
    error = None  # 失败原因代码
    if not lu_ok:  # 响度仍出窗
        error = "normalize_out_of_tolerance"
    elif not tp_final_ok:  # 峰值仍越线
        error = "normalize_true_peak_exceeded"
    result = {"src": str(src_p), "dst": str(dst_p), "ok": ok, "skipped": False,
              "rounds": rounds, "gain_db": round(gain_db, 2),
              "target_lufs": target, "tolerance_lu": tol, "max_true_peak_dbtp": max_tp,
              "input": input_view,
              "output": {"lufs": final_m["lufs"], "true_peak": final_m["true_peak"],
                         "lra": final_m["lra"]},
              "delta_lu": err_final, "history": history, "error": error}
    log.info("响度归一完成 %s → %s: %s LUFS / %s dBTP（%d 轮，增益 %+.2fdB，%s）",
             src_p.name, dst_p.name, final_m["lufs"], final_m["true_peak"], rounds, gain_db,
             "PASS" if ok else f"FAIL:{error}")
    return result


def normalize_batch(files: list, out_dir=None, in_place: bool = False,
                    targets: dict = None) -> dict:
    """批量响度归一：输出到目录或原地替换（原地仅在回执 PASS 时才覆盖原件）。

    :param files: 源音频路径列表
    :param out_dir: 输出目录（与 in_place 二选一）
    :param in_place: True 时原地替换（先渲临时文件，回测 PASS 才原子替换，失败保留原件）
    :param targets: 可选目标覆盖
    :return: {"schema","kind","targets","records","errors","warnings","checked","normalized","skipped","ok"}
    :raises ValueError: 既没给 out_dir 又没开 in_place、或两者同时给、或文件列表为空
    """
    paths = [Path(f) for f in list(files or [])]  # 统一 pathlib
    if not paths:  # 空列表无从处理
        raise ValueError("至少提供一个音频文件")
    if not out_dir and not in_place:  # 没给交付去向
        raise ValueError("必须指定 out_dir 或 in_place=True 之一")
    if out_dir and in_place:  # 两种去向互斥，避免语义含糊
        raise ValueError("out_dir 与 in_place 只能二选一")
    t = resolve_targets(targets)  # 校验目标
    records, errors = [], []  # 汇总容器
    normalized = skipped = 0  # 计数：实际归一数 / 已达标跳过数
    for p in paths:
        label = p.name  # 报告标签
        if in_place:  # 原地模式：先写同目录临时文件，PASS 再替换
            work = p.with_name(f"{p.stem}.norm_tmp{p.suffix}")  # 临时成品路径（同目录保证可原子替换）
        else:  # 输出目录模式
            work = Path(out_dir) / p.name  # 同名落到输出目录
        try:
            rec = normalize_file(p, work, targets=t)  # 单文件归一（含回测）
        except ValueError as e:  # 缺失/损坏/渲染失败：记错误继续下一个，不中断批量
            if in_place and work.exists():  # 清理可能残留的临时文件
                work.unlink()
            errors.append({"severity": "error", "code": "normalize_failed", "target": label,
                           "detail": f"{label}: {e}"})
            records.append({"file": label, "path": str(p), "ok": False, "skipped": False,
                            "error": "normalize_failed", "detail": str(e)})
            log.error("响度归一失败 %s: %s", label, e)
            continue
        rec["file"] = label  # 报告里统一带文件名
        if in_place:
            rec["in_place"] = True  # 标记原地模式
            if rec["skipped"]:  # 已达标、什么都没改
                rec["dst"] = str(p)
                if work != p and work.exists():  # 跳过分支会拷贝到 work，这里清理临时件
                    work.unlink()
            elif rec["ok"]:  # 回测 PASS 才覆盖原件（不留半成品）
                work.replace(p)  # 原子替换
                rec["dst"] = str(p)
            else:  # 回测 FAIL：保留原件，清理临时件（不合格不覆盖）
                if work.exists():
                    work.unlink()
                rec["kept_original"] = True
                rec["dst"] = str(p)
        if rec["skipped"]:  # 统计跳过数
            skipped += 1
        elif rec["ok"]:  # 统计实际归一数
            normalized += 1
        if not rec["ok"]:  # 未达标记错误
            errors.append({"severity": "error",
                           "code": rec.get("error") or "normalize_out_of_tolerance",
                           "target": label,
                           "detail": f"{label}: 归一后 {rec.get('output', {}).get('lufs')} LUFS / "
                                     f"{rec.get('output', {}).get('true_peak')} dBTP 未进 "
                                     f"{t['target_lufs']}±{t['tolerance_lu']} LU / ≤{t['max_true_peak_dbtp']} dBTP"})
        records.append(rec)
    result = {"schema": LOUDNESS_SCHEMA, "kind": "normalize", "targets": t,
              "records": records, "errors": errors, "warnings": [],
              "checked": len(records), "normalized": normalized, "skipped": skipped,
              "ok": not errors}
    log.info("响度归一批量：%d 个文件，实际归一 %d，已达标跳过 %d，失败 %d",
             len(records), normalized, skipped, len(errors))
    return result


def run_loudness_qc(files: list, targets: dict = None, strict: bool = False) -> dict:
    """响度验收：逐文件测 LUFS / 真峰值 / LRA，超窗或峰值越线记错误。

    :param files: 音频路径列表
    :param targets: 可选目标覆盖（含平台预设解析后的 dict）
    :param strict: True 时警告也算失败（与其它 qc 模块的硬门槛语义一致）
    :return: 报告 dict：schema/kind/targets/records/errors/warnings/checks/strict/all_ok
    :raises ValueError: 文件列表为空或目标非法
    """
    paths = [Path(f) for f in list(files or [])]  # 统一 pathlib
    if not paths:  # 至少给一个文件
        raise ValueError("至少提供一个音频文件")
    t = resolve_targets(targets)  # 校验目标
    target, tol, max_tp = t["target_lufs"], t["tolerance_lu"], t["max_true_peak_dbtp"]
    records, errors, warnings = [], [], []  # 汇总容器
    for i, p in enumerate(paths):
        label, tag = p.name, f"audio_{i + 1}"  # 报告标签与问题定位标签
        if not p.exists():  # 文件缺失
            errors.append({"severity": "error", "code": "loudness_unmeasurable", "target": tag,
                           "detail": f"{label} 文件不存在"})
            records.append({"file": label, "path": str(p), "ok": False, "error": "loudness_unmeasurable"})
            log.error("响度验收缺文件：%s", p)
            continue
        try:
            m = measure_loudness(p, t)  # 实测
        except ValueError as e:  # 解码失败/ffmpeg 异常
            errors.append({"severity": "error", "code": "loudness_unmeasurable", "target": tag,
                           "detail": f"{label}: {e}"})
            records.append({"file": label, "path": str(p), "ok": False, "error": "loudness_unmeasurable"})
            log.error("响度验收不可读：%s (%s)", label, e)
            continue
        if m["silent"]:  # 静音（-inf LUFS）单独按静音报，不混进「太小声」
            errors.append({"severity": "error", "code": "loudness_silent", "target": tag,
                           "detail": f"{label} 整段近似无声，无响度读数"})
            records.append({"file": label, "path": str(p), "ok": False, "error": "loudness_silent",
                            "lufs": None, "true_peak": m["true_peak"], "lra": m["lra"]})
            log.error("响度验收静音：%s", label)
            continue
        delta = round(m["lufs"] - target, 2)  # 相对目标偏差（正=偏响，负=偏轻）
        rec = {"file": label, "path": str(p), "lufs": m["lufs"], "true_peak": m["true_peak"],
               "lra": m["lra"], "delta_lu": delta, "ok": True, "error": None}
        if delta < -tol:  # 太小声（edge-tts 原始输出常见 -22~-25 LUFS，正是要拦的）
            rec["ok"] = False
            rec["error"] = "loudness_too_quiet"
            errors.append({"severity": "error", "code": "loudness_too_quiet", "target": tag,
                           "detail": f"{label} 响度 {m['lufs']} LUFS，比目标 {target} 低 {abs(delta)} LU"
                                     f"（容差 ±{tol}）"})
            log.warning("响度偏小：%s %.2f LUFS", label, m["lufs"])
        elif delta > tol:  # 太响
            rec["ok"] = False
            rec["error"] = "loudness_too_loud"
            errors.append({"severity": "error", "code": "loudness_too_loud", "target": tag,
                           "detail": f"{label} 响度 {m['lufs']} LUFS，比目标 {target} 高 {delta} LU"
                                     f"（容差 ±{tol}）"})
            log.warning("响度偏大：%s %.2f LUFS", label, m["lufs"])
        if m["true_peak"] is not None and m["true_peak"] > max_tp + 1e-9:  # 真峰值越天花板
            rec["ok"] = False
            rec["error"] = rec["error"] or "true_peak_exceeded"
            errors.append({"severity": "error", "code": "true_peak_exceeded", "target": tag,
                           "detail": f"{label} 真峰值 {m['true_peak']} dBTP > 天花板 {max_tp} dBTP，"
                                     f"平台二次编码易削波"})
            log.warning("真峰值越线：%s %.2f dBTP", label, m["true_peak"])
        records.append(rec)
    blocking = errors + (warnings if strict else [])  # strict 时警告也一票否决
    report = {"schema": LOUDNESS_SCHEMA, "kind": "loudness_qc", "targets": t,
              "records": records, "errors": errors, "warnings": warnings,
              "checks": {"loudness_ok": not errors, "all_ok": not blocking},
              "strict": bool(strict), "all_ok": not blocking}
    log.info("响度验收：%d 个文件，错误 %d，警告 %d，all_ok=%s",
             len(records), len(errors), len(warnings), report["all_ok"])
    return report


def _atempo_chain(factor: float) -> str:
    """把时间伸缩倍率拆成 atempo 串联串：单节限定 0.5–2.0，超出区间分段相乘。"""
    parts, remain = [], float(factor)  # 各节倍率与剩余倍率
    while remain < _ATEMPO_MIN - 1e-9:  # 太慢吞不下：先挂一节 0.5
        parts.append(_ATEMPO_MIN)
        remain /= _ATEMPO_MIN
    while remain > _ATEMPO_MAX + 1e-9:  # 太快吞不下：先挂一节 2.0
        parts.append(_ATEMPO_MAX)
        remain /= _ATEMPO_MAX
    parts.append(round(remain, 6))  # 最后一节收尾
    return ",".join(f"atempo={p}" for p in parts)  # ffmpeg -af 直接可用


def duration_of(path) -> float:
    """实测音频时长（秒）：复用 narration 的 16k 单声道解码。

    :raises ValueError: 文件缺失或无法解码
    """
    samples, sr = _decode_pcm(Path(path))  # 解码为 16k 单声道 int16
    if not samples:  # 空音频
        raise ValueError(f"音频无采样数据: {Path(path).name}")
    return round(len(samples) / float(sr), 3)  # 采样数 / 采样率


def plan_tempo(text_or_chars, duration_sec: float, targets: dict = None) -> dict:
    """规划保调降速：语速超 qc 阈值时算「要放慢到几倍」，放慢幅度封顶 max_tempo_slowdown。

    :param text_or_chars: 口播文案 str（按有效字数口径计数）或已有有效字数 int
    :param duration_sec: 配音实测时长（秒）
    :param targets: 可选目标覆盖（用 max_tempo_slowdown 控制放慢上限）
    :return: {"chars","duration_sec","chars_per_sec","target_chars_per_sec","min_factor",
              "needed","feasible","factor","new_duration_sec","post_chars_per_sec","suggestion","reason"}
    :raises ValueError: 时长为负/零、字数非法
    """
    t = resolve_targets(targets)  # 校验目标
    target_cps = float(METRICS["max_chars_per_sec"])  # 语速上限（字/秒），与 qc/narration 同源
    if isinstance(text_or_chars, str):  # 文案输入：按有效字数（汉字/字母/数字）计数
        chars = _eff_chars(text_or_chars)
    else:  # 数字输入：直接当有效字数
        chars = int(text_or_chars)
    if chars < 0:  # 负数无意义
        raise ValueError(f"字数不能为负：{chars}")
    dur = float(duration_sec)
    if dur <= 0:  # 零/负时长没法算语速
        raise ValueError(f"时长必须 > 0，实得 {duration_sec}")
    cps = chars / dur  # 当前语速（字/秒）
    min_factor = round(1.0 - t["max_tempo_slowdown"], 4)  # 倍率下限（默认 0.85 = 最多放慢 15%）
    rec = {"chars": chars, "duration_sec": round(dur, 3), "chars_per_sec": round(cps, 2),
           "target_chars_per_sec": target_cps, "min_factor": min_factor,
           "needed": False, "feasible": True, "factor": 1.0,
           "new_duration_sec": round(dur, 3), "post_chars_per_sec": round(cps, 2),
           "suggestion": None, "reason": None}
    if chars == 0 or cps <= target_cps:  # 语速达标（或空文案）：不用动
        return rec
    need = target_cps / cps  # 达标需要的伸缩倍率（<1 即放慢）
    rec["needed"] = True  # 需要降速
    if need < min_factor:  # 放满上限仍不达标：不硬压，报不可行并给拆句建议
        rec["feasible"] = False  # 不可行
        rec["factor"] = min_factor  # 给出「能放的最大幅度」供参考
        rec["new_duration_sec"] = round(dur / min_factor, 3)  # 放满上限后的时长
        rec["post_chars_per_sec"] = round(cps * min_factor, 2)  # 放满上限后的语速（仍超标）
        rec["suggestion"] = split_long_sentence(text_or_chars) if isinstance(text_or_chars, str) else None
        rec["reason"] = (f"语速 {cps:.2f} 字/秒，达标需放慢到 {need:.3f} 倍，低于下限 {min_factor}"
                         f"（最多放慢 {round(t['max_tempo_slowdown'] * 100)}%）；"
                         f"放满上限仍 {cps * min_factor:.2f} 字/秒，建议拆句或删字重录")
        return rec
    factor = math.floor(need * 10000) / 10000  # 向下截断 4 位：宁可多放慢一丝，也不越语速红线
    rec["factor"] = factor  # 规划的伸缩倍率
    rec["new_duration_sec"] = round(dur / factor, 3)  # 降速后的预计时长（下游镜头时长要跟着改）
    rec["post_chars_per_sec"] = round(cps * factor, 2)  # 降速后的语速（必 ≤ 上限）
    return rec


def change_tempo(src, dst, factor: float, targets: dict = None) -> dict:
    """按倍率做一个音频的保调时间伸缩（ffmpeg atempo，保持音高），并回测成品时长。

    :param src: 源音频路径
    :param dst: 目标音频路径（后缀决定编码格式）
    :param factor: 伸缩倍率（<1 放慢变长，>1 加快变短；0.85 = 放慢到 85% 速度）
    :param targets: 可选目标覆盖（仅校验用）
    :return: {"src","dst","factor","atempo","input_duration_sec","expected_duration_sec",
              "output_duration_sec","changed","ok","error"}
    :raises ValueError: 文件缺失、倍率非法、格式不支持或 atempo 渲染失败
    """
    src_p, dst_p = Path(src), Path(dst)  # 统一 pathlib
    if not src_p.exists():  # 缺失直接报错
        raise ValueError(f"音频文件不存在: {src_p}")
    resolve_targets(targets)  # 目标非法时提前失败
    f = float(factor)  # 倍率
    if not math.isfinite(f) or f <= 0:  # 非正/NaN/Inf 都不合法
        raise ValueError(f"倍率必须为正数，实得 {factor!r}")
    if abs(f - 1.0) < 1e-9:  # 1.0 = 不变速：只做拷贝，不重编码
        dst_p.parent.mkdir(parents=True, exist_ok=True)
        if src_p.resolve() != dst_p.resolve():  # 同路径就不用拷
            shutil.copyfile(src_p, dst_p)
        dur = duration_of(src_p)  # 实测时长
        return {"src": str(src_p), "dst": str(dst_p), "factor": 1.0, "atempo": "atempo=1",
                "input_duration_sec": dur, "expected_duration_sec": dur,
                "output_duration_sec": dur, "changed": False, "ok": True, "error": None}
    encoder = _encode_args(dst_p)  # 目标格式校验
    in_dur = duration_of(src_p)  # 处理前时长
    chain = _atempo_chain(f)  # atempo 串联串（保音高）
    _render(src_p, dst_p, chain, encoder)  # 交给 ffmpeg 做时间伸缩 + 编码
    out_dur = duration_of(dst_p)  # 回测成品时长
    expected = round(in_dur / f, 3)  # 理论时长 = 原时长 / 倍率
    tol = max(0.12, expected * 0.05)  # 时长容差：绝对 0.12s 或 5% 取大（编码器补帧会有毫秒级偏差）
    ok = abs(out_dur - expected) <= tol  # 时长对不上说明处理异常
    rec = {"src": str(src_p), "dst": str(dst_p), "factor": round(f, 4), "atempo": chain,
           "input_duration_sec": in_dur, "expected_duration_sec": expected,
           "output_duration_sec": out_dur, "changed": True, "ok": ok,
           "error": None if ok else "tempo_duration_mismatch"}
    log.info("保调降速 %s → %s: 倍率 %.4f，时长 %.2fs → %.2fs（预期 %.2fs）%s",
             src_p.name, dst_p.name, f, in_dur, out_dur, expected, "OK" if ok else "FAIL")
    return rec


def apply_tempo_batch(files: list, texts: list, out_dir, targets: dict = None) -> dict:
    """批量保调降速：逐段按「文案 + 实测时长」规划，达标不动、可修则放慢、超限报拆句建议。

    :param files: 配音段音频路径列表
    :param texts: 与 files 逐段对应的口播文案列表（等长）
    :param out_dir: 降速成品输出目录（只写实际降速的段，无需降速的段不产出）
    :param targets: 可选目标覆盖
    :return: {"schema","kind","targets","records","errors","warnings","checked","applied","ok"}
    :raises ValueError: 段数不一致、音频列表为空或目标非法
    """
    paths = [Path(f) for f in list(files or [])]  # 统一 pathlib
    items = list(texts or [])  # 拷贝避免改调用方
    if not paths:  # 空列表无从处理
        raise ValueError("至少提供一个配音段音频")
    if len(items) != len(paths):  # 段数不齐没法逐段规划
        raise ValueError(f"音频段数与文案段数不一致：{len(paths)} vs {len(items)}")
    t = resolve_targets(targets)  # 校验目标
    out = Path(out_dir)  # 输出目录
    records, errors = [], []  # 汇总容器
    applied = 0  # 实际执行降速的段数
    for p, txt in zip(paths, items):
        label = p.name  # 报告标签
        try:
            dur = duration_of(p)  # 实测时长
        except ValueError as e:  # 缺失/不可解码
            errors.append({"severity": "error", "code": "audio_unreadable", "target": label,
                           "detail": f"{label}: {e}"})
            records.append({"file": label, "path": str(p), "ok": False, "applied": False,
                            "error": "audio_unreadable", "detail": str(e)})
            continue
        plan = plan_tempo(txt, dur, t)  # 规划
        rec = {"file": label, "path": str(p), "ok": True, "applied": False,
               "output": None, "error": None, **plan}
        if not plan["needed"]:  # 语速达标：不动
            rec["detail"] = "语速达标，无需降速"
        elif not plan["feasible"]:  # 放满上限仍超速：不硬压，报错 + 拆句建议
            rec["ok"] = False
            rec["error"] = "tempo_over_limit"
            errors.append({"severity": "error", "code": "tempo_over_limit", "target": label,
                           "detail": f"{label}: {plan['reason']}", "suggestion": plan["suggestion"]})
            log.warning("语速超上限无法靠降速解决：%s（%.2f 字/秒）", label, plan["chars_per_sec"])
        else:  # 可修：按规划倍率降速到输出目录
            out.mkdir(parents=True, exist_ok=True)  # 保证输出目录存在
            try:
                r = change_tempo(p, out / p.name, plan["factor"], t)  # 实际降速
            except ValueError as e:  # 渲染失败
                rec["ok"] = False
                rec["error"] = "tempo_failed"
                rec["detail"] = str(e)
                errors.append({"severity": "error", "code": "tempo_failed", "target": label,
                               "detail": f"{label}: {e}"})
                records.append(rec)
                continue
            rec["applied"] = True  # 已实际处理
            rec["output"] = str(out / p.name)  # 成品路径
            rec["output_duration_sec"] = r["output_duration_sec"]  # 成品实测时长
            rec["ok"] = r["ok"]  # 时长回测结论
            rec["error"] = r.get("error")
            if rec["ok"]:
                applied += 1
                rec["detail"] = (f"已放慢到 {plan['factor']:.4f} 倍：{dur:.2f}s → "
                                 f"{r['output_duration_sec']:.2f}s")
            else:
                errors.append({"severity": "error", "code": r.get("error") or "tempo_failed",
                               "target": label,
                               "detail": f"{label} 降速后时长 {r['output_duration_sec']}s 与预期 "
                                         f"{r['expected_duration_sec']}s 不符"})
        records.append(rec)
    result = {"schema": TEMPO_SCHEMA, "kind": "tempo", "targets": t, "records": records,
              "errors": errors, "warnings": [], "checked": len(records), "applied": applied,
              "ok": not errors}
    log.info("保调降速批量：%d 段，实际降速 %d 段，错误 %d", len(records), applied, len(errors))
    return result


def format_report(report: dict) -> str:
    """把三类报告（响度验收 / 响度归一 / 保调降速）渲染成人类可读纯文本。"""
    kind = report.get("kind", "loudness_qc")  # 按报告类型分派
    t = report.get("targets", {})  # 目标口径（打印出来便于复核报告是按哪套阈值判的）
    if kind == "tempo":  # ---------- 保调降速 ----------
        lines = ["viralpipe 保调降速报告", f"schema: {report.get('schema', TEMPO_SCHEMA)}",
                 f"语速上限: {METRICS['max_chars_per_sec']} 字/秒 / 最多放慢 "
                 f"{round(t.get('max_tempo_slowdown', 0.15) * 100)}%（倍率下限 {1 - t.get('max_tempo_slowdown', 0.15):.2f}）"]
        for rec in report.get("records", []):  # 逐段指标行
            if "chars_per_sec" not in rec:  # 不可读占位记录
                lines.append(f"  {rec['file']}: FAIL（{rec.get('error', 'unknown')}）")
                continue
            flag = "OK" if rec.get("ok") else "FAIL"
            action = ("已降速" if rec.get("applied") else ("无需降速" if not rec.get("needed") else "不可修"))
            lines.append(f"  {rec['file']}: {rec['chars']} 字 / {rec['duration_sec']}s = "
                         f"{rec['chars_per_sec']} 字/秒（上限 {rec['target_chars_per_sec']}）→ "
                         f"{action} 倍率 {rec['factor']}，预计 {rec['new_duration_sec']}s / "
                         f"{rec['post_chars_per_sec']} 字/秒 [{flag}]")
            if rec.get("applied") and rec.get("output_duration_sec") is not None:  # 成品时长回执
                lines.append(f"      成品: {rec.get('output')}（实测 {rec['output_duration_sec']}s）")
                lines.append("      提示: 音频变长后请重跑 timeline-plan --mode retime 同步镜头时长")
        lines.append(f"实际降速: {report.get('applied', 0)} 段  错误: {len(report.get('errors', []))}")
        for item in report.get("errors", []):  # 逐条错误（含拆句建议）
            sug = item.get("suggestion")
            extra = f" → 建议拆句: {' / '.join(sug)}" if sug else ""
            lines.append(f"  [{item['severity'].upper()}] {item['code']} {item.get('target', '')}: "
                         f"{item['detail']}{extra}")
        lines.append(f"结论: {'PASS' if report.get('ok') else 'FAIL'}")
        return "\n".join(lines)
    if kind == "normalize":  # ---------- 响度归一 ----------
        lines = ["viralpipe 响度归一报告", f"schema: {report.get('schema', LOUDNESS_SCHEMA)}",
                 f"目标: {t.get('target_lufs')} LUFS ±{t.get('tolerance_lu')} LU / "
                 f"真峰值 ≤{t.get('max_true_peak_dbtp')} dBTP"]
        for rec in report.get("records", []):  # 逐文件回执
            if rec.get("skipped"):  # 已达标跳过
                inp = rec.get("input", {})
                lines.append(f"  {rec['file']}: 已达标跳过（{inp.get('lufs')} LUFS / "
                             f"{inp.get('true_peak')} dBTP）[OK]")
                continue
            if "input" not in rec:  # 失败占位记录
                lines.append(f"  {rec['file']}: FAIL（{rec.get('error', 'unknown')}）"
                             f"{'：' + rec['detail'] if rec.get('detail') else ''}")
                continue
            inp, out = rec.get("input", {}), rec.get("output", {})
            flag = "OK" if rec.get("ok") else f"FAIL（{rec.get('error')}）"
            lines.append(f"  {rec['file']}: 输入 {inp.get('lufs')} LUFS / {inp.get('true_peak')} dBTP → "
                         f"输出 {out.get('lufs')} LUFS / {out.get('true_peak')} dBTP（{rec.get('rounds')} 轮，"
                         f"增益 {rec.get('gain_db'):+}dB，偏差 {rec.get('delta_lu'):+} LU）[{flag}]")
            if rec.get("kept_original"):  # 原地模式未通过时不覆盖原件
                lines.append("      原地模式未通过回测，已保留原件未覆盖")
        lines.append(f"检查 {report.get('checked', 0)} 个文件，实际归一 {report.get('normalized', 0)}，"
                     f"跳过 {report.get('skipped', 0)}，错误 {len(report.get('errors', []))}")
        for item in report.get("errors", []):  # 逐条错误
            lines.append(f"  [{item['severity'].upper()}] {item['code']} {item.get('target', '')}: {item['detail']}")
        lines.append(f"结论: {'PASS' if report.get('ok') else 'FAIL'}")
        return "\n".join(lines)
    # ---------- 响度验收（默认） ----------
    lines = ["viralpipe 响度验收报告", f"schema: {report.get('schema', LOUDNESS_SCHEMA)}",
             f"目标: {t.get('target_lufs')} LUFS ±{t.get('tolerance_lu')} LU / "
             f"真峰值 ≤{t.get('max_true_peak_dbtp')} dBTP"]
    for name, ok in report.get("checks", {}).items():  # 各维度开关
        lines.append(f"  {name}: {'OK' if ok else 'FAIL'}")
    for rec in report.get("records", []):  # 逐文件读数
        if "lufs" not in rec or rec.get("lufs") is None:  # 不可读/静音占位记录
            lines.append(f"  {rec['file']}: FAIL（{rec.get('error', 'unknown')}）")
            continue
        lines.append(f"  {rec['file']}: {rec['lufs']} LUFS / 真峰值 {rec['true_peak']} dBTP / "
                     f"LRA {rec['lra']} LU / 偏差 {rec['delta_lu']:+} LU "
                     f"[{'OK' if rec.get('ok') else 'FAIL'}]")
    lines.append(f"错误: {len(report.get('errors', []))}  警告: {len(report.get('warnings', []))}")
    for item in report.get("errors", []) + report.get("warnings", []):  # 逐条问题
        lines.append(f"  [{item['severity'].upper()}] {item['code']} {item.get('target', '')}: {item['detail']}")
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
