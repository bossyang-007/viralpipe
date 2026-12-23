# -*- coding: utf-8 -*-
"""镜头停留参数化 + 时间轴自动补足（阶段 13，backlog 落地）。

借鉴竞品共识，把「每镜最后一个元素出现后至少留 1.1 秒」这类节奏经验
从口头约定升级成可配置、可测量、可自动补足的确定性参数：
- article2media（v1.6/v2.4）：每镜末元素出现后留 ≥1.1s；审片报告量化节奏指标。
- logamee-film-forge / logamee-html-constraint：生产与质检分离，正式音频生成后
  必须按当前音频重新生成字幕时间与总时间线，贯穿字幕/Cue 时钟与安全区检查。
- xueren-wechat-article-video：retime_demoData.py 专职调整镜头时序；封面增加
  中央文字活动区（与本项目 qc 中央 60% 安全区同源）。
- HyperFrames-video SKILL：tts.py --timed 逐段测量实际 PCM 字节产出精确时间戳，
  明确「估算时长与实测音频差距可达 30–40%」，与本模块「按实测时长反推」同频。

设计原则（对齐路线图定位）：
1. 与 video.py 的 draw_segment 逐项对应复刻元素完成时刻，不用字数粗估；
2. 有字级时间戳 sidecar（.words.json）时按真实发音结束时刻算，无则按打字机公式闭式求解；
3. 全部阈值可配置，缺省与 qc.METRICS["min_dwell_sec"] 保持单一事实源；
4. 缺省不改动历史视频配置的时长，只有显式配置 tail_hold_sec/min_tail_hold_sec
   或 timeline_auto_pad 时 video.init 才自动补足，保证旧配置逐帧一致；
5. 纯标准库、零网络、零外部依赖，禁用 os 库（文件操作一律 pathlib），
   无密钥；逐行注释 + 多日志输出，便于无人值守流水线排查。
"""
import copy  # 非 in_place 模式深拷贝配置，绝不污染调用方原始 dict
import logging  # 多日志输出，便于按时间戳排查
import math  # ceil 向上取整到 0.01s，避免浮点误差把停留压到阈值下方
from pathlib import Path  # 全部文件操作走 pathlib，禁用 os 库

# 统一日志格式：与各模块保持一致
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("viralpipe.timeline")

# 报告结构版本：字段语义变化时递增，便于下游按版本解析
TIMELINE_SCHEMA = "viralpipe.timeline/1.0"

# 缺省阈值集（min_tail_hold_sec 运行时优先取 qc.METRICS["min_dwell_sec"] 单一事实源）
DEFAULT_METRICS = {
    "min_tail_hold_sec": 1.1,   # 每镜最后一个视觉元素出现后最短停留（秒）
    "buffer_sec": 0.8,          # 旁白结束到本镜结束的缓冲（与 video.init 默认一致）
    "min_segment_sec": 0.6,     # 单镜时长下限，防 0/负值配置
    "round_step": 0.01,         # 时长向上取整粒度（秒）
}

# 打字机参数表（与 video.draw_segment 逐项对应）：类型 → (delay, fill, 字段名)
# 元素完成时刻 = delay + fill * 镜头时长；
# 要求停留 >= H ⇒ D - (delay + fill*D) >= H ⇒ D >= (H + delay) / (1 - fill)
TYPEWRITER = {
    "cover": (0.9, 0.85, "subtitle"),   # 封面口播字幕
    "step": (0.3, 0.80, "subtitle"),    # 步骤口播字幕
    "case": (0.4, 0.85, "cmd"),         # 实战案例代码逐字打出
    "end": (0.2, 0.50, "text"),         # 片尾标语
}

COVER_FADE_SEC = 0.7  # 封面淡入完成时刻（无字幕时最后一个视觉元素）
TYPEWRITER_MIN_FILL = 0.20  # 打字机最短占镜比例（再快就读不清，此时应改用延长时长）


def resolve_metrics(cfg: dict = None, overrides: dict = None) -> dict:
    """合并阈值集：qc 单一事实源 → 配置内字段 → 显式覆盖，并校验数值合法。

    :param cfg: 视频配置 dict（可含 tail_hold_sec / min_tail_hold_sec / buffer_sec / min_segment_sec）
    :param overrides: 命令行等显式覆盖项，优先级最高
    :return: 规范化后的阈值 dict
    :raises ValueError: 阈值为非数值、非正数或明显越界
    """
    # 从 qc 读取末元素停留的单一事实源，避免两处阈值漂移
    try:
        from viralpipe.qc import METRICS as QC_METRICS
        default_tail = float(QC_METRICS.get("min_dwell_sec", 1.1))
    except Exception:  # qc 未安装/导入异常时退回模块常量，不阻塞时间轴计算
        default_tail = DEFAULT_METRICS["min_tail_hold_sec"]
    metrics = dict(DEFAULT_METRICS)  # 拷贝缺省值，绝不影响全局常量
    metrics["min_tail_hold_sec"] = default_tail
    # 配置内字段：先读简写 tail_hold_sec，再读全称 min_tail_hold_sec（后者优先）
    if cfg:
        if cfg.get("tail_hold_sec") is not None:
            metrics["min_tail_hold_sec"] = cfg["tail_hold_sec"]
        for key in ("min_tail_hold_sec", "buffer_sec", "min_segment_sec", "round_step"):
            if cfg.get(key) is not None:
                metrics[key] = cfg[key]
    # 显式覆盖优先级最高；同时兼容简写键名
    if overrides:
        for key, val in overrides.items():
            if val is not None:
                metrics["min_tail_hold_sec" if key == "tail_hold_sec" else key] = val
    # 统一数值校验：所有阈值必须是有限正数，且不超过 30 秒防误配
    for key, val in metrics.items():
        try:
            num = float(val)
        except (TypeError, ValueError):
            raise ValueError(f"时间轴阈值 {key} 不是合法数字: {val!r}")
        if not math.isfinite(num) or num <= 0:
            raise ValueError(f"时间轴阈值 {key} 必须为正有限数: {val!r}")
        if num > 30:
            raise ValueError(f"时间轴阈值 {key} 超过 30 秒上限: {val!r}")
        metrics[key] = num
    log.info("时间轴阈值：末元素停留>=%.2fs / 旁白缓冲>=%.2fs / 单镜>=%.2fs / 取整=%.2fs",
             metrics["min_tail_hold_sec"], metrics["buffer_sec"],
             metrics["min_segment_sec"], metrics["round_step"])
    return metrics


def attach_word_times(cfg: dict) -> dict:
    """为含旁白的段落补挂字级时间戳 sidecar（与 video.init 编号规则一致）。

    :param cfg: 视频配置 dict（原地写入内部键 _word_times，写回配置时无副作用）
    :return: 同一个 cfg 对象，便于链式调用
    """
    from viralpipe.video import load_word_times  # 延迟导入：避免 video 与 timeline 循环依赖

    root = Path(cfg["root"])  # 根目录走 pathlib
    audiodir = (Path(cfg["audio_dir"]) if cfg.get("audio_dir")
                else root / cfg.get("output_dir", "videos") / "audio")
    prefix = cfg.get("audio_prefix", "")
    ni = 0  # 有旁白段落的过滤下标（与 voice.synth_batch 一致）
    for seg in cfg.get("segments", []):
        if seg.get("narration"):
            if "_word_times" not in seg:
                wt = load_word_times(audiodir, ni, prefix)
                if wt:
                    seg["_word_times"] = wt  # 挂上后字幕按真实发音进度显形
                    log.info("seg[%d] 命中字级时间戳 sidecar（%d 词）", ni, len(wt))
            ni += 1
    return cfg


def element_done_at(seg: dict, duration: float, word_times: list = None) -> float:
    """计算单个镜头最后一个视觉元素出现的时刻（相对本镜起点，秒）。

    公式逐项复刻 video.draw_segment，保证测量与真实渲染一致：
    - 打字机元素：delay + fill * duration（有字级时间戳且为口播字幕时改取末词时刻）
    - pit 高亮轮播：duration * (n-1) / n（最后一轮高亮出现时刻）
    - cover 淡入：0.7s（若无口播字幕）
    - image 等静态元素：0.0（首帧即全部可见）

    :param seg: 单镜配置 dict
    :param duration: 本镜时长（秒）
    :param word_times: 字级时间戳列表（可选，仅口播字幕字段使用）
    :return: 元素完成时刻，钳制在 [0, duration]
    """
    typ = seg.get("type", "")  # 镜头类型
    duration = max(0.0, float(duration))  # 负时长按 0 处理，避免算出负时刻
    if typ in TYPEWRITER:
        d0, f0, field = TYPEWRITER[typ]  # 取对应打字机缺省参数
        delay = float(seg.get("typewriter_delay", d0))  # 允许配置覆盖起打延时
        fill = float(seg.get("typewriter_fill", f0))    # 允许配置覆盖占镜比例
        text = seg.get(field, "")  # 该类型的最后一个动态元素文本
        # 字级时间戳优先：字幕在最后一个词开口时全部显形，与时长无关
        if field == "subtitle" and word_times and text:
            last_t = max(float(w.get("t", 0.0)) for w in word_times)
            return min(duration, max(0.0, last_t))
        if text:
            return min(duration, delay + fill * duration)  # 打字机闭式完成时刻
        return min(duration, COVER_FADE_SEC) if typ == "cover" else 0.0
    if typ == "pit":
        n = max(1, int(seg.get("highlight_count", 3)))  # 高亮轮数至少 1
        return duration * (n - 1) / n  # 最后一轮高亮出现时刻
    if typ == "cover":
        return min(duration, COVER_FADE_SEC)  # 封面淡入完成时刻
    return 0.0  # image / 未知类型：静态首帧即完成


def required_duration(seg: dict, metrics: dict, word_times: list = None) -> float:
    """求满足「末元素停留 + 旁白缓冲 + 单镜下限」的最短镜头时长（向上取整到 0.01s）。

    :param seg: 单镜配置 dict
    :param metrics: resolve_metrics 产出的阈值集
    :param word_times: 字级时间戳列表（可选）
    :return: 最短合规时长（秒）
    """
    tail = metrics["min_tail_hold_sec"]  # 末元素最短停留
    narr = float(seg.get("narration_sec") or 0.0)  # 该镜实测旁白时长（秒）
    narr_req = narr + metrics["buffer_sec"] if narr > 0 else 0.0  # 有旁白才要求缓冲
    typ = seg.get("type", "")  # 镜头类型
    if typ in TYPEWRITER:
        d0, f0, field = TYPEWRITER[typ]
        delay = float(seg.get("typewriter_delay", d0))  # 与 element_done_at 一致
        fill = float(seg.get("typewriter_fill", f0))    # 与 element_done_at 一致
        text = seg.get(field, "")
        if field == "subtitle" and word_times and text:
            # 有字级时间戳：完成时刻固定为末词时刻，直接加停留
            last_t = max(float(w.get("t", 0.0)) for w in word_times)
            visual_req = last_t + tail
        elif text:
            # 解不等式 D - (delay + fill*D) >= tail，闭式求 D
            visual_req = (tail + delay) / (1.0 - fill)
        else:
            visual_req = (COVER_FADE_SEC + tail) if typ == "cover" else tail
    elif typ == "pit":
        n = max(1, int(seg.get("highlight_count", 3)))
        visual_req = tail * n  # 每轮高亮占 D/n，末轮后留 tail ⇒ D >= tail*n
    elif typ == "cover":
        visual_req = COVER_FADE_SEC + tail  # 淡入完成后还需留足停留
    else:
        visual_req = tail  # 静态镜头：整镜时长本身就是停留
    need = max(metrics["min_segment_sec"], narr_req, visual_req)  # 取三条约束最大值
    step = metrics["round_step"]  # 向上取整，宁可多留 0.01s 也不压线
    # 减 1e-9 消除 1.4/0.2=7.000000000000001 这类浮点噪声，避免白多留 0.01s
    return round(math.ceil(need / step - 1e-9) * step, 4)


def check_timeline(cfg: dict, metrics: dict = None, attach_sidecars: bool = False) -> dict:
    """只读检查当前视频配置的镜头时间轴，输出可证伪违规明细。

    :param cfg: 视频配置 dict
    :param metrics: 可选阈值覆盖（缺省由 resolve_metrics 合并 cfg 与 qc）
    :param attach_sidecars: 是否尝试补挂 .words.json 字级时间戳
    :return: {"schema", "metrics", "total", "segments", "ok", "violations", "adjusted_count"}
    """
    m = resolve_metrics(cfg, metrics)  # 合并并校验阈值
    if attach_sidecars:
        attach_word_times(cfg)  # 需要时先挂字级时间戳再测量
    segs_report = []  # 逐镜诊断
    violations = []  # 违规明细
    total = 0.0  # 全片总时长
    for i, seg in enumerate(cfg.get("segments", [])):
        dur = float(seg.get("duration") or 0.0)  # 当前配置时长
        wt = seg.get("_word_times")  # 字级时间戳（可能为 None）
        done = element_done_at(seg, dur, wt)  # 末元素出现时刻
        tail_hold = dur - done  # 实际末元素停留
        narr = float(seg.get("narration_sec") or 0.0)  # 实测旁白时长
        narr_budget = dur - narr if narr > 0 else None  # 旁白后剩余缓冲
        req = required_duration(seg, m, wt)  # 合规最短时长
        total += dur  # 累加总时长
        rec = {
            "index": i, "type": seg.get("type", ""),
            "duration": round(dur, 3), "element_done_at": round(done, 3),
            "tail_hold": round(tail_hold, 3), "narration_sec": round(narr, 3),
            "narration_buffer": round(narr_budget, 3) if narr_budget is not None else None,
            "required_duration": round(req, 3), "has_word_times": bool(wt),
        }
        segs_report.append(rec)  # 记录逐镜测量值
        # 硬门槛 1：末元素停留不足（留 1e-6 容差避免浮点误报）
        if tail_hold + 1e-6 < m["min_tail_hold_sec"]:
            violations.append({"code": "tail_hold_short", "index": i,
                               "type": rec["type"], "tail_hold": rec["tail_hold"],
                               "threshold": m["min_tail_hold_sec"],
                               "required_duration": rec["required_duration"]})
            log.error("时间轴 FAIL [tail_hold_short] seg[%d](%s) 停留 %.2fs < %.2fs，需时长 >= %.2fs",
                      i, rec["type"], rec["tail_hold"], m["min_tail_hold_sec"], req)
        # 硬门槛 2：旁白后缓冲不足（防语音被硬切）
        if narr_budget is not None and narr_budget + 1e-6 < m["buffer_sec"]:
            violations.append({"code": "narration_buffer_short", "index": i,
                               "type": rec["type"], "buffer": round(narr_budget, 3),
                               "threshold": m["buffer_sec"],
                               "required_duration": rec["required_duration"]})
            log.error("时间轴 FAIL [narration_buffer_short] seg[%d](%s) 缓冲 %.2fs < %.2fs",
                      i, rec["type"], narr_budget, m["buffer_sec"])
    report = {"schema": TIMELINE_SCHEMA, "metrics": m, "total": round(total, 2),
              "segments": segs_report, "ok": not violations, "violations": violations,
              "adjusted_count": 0}
    log.info("时间轴检查：%d 镜 / 总时长 %.2fs / 违规 %d 项 / %s",
             len(segs_report), total, len(violations), "PASS" if report["ok"] else "FAIL")
    return report


def retime_segment(seg: dict, metrics: dict, word_times: list = None) -> tuple:
    """优先重排打字机节奏以留足末元素停留，不拉长无声时长（mode=retime 核心）。

    思路对齐竞品「正式音频生成后按当前音频重新生成字幕时间与总时间线」：
    镜头时长由实测旁白决定，打字机占镜比例 fill 应反推为
        (时长 - 末元素停留 - 起打延时) / 时长
    这样既不改动音画同步，也不用靠硬拉时长制造几秒静音尾。
    若重排后 fill 低于 TYPEWRITER_MIN_FILL（打太快读不清），则退回补足时长。

    :param seg: 单镜配置 dict（原地写入 typewriter_fill）
    :param metrics: resolve_metrics 产出的阈值集
    :param word_times: 字级时间戳列表（可选）
    :return: (是否重排成功, 仍需补足的时长增量秒数)
    """
    typ = seg.get("type", "")  # 镜头类型
    dur = float(seg.get("duration") or 0.0)  # 当前镜头时长
    tail = metrics["min_tail_hold_sec"]  # 末元素最短停留
    if typ not in TYPEWRITER or word_times:
        return False, 0.0  # 非打字机镜头 / 有字级时间戳：只能靠补时长
    d0, f0, field = TYPEWRITER[typ]  # 缺省打字机参数
    delay = float(seg.get("typewriter_delay", d0))  # 当前起打延时
    fill = float(seg.get("typewriter_fill", f0))    # 当前占镜比例
    if not seg.get(field):
        return False, 0.0  # 无打字机文字：不能靠重排解决
    target_done = dur - tail  # 期望末元素完成时刻
    if target_done <= delay:
        return False, 0.0  # 镜头太短连起打延时都放不下，只能补时长
    new_fill = (target_done - delay) / dur  # 反推所需占镜比例
    if new_fill >= TYPEWRITER_MIN_FILL and new_fill < fill:
        # 向下截断到四位小数，避免四舍五入把末元素推过停留红线 0.0001s
        seg["typewriter_fill"] = math.floor(new_fill * 10000) / 10000
        log.info("seg[%s](%s) 打字机占镜比例 %.3f -> %.3f（时长保持 %.2fs，末元素留 %.2fs）",
                 typ, field, fill, seg["typewriter_fill"], dur, tail)
        return True, 0.0
    if new_fill < TYPEWRITER_MIN_FILL:
        # 打太快会读不清：锁定最短可读比例，并把时长补到合规下限
        seg["typewriter_fill"] = TYPEWRITER_MIN_FILL
        probe = dict(seg)  # 副本上算所需时长，避免重复写回
        need = required_duration(probe, metrics, word_times)
        return False, max(0.0, need - dur)
    return False, 0.0  # 当前已合规，无需调整


def plan_timeline(cfg: dict, metrics: dict = None, allow_shrink: bool = False,
                  in_place: bool = False, attach_sidecars: bool = False,
                  mode: str = "pad") -> tuple:
    """按阈值规划镜头时间轴，返回 (配置, 时间轴报告)。

    :param cfg: 视频配置 dict
    :param metrics: 可选阈值覆盖
    :param allow_shrink: True 时允许把过长镜头压缩到最短合规时长（默认只补不缩）
    :param in_place: True 时原地修改 cfg（供 video.init 使用），否则深拷贝返回新配置
    :param attach_sidecars: 是否补挂 .words.json 字级时间戳
    :param mode: pad=只补时长（默认，向后兼容）；retime=优先重排打字机节奏，必要时才补时长
    :return: (调整后的 cfg, report)
    """
    if mode not in ("pad", "retime"):
        raise ValueError(f"未知时间轴模式: {mode!r}（只支持 pad / retime）")
    m = resolve_metrics(cfg, metrics)  # 先合并校验阈值，非法直接抛 ValueError
    work = cfg if in_place else copy.deepcopy(cfg)  # 选择原地或拷贝
    if attach_sidecars:
        attach_word_times(work)  # 挂字级时间戳后再计算每镜需求
    before = sum(float(s.get("duration") or 0.0) for s in work.get("segments", []))
    adjusted = 0  # 实际被调整的镜头数
    retimed = 0   # 实际重排打字机节奏的镜头数
    for i, seg in enumerate(work.get("segments", [])):
        old = float(seg.get("duration") or 0.0)  # 原时长
        wt = seg.get("_word_times")  # 字级时间戳（可能为 None）
        need_add = 0.0  # retime 模式下仍需补足的时长
        done_rt = False  # 本镜是否已通过重排打字机达标
        if mode == "retime" and not allow_shrink:
            done_rt, need_add = retime_segment(seg, m, wt)
            if done_rt:
                retimed += 1
                adjusted += 1
        req = required_duration(seg, m, wt)  # 合规最短时长
        # pad 模式：取 max(原时长, 需求)；retime 模式：若已重排则只补仍缺的增量
        if mode == "retime" and not allow_shrink and need_add == 0.0 and done_rt:
            new = old  # 重排已达标，时长不动
        else:
            # req 已按写回后的 typewriter_fill（可能锁到 MIN_FILL）重算，直接取 max 即可
            new = req if allow_shrink else max(old, req)
        if abs(new - old) > 1e-6:
            seg["duration"] = round(new, 2)  # 写回两位小数，确定性可复现
            adjusted += 1
            log.info("seg[%d](%s) 时长 %.2fs -> %.2fs（末元素停留>=%.2fs）",
                     i, seg.get("type", ""), old, new, m["min_tail_hold_sec"])
    report = check_timeline(work, metrics=m)  # 对调整后配置复检，确保零违规
    report["mode"] = mode  # 记录本次模式，便于审计复现
    report["total_before"] = round(before, 2)  # 调整前总时长（便于审计）
    report["total_after"] = report["total"]  # 调整后总时长
    report["adjusted_count"] = adjusted  # 调整镜头数
    report["retimed_count"] = retimed  # 重排打字机节奏镜头数
    log.info("时间轴规划完成（%s）：补足/重排 %d 镜（重排 %d），总时长 %.2fs -> %.2fs，ok=%s",
             mode, adjusted, retimed, before, report["total"], report["ok"])
    return work, report


def format_report(report: dict) -> str:
    """把时间轴报告格式化为可读纯文本（日志/简报/CLI 共用）。"""
    m = report["metrics"]  # 本次阈值
    lines = [  # 标题与阈值摘要
        "镜头停留时间轴报告（" + TIMELINE_SCHEMA + "）",
        f"阈值：末元素停留 >= {m['min_tail_hold_sec']:.2f}s / 旁白缓冲 >= {m['buffer_sec']:.2f}s"
        f" / 单镜 >= {m['min_segment_sec']:.2f}s",
        f"结论：{'PASS' if report['ok'] else 'FAIL'} | 镜数 {len(report['segments'])}"
        f" | 调整 {report['adjusted_count']} 镜 | 总时长 {report['total']:.2f}s"
        + (f"（原 {report['total_before']:.2f}s）" if "total_before" in report else "")
        + (f" | 模式 {report['mode']}（重排 {report['retimed_count']} 镜）"
           if "mode" in report else ""),
    ]
    for s in report["segments"]:  # 逐镜明细
        buf = "-" if s["narration_buffer"] is None else f"{s['narration_buffer']:.2f}s"
        lines.append(
            f"  seg[{s['index']:02d}] {s['type']:<6} 时长 {s['duration']:>6.2f}s"
            f" | 末元素 {s['element_done_at']:>6.2f}s | 停留 {s['tail_hold']:>6.2f}s"
            f" | 旁白缓冲 {buf:>7} | 需 >= {s['required_duration']:>6.2f}s"
            f" | 字级时间戳 {'有' if s['has_word_times'] else '无'}"
        )
    for v in report["violations"]:  # 违规明细
        lines.append(f"  [FAIL] {v['code']} seg[{v['index']}] {v}")
    return "\n".join(lines)  # 纯文本行拼接
