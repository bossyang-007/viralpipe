# -*- coding: utf-8 -*-
"""首屏钩子节奏与字幕块字数双口径质检模块（阶段 15，backlog 落地）。

把「开头太拖」「字幕挤成一团」「屏幕上写的和念的不一样」这三类只靠肉眼发现的
问题，翻译成脚本能拦的确定性指标（全部本地、纯标准库、零模型零显卡）：

- article2media 自动验收体系（2026-12 审片口径）：首句说完 ≤5.2s、首个画面信息 ≤2.5s、
  最长静止 ≤5s、字幕丢帧 0；
- talking-head-video-skill：每块字幕严格 ≤14 字，绝不一味缩小字号硬塞；
- VideoCaptioner v1.3.3：LLM 语义断句替代按字数硬切，叠加自动校验纠错；
- 屏幕词 / 发音词双轨（text vs tts）：数字、英文、缩写在屏幕与口播中读法不同，
  需要显式对齐，避免「3D」被念错或字幕与旁白对不上。

对外四个入口：
1. `split_subtitle`：把超长字幕按标点优先切成 ≤14 字块（无标点硬切不丢字不切 ASCII 词）；
2. `check_hook`：首句时长 / 首画面 / 最长静止预算（有 .words.json 字级时间戳用实测，
   没有则显式标注估算，不把估算误报成硬错误）；
3. `check_subtitle_blocks`：逐块屏幕字数 + 平均停留 + 复用 qc 的过短/闪断/末镜停留口径；
4. `check_dual_track`：屏幕词与发音词双轨对齐提示；
5. `run_hook_qc`：总开关汇总，错误硬阻断、警告 --strict 才一票否决。

设计约束：禁用 os 库（文件操作走 pathlib）、逐行注释 + 多日志输出、密钥零涉及。
"""
import json  # 报告落盘序列化，ensure_ascii=False 保留中文可读
import logging  # 多日志输出，便于无人值守按时间戳排查
import re  # 数字/英文/标点识别与子句切分
from pathlib import Path  # 全部文件操作走 pathlib，禁用 os 库

# 复用既有模块的单一事实源：有效字数口径、语速阈值、字幕时间轴口径、拆句工具
from viralpipe.qc import METRICS, _eff_chars, check_timeline as check_caption_timeline
from viralpipe.narration import _CLAUSE_RE, _cut_hard, split_sentences

# 统一日志格式：与各模块保持一致
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("viralpipe.subtitle")

# 报告结构版本：字段语义变化时递增，便于下游按版本解析
HOOK_SCHEMA = "viralpipe.hook/1.0"

# 首屏钩子与字幕块指标集（阈值均可由调用方覆盖）
HOOK_BUDGET = {
    "first_sentence_sec": 5.2,       # 首句说完上限（article2media 首句 ≤5.2s）
    "first_frame_sec": 2.5,          # 首个画面信息出现上限（≤2.5s）
    "max_static_sec": 5.0,           # 最长静止上限（无新画面/新字幕 ≤5s）
    "subtitle_max_chars": 14,        # 单块字幕屏幕字数上限（talking-head 严格 ≤14 字）
    "subtitle_hard_max_chars": 22,   # 硬上限：超过必须重切，不能靠缩小字号硬塞
    "min_avg_dwell_sec": 1.3,        # 字幕平均停留下限（article2media ≥1.3s）
    "min_dwell_sec": METRICS["min_subtitle_dwell"],  # 单条字幕最短停留（0.55s）
    "max_gap_sec": METRICS["max_subtitle_gap"],      # 相邻字幕最大闪断空档（0.6s）
    "min_tail_hold_sec": METRICS["min_dwell_sec"],   # 末元素最短停留（1.1s）
    "pace_chars_per_sec": METRICS["max_chars_per_sec"],  # 估算语速上限（5.2 字/秒）
    "dual_track_ratio": 1.6,         # 屏幕词/发音词有效字数差异告警倍率
}

# 允许覆盖的阈值上限：防止误配出无意义的大数（与 timeline 模块同口径）
_MAX_THRESHOLD = 30.0

# 屏幕词中需要口播显式对齐的符号：数字、英文字母；中文标点不在此列
_SPECIAL_RE = re.compile(r"[0-9A-Za-z]+")


def resolve_metrics(metrics: dict = None) -> dict:
    """合并默认指标与调用方覆盖项，并做基本合法性校验。

    :param metrics: 覆盖字典（键与 HOOK_BUDGET 一致，允许只传部分键）
    :return: 新的完整指标字典（不修改全局 HOOK_BUDGET）
    """
    merged = dict(HOOK_BUDGET)  # 复制默认值，避免污染全局
    for key, val in (metrics or {}).items():  # 逐项覆盖
        if key not in merged:  # 未知键直接报错，不静默忽略
            raise ValueError(f"未知质检指标: {key}")
        num = float(val)  # 全部指标都是数值，非法字符串在此抛 ValueError
        if num <= 0 or num > _MAX_THRESHOLD:  # 上限保护，防误配
            raise ValueError(f"指标 {key} 必须落在 (0, {_MAX_THRESHOLD}]，实得 {val}")
        merged[key] = num
    # 逻辑一致性：软上限不能超过硬上限（否则约束形同虚设）
    if merged["subtitle_max_chars"] > merged["subtitle_hard_max_chars"]:
        raise ValueError("subtitle_max_chars 不能大于 subtitle_hard_max_chars")
    log.debug("质检指标已解析: %s", merged)
    return merged


def screen_chars(text: str) -> int:
    """统计屏幕可见有效字数（与 qc._eff_chars 同一口径，剔标点空白）。"""
    return _eff_chars(str(text or ""))


def split_subtitle(text: str, max_chars: int = None) -> list[str]:
    """把超长字幕切成 ≤max_chars 字的块：标点优先，无标点硬切兜底。

    借鉴 VideoCaptioner「按语义断句」思想，在纯标准库确定性前提下用
    「逗号/顿号/冒号/分号 → 句末标点 → 词首硬切」三级优先，拼接后逐字符等于原文。

    :param text: 原始字幕文本
    :param max_chars: 每块有效字数上限，缺省取 HOOK_BUDGET["subtitle_max_chars"]
    :return: 切块列表（原样保留所有字符，不丢字）
    """
    limit = HOOK_BUDGET["subtitle_max_chars"] if max_chars is None else int(max_chars)
    if limit <= 0:  # 非法上限直接报错
        raise ValueError(f"max_chars 必须 > 0，实得 {max_chars}")
    raw = str(text or "")  # 统一字符串
    if screen_chars(raw) <= limit:  # 本来就够短，原样返回不拆分
        return [raw]
    clauses = _CLAUSE_RE.findall(raw)  # 按子句标点切，保留标点与空白
    if not clauses:  # 空输入兜底
        return []
    chunks, buf = [], ""  # 切块结果与当前贪心合并缓冲
    for clause in clauses:  # 逐子句贪心合并
        if screen_chars(clause) > limit:  # 单个子句本身超长：先收尾缓冲再硬切
            if buf:  # 缓冲非空先落块，避免与硬切内容混在一起
                chunks.append(buf)
                buf = ""
            chunks.extend(_cut_hard(clause, limit))  # 硬切不切 ASCII 词、不丢字
            continue
        if buf and screen_chars(buf + clause) > limit:  # 合并会超上限，先落旧块
            chunks.append(buf)
            buf = clause
        else:  # 合并仍在上限内，继续攒
            buf += clause
    if buf:  # 收尾最后一块
        chunks.append(buf)
    log.debug("字幕拆块 %d 字 → %d 块（上限 %d）", screen_chars(raw), len(chunks), limit)
    return chunks


def _first_sentence(script) -> str:
    """从口播文案中取首句：字符串按句读切，列表取第一项的首句。

    :param script: str 或 list[str]（逐段旁白）
    :return: 首句文本（保留句末标点）
    """
    if isinstance(script, (list, tuple)):  # 多段旁白：取首段首句
        for item in script:  # 跳过纯空白段，避免空首句
            sents = split_sentences(str(item or ""))
            if sents:
                return sents[0]
        return ""
    return split_sentences(str(script or ""))[0] if split_sentences(str(script or "")) else ""


def _first_sentence_duration(script, timeline: list, sidecar, metrics: dict) -> tuple:
    """测首句说完耗时：字级时间戳实测 > 时间轴首条实测 > 语速估算。

    :param script: 口播文案（str 或 list[str]）
    :param timeline: 字幕/镜头时间轴列表
    :param sidecar: .words.json 内容（dict/list/Path/str），None 表示无实测
    :param metrics: 指标字典
    :return: (秒数, 是否实测, 来源说明)
    """
    first = _first_sentence(script)  # 首句文本
    need = screen_chars(first)  # 首句有效字数
    if need == 0:  # 没给文案，无法测首句
        return 0.0, False, "no_script"
    # 优先级 1：edge-tts WordBoundary sidecar（{"text":..., "words":[{"t":..,"text":..}]}）
    words = None
    if sidecar is not None:  # 调用方传入了 sidecar
        if isinstance(sidecar, (str, Path)):  # 传路径时读文件
            p = Path(sidecar)
            words = json.loads(p.read_text(encoding="utf-8")) if p.is_file() else None
        else:
            words = sidecar
        if isinstance(words, dict):  # 兼容直接传整个 sidecar 文件或只传 words 数组
            words = words.get("words")
    if isinstance(words, list) and words:  # 有有效字级事件，按累计字数定位首句说完时刻
        acc, done_at = 0, None  # 累计有效字数与说完时刻
        for i, w in enumerate(words):  # 逐词累计
            acc += screen_chars(w.get("text", ""))  # 累加该词有效字数
            if acc >= need:  # 已覆盖首句全部字数
                # 下一个「有有效字」的词才是首句说完时刻：跳过纯标点词（如「。」），
                # 否则 edge-tts 的标点事件会把首句时长虚高一个词距
                nxt = None  # 下一个有效词的起始时刻
                for later in words[i + 1:]:  # 向后找首个含有效字的词
                    if screen_chars(later.get("text", "")) > 0:
                        nxt = later
                        break
                if nxt is not None:  # 有下一有效词：它开始即首句说完
                    done_at = float(nxt["t"])
                else:  # 末词：按语速补上末词剩余读音时长
                    done_at = float(w["t"]) + max(0.0, screen_chars(w.get("text", "")) /
                                                 metrics["pace_chars_per_sec"])
                break
        if done_at is not None:  # 实测成功直接返回
            return round(done_at, 3), True, "word_boundary"
    # 优先级 2：时间轴首条（按首句占首条字幕有效字数的比例折算说完时刻）
    # 首条字幕常含两句（如「录完口播最烦删卡壳。今天五步……」），整条 end 会把首句高估，
    # 因此在确定性前提下按有效字数比例线性折算，仍标为实测（来源 first_caption）。
    ordered = _ordered_timeline(timeline)  # 按 start 排序后的时间轴
    if ordered:  # 有时间轴首条
        cap = ordered[0]  # 首条字幕
        cap_chars = screen_chars(cap.get("text", ""))  # 首条总有效字数
        span = max(0.0, float(cap["end"]) - float(cap["start"]))  # 首条停留时长
        if cap_chars >= need * 0.8:  # 首句确实落在这条字幕里
            ratio = min(1.0, need / cap_chars)  # 首句占比（不超过整条）
            return round(span * ratio, 3), True, "first_caption"
    # 优先级 3：按语速上限估算（显式标注非实测，避免误报为硬错误）
    est = round(need / metrics["pace_chars_per_sec"], 3)
    return est, False, "estimated"


def _ordered_timeline(timeline) -> list[dict]:
    """归一化时间轴：接受 None / list / {"captions": [...]} / {"segments": [...]}。"""
    if timeline is None:  # 未提供时间轴
        return []
    if isinstance(timeline, dict):  # 兼容配置对象或包装字典
        for key in ("captions", "subtitles", "segments"):  # 常见字段名逐个尝试
            if isinstance(timeline.get(key), list):
                timeline = timeline[key]
                break
        else:  # 没有数组字段则视为无时间轴
            return []
    if not isinstance(timeline, list):  # 非法类型直接返回空，交由调用方判空
        return []
    # 只保留带 start/end 的条目，按 start 升序（容错乱序输入）
    valid = [c for c in timeline if isinstance(c, dict)
             and "start" in c and "end" in c]  # 过滤缺字段条目
    return sorted(valid, key=lambda c: float(c["start"]))


def _visual_cues(timeline: list[dict]) -> list[float]:
    """提取画面信息出现时刻：优先 visual_at，其次每条时间轴起点。

    画面静止 definition：连续两次「出现新画面元素」之间无新信息即算静止；
    若调用方能给出 visual_at（如 video 配置里元素淡入时刻），判定更精确。
    """
    cues = []  # 时刻列表
    for cap in timeline:  # 逐条扫描
        if cap.get("visual_at") is not None:  # 显式画面元素出现时刻
            cues.append(float(cap["visual_at"]))
        elif cap.get("first_visual_sec") is not None:  # 兼容别名
            cues.append(float(cap["first_visual_sec"]))
        else:  # 退化为字幕起点（字幕出现也算画面有新信息）
            cues.append(float(cap["start"]))
    return sorted(cues)


def check_hook(script=None, timeline=None, sidecar=None, metrics: dict = None) -> dict:
    """首屏钩子节奏质检：首句说完 ≤5.2s / 首画面 ≤2.5s / 最长静止 ≤5s。

    :param script: 口播文案（str 或 list[str]），用于测首句时长
    :param timeline: 字幕/镜头时间轴列表
    :param sidecar: .words.json 字级时间戳（dict/list/Path/str，可选）
    :param metrics: 指标覆盖字典
    :return: {"first_sentence_sec", "measured", "first_frame_sec", "max_static_sec",
              "violations", "ok"}
    """
    m = resolve_metrics(metrics)  # 合并并校验指标
    violations = []  # 违规明细
    ordered = _ordered_timeline(timeline)  # 归一化时间轴
    dur, measured, source = _first_sentence_duration(script, ordered, sidecar, m)
    # 1) 首句预算：实测超标算错误；估算超标只给警告，避免无实测时误伤
    if dur > m["first_sentence_sec"]:  # 超首句时长红线
        violations.append({
            "severity": "error" if measured else "warning",  # 实测才硬阻断
            "code": "hook_first_sentence_slow",
            "detail": f"首句约 {dur}s（上限 {m['first_sentence_sec']}s，来源 {source}）",
            "suggestion": "把首句压到 8–25 字，用一句身份代入或好奇缺口开场",
        })
    # 2) 首画面预算：取第一个画面信息出现时刻
    cues = _visual_cues(ordered)  # 画面信息时刻
    first_frame = cues[0] if cues else 0.0  # 无时间轴时按 0 处理（不误报）
    if cues and first_frame > m["first_frame_sec"]:  # 首画面来得太晚
        violations.append({
            "severity": "error", "code": "hook_first_frame_slow",
            "detail": f"首个画面信息 {first_frame}s 才出现（上限 {m['first_frame_sec']}s）",
            "suggestion": "封面/首帧即给结论或钩子，别用空镜铺垫",
        })
    # 3) 最长静止：相邻画面信息时刻最大间隔，末条到 total（若有）也算
    max_static = 0.0  # 最大静止时长
    for i in range(1, len(cues)):  # 逐对计算间隔
        max_static = max(max_static, cues[i] - cues[i - 1])
    if ordered:  # 末条到总时长的尾巴也算静止
        total = ordered[-1].get("total")  # 总时长字段（可选）
        if total is not None and cues:  # 有总时长才检查尾段
            max_static = max(max_static, float(total) - cues[-1])
    max_static = round(max(0.0, max_static), 3)  # 非负保留三位小数
    if cues and max_static > m["max_static_sec"]:  # 静止过久
        violations.append({
            "severity": "error", "code": "hook_static_too_long",
            "detail": f"最长静止 {max_static}s（上限 {m['max_static_sec']}s）",
            "suggestion": "插入步骤卡切换/关键词高亮，或按 timeline-plan 重排节奏",
        })
    result = {
        "first_sentence": _first_sentence(script),  # 首句原文，便于人工复核
        "first_sentence_sec": dur, "measured": measured, "source": source,
        "first_frame_sec": round(first_frame, 3), "max_static_sec": max_static,
        "violations": violations,  # 违规明细（含 severity）
        "ok": not any(v["severity"] == "error" for v in violations),
    }
    log.info("首屏钩子质检：首句 %.2fs(%s) 首画面 %.2fs 最长静止 %.2fs 违规 %d",
             dur, source, first_frame, max_static, len(violations))
    return result


def check_subtitle_blocks(timeline=None, metrics: dict = None) -> dict:
    """字幕块字数双口径质检：屏幕字数 ≤14（硬上限 22）+ 平均停留 ≥1.3s + 时间轴指标。

    单条过短/闪断/末镜停留直接复用 qc.check_timeline，保证指标口径单一事实源。

    :param timeline: 字幕时间轴列表
    :param metrics: 指标覆盖字典
    :return: {"checked", "avg_dwell_sec", "violations", "ok"}
    """
    m = resolve_metrics(metrics)  # 合并并校验指标
    ordered = _ordered_timeline(timeline)  # 归一化时间轴
    violations = []  # 违规明细
    dwells = []  # 逐条停留时长，用于算平均
    for i, cap in enumerate(ordered):  # 逐块检查屏幕字数
        text = str(cap.get("text", ""))  # 屏幕显示文本
        n = screen_chars(text)  # 有效字数
        dwell = max(0.0, float(cap["end"]) - float(cap["start"]))  # 停留秒数
        dwells.append(dwell)
        if n > m["subtitle_hard_max_chars"]:  # 超硬上限：必须重切
            violations.append({
                "severity": "error", "code": "subtitle_hard_over", "index": i,
                "detail": f"第 {i + 1} 块 {n} 字（硬上限 {int(m['subtitle_hard_max_chars'])} 字）",
                "suggestion": " / ".join(split_subtitle(text, int(m["subtitle_max_chars"]))),
            })
        elif n > m["subtitle_max_chars"]:  # 超软上限：给拆块建议（警告）
            violations.append({
                "severity": "warning", "code": "subtitle_over_limit", "index": i,
                "detail": f"第 {i + 1} 块 {n} 字（上限 {int(m['subtitle_max_chars'])} 字）",
                "suggestion": " / ".join(split_subtitle(text, int(m["subtitle_max_chars"]))),
            })
    avg = round(sum(dwells) / len(dwells), 3) if dwells else 0.0  # 平均停留
    if dwells and avg < m["min_avg_dwell_sec"]:  # 平均停留太短，读不完
        violations.append({
            "severity": "warning", "code": "subtitle_avg_dwell_short",
            "detail": f"平均停留 {avg}s（下限 {m['min_avg_dwell_sec']}s）",
            "suggestion": "合并过短字幕或放慢语速，不要用缩小字号硬塞",
        })
    # 复用 qc 的时间轴指标，把过短/闪断/末镜停留纳入同一份报告
    if ordered:  # 有时间轴才做 qc 时间轴检查
        qc_res = check_caption_timeline(
            ordered, min_dwell_sec=m["min_tail_hold_sec"])
        for v in qc_res.get("violations", []):  # 逐条映射为统一错误
            code = v["code"] if v["code"].startswith("subtitle_") else "subtitle_" + v["code"]
            violations.append({
                "severity": "error", "code": code,
                "index": v.get("index"),
                "detail": f"{v['code']} 实测 {v.get('dwell', v.get('gap'))}s / "
                          f"阈值 {v.get('threshold')}s",
            })
    result = {
        "checked": len(ordered), "avg_dwell_sec": avg,
        "violations": violations,
        "ok": not any(v["severity"] == "error" for v in violations),
    }
    log.info("字幕块质检：%d 块，平均停留 %.2fs，违规 %d",
             len(ordered), avg, len(violations))
    return result


def check_dual_track(blocks=None, metrics: dict = None) -> dict:
    """屏幕词 / 发音词双轨质检（text vs tts）：查数字英文读法与长度漂移。

    :param blocks: [{"text": "屏幕词", "tts": "发音词"}, ...]；缺 tts 的块跳过不误报
    :param metrics: 指标覆盖字典
    :return: {"checked", "violations", "ok"}
    """
    m = resolve_metrics(metrics)  # 合并并校验指标
    violations = []  # 告警明细（双轨属提示层，不硬阻断）
    checked = 0  # 有 tts 的块数
    for i, item in enumerate(blocks or []):  # 逐块检查
        if not isinstance(item, dict) or not item.get("tts"):  # 未提供发音词则跳过
            continue
        checked += 1  # 纳入统计
        screen = str(item.get("text", ""))  # 屏幕词
        tts = str(item["tts"])  # 发音词
        # 数字/英文串在屏幕出现但发音词里完全没提 → 提示核对读法（如 3D / 2026）
        specials = _SPECIAL_RE.findall(screen)  # 屏幕里的数字与英文串
        missing = [s for s in specials if s not in tts]  # 发音词未显式保留的串
        if missing:  # 有未对齐的专用读法
            violations.append({
                "severity": "warning", "code": "dual_track_pronunciation", "index": i,
                "detail": f"屏幕词含 {', '.join(missing)}，发音词未显式标注读法",
                "suggestion": f"在 tts 字段写清读作什么（如「3D」→「三 D」）",
            })
        n_s, n_t = screen_chars(screen), screen_chars(tts)  # 两侧有效字数
        if n_s > 0 and (n_t > n_s * m["dual_track_ratio"]
                        or n_s > n_t * m["dual_track_ratio"]):
            violations.append({
                "severity": "warning", "code": "dual_track_length_mismatch", "index": i,
                "detail": f"屏幕 {n_s} 字 / 发音 {n_t} 字，差异超 {m['dual_track_ratio']} 倍",
                "suggestion": "核对是否漏字或把口播补充说明误写进屏幕字幕",
            })
    # 双轨属提示层：全部违规均为 warning，不把 checks["dual_track"] 打成 FAIL
    result = {"checked": checked, "violations": violations,
              "ok": not any(v["severity"] == "error" for v in violations)}
    log.info("双轨质检：%d 块有发音词，提示 %d", checked, len(violations))
    return result


def run_hook_qc(script=None, timeline=None, sidecar=None, dual_track=None,
                metrics: dict = None, strict: bool = False) -> dict:
    """总开关：汇总首屏钩子、字幕块、双轨三维质检，输出统一报告。

    :param script: 口播文案（str 或 list[str]）
    :param timeline: 字幕/镜头时间轴列表
    :param sidecar: .words.json 字级时间戳（可选）
    :param dual_track: 屏幕词/发音词双轨块列表（可选）
    :param metrics: 指标覆盖字典
    :param strict: 警告也一票否决（硬门槛）
    :return: {"schema", "metrics", "checks", "hook", "subtitle", "dual_track",
              "errors", "warnings", "all_ok"}
    """
    m = resolve_metrics(metrics)  # 统一指标，保证三个子检查同口径
    hook = check_hook(script, timeline, sidecar, m)  # 首屏钩子
    subs = check_subtitle_blocks(timeline, m)  # 字幕块字数与停留
    dual = check_dual_track(dual_track, m)  # 双轨对齐
    errors, warnings = [], []  # 分级问题汇总
    for part in (hook, subs, dual):  # 逐维度收集
        for v in part.get("violations", []):  # 逐条违规
            item = dict(v)  # 拷贝一份，避免改动子报告
            item["severity"] = v.get("severity", "warning")  # 缺省按警告处理
            (errors if item["severity"] == "error" else warnings).append(item)
    checks = {"hook": hook["ok"], "subtitle": subs["ok"], "dual_track": dual["ok"]}
    all_ok = not errors and (not warnings if strict else True)  # 总开关
    report = {
        "schema": HOOK_SCHEMA, "metrics": m, "checks": checks,
        "hook": hook, "subtitle": subs, "dual_track": dual,
        "errors": errors, "warnings": warnings, "all_ok": all_ok,
    }
    log.info("首屏/字幕质检完成：错误 %d 警告 %d strict=%s → %s",
             len(errors), len(warnings), strict, "PASS" if all_ok else "FAIL")
    return report


def format_report(report: dict) -> str:
    """把质检报告渲染成人类可读纯文本（CLI 打印 / --report 落盘）。"""
    lines = ["viralpipe 首屏钩子与字幕块质检报告",
             f"schema: {report.get('schema', HOOK_SCHEMA)}"]
    for name, ok in report.get("checks", {}).items():  # 各维度开关
        lines.append(f"  {name}: {'OK' if ok else 'FAIL'}")
    hook = report.get("hook", {})  # 首屏摘要
    lines.append(f"首屏: 首句 {hook.get('first_sentence_sec', 0)}s"
                 f"（{'实测' if hook.get('measured') else '估算'}/"
                 f"{hook.get('source', '-')}）"
                 f" 首画面 {hook.get('first_frame_sec', 0)}s"
                 f" 最长静止 {hook.get('max_static_sec', 0)}s")
    if hook.get("first_sentence"):  # 首句原文，便于人工核对
        lines.append(f"  首句原文: {hook['first_sentence']}")
    subs = report.get("subtitle", {})  # 字幕摘要
    lines.append(f"字幕: {subs.get('checked', 0)} 块，"
                 f"平均停留 {subs.get('avg_dwell_sec', 0)}s")
    dual = report.get("dual_track", {})  # 双轨摘要
    lines.append(f"双轨: {dual.get('checked', 0)} 块有发音词")
    lines.append(f"错误: {len(report.get('errors', []))}  "
                 f"警告: {len(report.get('warnings', []))}")
    for item in report.get("errors", []) + report.get("warnings", []):  # 逐条问题
        sug = item.get("suggestion")
        extra = f" → 建议: {sug}" if sug else ""
        idx = f"#{item['index'] + 1}" if isinstance(item.get("index"), int) else ""
        lines.append(f"  [{item['severity'].upper()}] {item['code']} {idx}: "
                     f"{item['detail']}{extra}")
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
