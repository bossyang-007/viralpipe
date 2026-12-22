# -*- coding: utf-8 -*-
"""可证伪质量指标集 + 渲染前/后自动质检模块（阶段 12，backlog 合并落地）。

借鉴竞品共识，把「感觉不对」翻译成脚本能拦的指标：
- article2media（v1.6/v2.4）：版面查溢出/截断/元素重叠/单字成行；审片报告量化
  旁白语速（宜 ≤ 5.2 字/秒）、字幕停留过短（<0.55s）、字幕闪断（<0.6s 空档）、
  每镜末元素至少留 1.1 秒；「模型做判断，脚本做测量」。
- svg-guard：三阶段检测（text→rect 溢出 / rect→viewBox 越界 / content_misfit），
  CI 非零退出码 + JSON/HTML 报告，且强调 CJK 字宽必须用真实字体测量而非字数估算。
- diagram-kit / svg-check：--strict 硬门槛、--report 报告、2px 容差、退出码契约。
- 本项目「视频号发布包」既有规则：封面关键文字保持中央 60% 安全区内。

本模块完全本地、零浏览器零显卡，直接复用 draw 的字体测量函数（_wrap/_trunc/
load_fonts/_resolve_size）做真实像素级测量，输出结构化报告：
    {"checks": {...}, "errors": [...], "warnings": [...], "metrics": {...}, "all_ok": bool}

设计约束：全标准库 + Pillow（已是核心依赖），禁用 os 库（文件操作一律 pathlib），
不碰任何密钥；逐行注释 + 多日志输出，便于无人值守流水线排查。
"""
import json  # 报告序列化：ensure_ascii=False 保留中文可读
import logging  # 多日志输出，便于按时间戳排查
from pathlib import Path  # 全部文件操作走 pathlib，禁用 os 库

# 统一日志格式：与各模块保持一致
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("viralpipe.qc")

# 可证伪指标集：全部可配置、可测量、可复现（数值来源见模块 docstring）
METRICS = {
    "max_chars_per_sec": 5.2,      # 旁白语速上限（字/秒，article2media 实测宜 ≤5.2）
    "min_subtitle_dwell": 0.55,    # 字幕最短停留（秒），低于此值视作一闪而过
    "max_subtitle_gap": 0.6,       # 相邻字幕最大空档（秒），超过视作闪断
    "min_dwell_sec": 1.1,          # 每镜最后一个元素出现后最短停留（秒）
    "safe_zone_ratio": 0.6,        # 分享卡片关键文字中央安全区占比（视频号规则）
    "edge_tolerance": 2.0,         # 像素级边界容差（借鉴 svg-check 的 2px 容差）
    "max_truncated": 0,            # 图内文字允许被截断的最多处数（0 = 零容忍）
}

# 报告结构版本：字段语义变化时递增，便于下游按版本解析
QC_SCHEMA = "viralpipe.qc/1.0"


def _eff_chars(text: str) -> int:
    """统计有效朗读字数：剔除空白与常见标点（语速口径与「字/秒」一致）。"""
    punct = "，。！？、；：（）()[]【】\"'“”‘’—-…,.!?;: \t\r\n/|~"
    return sum(1 for ch in str(text) if ch not in punct)  # 逐字过滤标点与空白


def _add_issue(bucket: list, severity: str, code: str, image: str,
               field: str, detail: str) -> None:
    """统一登记一条质检问题，并打对应级别日志（错误 ERROR / 警告 WARNING）。"""
    item = {"severity": severity, "code": code, "image": image,
            "field": field, "detail": detail}
    bucket.append(item)  # 追加到 errors 或 warnings
    if severity == "error":
        log.error("QC FAIL [%s] %s/%s: %s", code, image, field, detail)
    else:
        log.warning("QC WARN [%s] %s/%s: %s", code, image, field, detail)


def _check_single_char_lines(lines: list[str], image: str, field: str,
                             warnings: list) -> None:
    """检查单字成行（article2media 版面验收项）：原串多字却折出 1 字行。"""
    # 只有总字数 > 1 且出现恰好 1 个字的行才算「单字成行」缺陷
    if sum(len(x) for x in lines) > 1 and any(len(x) == 1 for x in lines):
        _add_issue(warnings, "warning", "single_char_line", image, field,
                   f"折行出现单字行：{lines!r}")


def _safe_zone_check(bbox: tuple, w: int, image: str, field: str,
                     warnings: list) -> None:
    """检查关键文字是否落在中央 safe_zone_ratio 宽度内（视频号分享卡片裁切规则）。"""
    ratio = METRICS["safe_zone_ratio"]  # 中央安全区比例
    left, right = w * (1 - ratio) / 2, w * (1 + ratio) / 2  # 安全区左右边界
    tol = METRICS["edge_tolerance"]  # 容差避免浮点误报
    if bbox[0] < left - tol or bbox[1] > right + tol:
        _add_issue(warnings, "warning", "safe_zone_violation", image, field,
                   f"文字横向超出中央 {int(ratio * 100)}% 安全区："
                   f"bbox={tuple(round(v, 1) for v in bbox)}，允许=[{left:.1f},{right:.1f}]")


def _cover_checks(spec: dict, size: str, errors: list, warnings: list,
                  stats: dict) -> None:
    """复刻 draw.draw_cover 的真实排版测量，抓截断/溢出/丢步骤/单字成行/安全区。

    排版公式与 draw.py 保持同步（横版 16:9 与竖版 9:16 / 3:4 两套分支）。
    用真实字体 getlength / _wrap 测量，不用字数估算（CJK 字宽随字体变化）。
    """
    from viralpipe.draw import _resolve_size, _trunc, _wrap, load_fonts

    w, h = _resolve_size(size)  # 统一解析预设/自定义元组
    image = f"cover_{size.replace(':', 'x')}"  # 报告里的图名标签
    title = spec["cover_title"]  # 主标题
    subtitle = spec["cover_subtitle"]  # 副标题
    steps = spec["cover_steps"]  # 步骤短语列表
    stats["cover_checked"] = stats.get("cover_checked", 0) + 1

    if w >= h:
        # ===== 横版：沿用 16:9 经典布局 =====
        scale, yk = w / 1200, h / 675  # 与 draw_cover 一致的比例系数
        f_title = load_fonts(int(72 * scale), bold=True)  # 主标题字体
        f_sub = load_fonts(int(40 * scale))  # 副标题字体
        t = _trunc(title, f_title, w - 120)  # 主标题单行截断
        if t != title:
            _add_issue(errors, "error", "cover_title_truncated", image, "cover_title",
                       f"主标题被截断：{title!r} → {t!r}")
        s = _trunc(subtitle, f_sub, w - 160)  # 副标题单行截断
        if s != subtitle:
            _add_issue(errors, "error", "cover_subtitle_truncated", image, "cover_subtitle",
                       f"副标题被截断：{subtitle!r} → {s!r}")
        # 标题右边界检查（居中绘制，理论不会越界，防自定义异常尺寸）
        for name, txt, font in (("cover_title", t, f_title), ("cover_subtitle", s, f_sub)):
            bbox = (w / 2 - font.getlength(txt) / 2, w / 2 + font.getlength(txt) / 2)
            if bbox[0] < -METRICS["edge_tolerance"] or bbox[1] > w + METRICS["edge_tolerance"]:
                _add_issue(errors, "error", "text_out_of_canvas", image, name,
                           f"文字越出画布：bbox={bbox}, w={w}")
        # 步骤横条：最多 6 条，每条短语最多 3 行
        if len(steps) > 6:
            _add_issue(errors, "error", "cover_step_dropped", image, "cover_steps",
                       f"横版封面最多容纳 6 条步骤，当前 {len(steps)} 条，将丢弃 {len(steps) - 6} 条")
        n = min(len(steps), 6)
        if n:
            gap, pad = 20, 24  # 与 draw_cover 一致
            box_w = (w - 80 - gap * (n - 1)) / n  # 单卡宽度
            f_txt = load_fonts(26)  # 步骤短语字号
            for i in range(n):
                lines = _wrap(steps[i], f_txt, box_w - pad * 2)  # 真实折行
                if len(lines) > 3 or "".join(lines) != steps[i]:
                    _add_issue(errors, "error", "cover_step_overflow", image,
                               f"cover_steps[{i}]",
                               f"步骤短语超过 3 行/被截断：{steps[i]!r} → {lines[:3]!r}")
                _check_single_char_lines(lines[:3], image, f"cover_steps[{i}]", warnings)
                # 文本右缘检查（卡片左缘 x + pad + 文本宽 ≤ 卡片右缘 - pad）
                for ln in lines[:3]:
                    if f_txt.getlength(ln) > box_w - pad * 2 + METRICS["edge_tolerance"]:
                        _add_issue(errors, "error", "text_out_of_card", image,
                                   f"cover_steps[{i}]", f"单行文字溢出卡片：{ln!r}")
    else:
        # ===== 竖版：标题折行居中 + 步骤纵向卡片列表 =====
        big = w >= 900  # 字号档位与 draw_cover 一致
        f_title = load_fonts(56 if big else 46, bold=True)
        f_sub = load_fonts(32 if big else 26)
        lines = _wrap(title, f_title, w - 100)  # 主标题最多 3 行
        if len(lines) > 3:
            _add_issue(errors, "error", "cover_title_overflow", image, "cover_title",
                       f"竖版封面主标题超过 3 行（实得 {len(lines)} 行），将被截断")
        for idx, ln in enumerate(lines[:3]):
            bbox = (w / 2 - f_title.getlength(ln) / 2,
                    w / 2 + f_title.getlength(ln) / 2)
            _safe_zone_check(bbox, w, image, f"cover_title[{idx}]", warnings)
        _check_single_char_lines(lines[:3], image, "cover_title", warnings)
        s = _trunc(subtitle, f_sub, w - 120)  # 副标题单行截断
        if s != subtitle:
            _add_issue(errors, "error", "cover_subtitle_truncated", image, "cover_subtitle",
                       f"副标题被截断：{subtitle!r} → {s!r}")
        _safe_zone_check((w / 2 - f_sub.getlength(s) / 2,
                          w / 2 + f_sub.getlength(s) / 2), w, image,
                         "cover_subtitle", warnings)
        # 卡片容量复算：与 draw_cover 的压缩/截断公式一致
        n = len(steps)
        if n:
            card_h = 110 if big else 96  # 标准卡片高
            card_gap = 16
            top_min = int(h * 0.10) + (72 if big else 58) * min(len(lines), 3) + 70
            avail = h - top_min - 60  # 与 draw_cover 的 top_min/avail 公式逐字一致
            need = n * card_h + (n - 1) * card_gap
            if need > avail:
                card_h = max(72, int((avail - (n - 1) * card_gap) / n))
                fit = int((avail + card_gap) // (card_h + card_gap))
                if fit < n:
                    _add_issue(errors, "error", "cover_step_dropped", image, "cover_steps",
                               f"竖版封面空间不足：{n} 条步骤只能画下 {fit} 条")
                    n = fit
            # 每条短语在卡片内最多 2 行（与 draw_cover 一致）
            pad, dia = 20, (52 if big else 46)
            f_txt = load_fonts(26 if big else 22)
            tw_x = 40 + pad + dia + 16
            card_w = w - 80
            for i in range(n):
                slines = _wrap(steps[i], f_txt, 40 + card_w - pad - tw_x)
                if len(slines) > 2 or "".join(slines) != steps[i]:
                    _add_issue(errors, "error", "cover_step_overflow", image,
                               f"cover_steps[{i}]",
                               f"竖版步骤短语超过 2 行/被截断：{steps[i]!r} → {slines[:2]!r}")
                _check_single_char_lines(slines[:2], image, f"cover_steps[{i}]", warnings)


def _steps_checks(spec: dict, size: str, errors: list, warnings: list,
                  stats: dict) -> None:
    """复刻 draw.draw_steps 的测量：步骤标题单行、说明横版 1 行/竖版 2 行。"""
    from viralpipe.draw import _resolve_size, _trunc, _wrap, load_fonts

    w, h = _resolve_size(size)
    image = f"steps_{size.replace(':', 'x')}"
    big = w >= 900
    f_t = load_fonts(36 if big else 30, bold=True)
    f_d = load_fonts(28 if big else 24)
    txt_x = 160 if big else 110
    max_txt_w = w - txt_x - 60
    stats["steps_checked"] = stats.get("steps_checked", 0) + 1
    if not spec["steps"]:
        _add_issue(errors, "error", "empty_steps", image, "steps", "步骤列表为空")
        return
    for i, (t, desc) in enumerate(spec["steps"]):
        title_line = _trunc(t, f_t, max_txt_w)
        if title_line != t:
            _add_issue(errors, "error", "step_title_truncated", image, f"steps[{i}][0]",
                       f"步骤标题被截断：{t!r} → {title_line!r}")
        if w >= h:
            dlines = [_trunc(desc, f_d, max_txt_w)]
            if dlines[0] != desc:
                _add_issue(errors, "error", "step_desc_overflow", image, f"steps[{i}][1]",
                           f"横版说明超过 1 行被截断：{desc!r} → {dlines[0]!r}")
        else:
            dlines = _wrap(desc, f_d, max_txt_w)
            if len(dlines) > 2 or "".join(dlines) != desc:
                _add_issue(errors, "error", "step_desc_overflow", image, f"steps[{i}][1]",
                           f"竖版说明超过 2 行被截断：{desc!r} → {dlines[:2]!r}")
            _check_single_char_lines(dlines[:2], image, f"steps[{i}][1]", warnings)
        for ln in ([title_line] + dlines[:2]):
            if f_t.getlength(ln) > max_txt_w + METRICS["edge_tolerance"]:
                _add_issue(errors, "error", "text_out_of_canvas", image, f"steps[{i}]",
                           f"文字右缘越界：{ln!r}（可用宽 {max_txt_w}px）")


def _pitfalls_checks(spec: dict, size: str, errors: list, warnings: list,
                     stats: dict) -> None:
    """复刻 draw.draw_pitfalls 的测量：横版每卡 2 行，竖版 3 行。"""
    from viralpipe.draw import _resolve_size, _wrap, load_fonts

    w, h = _resolve_size(size)
    image = f"pitfalls_{size.replace(':', 'x')}"
    big = w >= 900
    f_b = load_fonts(30 if big else 24)
    txt_w = w - (300 if big else 220)
    max_lines = 2 if w >= h else 3
    stats["pitfalls_checked"] = stats.get("pitfalls_checked", 0) + 1
    for i, txt in enumerate(spec["pitfalls"]):
        lines = _wrap(txt, f_b, txt_w)
        if len(lines) > max_lines or "".join(lines) != txt:
            _add_issue(errors, "error", "pitfall_overflow", image, f"pitfalls[{i}]",
                       f"避坑提示超过 {max_lines} 行被截断：{txt!r} → {lines[:max_lines]!r}")
        _check_single_char_lines(lines[:max_lines], image, f"pitfalls[{i}]", warnings)
        for ln in lines[:max_lines]:
            if f_b.getlength(ln) > txt_w + METRICS["edge_tolerance"]:
                _add_issue(errors, "error", "text_out_of_canvas", image, f"pitfalls[{i}]",
                           f"文字右缘越界：{ln!r}（可用宽 {txt_w}px）")


def check_layout(spec: dict, sizes=None) -> dict:
    """渲染前版面质检（不落盘、不耗资产）：按真实字体测量所有文本是否溢出/截断。

    :param spec: manifest.normalize_spec 产出的规范化 dict
    :param sizes: 要检查的尺寸预设列表；None 取 spec["sizes"]
    :return: {"errors": [...], "warnings": [...], "stats": {...}}
    """
    from viralpipe.draw import _resolve_size  # 延迟导入，校验 size 合法性

    sizes = spec.get("sizes", ("16:9",)) if sizes is None else sizes  # 缺省沿用 spec
    errors, warnings, stats = [], [], {}  # 分级问题 + 统计
    for size in sizes:
        _resolve_size(size)  # 非法尺寸直接抛 ValueError（与 draw 一致）
        _cover_checks(spec, size, errors, warnings, stats)
        _steps_checks(spec, size, errors, warnings, stats)
        _pitfalls_checks(spec, size, errors, warnings, stats)
    log.info("版面质检完成：尺寸=%d 错误=%d 警告=%d", len(sizes), len(errors), len(warnings))
    return {"errors": errors, "warnings": warnings, "stats": stats}


def check_pace(narration: str | list[str], duration: float | list[float]) -> dict:
    """旁白语速检查：有效字数 / 秒数 ≤ max_chars_per_sec（借鉴 article2media 审片报告）。

    :param narration: 单段旁白文本，或逐段文本列表
    :param duration: 单段时长（秒），或逐段时长列表（与 narration 等长）
    :return: {"chars", "seconds", "chars_per_sec", "threshold", "ok", "violations"}
    """
    max_cps = METRICS["max_chars_per_sec"]  # 语速阈值
    # 统一成逐段列表，便于同时支持单段与多段调用
    texts = [narration] if isinstance(narration, str) else list(narration)
    secs = [duration] if isinstance(duration, (int, float)) else list(duration)
    if len(texts) != len(secs):
        raise ValueError(f"旁白段数与时长段数不一致：{len(texts)} vs {len(secs)}")
    violations = []  # 超标段列表
    for i, (txt, sec) in enumerate(zip(texts, secs)):
        if sec <= 0:
            raise ValueError(f"第 {i + 1} 段时长必须 > 0，实得 {sec}")
        chars = _eff_chars(txt)
        cps = chars / float(sec)
        if cps > max_cps:
            violations.append({"segment": i + 1, "chars": chars, "seconds": float(sec),
                               "chars_per_sec": round(cps, 2), "threshold": max_cps})
            log.error("语速超标：第 %d 段 %.2f 字/秒 > %.2f", i + 1, cps, max_cps)
    total_chars = sum(_eff_chars(t) for t in texts)  # 总有效字数
    total_sec = sum(float(s) for s in secs)  # 总时长
    overall = total_chars / total_sec if total_sec else 0.0  # 整体语速
    log.info("语速质检：%d 字 / %.2f 秒 = %.2f 字/秒（上限 %.2f，超标 %d 段）",
             total_chars, total_sec, overall, max_cps, len(violations))
    return {"chars": total_chars, "seconds": round(total_sec, 3),
            "chars_per_sec": round(overall, 2), "threshold": max_cps,
            "ok": not violations, "violations": violations}


def check_timeline(captions: list[dict], min_dwell_sec=None) -> dict:
    """字幕/镜头时间轴质检：字幕过短、闪断空档、末镜停留（article2media 审片指标）。

    :param captions: [{"text": "...", "start": 0.0, "end": 1.5}, ...]（按 start 升序）
    :param min_dwell_sec: 末元素最短停留秒数，缺省取 METRICS["min_dwell_sec"]
    :return: {"short_dwell_count", "flash_gap_count", "last_dwell", "ok", "violations"}
    """
    min_dwell = METRICS["min_dwell_sec"] if min_dwell_sec is None else min_dwell_sec
    min_sub = METRICS["min_subtitle_dwell"]  # 单条字幕最短停留
    max_gap = METRICS["max_subtitle_gap"]  # 相邻字幕最大空档
    violations = []  # 逐项违规明细
    short_dwell, flash_gap = 0, 0
    ordered = sorted(captions, key=lambda c: float(c["start"]))  # 按开始时间排序容错
    for i, cap in enumerate(ordered):
        start, end = float(cap["start"]), float(cap["end"])  # 起止秒
        dwell = end - start  # 单条停留时长
        if dwell < min_sub:
            short_dwell += 1
            violations.append({"code": "subtitle_too_short", "index": i,
                               "dwell": round(dwell, 3), "threshold": min_sub})
        if i + 1 < len(ordered):
            gap = float(ordered[i + 1]["start"]) - end  # 到下一条的空档
            if gap > max_gap:
                flash_gap += 1
                violations.append({"code": "subtitle_flash_gap", "index": i,
                                   "gap": round(gap, 3), "threshold": max_gap})
    # 末元素停留：最后一条字幕结束到视频总时长（若有 total 字段）或末条自身停留
    last = ordered[-1] if ordered else None  # 可能为空时间轴
    last_dwell = 0.0
    if last:
        total = last.get("total")  # 调用方可传视频总时长做精确判定
        last_dwell = float(total) - float(last["end"]) if total is not None \
            else float(last["end"]) - float(last["start"])
        if last_dwell < min_dwell:
            violations.append({"code": "min_dwell_short", "index": len(ordered) - 1,
                               "dwell": round(last_dwell, 3), "threshold": min_dwell})
    result = {"short_dwell_count": short_dwell, "flash_gap_count": flash_gap,
              "last_dwell": round(last_dwell, 3), "ok": not violations,
              "violations": violations}
    log.info("时间轴质检：过短=%d 闪断=%d 末停留=%.2fs（最低 %.2fs）",
             short_dwell, flash_gap, last_dwell, min_dwell)
    return result


def check_images(files: list) -> dict:
    """出图后文件级质检：可读 / 尺寸达标 / 非空白（借鉴 visual_qa 栅格化自检）。

    :param files: PNG 路径列表（Path 或 str）
    :return: {"errors": [...], "warnings": [...], "checked": int, "records": [...]}
    """
    from PIL import Image  # 延迟导入，仅读图像头与缩略采样

    errors, warnings, records = [], [], []  # 分级问题 + 逐图记录
    for raw in files:
        p = Path(raw)  # 统一 Path
        label = p.name  # 报告里的图名
        if not p.exists():
            _add_issue(errors, "error", "image_missing", label, "file", "文件不存在")
            continue
        try:
            with Image.open(p) as im:
                im.load()  # 真正解码，捕获截断损坏的 PNG
                w, h = im.size  # 像素尺寸
                # 缩略到 64×64 统计颜色数（既能判空白又不会拖慢大批量质检）
                colors = len(im.convert("RGB").resize((64, 64)).getcolors(64 * 64) or [])
        except Exception as e:  # 损坏图片统一记错误，不中断整批质检
            _add_issue(errors, "error", "image_unreadable", label, "file", f"无法解码：{e}")
            continue
        if w < 320 or h < 100:
            _add_issue(errors, "error", "image_too_small", label, "size",
                       f"尺寸过小：{w}x{h}（最小 320x100）")
        if colors < 2:
            _add_issue(errors, "error", "image_blank", label, "pixels",
                       f"纯色空白图（采样颜色数={colors}）")
        records.append({"path": label, "size": [w, h], "colors": colors,
                        "bytes": p.stat().st_size})
    log.info("图片质检完成：检查 %d 张，错误 %d，警告 %d",
             len(records), len(errors), len(warnings))
    return {"errors": errors, "warnings": warnings,
            "checked": len(records), "records": records}


def run_qc(spec: dict = None, files: list = None, narration=None, duration=None,
           captions: list[dict] = None, sizes=None, strict: bool = False) -> dict:
    """总质检入口：汇总版面、产物、语速、时间轴四类指标，给出可证伪总开关。

    :param spec: normalize_spec 产出的规范化 spec（提供则跑渲染前版面质检）
    :param files: 已渲染 PNG 路径列表（提供则跑出图后文件质检）
    :param narration/duration: 旁白文本与时长（同时提供才跑语速质检）
    :param captions: 字幕时间轴列表（提供则跑时间轴质检）
    :param sizes: 覆盖 spec 里的尺寸列表
    :param strict: True 时警告也算失败（对应 CLI --strict 硬门槛）
    :return: 结构化报告 dict，含 checks / errors / warnings / metrics / all_ok
    """
    errors, warnings = [], []  # 分级问题汇总
    checks = {}  # 各维度布尔开关
    metrics = dict(METRICS)  # 本次使用的阈值集（便于报告留痕）

    if spec is not None:
        layout = check_layout(spec, sizes=sizes)  # 渲染前真实字体测量
        errors.extend(layout["errors"])
        warnings.extend(layout["warnings"])
        checks["layout_ok"] = not layout["errors"]
        metrics["layout"] = layout["stats"]
    if files is not None:
        imgs = check_images(files)  # 出图后文件级质检
        errors.extend(imgs["errors"])
        warnings.extend(imgs["warnings"])
        checks["images_ok"] = not imgs["errors"]
        metrics["images"] = imgs["records"]
    if narration is not None and duration is not None:
        pace = check_pace(narration, duration)  # 旁白语速
        checks["pace_ok"] = pace["ok"]
        metrics["pace"] = {k: v for k, v in pace.items() if k != "violations"}
        for v in pace["violations"]:
            _add_issue(errors, "error", "pace_too_fast", f"segment_{v['segment']}",
                       "narration", f"{v['chars_per_sec']} 字/秒 > {v['threshold']}")
    if captions is not None:
        tl = check_timeline(captions)  # 字幕时间轴
        checks["timeline_ok"] = tl["ok"]
        metrics["timeline"] = {k: v for k, v in tl.items() if k != "violations"}
        for v in tl["violations"]:
            _add_issue(errors, "error", v["code"], f"caption_{v['index']}",
                       "timeline", f"实得 {v.get('dwell', v.get('gap'))} < {v['threshold']}")

    # 总开关：默认只卡 errors；strict=True 时 warnings 也一票否决
    blocking = errors + (warnings if strict else [])
    checks["all_ok"] = not blocking
    report = {"schema": QC_SCHEMA, "checks": checks, "errors": errors,
              "warnings": warnings, "metrics": metrics, "strict": bool(strict),
              "all_ok": checks["all_ok"]}
    log.info("QC 汇总：errors=%d warnings=%d strict=%s all_ok=%s",
             len(errors), len(warnings), strict, report["all_ok"])
    return report


def format_report(report: dict) -> str:
    """把结构化 QC 报告渲染成人类可读文本（CLI 打印 / --report 落盘）。"""
    lines = ["viralpipe 质检报告", f"schema: {report.get('schema', QC_SCHEMA)}"]
    for name, ok in report.get("checks", {}).items():
        lines.append(f"  {name}: {'OK' if ok else 'FAIL'}")
    lines.append(f"错误: {len(report.get('errors', []))}  警告: {len(report.get('warnings', []))}")
    for item in report.get("errors", []) + report.get("warnings", []):
        lines.append(f"  [{item['severity'].upper()}] {item['code']} "
                     f"{item['image']}/{item['field']}: {item['detail']}")
    lines.append(f"结论: {'PASS' if report.get('all_ok') else 'FAIL'}")
    return "\n".join(lines)  # 纯文本，无 markdown 符号，便于贴日志
