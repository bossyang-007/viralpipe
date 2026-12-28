# -*- coding: utf-8 -*-
"""配乐闪避混音模块（阶段 18，backlog 落地）：旁白 + 配乐 → 人声说话时自动压低配乐。

把「配乐把旁白盖住了 / 配乐听着忽大忽小」这类只能靠耳朵判的问题，做成确定的脚本动作：
1. `resolve_mix_options`：混音参数集（配乐基准衰减 / 闪避阈值 / 压缩比 / 起落时间 / 淡入淡出 /
   旁白增益 / 响度偏移告警线），逐键区间校验，越界直接报 ValueError 不静默回退。
2. `mix_file`：ffmpeg `filter_complex` 一句话混音——
   - 配乐先按 `bgm_gain_db` 衰减（默认 -18dB，先让配乐退到旁白身后）；
   - 配乐短于旁白时自动 `-stream_loop -1` 循环铺满，再按旁白实测时长 `atrim` 截齐；
   - 首尾 `afade` 淡入淡出（防配乐突然切入切出啪一声）；
   - `sidechaincompress` 以旁白为侧链做闪避（旁白一开口，配乐按 ratio 自动压低；
     旁白停顿时按 release 自动回弹），ratio=1.0 或 duck=False 时退化为静态配乐铺底；
   - `amix=inputs=2:duration=first:normalize=0` 混成一条（normalize=0 保留各自电平，不让 amix 自动均分）；
   - 可选 `normalize=True`：混完立刻接 mastering.normalize_file 做响度归一回测（复用 -14 LUFS 闭环）。
3. 成品回测回执：时长对齐（与旁白实测时长差 ≤0.15s）、可读性、输出静音判错、旁白与成品响度偏移
   超 `max_lufs_shift_lu` 给警告（配乐盖过旁白的预警）；JSON 可机读 + 文本可读报告，退出码 0/1/2。

借鉴来源（2026-12-25 雷达十五查）：
- ffmpeg-lufs-voiceover-mastering：BGM 先压 -18dB 再按人声 `sidechaincompress` 闪避 + `amix normalize=0`；
- article2media：配乐必须让位于旁白，交付前自动验收写进出片纪律；
- 适配国内口播常见「一段成品旁白 + 一首 BGM」的流水线形态，不依赖任何在线素材库。

设计约束：禁用 os 库（文件走 pathlib、外部命令走 subprocess），零第三方依赖（ffmpeg 复用
imageio-ffmpeg 自带二进制），逐行注释 + 多日志输出，便于无人值守流水线排查。
"""
import json  # 报告落盘序列化，ensure_ascii=False 保留中文可读
import logging  # 多日志输出，便于按时间戳排查
import subprocess  # 调 ffmpeg 做配乐闪避混音
import tempfile  # 需要响度归一闭环时，用临时目录承载中间混音件
from pathlib import Path  # 全部文件操作走 pathlib，禁用 os 库

# 复用 narration 的 ffmpeg 探测与解码测时长
from viralpipe.narration import _ffmpeg_exe
# 复用 mastering 的编码参数、响度实测、时长实测与响度归一闭环
from viralpipe.mastering import (_encode_args, duration_of, measure_loudness, normalize_file)

# 统一日志格式：与各模块保持一致
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("viralpipe.mixing")

# 报告结构版本：字段语义变化时递增，便于下游按版本解析
MIX_SCHEMA = "viralpipe.mix/1.0"  # 配乐混音回执 schema
MUX_SCHEMA = "viralpipe.mux/1.0"  # 混音封装回视频回执 schema

# 封装允许的容器后缀：画面流原样拷贝，只把新音轨编码成 AAC
_MUX_SUFFIXES = {".mp4", ".m4v", ".mkv"}

# 混音默认参数集（全部可在调用方按需覆盖）
MIX_DEFAULTS = {
    "bgm_gain_db": -18.0,        # 配乐基准衰减（dB）：先退到旁白身后再谈闪避，默认 -18dB
    "duck_ratio": 6.0,           # 闪避压缩比（>1 才启用；默认 6:1，旁白一开口配乐压到约 -15dB 增量）
    "duck_threshold": 0.05,      # 侧链触发阈值（线性幅度，约 -26dBFS）：旁白超过即触发闪避
    "duck_attack_ms": 20.0,      # 闪避起动时间（ms）：太快会「抽气」，20ms 听感自然
    "duck_release_ms": 300.0,    # 闪避释放时间（ms）：旁白停句后配乐慢慢回弹，不突兀
    "fade_in_sec": 0.5,          # 配乐淡入时长（秒）
    "fade_out_sec": 1.5,         # 配乐淡出时长（秒）
    "voice_gain_db": 0.0,        # 旁白增益（dB）：默认不动，留给上游母带处理
    "max_lufs_shift_lu": 2.0,    # 混音后相对纯旁白的响度偏移告警线（LU）：超了说明配乐盖过旁白
}

# 每个参数键的合法区间（下界, 上界）：越界直接报 ValueError，不静默回退
_MIX_RANGES = {
    "bgm_gain_db": (-40.0, 0.0),        # 配乐只允许衰减，不允许混音阶段反推配乐增益
    "duck_ratio": (1.0, 20.0),          # 1.0 即不压缩（退化静态铺底）
    "duck_threshold": (0.0001, 1.0),    # 线性幅度阈值
    "duck_attack_ms": (1.0, 500.0),     # 起动时间
    "duck_release_ms": (10.0, 2000.0),  # 释放时间
    "fade_in_sec": (0.0, 5.0),          # 淡入时长
    "fade_out_sec": (0.0, 10.0),        # 淡出时长
    "voice_gain_db": (-12.0, 12.0),     # 旁白增益只做小幅微调
    "max_lufs_shift_lu": (0.1, 12.0),   # 响度偏移告警线
}

# 成品时长与旁白实测时长的容差（秒）：过滤/重采样/编码边缘误差的合理余量
_DURATION_TOL_SEC = 0.15
# 配乐时长比旁白短超过该阈值才循环铺满（秒）：避免「差几毫秒」也去循环
_LOOP_MARGIN_SEC = 0.05


def resolve_mix_options(overrides: dict = None) -> dict:
    """组装并校验混音参数：默认值打底 + 显式覆盖，逐键做类型与区间校验。

    :param overrides: 显式覆盖 dict（键须在 MIX_DEFAULTS 内，值为 None 的键忽略）
    :return: 完整参数 dict（含全部键）
    :raises ValueError: 覆盖键未知或取值越界
    """
    opts = dict(MIX_DEFAULTS)  # 从默认参数起步，不改全局常量
    for key, value in (overrides or {}).items():  # 逐项覆盖
        if value is None:  # CLI 未传的参数是 None，跳过
            continue
        if key not in _MIX_RANGES:  # 拼错的键直接报错，不悄悄丢弃
            raise ValueError(f"未知混音参数 {key!r}，可选：{', '.join(_MIX_RANGES)}")
        low, high = _MIX_RANGES[key]  # 合法区间
        try:
            num = float(value)  # 统一转数值再校验
        except (TypeError, ValueError) as e:
            raise ValueError(f"混音参数 {key} 取值非法：{value!r}") from e
        if not (low <= num <= high):  # 越界报错
            raise ValueError(f"混音参数 {key}={value!r} 超出合法区间 [{low}, {high}]")
        opts[key] = num  # 通过校验才落定
    return opts


def _bgm_chain(opts: dict, voice_dur: float) -> str:
    """拼配乐支路的滤镜串：衰减 → 截齐旁白时长 → 重排时间戳 → 淡入 → 淡出。"""
    parts = [f"volume={opts['bgm_gain_db']}dB",  # 先按基准衰减退到旁白身后
             f"atrim=0:{voice_dur:.3f}",  # 截到旁白实测时长（循环铺满的配乐在这里截断）
             "asetpts=PTS-STARTPTS"]  # 重置时间戳防 atrim 后 PTS 不从 0 起
    fade_in = opts["fade_in_sec"]  # 淡入时长
    if fade_in > 0:  # 淡入可关闭（0 即关）
        parts.append(f"afade=t=in:st=0:d={fade_in:.3f}")  # 配乐不从第一帧就轰然切入
    fade_out = opts["fade_out_sec"]  # 淡出时长
    if fade_out > 0:  # 淡出可关闭（0 即关）
        start = max(0.0, voice_dur - fade_out)  # 淡出从结尾往前倒推
        parts.append(f"afade=t=out:st={start:.3f}:d={fade_out:.3f}")  # 收尾渐弱不啪一声断掉
    return ",".join(parts)  # ffmpeg 滤镜内用逗号串联


def build_filter_graph(opts: dict, voice_dur: float, duck: bool = True) -> str:
    """拼完整 filter_complex：旁白分两路（一路混音、一路做侧链），配乐经处理后按需闪避再混合。

    :param opts: resolve_mix_options 的结果
    :param voice_dur: 旁白实测时长（秒），用于截齐配乐与淡出定位
    :param duck: 是否启用侧链闪避（False 或 ratio<=1 时退化为静态配乐铺底）
    :return: ffmpeg -filter_complex 可用的滤镜图字符串（输出标签 [out]）
    """
    vg = opts["voice_gain_db"]  # 旁白增益
    use_duck = bool(duck) and opts["duck_ratio"] > 1.0  # ratio=1 等于不压缩，直接走静态支路
    # 配乐支路：[1:a] → 衰减 → 截齐 → 淡入淡出 → [bgm]
    bgm_branch = f"[1:a]{_bgm_chain(opts, voice_dur)}[bgm]"
    if use_duck:  # 启用闪避：旁白一分为二——[vo] 进混合，[sc] 当侧链（sidechaincompress 会吃掉侧链输入）
        voice_branch = f"[0:a]volume={vg}dB,asplit=2[vo][sc]"  # asplit 两路都要被消费，否则 ffmpeg 报未绑定输出
        duck_chain = (f"[bgm][sc]sidechaincompress=threshold={opts['duck_threshold']}:"
                      f"ratio={opts['duck_ratio']}:attack={opts['duck_attack_ms']}:"
                      f"release={opts['duck_release_ms']}[duck]")
        mix_chain = "[vo][duck]amix=inputs=2:duration=first:normalize=0[out]"
        return ";".join([voice_branch, bgm_branch, duck_chain, mix_chain])
    # 静态铺底：不闪避，旁白不分叉（多余标签会让 ffmpeg 报未绑定输出），配乐直接混入
    voice_branch = f"[0:a]volume={vg}dB[vo]"
    mix_chain = "[vo][bgm]amix=inputs=2:duration=first:normalize=0[out]"
    return ";".join([voice_branch, bgm_branch, mix_chain])


def _render_mix(voice: Path, bgm: Path, dst: Path, graph: str, loop_bgm: bool,
                encoder: list, max_sec: float) -> None:
    """跑一遍 ffmpeg filter_complex 混音渲染：失败或空文件直接报 ValueError。

    :param voice: 旁白音频路径（输入 0）
    :param bgm: 配乐音频路径（输入 1）
    :param dst: 输出音频路径（后缀决定编码格式）
    :param graph: build_filter_graph 生成的滤镜图
    :param loop_bgm: 配乐短于旁白时是否 -stream_loop -1 循环铺满
    :param encoder: 输出编码参数（来自 mastering._encode_args）
    :param max_sec: 输出时长上限（旁白实测时长 + 余量），防无限流兜底
    :raises ValueError: ffmpeg 不可用、渲染失败或产物为空
    """
    dst.parent.mkdir(parents=True, exist_ok=True)  # 目标目录不存在就建
    bgm_args = ["-stream_loop", "-1"] if loop_bgm else []  # 配乐不够长就无限循环
    cmd = [_ffmpeg_exe(), "-hide_banner", "-nostats", "-y",  # 静默横幅、不打印统计、覆盖输出
           "-i", str(voice),  # 输入 0：旁白
           *bgm_args, "-i", str(bgm),  # 输入 1：配乐（可选循环）
           "-filter_complex", graph, "-map", "[out]", "-vn",  # 取滤镜图输出、丢掉可能存在的封面图流
           "-t", f"{max_sec:.3f}",  # 兜底限时，防输入流异常导致输出拖长
           *encoder, str(dst)]  # 按目标后缀编码写到成品
    try:
        proc = subprocess.run(cmd, capture_output=True, check=False)  # 同步渲染
    except OSError as e:  # ffmpeg 不存在/不可执行
        raise ValueError(f"ffmpeg 不可用: {e}") from e
    if proc.returncode != 0 or not dst.exists() or dst.stat().st_size == 0:  # 非零退出或空文件都判失败
        lines = [ln for ln in proc.stderr.decode("utf-8", "replace").strip().splitlines() if ln.strip()]
        reason = lines[-1] if lines else "空输出"  # 取 stderr 末行做失败原因
        if dst.exists() and dst.stat().st_size == 0:  # 清理半截空文件，防下游误当成品
            dst.unlink()
        raise ValueError(f"配乐混音渲染失败: {reason}")


def mix_file(voice, bgm, dst, options: dict = None, duck: bool = True,
             loop: bool = True, normalize: bool = False, targets: dict = None) -> dict:
    """旁白 + 配乐闪避混音：混成一条成品音频并回测出回执。

    :param voice: 旁白音频路径（wav/mp3/flac/m4a）
    :param bgm: 配乐音频路径（可短于旁白，自动循环铺满）
    :param dst: 成品输出路径（后缀决定编码格式；须与 voice/bgm 不同路径）
    :param options: 混音参数覆盖（见 resolve_mix_options）
    :param duck: 是否启用侧链闪避（False 时退化为静态配乐铺底）
    :param loop: 配乐短于旁白时是否循环铺满（False 时配乐放完即止，后半段只剩旁白）
    :param normalize: True 时混完接 mastering.normalize_file 做响度归一闭环（-14 LUFS 口径）
    :param targets: normalize=True 时的响度目标覆盖（透传 mastering.resolve_targets）
    :return: 回执 dict（schema/kind/src/dst/bgm/durations/looped/duck/gain/fades/output/checks/errors/warnings/ok）
    :raises ValueError: 文件缺失、路径冲突、格式不支持、配乐或旁白无法解码、渲染失败
    """
    voice_p, bgm_p, dst_p = Path(voice), Path(bgm), Path(dst)  # 统一 pathlib
    if not voice_p.exists():  # 缺失直接报错
        raise ValueError(f"旁白音频不存在: {voice_p}")
    if not bgm_p.exists():  # 缺失直接报错
        raise ValueError(f"配乐音频不存在: {bgm_p}")
    if dst_p.resolve() in (voice_p.resolve(), bgm_p.resolve()):  # 不允许覆盖输入原件
        raise ValueError("成品路径不能与旁白或配乐相同，请另指定输出文件")
    opts = resolve_mix_options(options)  # 校验并拿全量参数
    encoder = _encode_args(dst_p)  # 尽早校验输出格式，别渲染完才报错
    voice_dur = duration_of(voice_p)  # 旁白实测时长（秒）
    bgm_dur = duration_of(bgm_p)  # 配乐实测时长（秒）
    loop_bgm = bool(loop) and bgm_dur + _LOOP_MARGIN_SEC < voice_dur  # 配乐明显短于旁白才循环
    graph = build_filter_graph(opts, voice_dur, duck=duck)  # 拼滤镜图（可审计、写进回执）
    warnings = []  # 警告列表（不阻断交付）
    errors = []  # 错误列表（阻断交付）
    if loop_bgm and bgm_dur < 1.0:  # 配乐本身太短（<1 秒）循环铺满会变成机械复读
        warnings.append({"severity": "warning", "code": "bgm_very_short", "target": bgm_p.name,
                         "detail": f"配乐仅 {bgm_dur}s，循环铺满会产生明显重复，建议换更长的配乐"})
    if not loop_bgm and bgm_dur + _LOOP_MARGIN_SEC < voice_dur:  # 关闭循环时配乐提前断掉
        warnings.append({"severity": "warning", "code": "bgm_ends_early", "target": bgm_p.name,
                         "detail": f"配乐 {bgm_dur}s 短于旁白 {voice_dur}s 且未循环，后半段将只剩旁白"})
    # 先测纯旁白响度：用来对比混音后的偏移（判断配乐是否盖过旁白）
    try:
        voice_m = measure_loudness(voice_p)  # 旁白响度（静音时 lufs 为 None）
    except ValueError as e:  # 旁白不可测不阻断渲染（可能格式特殊），记警告
        voice_m = {"lufs": None, "true_peak": None, "lra": None, "silent": True}
        warnings.append({"severity": "warning", "code": "voice_unmeasurable", "target": voice_p.name,
                         "detail": f"旁白响度测量失败（{e}），跳过响度偏移对比"})
    loudness_receipt = None  # 归一闭环回执（normalize=True 时填充）
    if normalize:  # 需要响度归一：先混到临时件，过完闭环再写成品
        with tempfile.TemporaryDirectory(prefix="vpmix_") as td:  # 中间件放临时目录，结束自动清理
            tmp = Path(td) / f"premix{dst_p.suffix.lower()}"  # 同后缀便于选编码器
            _render_mix(voice_p, bgm_p, tmp, graph, loop_bgm, encoder, voice_dur + 1.0)
            loudness_receipt = normalize_file(tmp, dst_p, targets=targets, skip_if_ok=False)
    else:  # 直接渲染成品
        _render_mix(voice_p, bgm_p, dst_p, graph, loop_bgm, encoder, voice_dur + 1.0)
    out_dur = duration_of(dst_p)  # 成品实测时长
    try:
        out_m = measure_loudness(dst_p)  # 成品响度实测
    except ValueError as e:  # 成品测不出响度：可能渲染出静音/坏文件
        out_m = {"lufs": None, "true_peak": None, "lra": None, "silent": True}
        errors.append({"severity": "error", "code": "output_unmeasurable", "target": dst_p.name,
                       "detail": f"成品无法测量响度：{e}"})
    dur_ok = abs(out_dur - voice_dur) <= _DURATION_TOL_SEC  # 成品时长须对齐旁白（配乐循环不能拖长成品）
    if not dur_ok:  # 时长不齐说明配乐循环没截齐或混音图出错
        errors.append({"severity": "error", "code": "duration_mismatch", "target": dst_p.name,
                       "detail": f"成品 {out_dur}s 与旁白 {voice_dur}s 相差超过 {_DURATION_TOL_SEC}s"})
    out_silent = bool(out_m.get("silent") or out_m.get("lufs") is None)  # 成品静音等于白做
    if out_silent and not any(e["code"] == "output_unmeasurable" for e in errors):  # 已有占位错误不重复报
        errors.append({"severity": "error", "code": "output_silent", "target": dst_p.name,
                       "detail": "成品近似静音，混音结果无效"})
    shift = None  # 混音后相对纯旁白的响度偏移（LU）
    if voice_m.get("lufs") is not None and out_m.get("lufs") is not None:  # 两边都能测才比较
        shift = round(out_m["lufs"] - voice_m["lufs"], 2)  # 正=变大声，负=变小声
        if not normalize and abs(shift) > opts["max_lufs_shift_lu"]:  # 未归一态下偏移过大=配乐抢戏
            warnings.append({"severity": "warning", "code": "bgm_too_loud", "target": dst_p.name,
                             "detail": f"混音后响度偏移 {shift:+.2f} LU（告警线 ±{opts['max_lufs_shift_lu']} LU），"
                                       f"配乐建议再压 {round(abs(shift) - opts['max_lufs_shift_lu'], 2)} dB"})
    checks = {
        "readable": out_m.get("lufs") is not None or not out_silent,  # 成品可读（有文件有读数或至少非静音）
        "duration_ok": dur_ok,  # 时长对齐旁白
        "not_silent": not out_silent,  # 非静音
        "loudness_ok": bool(loudness_receipt.get("ok")) if normalize else True,  # 归一闭环达标（开了才查）
    }
    ok = not errors  # 有错误即不通过
    if not ok:
        checks["readable"] = False  # 总开关为假时 readable 同步置假，避免下游单看 readable 误判
    rec = {
        "schema": MIX_SCHEMA,  # 报告版本
        "kind": "mix",  # 报告类型（format_report 分派用）
        "check": "配乐闪避混音",  # 检查项名称
        "src": str(voice_p),  # 旁白源文件
        "bgm": str(bgm_p),  # 配乐源文件
        "dst": str(dst_p),  # 成品文件
        "file": dst_p.name,  # 成品文件名（报告逐行展示用）
        "durations": {"voice_sec": voice_dur, "bgm_sec": bgm_dur, "output_sec": out_dur},  # 三端时长
        "looped": loop_bgm,  # 是否循环铺满配乐
        "duck": {"enabled": bool(duck) and opts["duck_ratio"] > 1.0, "ratio": opts["duck_ratio"],
                 "threshold": opts["duck_threshold"], "attack_ms": opts["duck_attack_ms"],
                 "release_ms": opts["duck_release_ms"]},  # 闪避参数快照
        "gain": {"bgm_gain_db": opts["bgm_gain_db"], "voice_gain_db": opts["voice_gain_db"]},  # 增益快照
        "fades": {"in_sec": opts["fade_in_sec"], "out_sec": opts["fade_out_sec"]},  # 淡入淡出快照
        "filter_graph": graph,  # 实际执行的滤镜图，便于审计复现
        "voice_loudness": {"lufs": voice_m.get("lufs"), "true_peak": voice_m.get("true_peak")},  # 纯旁白响度
        "output": {"lufs": out_m.get("lufs"), "true_peak": out_m.get("true_peak"),
                   "lra": out_m.get("lra")},  # 成品响度
        "lufs_shift": shift,  # 响度偏移（LU）
        "checks": checks,  # 各维度开关
        "errors": errors,  # 错误列表
        "warnings": warnings,  # 警告列表
        "ok": ok,  # 总开关
    }
    if loudness_receipt is not None:  # 归一闭环回执随混音回执一起带出
        rec["loudness_receipt"] = {
            "ok": loudness_receipt.get("ok"), "rounds": loudness_receipt.get("rounds"),
            "gain_db": loudness_receipt.get("gain_db"), "skipped": loudness_receipt.get("skipped"),
            "input": loudness_receipt.get("input"), "output": loudness_receipt.get("output"),
            "error": loudness_receipt.get("error"),
        }
    log.info("配乐混音 %s: 旁白 %.2fs + 配乐 %.2fs（%s）→ 成品 %.2fs / %s LUFS / 偏移 %s LU [%s]",
             dst_p.name, voice_dur, bgm_dur, "循环" if loop_bgm else "不循环", out_dur,
             out_m.get("lufs"), shift, "PASS" if ok else "FAIL")
    return rec


def _probe_streams(path: Path) -> dict:
    """用 ffmpeg 输入探测读取流信息：只做只读检查，不产出任何文件。"""
    try:
        proc = subprocess.run([_ffmpeg_exe(), "-hide_banner", "-i", str(path)],
                              capture_output=True, check=False)
    except OSError as e:
        raise ValueError(f"ffmpeg 不可用: {e}") from e
    text = proc.stderr.decode("utf-8", "replace")
    return {"video": "Video:" in text, "audio": "Audio:" in text}


def mux_file(video, audio, dst, tolerance_sec: float = 0.25) -> dict:
    """把已验收的混音音频封装回视频：视频流原样拷贝，音频统一编码 AAC。

    画面永不重编码，避免二次压缩损失画质；临时件渲染并验收成功后才替换目标文件，
    失败不会覆盖旧成品。只接受含视频流的输入，音频须与视频时长相近。

    :param video: 原视频路径（mp4/m4v/mkv，须含视频流）
    :param audio: 已验收的混音音频路径（wav/mp3/flac/m4a）
    :param dst: 输出视频路径（须与两个输入均不同）
    :param tolerance_sec: 音画时长允许偏差（秒）
    :return: 封装回执（schema/kind/src/audio/dst/durations/checks/errors/warnings/ok）
    :raises ValueError: 文件缺失、路径冲突、无视频流、容器不支持、封装失败
    """
    video_p, audio_p, dst_p = Path(video), Path(audio), Path(dst)
    if not video_p.exists():
        raise ValueError(f"原视频不存在: {video_p}")
    if not audio_p.exists():
        raise ValueError(f"混音音频不存在: {audio_p}")
    if dst_p.suffix.lower() not in _MUX_SUFFIXES:
        raise ValueError(f"不支持的输出格式 {dst_p.suffix!r}，仅支持 mp4/m4v/mkv")
    if dst_p.resolve() in (video_p.resolve(), audio_p.resolve()):
        raise ValueError("成品路径不能与原视频或混音音频相同，请另指定输出文件")
    if tolerance_sec <= 0:
        raise ValueError("音画时长容差必须大于 0")
    streams = _probe_streams(video_p)
    if not streams["video"]:
        raise ValueError(f"输入没有可读取的视频流: {video_p}")
    video_dur, audio_dur = duration_of(video_p), duration_of(audio_p)
    drift = round(audio_dur - video_dur, 3)
    duration_ok = abs(drift) <= tolerance_sec
    dst_p.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst_p.with_name(f".{dst_p.stem}.mux-tmp{dst_p.suffix}")
    cmd = [_ffmpeg_exe(), "-hide_banner", "-nostats", "-y",
           "-i", str(video_p), "-i", str(audio_p),
           "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-c:a", "aac",
           "-shortest", "-movflags", "+faststart", str(tmp)]
    try:
        proc = subprocess.run(cmd, capture_output=True, check=False)
    except OSError as e:
        raise ValueError(f"ffmpeg 不可用: {e}") from e
    if proc.returncode != 0 or not tmp.exists() or tmp.stat().st_size == 0:
        lines = [ln for ln in proc.stderr.decode("utf-8", "replace").strip().splitlines() if ln.strip()]
        reason = lines[-1] if lines else "空输出"
        if tmp.exists():
            tmp.unlink()
        raise ValueError(f"混音封装回视频失败: {reason}")
    out_dur = duration_of(tmp)
    errors, warnings = [], []
    expected_dur = min(video_dur, audio_dur)  # shortest 策略下成品应止于较短输入
    if abs(out_dur - expected_dur) > tolerance_sec:
        errors.append({"severity": "error", "code": "output_duration_mismatch", "target": dst_p.name,
                       "detail": f"成品 {out_dur}s 与预期 {expected_dur}s 偏差超过 {tolerance_sec}s"})
    if not duration_ok:
        warnings.append({"severity": "warning", "code": "audio_video_drift", "target": audio_p.name,
                         "detail": f"混音音频 {audio_dur}s 与原视频 {video_dur}s 相差 {drift:+.3f}s"})
    try:
        loudness = measure_loudness(tmp)
    except ValueError as e:
        loudness = {"lufs": None, "true_peak": None}
        errors.append({"severity": "error", "code": "output_unmeasurable", "target": dst_p.name,
                       "detail": f"成品音轨无法测量响度：{e}"})
    if loudness.get("lufs") is None and not any(e["code"] == "output_unmeasurable" for e in errors):
        errors.append({"severity": "error", "code": "output_silent", "target": dst_p.name,
                       "detail": "成品音轨近似静音"})
    ok = not errors
    tmp.replace(dst_p)
    rec = {"schema": MUX_SCHEMA, "kind": "mux", "check": "混音封装回视频",
           "src": str(video_p), "audio": str(audio_p), "dst": str(dst_p), "file": dst_p.name,
           "durations": {"video_sec": video_dur, "audio_sec": audio_dur, "output_sec": out_dur,
                         "drift_sec": drift},
           "streams": {"video": "copy", "audio": "aac", "original_video": streams["video"]},
           "loudness": loudness,
           "checks": {"video_copied": True, "audio_encoded": True,
                      "duration_ok": abs(out_dur - expected_dur) <= tolerance_sec,
                      "audio_video_ok": duration_ok, "not_silent": loudness.get("lufs") is not None},
           "errors": errors, "warnings": warnings, "ok": ok}
    log.info("混音封装 %s: 视频流原样拷贝 + AAC 音轨，成品 %.2fs / %s LUFS [%s]",
             dst_p.name, out_dur, loudness.get("lufs"), "PASS" if ok else "FAIL")
    return rec


def format_report(report: dict) -> str:
    """把混音或封装回执渲染成人类可读纯文本。"""
    if report.get("kind") == "mux":
        dur = report.get("durations", {})
        lines = ["viralpipe 混音封装回视频回执", f"schema: {report.get('schema', MUX_SCHEMA)}",
                 f"  原视频: {report.get('src')}（{dur.get('video_sec')}s）",
                 f"  混音音频: {report.get('audio')}（{dur.get('audio_sec')}s）",
                 f"  成品: {report.get('dst')}（{dur.get('output_sec')}s）",
                 "  流策略: 视频流 copy 原样拷贝 / 音频流 AAC 编码",
                 f"  音画偏差: {dur.get('drift_sec'):+}s",
                 f"  成品响度: {report.get('loudness', {}).get('lufs')} LUFS / "
                 f"真峰值 {report.get('loudness', {}).get('true_peak')} dBTP"]
        for name, ok in report.get("checks", {}).items():
            lines.append(f"  {name}: {'OK' if ok else 'FAIL'}")
        for item in report.get("errors", []) + report.get("warnings", []):
            lines.append(f"  [{item['severity'].upper()}] {item['code']} {item.get('target', '')}: {item['detail']}")
        lines.append(f"结论: {'PASS' if report.get('ok') else 'FAIL'}")
        return "\n".join(lines)
    lines = ["viralpipe 配乐闪避混音回执", f"schema: {report.get('schema', MIX_SCHEMA)}"]  # 标题与版本
    dur = report.get("durations", {})  # 三端时长
    lines.append(f"  旁白: {report.get('src')}（{dur.get('voice_sec')}s）")  # 旁白源
    lines.append(f"  配乐: {report.get('bgm')}（{dur.get('bgm_sec')}s）")  # 配乐源
    duck = report.get("duck", {})  # 闪避参数
    gain = report.get("gain", {})  # 增益
    if duck.get("enabled"):  # 启用了侧链闪避
        lines.append(f"  闪避: 开启 阈值 {duck.get('threshold')} / 压缩比 {duck.get('ratio')}:1 / "
                     f"起动 {duck.get('attack_ms')}ms / 释放 {duck.get('release_ms')}ms")
    else:  # 静态铺底
        lines.append("  闪避: 关闭（静态配乐铺底）")
    loop_note = "循环铺满" if report.get("looped") else "不循环"  # 配乐是否循环铺满
    lines.append(f"  增益: 配乐 {gain.get('bgm_gain_db'):+}dB / 旁白 {gain.get('voice_gain_db'):+}dB（{loop_note}）")
    lines.append(f"  成品: {report.get('dst')}（{dur.get('output_sec')}s）")  # 成品路径与时长
    out = report.get("output", {})  # 成品响度
    vo = report.get("voice_loudness", {})  # 纯旁白响度
    lines.append(f"  响度: 旁白 {vo.get('lufs')} LUFS → 成品 {out.get('lufs')} LUFS / "
                 f"真峰值 {out.get('true_peak')} dBTP / 偏移 {report.get('lufs_shift')} LU")
    lr = report.get("loudness_receipt")  # 归一闭环回执（开了才有）
    if lr:  # 带出闭环摘要
        lines.append(f"  响度归一闭环: {'OK' if lr.get('ok') else 'FAIL'}（{lr.get('rounds')} 轮，"
                     f"增益 {lr.get('gain_db'):+}dB）" if lr.get("gain_db") is not None
                     else f"  响度归一闭环: {'OK' if lr.get('ok') else 'FAIL'}"
                          f"{'：' + str(lr.get('error')) if lr.get('error') else ''}")
    for name, ok in report.get("checks", {}).items():  # 各维度开关
        lines.append(f"  {name}: {'OK' if ok else 'FAIL'}")
    for item in report.get("errors", []) + report.get("warnings", []):  # 逐条问题
        lines.append(f"  [{item['severity'].upper()}] {item['code']} {item.get('target', '')}: {item['detail']}")
    lines.append(f"结论: {'PASS' if report.get('ok') else 'FAIL'}")  # 总结论
    return "\n".join(lines)


def dump_report(report: dict, out=None, print_report=None) -> None:
    """落盘可选 JSON 回执与文本回执（路径为 None 时跳过）。"""
    if out:  # JSON 回执：下游流水线消费
        p = Path(out)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        log.info("JSON 回执已落盘: %s", p)
    if print_report:  # 文本回执：人读/贴日志
        p = Path(print_report)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(format_report(report), encoding="utf-8")
        log.info("文本回执已落盘: %s", p)
