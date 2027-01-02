# -*- coding: utf-8 -*-
"""viralpipe 命令行入口：pyproject.toml [project.scripts] 声明的 main 所在。

缺陷回流（2026-12-20）：骨架阶段 pyproject 声明了 viralpipe = "viralpipe.cli:main"，
但 cli.py 未随骨架落盘，导致 pip install -e . 后 viralpipe 命令直接报错。本轮补齐。

设计取向（对齐路线图定位）：只暴露三个高频子命令，保持「确定性流水线」的薄入口，
不做子命令全家桶——复杂编排交给调用方脚本与后续 WorkBuddy 技能包。
"""
import argparse
import json  # write 子命令把结构化稿件序列化为 JSON 文件
import logging
import sys
from pathlib import Path

# 统一日志格式：与各模块一致，便于无人值守时按时间戳排查
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("viralpipe.cli")


def _cmd_draw(args: argparse.Namespace) -> int:
    """draw 子命令：用步骤列表出一张步骤分解图（最小可用冒烟入口）。

    :param args: 解析后的命令行参数（steps 以 | 分隔的 标题::说明 对）
    :return: 进程退出码，0=成功
    """
    # 延迟导入：只有真正用到 draw 时才加载 PIL，加快 --help 响应
    from viralpipe.draw import draw_steps

    # 解析 "标题::说明" 对；格式错误的项直接报错，避免静默出废图
    steps = []
    for item in (args.steps or "").split("|"):
        if not item.strip():
            continue  # 跳过空段（容忍首尾多余分隔符）
        if "::" not in item:
            log.error("步骤格式错误（应为 标题::说明）: %s", item)
            return 2
        t, d = item.split("::", 1)  # 说明里允许再出现 ::，只按第一个切
        steps.append((t.strip(), d.strip()))
    if not steps:
        log.error("未提供任何步骤")
        return 2
    # 尺寸参数：预设名直接透传；"宽x高" 形式转成元组交给 _resolve_size 校验
    size_arg = args.size
    if ":" not in size_arg and "x" in size_arg.lower():
        try:
            pw, ph = size_arg.lower().split("x", 1)
            size_arg = (int(pw), int(ph))  # 如 720x1280 → (720, 1280)
        except ValueError:
            log.error("尺寸格式错误（应为 16:9/9:16/3:4 或 宽x高）: %s", args.size)
            return 2
    # 尺寸/主题非法都归 ValueError，统一转退出码 2，避免栈回溯吓到命令行用户
    boxes = [] if getattr(args, "boxes_out", None) else None  # 受控绘制 API 文字框收集器
    try:
        out = draw_steps(steps, args.out, size=size_arg, theme=args.theme, boxes=boxes)
    except ValueError as e:
        log.error("出图参数错误: %s", e)
        return 2
    if getattr(args, "boxes_out", None):
        bp = Path(args.boxes_out)
        bp.parent.mkdir(parents=True, exist_ok=True)
        bp.write_text(json.dumps(boxes, ensure_ascii=False, indent=2), encoding="utf-8")
        log.info("文字框已落盘：%s（%d 个）", bp, len(boxes))
    log.info("OK %s", out)
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    """verify 子命令：对成稿 HTML 跑八项结构校验，任一 FAIL 则退出码 1。"""
    from viralpipe.article import verify_html

    checks = verify_html(args.html)
    # 全部通过才返回 0，供流水线上游判断是否可交付
    return 0 if all(checks.values()) else 1


def _cmd_plain(args: argparse.Namespace) -> int:
    """plain 子命令：从成稿 HTML 提取纯文本版写到指定文件（缺省 .txt 后缀）。"""
    from viralpipe.article import extract_plain_text

    text = extract_plain_text(args.html)
    # 输出路径缺省时与源 HTML 同目录同名换 .txt
    out = Path(args.out) if args.out else Path(args.html).with_suffix(".txt")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    log.info("OK %s（%d 字）", out, len(text))
    return 0


def _cmd_write(args: argparse.Namespace) -> int:
    """write 子命令：调 LLM 写稿，把结构化 JSON 写到指定文件（供下游模块消费）。

    :param args: 解析后的命令行参数
    :return: 进程退出码，0=成功
    """
    from viralpipe.writer import write  # 延迟导入，只有真正写稿时才加载

    try:
        data = write(args.topic, audience=args.audience, extra=args.extra)
    except RuntimeError as e:
        # 配置缺失/网络失败/结构不合格都归到 WriterError(RuntimeError)，统一日志不裸抛
        log.error("写稿失败: %s", e)
        return 1
    # 输出路径缺省时按「标题-时间」规则命名（产物命名规范）
    out = args.out
    if not out:
        from viralpipe.article import gen_filename  # 延迟导入命名工具
        out = gen_filename(data["title_candidates"][0]) + ".json"
    p = Path(out)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    log.info("OK %s（标题 %d 条 / 段落 %d 节）", p,
             len(data["title_candidates"]), len(data["sections"]))
    return 0


def _cmd_voice_clone(args: argparse.Namespace) -> int:
    """voice-clone 子命令：老杨音色自检 / 单段合成 / 批量合成。

    :param args: 解析后的命令行参数
    :return: 进程退出码，0=成功
    """
    # 延迟导入：只有真正用老杨音色时才加载 onnxruntime 等重依赖
    from viralpipe.voice_clone import check_env, synth, synth_batch

    # check：环境自检，打印五项体检表
    if args.action == "check":
        result = check_env()
        # 逐项打印，便于用户定位缺哪项
        for name, ok in result.items():
            log.info("%s: %s", name, "OK" if ok else "FAIL")
        # 未就绪时给出关键提示
        if not result["ready"]:
            log.error("老杨音色未就绪：模型/参考音频走环境变量 VP_LAOYANG_MODEL_DIR / "
                      "VP_LAOYANG_PROMPT；缺 VC++ DLL 见文档")
        return 0 if result["ready"] else 1
    # synth：单段合成（文本直接传或读文件）
    if args.action == "synth":
        text = args.text
        if args.text_file:
            text = Path(args.text_file).read_text(encoding="utf-8")
        if not text:
            log.error("未提供文本（--text 或 --text-file）")
            return 2
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        try:
            synth(text, out, max_frames=args.max_frames)
        except RuntimeError as e:
            log.error("老杨音色合成失败: %s", e)
            return 1
        log.info("OK %s", out)
        return 0
    # batch：批量合成并写回配置
    if args.action == "batch":
        try:
            synth_batch(args.config, prefix=args.prefix)
        except RuntimeError as e:
            log.error("老杨音色批量失败: %s", e)
            return 1
        log.info("OK 配置已更新: %s", args.config)
        return 0
    return 2


def _load_manifest_spec(args: argparse.Namespace) -> dict:
    """manifest-render 用：从 --spec JSON 文件读取并归一化出图 spec。

    spec 文件格式（UTF-8 JSON）：
    {"cover_title":..., "cover_subtitle":..., "cover_steps":[...],
     "steps":[[标题,说明],...], "pitfalls":[...], "themes":[...], "sizes":[...]}
    :return: 归一化后的 spec dict
    """
    from viralpipe.manifest import normalize_spec  # 延迟导入

    p = Path(args.spec)
    # 读文件失败 / 非法 JSON 都归 OSError/ValueError，统一在这里报错不裸抛
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ValueError(f"spec 文件读取/解析失败: {p} ({e})") from e
    # 必填字段缺失直接报错，避免静默出半张图
    for key in ("cover_title", "cover_subtitle", "cover_steps", "steps", "pitfalls"):
        if key not in raw:
            raise ValueError(f"spec 缺必填字段: {key}")
    return normalize_spec(raw["cover_title"], raw["cover_subtitle"], raw["cover_steps"],
                          raw["steps"], raw["pitfalls"],
                          themes=raw.get("themes"), sizes=raw.get("sizes"))


def _cmd_manifest_render(args: argparse.Namespace) -> int:
    """manifest-render：按 spec 出图并落 manifest.json（确定性可证伪 render 侧）。"""
    try:
        spec = _load_manifest_spec(args)  # 读并归一化 spec
    except ValueError as e:
        log.error("出图参数错误: %s", e)
        return 2
    from viralpipe.manifest import render_tracked  # 延迟导入
    # name 缺省按「标题-时间」规则命名（产物命名规范），保证不覆盖历史产物
    name = args.name
    if not name:
        from viralpipe.article import gen_filename
        name = gen_filename(spec["cover_title"])
    try:
        mp = render_tracked(spec, args.out, name, qc_check=args.qc)
    except (ValueError, OSError, RuntimeError) as e:
        log.error("出图失败: %s", e)
        return 1
    log.info("OK manifest=%s（spec 已固化，可用 manifest-verify 校验/重渲）", mp)
    return 0


def _cmd_manifest_verify(args: argparse.Namespace) -> int:
    """manifest-verify：校验产物完好性，--rerender 重渲比对，--qc 跑可证伪质检。"""
    from viralpipe.manifest import verify  # 延迟导入
    checks = verify(args.manifest, rerender=args.rerender, qc_check=args.qc)
    # 逐项打印，跳过附加的 qc 报告字典（只打印布尔/None 检查项）
    for name, ok in checks.items():
        if name == "qc":
            continue
        log.info("  %s: %s", name,
                 "SKIP" if ok is None else ("OK" if ok else "FAIL"))
    if args.qc and isinstance(checks.get("qc"), dict):
        from viralpipe.qc import format_report
        log.info("\n%s", format_report(checks["qc"]))
    # 总开关决定退出码：0=可通过，1=校验失败
    return 0 if checks.get("all_ok") else 1


def _cmd_qc(args: argparse.Namespace) -> int:
    """qc 子命令：可证伪质检（版面溢出/产物非空白/语速/字幕时间轴），退出码 0/1。"""
    from viralpipe.qc import format_report, run_qc  # 延迟导入

    spec = None
    if args.spec:
        try:
            spec = _load_manifest_spec(args)  # 复用 manifest spec 校验与归一化
        except ValueError as e:
            log.error("质检参数错误: %s", e)
            return 2
    # 旁白文本：直接传参或从 UTF-8 文件读取
    narration = args.narration
    if args.narration_file:
        try:
            narration = Path(args.narration_file).read_text(encoding="utf-8")
        except OSError as e:
            log.error("旁白文件读取失败: %s", e)
            return 2
    # 字幕时间轴 JSON（可选）
    captions = None
    if args.timeline:
        try:
            captions = json.loads(Path(args.timeline).read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            log.error("时间轴读取/解析失败: %s", e)
            return 2
    try:
        report = run_qc(spec=spec, files=args.files or None,
                        narration=narration, duration=args.duration,
                        captions=captions, strict=args.strict)
    except (ValueError, OSError, RuntimeError) as e:
        log.error("质检执行失败: %s", e)
        return 2
    # 落盘 JSON 报告（可选，便于 CI / 归档）
    if args.out:
        p = Path(args.out)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        log.info("JSON 质检报告已落盘: %s", p)
    # 落盘可读文本报告（可选）
    text = format_report(report)
    if args.report:
        p = Path(args.report)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        log.info("文本质检报告已落盘: %s", p)
    log.info("\n%s", text)
    return 0 if report["all_ok"] else 1


def _load_config_json(path: str) -> dict:
    """读取视频配置 JSON，解析失败统一归 ValueError 供子命令转退出码 2。"""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ValueError(f"配置读取/解析失败: {path} ({e})") from e
    if not isinstance(data, dict) or not isinstance(data.get("segments"), list):
        raise ValueError(f"配置必须是含 segments 数组的 JSON 对象: {path}")
    return data


def _timeline_overrides(args: argparse.Namespace) -> dict:
    """从命令行参数提取显式时间轴阈值覆盖（未传的键不进 dict，保留配置/缺省值）。"""
    out = {}
    if getattr(args, "min_tail_hold", None) is not None:
        out["min_tail_hold_sec"] = args.min_tail_hold
    if getattr(args, "buffer_sec", None) is not None:
        out["buffer_sec"] = args.buffer_sec
    return out


def _cmd_timeline_plan(args: argparse.Namespace) -> int:
    """timeline-plan：按末元素停留阈值自动补足镜头时长，写出调整后视频配置。"""
    from viralpipe.timeline import format_report, plan_timeline

    try:
        cfg = _load_config_json(args.config)
        new_cfg, report = plan_timeline(
            cfg, metrics=_timeline_overrides(args), allow_shrink=args.allow_shrink,
            attach_sidecars=not args.no_sidecar, mode=args.mode)
    except ValueError as e:
        log.error("时间轴规划失败: %s", e)
        return 2
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(new_cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    log.info("调整后视频配置已落盘: %s", out)
    if args.report:
        rp = Path(args.report)
        rp.parent.mkdir(parents=True, exist_ok=True)
        rp.write_text(format_report(report), encoding="utf-8")
        log.info("时间轴报告已落盘: %s", rp)
    log.info("\n%s", format_report(report))
    return 0 if report["ok"] else 1


def _cmd_timeline_check(args: argparse.Namespace) -> int:
    """timeline-check：只读校验镜头时间轴，不合格退出码 1，参数错退出码 2。"""
    from viralpipe.timeline import check_timeline, format_report

    try:
        cfg = _load_config_json(args.config)
        report = check_timeline(cfg, metrics=_timeline_overrides(args),
                                attach_sidecars=not args.no_sidecar)
    except ValueError as e:
        log.error("时间轴检查失败: %s", e)
        return 2
    log.info("\n%s", format_report(report))
    return 0 if report["ok"] else 1


def _cmd_narration_qc(args: argparse.Namespace) -> int:
    """narration-qc：口播文案节奏 + 配音段成品自检，合格退出码 0，不合格 1，参数错 2。"""
    from viralpipe.narration import dump_report, format_report, run_narration_qc  # 延迟导入

    text = args.text  # 命令行直接传的口播文案
    if args.text_file:  # 文案文件优先（UTF-8），读取失败归参数错误
        try:
            text = Path(args.text_file).read_text(encoding="utf-8")
        except OSError as e:
            log.error("口播文案文件读取失败: %s (%s)", args.text_file, e)
            return 2
    files = args.audio or None  # 未传音频则只查文案
    if text is None and not files:  # 两样都没给，明确报参数错误
        log.error("至少提供 --text / --text-file 或 --audio 之一")
        return 2
    try:
        report = run_narration_qc(text, files, texts=args.audio_texts,
                                  strict=args.strict)
    except (ValueError, OSError) as e:  # 文案为空/段数不齐/路径异常统一归 2
        log.error("口播质检参数错误: %s", e)
        return 2
    dump_report(report, out=args.out, print_report=args.report)  # 可选落盘两类报告
    log.info("\n%s", format_report(report))  # 控制台打印可读报告
    return 0 if report["all_ok"] else 1  # 总开关决定退出码契约


def _cmd_hook_qc(args: argparse.Namespace) -> int:
    """hook-qc：首屏钩子预算 + 字幕块字数双口径 + 双轨对齐质检（阶段 15）。"""
    from viralpipe.subtitle import dump_report, format_report, run_hook_qc  # 延迟导入

    text = args.text  # 命令行直接传的口播文案
    if args.text_file:  # 文案文件优先（UTF-8），读取失败归参数错误
        try:
            text = Path(args.text_file).read_text(encoding="utf-8")
        except OSError as e:
            log.error("口播文案文件读取失败: %s (%s)", args.text_file, e)
            return 2
    timeline, dual_track = None, None  # 时间轴与双轨默认无
    if args.timeline:  # 时间轴 JSON：支持数组或 {"captions":[...]} 等包装
        try:
            timeline = json.loads(Path(args.timeline).read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            log.error("时间轴文件读取/解析失败: %s (%s)", args.timeline, e)
            return 2
    if args.dual_track:  # 屏幕词/发音词双轨 JSON 数组
        try:
            dual_track = json.loads(Path(args.dual_track).read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            log.error("双轨文件读取/解析失败: %s (%s)", args.dual_track, e)
            return 2
    if text is None and timeline is None and dual_track is None:  # 至少给一项输入
        log.error("至少提供 --text / --text-file / --timeline / --dual-track 之一")
        return 2
    try:
        report = run_hook_qc(text, timeline=timeline, sidecar=args.sidecar,
                             dual_track=dual_track, strict=args.strict)
    except (ValueError, OSError, json.JSONDecodeError) as e:  # 指标/文件/sidecar 错归 2
        log.error("首屏/字幕质检参数错误: %s", e)
        return 2
    dump_report(report, out=args.out, print_report=args.report)  # 可选落盘两类报告
    log.info("\n%s", format_report(report))  # 控制台打印可读报告
    return 0 if report["all_ok"] else 1  # 总开关决定退出码契约


def _load_ledger_input(path: str, field: str = None):
    """读取账本输入文件（txt/html/json），可选按字段提取数组里的某一列。

    例如 --config video_config.json --field subtitle 只取每镜字幕做对账，
    避免旁白与字幕混在一起导致误报。

    :param path: 输入文件路径
    :param field: 可选字段名（用于 JSON 数组/段列表）
    :return: 归一化前的原始输入对象
    """
    p = Path(path)  # 路径对象
    try:
        raw = p.read_text(encoding="utf-8")  # 统一 UTF-8
        obj = json.loads(raw) if p.suffix.lower() == ".json" else raw
    except (OSError, ValueError) as e:
        raise ValueError(f"账本输入读取/解析失败: {p} ({e})") from e
    if not field:  # 未指定字段，原样返回
        return obj
    # 指定字段：从 captions/segments/subtitles 数组或顶层数组里逐项提取
    if isinstance(obj, dict):  # 兼容包装对象
        for key in ("captions", "subtitles", "segments", "blocks", "sections"):
            if isinstance(obj.get(key), list):
                obj = obj[key]
                break
    if isinstance(obj, list):  # 逐项取字段
        out = []  # 提取结果
        for item in obj:  # 逐项扫描
            if isinstance(item, dict) and isinstance(item.get(field), str) and item[field].strip():
                out.append(item[field].strip())
            elif isinstance(item, str):  # 纯字符串数组直接保留
                out.append(item)
        return out
    raise ValueError(f"字段 {field} 需要 JSON 数组或含 captions/segments 的对象: {p}")


def _cmd_ledger_qc(args: argparse.Namespace) -> int:
    """ledger-qc：原文块账本逐块对账，合格退出码 0，不合格 1，参数错 2。"""
    from viralpipe.ledger import dump_report, format_report, run_ledger_qc  # 延迟导入

    try:
        source = _load_ledger_input(args.source, args.source_field)  # 原文输入
        targets = {}  # 产物流字典
        # 各产物流分别读取，可选 --field 抽取指定字段
        for flag, name in (("narration", "narration"), ("timeline", "subtitles"),
                           ("spec", "draw"), ("config", "config")):
            path = getattr(args, flag, None)  # 该流是否提供
            if path:  # 提供了就读入
                targets[name] = _load_ledger_input(path, getattr(args, flag + "_field", None))
        # 允许省略的块 id：逗号分隔，支持按流名指定（流名=id1,id2）
        omit = None  # 默认无省略
        if args.omit:  # 解析 --omit
            omit = {}  # 按流名分字典
            for part in args.omit.split(";"):  # 分号分不同流
                if "=" in part:  # 流名=id 列表
                    stream, ids = part.split("=", 1)
                    omit[stream.strip()] = {x.strip() for x in ids.split(",") if x.strip()}
                else:  # 全局 id 列表
                    ids = {x.strip() for x in part.split(",") if x.strip()}
                    for key in targets:  # 施加到所有流
                        omit.setdefault(key, set()).update(ids)
        report = run_ledger_qc(source, targets, allow_omit=omit,
                               strict=args.strict)  # 执行对账
    except ValueError as e:  # 文件/JSON/字段/参数错误统一转退出码 2
        log.error("账本参数错误: %s", e)
        return 2
    dump_report(report, out=args.out, print_report=args.report)  # 可选落盘两类报告
    log.info("\n%s", format_report(report))  # 控制台打印可读报告
    return 0 if report["all_ok"] else 1  # 总开关决定退出码契约


def _mastering_targets_from_args(args: argparse.Namespace) -> dict:
    """把 CLI 的响度/降速开关组装成覆盖 dict（未传的开关为 None，交由 resolve_targets 忽略）。"""
    overrides = {}  # 只收集显式传入的覆盖项
    if getattr(args, "target_lufs", None) is not None:  # 目标响度
        overrides["target_lufs"] = args.target_lufs
    if getattr(args, "tolerance_lu", None) is not None:  # 容差窗口
        overrides["tolerance_lu"] = args.tolerance_lu
    if getattr(args, "max_true_peak", None) is not None:  # 真峰值天花板
        overrides["max_true_peak_dbtp"] = args.max_true_peak
    if getattr(args, "max_rounds", None) is not None:  # 闭环轮数
        overrides["max_rounds"] = args.max_rounds
    if getattr(args, "max_slowdown", None) is not None:  # 降速上限
        overrides["max_tempo_slowdown"] = args.max_slowdown
    return overrides  # 交给模块统一校验（未知键/越界都会报 ValueError）


def _cmd_loudness_qc(args: argparse.Namespace) -> int:
    """loudness-qc：响度验收（LUFS/真峰值/LRA），合格退出码 0，不合格 1，参数错 2。"""
    from viralpipe.mastering import dump_report, format_report, run_loudness_qc  # 延迟导入

    try:
        from viralpipe.mastering import resolve_targets  # 先按 --preset 打底再叠显式覆盖
        targets = resolve_targets(_mastering_targets_from_args(args), preset=args.preset)
        report = run_loudness_qc(args.files, targets=targets, strict=args.strict)  # 执行验收
    except ValueError as e:  # 未给文件/档位未知/参数越界统一转退出码 2
        log.error("响度验收参数错误: %s", e)
        return 2
    dump_report(report, out=args.out, print_report=args.report)  # 可选落盘两类报告
    log.info("\n%s", format_report(report))  # 控制台打印可读报告
    return 0 if report["all_ok"] else 1  # 总开关决定退出码契约


def _cmd_loudness_normalize(args: argparse.Namespace) -> int:
    """loudness-normalize：批量响度归一（闭环回测），全部 PASS 退出码 0，否则 1，参数错 2。"""
    from viralpipe.mastering import dump_report, format_report, normalize_batch  # 延迟导入
    from viralpipe.mastering import resolve_targets  # 目标解析

    try:
        if not args.out_dir and not args.in_place:  # 没给去向直接判参数错
            raise ValueError("必须指定 --out-dir 或 --in-place 之一")
        targets = resolve_targets(_mastering_targets_from_args(args), preset=args.preset)
        result = normalize_batch(args.files, out_dir=args.out_dir, in_place=args.in_place,
                                 targets=targets)  # 批量归一
    except ValueError as e:  # 参数/目标/去向冲突统一转退出码 2
        log.error("响度归一参数错误: %s", e)
        return 2
    dump_report(result, out=args.out, print_report=args.report)  # 可选落盘两类报告
    log.info("\n%s", format_report(result))  # 控制台打印可读报告
    return 0 if result["ok"] else 1  # 全部 PASS 才算合格


def _cmd_tempo_fix(args: argparse.Namespace) -> int:
    """tempo-fix：保调降速（语速超限才放慢、封顶 15%），全部 OK 退出码 0，否则 1，参数错 2。"""
    from viralpipe.mastering import apply_tempo_batch, dump_report, format_report  # 延迟导入
    from viralpipe.mastering import resolve_targets  # 目标解析

    try:
        targets = resolve_targets(_mastering_targets_from_args(args), preset=args.preset)
        result = apply_tempo_batch(args.files, args.texts, args.out_dir, targets=targets)  # 批量降速
    except ValueError as e:  # 段数不齐/目标非法/目录缺失统一转退出码 2
        log.error("保调降速参数错误: %s", e)
        return 2
    dump_report(result, out=args.out, print_report=args.report)  # 可选落盘两类报告
    log.info("\n%s", format_report(result))  # 控制台打印可读报告
    return 0 if result["ok"] else 1  # 有超限/失败段即不合格


def _cmd_bgm_mix(args: argparse.Namespace) -> int:
    """bgm-mix：旁白 + 配乐闪避混音（成品回测），PASS 退出码 0，FAIL 1，参数错 2。"""
    from viralpipe.mixing import dump_report, format_report, mix_file  # 延迟导入
    from viralpipe.mastering import resolve_targets  # 归一目标解析

    overrides = {}  # 只收集显式传入的混音参数
    # 逐项把 CLI 开关映射到 MIX_DEFAULTS 的键名（未传的开关保持 None，由 resolve_mix_options 忽略）
    mapping = {
        "bgm_gain_db": args.bgm_gain_db, "duck_ratio": args.duck_ratio,
        "duck_threshold": args.duck_threshold, "duck_attack_ms": args.duck_attack_ms,
        "duck_release_ms": args.duck_release_ms, "fade_in_sec": args.fade_in,
        "fade_out_sec": args.fade_out, "voice_gain_db": args.voice_gain_db,
        "max_lufs_shift_lu": args.max_lufs_shift,
    }
    for key, value in mapping.items():  # 只收集非 None
        if value is not None:
            overrides[key] = value
    try:
        targets = None  # 未开归一不需要目标
        if args.normalize:  # 开了归一：按预设打底 + 显式覆盖解析响度目标
            targets = resolve_targets(_mastering_targets_from_args(args), preset=args.preset)
        receipt = mix_file(args.voice, args.bgm, args.out_file, options=overrides,
                           duck=not args.no_duck, loop=not args.no_loop,
                           normalize=args.normalize, targets=targets)
    except ValueError as e:  # 文件缺失/路径冲突/参数越界/渲染失败统一转退出码 2
        log.error("配乐混音参数或渲染错误: %s", e)
        return 2
    dump_report(receipt, out=args.out, print_report=args.report)  # 可选落盘两类回执
    log.info("\n%s", format_report(receipt))  # 控制台打印可读回执
    return 0 if receipt["ok"] else 1  # 总开关决定退出码契约


def _cmd_mux_video(args: argparse.Namespace) -> int:
    """mux-video：混音音频封装回视频（视频流不重编码），退出码 0/1/2。"""
    from viralpipe.mixing import dump_report, format_report, mux_file
    try:
        receipt = mux_file(args.video, args.audio, args.out_file, tolerance_sec=args.tolerance)
    except ValueError as e:
        log.error("混音封装参数或渲染错误: %s", e)
        return 2
    dump_report(receipt, out=args.out, print_report=args.report)
    log.info("\n%s", format_report(receipt))
    return 0 if receipt["ok"] else 1


def _cmd_avatar(args: argparse.Namespace) -> int:
    """avatar：照片角落出镜（音频能量驱动口型/声波），退出码 0/1/2。"""
    from viralpipe.avatar import dump_report, format_report, overlay_avatar
    opts = {"corner": args.corner, "mode": args.mode, "shape": args.shape,
            "size_ratio": args.size_ratio, "fps": args.fps,
            "mouth_x": args.mouth_x, "mouth_y": args.mouth_y, "mouth_scale": args.mouth_scale}
    try:
        rec = overlay_avatar(args.video, args.photo, args.out_file, options=opts,
                             probe_only=args.probe)
    except ValueError as e:
        log.error("照片出镜参数或渲染错误: %s", e)
        return 2
    dump_report(rec, out=args.out, print_report=args.report)
    log.info("\n%s", format_report(rec))
    return 0 if rec["ok"] else 1


def _cmd_lipsync(args: argparse.Namespace) -> int:
    """lipsync：照片真口型角落出镜（Wav2Lip ONNX），退出码 0/1/2。"""
    from viralpipe.lipsync import dump_report, format_report, overlay_lipsync
    opts = {"corner": args.corner, "shape": args.shape, "fps": args.fps,
            "size_ratio": args.size_ratio, "margin_ratio": args.margin_ratio,
            "blend_mode": args.blend_mode, "color_match": not args.no_color_match,
            "sharpness": args.sharpness, "tight_box": not args.no_tight_box,
            "full_head": not args.no_full_head,
            "enhance": args.enhance, "enhance_mode": args.enhance_mode,
            "enhance_strength": args.enhance_strength, "enhance_model": args.enhance_model,
            "adaptive": args.adaptive, "adaptive_low": args.adaptive_low,
            "adaptive_high": args.adaptive_high, "adaptive_min_strength": args.adaptive_min_strength,
            "adaptive_min_face_px": args.adaptive_min_face_px, "adaptive_samples": args.adaptive_samples,
            "recurrent": args.recurrent, "temporal_smooth": args.temporal_smooth,
            "mel_interp": not args.no_mel_interp}
    try:
        rec = overlay_lipsync(args.video, args.photo, args.out_file, options=opts,
                              audio=args.audio, model_path=args.model_path)
    except ValueError as e:
        log.error("真口型参数或渲染错误: %s", e)
        return 2
    dump_report(rec, out=args.out, print_report=args.report)
    log.info("\n%s", format_report(rec))
    return 0 if rec["ok"] else 1


def _cmd_audio_check(args: argparse.Namespace) -> int:
    """audio-check：最终成片音轨实测门禁，退出码 0=PASS / 1=FAIL / 2=参数错误。"""
    from viralpipe.audio_check import check_video_audio, dump_report, format_report
    limits = {}
    for key, val in (("min_mean_db", args.min_mean_db), ("min_max_db", args.min_max_db),
                     ("max_silence_ratio", args.max_silence_ratio),
                     ("max_sync_delta_sec", args.max_sync_delta)):
        if val is not None:
            limits[key] = val
    try:
        rec = check_video_audio(args.video, limits=limits or None, strict=args.strict)
    except ValueError as e:
        log.error("音轨门禁参数或解码错误: %s", e)
        return 2
    if args.out:
        dump_report(rec, args.out, as_json=args.out.lower().endswith(".json"))
    if args.report:
        dump_report(rec, args.report)
    log.info("\n%s", format_report(rec))
    return 0 if rec["ok"] else 1


def _load_json_arg(value, label: str):
    """读取路径或解析 JSON 字符串/字典；异常统一归 ValueError。"""
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        return value
    p = Path(value)
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            raise ValueError(f"{label} 读取/解析失败：{p} ({e})") from e
    try:
        return json.loads(str(value))
    except ValueError as e:
        raise ValueError(f"{label} 既不是存在的文件也不是合法 JSON：{value}") from e


def _cmd_readcheck(args: argparse.Namespace) -> int:
    """readcheck：帧级画面与文字框碰撞门禁，退出码 0=PASS / 1=FAIL / 2=参数错误。"""
    from viralpipe.readcheck import dump_report, format_report, run_readcheck

    try:
        boxes = _load_json_arg(args.boxes, "文字框")
        intentional = _load_json_arg(args.intentional, "意图豁免台账")
        rec = run_readcheck(
            video=args.video, boxes=boxes, size=args.size,
            intentional=intentional, strict=args.strict,
            crop_subtitle_band=args.crop_subtitle_band,
        )
    except (ValueError, OSError, RuntimeError) as e:
        log.error("帧级 readcheck 执行失败: %s", e)
        return 2
    if args.out:
        dump_report(rec, args.out, as_json=args.out.lower().endswith(".json"))
    if args.report:
        dump_report(rec, args.report)
    log.info("\n%s", format_report(rec))
    return 0 if rec["all_ok"] else 1


def _cmd_scene_audio_qc(args: argparse.Namespace) -> int:
    """scene-audio-qc：分场响度/2-5kHz/底噪/相邻跳变门，退出码 0=PASS / 1=FAIL / 2=参数错误。"""
    from viralpipe.scene_audio import dump_report, format_report, run_scene_audio_qc

    limits = {}
    for key, val in (("target_lufs", args.target_lufs),
                     ("max_jump_db", args.max_jump_db),
                     ("max_harsh_ratio_db", args.max_harsh_ratio_db),
                     ("max_noise_floor_db", args.max_noise_floor_db),
                     ("max_gain_up_db", args.max_gain_up_db)):
        if val is not None:
            limits[key] = val
    try:
        scenes = _load_json_arg(args.scenes, "分场时间窗") if args.scenes else None
        rec = run_scene_audio_qc(
            files=args.files, single_file=args.audio, scenes=scenes,
            limits=limits or None, strict=args.strict,
        )
    except (ValueError, OSError, RuntimeError) as e:
        log.error("分场响度质检执行失败: %s", e)
        return 2
    if args.out:
        dump_report(rec, args.out, as_json=args.out.lower().endswith(".json"))
    if args.report:
        dump_report(rec, args.report)
    log.info("\n%s", format_report(rec))
    return 0 if rec["ok"] else 1


def _cmd_facts_extract(args: argparse.Namespace) -> int:
    """facts-extract：抽出稿件里的候选事实句并落 facts.md 表格模板，退出码 0/2。"""
    from viralpipe.facts import dump_report as dump_claims, extract_claims

    claims = extract_claims(args.text)
    if args.out:
        # 生成可直接填写的 Markdown 事实表模板（状态留空，禁止自动填「已核」）
        lines = [
            "# 事实清单 facts.md",
            "",
            "> 逐条回源：已核/二手须填 URL 与来源日期，计算须填算式；查不到的删掉或标未核实。",
            "",
            "| 事实id | 断言 | 状态 | 出处 | 来源日期 | 证据等级 | 算式 | 备注 | 版本 | 用在 |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
        for cl in claims:
            lines.append(f"| {cl['id']} | {cl['text'].replace('|', '｜')} |  |  |  |  |  |  |  | 第{cl['line']}行 |")
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text("\n".join(lines) + "\n", encoding="utf-8")
        log.info("事实表模板已写入：%s", out)
    if args.report:
        dump_claims({"claims": claims, "errors": [], "warnings": [],
                     "ok": True, "summary": {"claim_count": len(claims)}}, args.report)
    log.info("候选事实句 %d 条：", len(claims))
    for cl in claims[:20]:
        log.info("  [%s] 第%d行 %s (%s)", cl["id"], cl["line"], cl["text"][:70], "/".join(cl["reasons"]))
    return 0


def _cmd_facts_qc(args: argparse.Namespace) -> int:
    """facts-qc：事实清单与出处溯源门禁，退出码 0=PASS / 1=FAIL / 2=参数错误。"""
    from viralpipe.facts import dump_report, format_report, run_facts_qc

    try:
        rec = run_facts_qc(
            args.facts, text=args.text, spec=_load_json_arg(args.spec, "出图 spec"),
            narration=args.narration, strict=args.strict,
            limits={"max_age_days": args.max_age_days} if args.max_age_days is not None else None,
        )
    except (ValueError, OSError, RuntimeError) as e:
        log.error("事实清单门禁执行失败: %s", e)
        return 2
    if args.out:
        dump_report(rec, args.out, as_json=args.out.lower().endswith(".json"))
    if args.report:
        dump_report(rec, args.report)
    log.info("\n%s", format_report(rec))
    return 0 if rec["ok"] else 1


def _cmd_gate(args: argparse.Namespace) -> int:
    """gate：统一确定性指标门 + 结构化根因分类回执，退出码 0=PASS / 1=FAIL / 2=参数错误。"""
    from viralpipe.gates import dump_report, format_report, run_gate

    # 可选注入外部模块回执（NAME=PATH，逗号分隔或重复传参）
    stages = {}
    for spec in args.stage_report or []:
        if "=" not in spec:
            log.error("阶段回执格式应为 NAME=PATH：%s", spec)
            return 2
        name, path = spec.split("=", 1)
        try:
            stages[name.strip()] = json.loads(Path(path.strip()).read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            log.error("阶段回执读取/解析失败：%s (%s)", spec, e)
            return 2
    try:
        rec = run_gate(
            video=args.video, config=args.config, spec=args.spec,
            narration=args.text, audio=args.audio,
            strict=args.strict, stages=stages or None,
            readcheck=args.readcheck,
            boxes=_load_json_arg(args.boxes, "文字框"),
            size=args.size,
            intentional=_load_json_arg(args.intentional, "意图豁免台账"),
            scene_files=args.scene_files,
            facts=args.facts, facts_text=args.facts_text,
            facts_spec=_load_json_arg(args.facts_spec, "事实门禁出图 spec"),
            facts_narration=args.facts_narration,
        )
    except (ValueError, OSError, RuntimeError) as e:
        log.error("指标门执行失败: %s", e)
        return 2
    if args.out:
        dump_report(rec, args.out, as_json=args.out.lower().endswith(".json"))
    if args.report:
        dump_report(rec, args.report)
    log.info("\n%s", format_report(rec))
    return 0 if rec["ok"] else 1


def main(argv: list[str] | None = None) -> int:
    """命令行主入口：argparse 多子命令分发。

    :param argv: 参数列表；None 时取 sys.argv[1:]
    :return: 进程退出码
    """
    p = argparse.ArgumentParser(prog="viralpipe",
                                description="教程类干货内容的确定性生产流水线")
    sub = p.add_subparsers(dest="cmd", required=True)

    # draw：步骤分解图
    p_draw = sub.add_parser("draw", help="出步骤分解图")
    p_draw.add_argument("--steps", required=True,
                        help="步骤串，| 分隔，每段 标题::说明")
    p_draw.add_argument("--out", required=True, help="输出 PNG 路径")
    p_draw.add_argument("--size", default="16:9",
                        help='尺寸预设 16:9/9:16/3:4 或 宽x高（如 720x1280），默认 16:9')
    p_draw.add_argument("--theme", default="classic",
                        help='配色主题 classic/tech/fresh/warm/ink，默认 classic')
    p_draw.add_argument("--boxes-out", default=None,
                        help="可选：把受控绘制的文字框坐标落盘为 JSON 供 readcheck 检查")
    p_draw.set_defaults(func=_cmd_draw)

    # verify：HTML 结构校验
    p_verify = sub.add_parser("verify", help="校验成稿 HTML 结构")
    p_verify.add_argument("html", help="成稿 HTML 路径")
    p_verify.set_defaults(func=_cmd_verify)

    # plain：提取纯文本版
    p_plain = sub.add_parser("plain", help="提取纯文本版")
    p_plain.add_argument("html", help="成稿 HTML 路径")
    p_plain.add_argument("--out", default=None, help="输出 txt 路径（缺省同名 .txt）")
    p_plain.set_defaults(func=_cmd_plain)

    # write：调 LLM 写稿（P0-C，密钥走环境变量 WRITER_API_KEY）
    p_write = sub.add_parser("write", help="调 LLM 写结构化稿件 JSON")
    p_write.add_argument("--topic", required=True, help="写作主题（一句话）")
    p_write.add_argument("--audience", default="AI 工具爱好者", help="目标读者画像")
    p_write.add_argument("--extra", default="", help="附加要求（可选）")
    p_write.add_argument("--out", default=None,
                         help="输出 JSON 路径（缺省按标题-时间规则命名）")
    p_write.set_defaults(func=_cmd_write)

    # voice-clone：老杨音色（可选引擎，MOSS-TTS-Nano 零样本克隆）
    p_vc = sub.add_parser("voice-clone", help="老杨音色：自检/单段合成/批量合成")
    p_vc.add_argument("action", choices=("check", "synth", "batch"),
                      help="check=环境自检，synth=单段合成，batch=批量合成视频配置")
    p_vc.add_argument("--text", default="", help="synth 用：要念的文本")
    p_vc.add_argument("--text-file", default=None, help="synth 用：文本文件路径（UTF-8）")
    p_vc.add_argument("--out", default="laoyang_out.wav", help="synth 用：输出 wav 路径")
    p_vc.add_argument("--max-frames", type=int, default=1000, help="synth 用：帧上限，长文本调大")
    p_vc.add_argument("--config", default="video_config.json", help="batch 用：视频配置 JSON 路径")
    p_vc.add_argument("--prefix", default="vp", help="batch 用：音频段前缀")
    p_vc.set_defaults(func=_cmd_voice_clone)

    # manifest-render：按 spec 出图并固化 manifest（确定性可证伪 render 侧）
    p_mr = sub.add_parser("manifest-render", help="按 spec JSON 出图并落 manifest.json")
    p_mr.add_argument("--spec", required=True, help="输入 spec JSON 文件路径（UTF-8）")
    p_mr.add_argument("--out", required=True, help="输出目录（图 + manifest.json）")
    p_mr.add_argument("--name", default=None,
                      help="产物基名（缺省按标题-时间规则命名，不覆盖历史产物）")
    p_mr.add_argument("--qc", action="store_true",
                      help="出图同时跑质检，把可证伪指标报告写进 manifest.qc")
    p_mr.set_defaults(func=_cmd_manifest_render)

    # manifest-verify：校验产物，--rerender 重渲逐张比对 sha256（证伪核心）
    p_mv = sub.add_parser("manifest-verify", help="校验 manifest，--rerender 重渲比对证明确定性")
    p_mv.add_argument("manifest", help="manifest.json 路径")
    p_mv.add_argument("--rerender", action="store_true",
                      help="用 spec 在临时目录重渲，逐张比对 sha256（确定性硬证据）")
    p_mv.add_argument("--qc", action="store_true",
                      help="按 spec 重跑可证伪质检（追加 qc_ok 检查项）")
    p_mv.set_defaults(func=_cmd_manifest_verify)

    # qc：可证伪指标集（版面溢出/产物非空白/语速/字幕时间轴）
    p_qc = sub.add_parser("qc", help="可证伪质检：版面溢出/语速/时间轴，合格退出码 0")
    p_qc.add_argument("--spec", default=None, help="spec JSON 文件（渲染前版面质检）")
    p_qc.add_argument("--files", nargs="*", default=None, help="已出 PNG 路径列表（文件级质检）")
    p_qc.add_argument("--narration", default=None, help="旁白文本（与 --duration 配合查语速）")
    p_qc.add_argument("--narration-file", default=None, help="旁白文本文件路径（UTF-8）")
    p_qc.add_argument("--duration", type=float, default=None, help="旁白时长（秒）")
    p_qc.add_argument("--timeline", default=None,
                      help="字幕时间轴 JSON 路径：[{text,start,end,total?}]")
    p_qc.add_argument("--strict", action="store_true", help="警告也算失败（硬门槛）")
    p_qc.add_argument("--out", default=None, help="输出 JSON 质检报告路径")
    p_qc.add_argument("--report", default=None, help="输出可读文本质检报告路径")
    p_qc.set_defaults(func=_cmd_qc)

    # timeline-plan：按末元素停留阈值自动补足镜头时长（阶段 13）
    p_tp = sub.add_parser("timeline-plan", help="按末元素停留阈值自动补足镜头时长并写回视频配置")
    p_tp.add_argument("--config", required=True, help="输入视频配置 JSON 路径")
    p_tp.add_argument("--out", required=True, help="调整后视频配置 JSON 输出路径")
    p_tp.add_argument("--min-tail-hold", type=float, default=None,
                      help="覆盖每镜末元素最短停留秒数（缺省取 qc 指标 1.1s）")
    p_tp.add_argument("--buffer-sec", type=float, default=None,
                      help="覆盖旁白后缓冲秒数（缺省 0.8s）")
    p_tp.add_argument("--mode", choices=("pad", "retime"), default="pad",
                      help="pad=补足时长（默认）；retime=优先重排打字机节奏、必要时才补时长")
    p_tp.add_argument("--allow-shrink", action="store_true",
                      help="允许把过长镜头压缩到最短合规时长（默认只补不缩）")
    p_tp.add_argument("--no-sidecar", action="store_true",
                      help="不加载 .words.json 字级时间戳（纯打字机口径）")
    p_tp.add_argument("--report", default=None, help="输出可读文本时间轴报告路径")
    p_tp.set_defaults(func=_cmd_timeline_plan)

    # timeline-check：只读校验镜头时间轴
    p_tc = sub.add_parser("timeline-check", help="只读校验镜头停留/旁白缓冲，合格退出码 0")
    p_tc.add_argument("--config", required=True, help="视频配置 JSON 路径")
    p_tc.add_argument("--min-tail-hold", type=float, default=None,
                      help="覆盖每镜末元素最短停留秒数")
    p_tc.add_argument("--buffer-sec", type=float, default=None,
                      help="覆盖旁白后缓冲秒数")
    p_tc.add_argument("--no-sidecar", action="store_true",
                      help="不加载 .words.json 字级时间戳")
    p_tc.set_defaults(func=_cmd_timeline_check)

    # narration-qc：口播短句节奏 + 配音段成品自检（阶段 14）
    p_nq = sub.add_parser("narration-qc",
                          help="口播文案节奏（8–25 字短句）+ 配音段成品自检（削波/空音/突断/语速）")
    p_nq.add_argument("--text", default=None, help="口播文案（整段）")
    p_nq.add_argument("--text-file", default=None, help="口播文案文件路径（UTF-8）")
    p_nq.add_argument("--audio", nargs="*", default=None,
                      help="配音段音频文件列表（wav/mp3 等 ffmpeg 可解码格式）")
    p_nq.add_argument("--audio-texts", nargs="*", default=None,
                      help="与 --audio 逐段对应的口播文本（查每段语速）")
    p_nq.add_argument("--strict", action="store_true", help="警告也算失败（硬门槛）")
    p_nq.add_argument("--out", default=None, help="输出 JSON 质检报告路径")
    p_nq.add_argument("--report", default=None, help="输出可读文本质检报告路径")
    p_nq.set_defaults(func=_cmd_narration_qc)

    # hook-qc：首屏钩子预算 + 字幕块字数双口径 + 双轨对齐（阶段 15）
    p_hq = sub.add_parser("hook-qc",
                          help="首句≤5.2s/首画面≤2.5s/最长静止≤5s + 字幕块≤14字双口径质检")
    p_hq.add_argument("--text", default=None, help="口播文案（整段）")
    p_hq.add_argument("--text-file", default=None, help="口播文案文件路径（UTF-8）")
    p_hq.add_argument("--timeline", default=None,
                      help="字幕时间轴 JSON 路径（数组或含 captions/segments 的对象）")
    p_hq.add_argument("--sidecar", default=None,
                      help="edge-tts 字级时间戳 .words.json 路径（有则首句用实测）")
    p_hq.add_argument("--dual-track", default=None,
                      help="屏幕词/发音词双轨 JSON 路径：[{text, tts}]")
    p_hq.add_argument("--strict", action="store_true", help="警告也算失败（硬门槛）")
    p_hq.add_argument("--out", default=None, help="输出 JSON 质检报告路径")
    p_hq.add_argument("--report", default=None, help="输出可读文本质检报告路径")
    p_hq.set_defaults(func=_cmd_hook_qc)

    # ledger-qc：原文块账本（输入→字幕/口播/图内文字逐块对账防漏字，阶段 16）
    p_lq = sub.add_parser("ledger-qc",
                          help="原文块账本：逐块对账防漏字与格式残留，合格退出码 0")
    p_lq.add_argument("--source", required=True, help="原文输入（txt/html/json）")
    p_lq.add_argument("--source-field", default=None,
                      help="原文 JSON 数组里取指定字段（可选）")
    p_lq.add_argument("--narration", default=None, help="口播/旁白产物文件（txt/json）")
    p_lq.add_argument("--narration-field", default=None, help="口播 JSON 数组取字段（可选）")
    p_lq.add_argument("--timeline", default=None, help="字幕时间轴产物文件（json/txt）")
    p_lq.add_argument("--timeline-field", default=None, help="字幕 JSON 数组取字段（可选）")
    p_lq.add_argument("--spec", default=None, help="manifest 出图 spec JSON 文件")
    p_lq.add_argument("--config", default=None, help="视频配置 JSON 文件")
    p_lq.add_argument("--config-field", default=None,
                      help="视频配置取字段（如 subtitle 只查字幕）")
    p_lq.add_argument("--omit", default=None,
                      help="允许省略的块 id，逗号分隔；可用 流名=id1,id2 分号分隔")
    p_lq.add_argument("--strict", action="store_true", help="格式残留警告也算失败")
    p_lq.add_argument("--out", default=None, help="输出 JSON 账本报告路径")
    p_lq.add_argument("--report", default=None, help="输出可读文本账本报告路径")
    p_lq.set_defaults(func=_cmd_ledger_qc)

    # 响度/降速三个子命令共用同一套口径（阶段 17）：档位预设名从模块常量取，避免两处维护
    from viralpipe.mastering import PLATFORM_PRESETS  # 轻量导入（不拉 PIL）

    def _add_target_args(parser: argparse.ArgumentParser, with_rounds: bool = False,
                         with_tempo: bool = False) -> None:
        """给子命令挂上统一的响度/降速口径参数（--preset 打底，显式项覆盖）。"""
        parser.add_argument("--preset", choices=tuple(PLATFORM_PRESETS), default=None,
                            help=f"平台档位预设（缺省 short_video：-14 LUFS ±1 / -1.5 dBTP）："
                                 f"{', '.join(PLATFORM_PRESETS)}")
        parser.add_argument("--target-lufs", type=float, default=None, help="覆盖目标集成响度（LUFS）")
        parser.add_argument("--tolerance-lu", type=float, default=None, help="覆盖容差窗口（±LU）")
        parser.add_argument("--max-true-peak", type=float, default=None, help="覆盖真峰值天花板（dBTP）")
        if with_rounds:  # 只有归一带闭环轮数
            parser.add_argument("--max-rounds", type=int, default=None, help="覆盖闭环最多渲染轮数（默认 5）")
        if with_tempo:  # 只有降速带放慢上限
            parser.add_argument("--max-slowdown", type=float, default=None,
                                help="覆盖最多放慢幅度（0.15 = 最多放慢 15%%，倍率下限 0.85）")

    # loudness-qc：响度验收（阶段 17）
    p_lu = sub.add_parser("loudness-qc",
                          help="响度验收：LUFS ±容差 / 真峰值天花板 / LRA，合格退出码 0")
    p_lu.add_argument("--files", nargs="+", required=True, help="待验收音频文件列表（wav/mp3 等）")
    _add_target_args(p_lu)  # 挂口径参数
    p_lu.add_argument("--strict", action="store_true", help="警告也算失败（硬门槛）")
    p_lu.add_argument("--out", default=None, help="输出 JSON 报告路径")
    p_lu.add_argument("--report", default=None, help="输出可读文本报告路径")
    p_lu.set_defaults(func=_cmd_loudness_qc)

    # loudness-normalize：两遍 loudnorm + 残差闭环 + 成品回测（阶段 17）
    p_ln = sub.add_parser("loudness-normalize",
                          help="响度归一：两遍 loudnorm 闭环修正 + 成品回测回执（-14 LUFS / -1.5 dBTP）")
    p_ln.add_argument("--files", nargs="+", required=True, help="待归一音频文件列表（wav/mp3/flac/m4a）")
    p_ln.add_argument("--out-dir", default=None, help="归一成品输出目录（与 --in-place 二选一）")
    p_ln.add_argument("--in-place", action="store_true",
                      help="原地替换（只在回测 PASS 时覆盖原件，不合格保留原件）")
    _add_target_args(p_ln, with_rounds=True)  # 挂口径参数 + 闭环轮数
    p_ln.add_argument("--out", default=None, help="输出 JSON 回执路径")
    p_ln.add_argument("--report", default=None, help="输出可读文本回执路径")
    p_ln.set_defaults(func=_cmd_loudness_normalize)

    # tempo-fix：保调降速（阶段 17）
    p_tf = sub.add_parser("tempo-fix",
                          help="保调降速：语速超限用 atempo 放慢（保持音高，封顶 15%%），超限报拆句建议")
    p_tf.add_argument("--files", nargs="+", required=True, help="配音段音频文件列表（与 --texts 逐段对应）")
    p_tf.add_argument("--texts", nargs="+", required=True, help="与 --files 逐段对应的口播文案")
    p_tf.add_argument("--out-dir", required=True, help="降速成品输出目录（只写实际降速的段）")
    _add_target_args(p_tf, with_tempo=True)  # 挂口径参数 + 放慢上限
    p_tf.add_argument("--out", default=None, help="输出 JSON 报告路径")
    p_tf.add_argument("--report", default=None, help="输出可读文本报告路径")
    p_tf.set_defaults(func=_cmd_tempo_fix)

    # bgm-mix：旁白 + 配乐闪避混音（阶段 18）
    p_mx = sub.add_parser("bgm-mix",
                          help="配乐闪避混音：旁白+配乐→侧链压缩自动压低配乐，输出成品与回执")
    p_mx.add_argument("--voice", required=True, help="旁白音频路径（wav/mp3/flac/m4a）")
    p_mx.add_argument("--bgm", required=True, help="配乐音频路径（短于旁白自动循环铺满）")
    p_mx.add_argument("--out-file", dest="out_file", required=True, help="成品输出路径（后缀决定编码）")
    p_mx.add_argument("--bgm-gain-db", type=float, default=None, help="配乐基准衰减 dB（默认 -18）")
    p_mx.add_argument("--duck-ratio", type=float, default=None, help="闪避压缩比（默认 6；1 退化为静态铺底）")
    p_mx.add_argument("--duck-threshold", type=float, default=None, help="侧链触发阈值线性幅度（默认 0.05）")
    p_mx.add_argument("--duck-attack-ms", type=float, default=None, help="闪避起动时间 ms（默认 20）")
    p_mx.add_argument("--duck-release-ms", type=float, default=None, help="闪避释放时间 ms（默认 300）")
    p_mx.add_argument("--fade-in", type=float, default=None, help="配乐淡入秒（默认 0.5）")
    p_mx.add_argument("--fade-out", type=float, default=None, help="配乐淡出秒（默认 1.5）")
    p_mx.add_argument("--voice-gain-db", type=float, default=None, help="旁白增益 dB（默认 0）")
    p_mx.add_argument("--max-lufs-shift", type=float, default=None, help="响度偏移告警线 LU（默认 2.0）")
    p_mx.add_argument("--no-duck", action="store_true", help="关闭侧链闪避（静态配乐铺底）")
    p_mx.add_argument("--no-loop", action="store_true", help="配乐短于旁白时不循环铺满（默认循环）")
    p_mx.add_argument("--normalize", action="store_true", help="混完接响度归一闭环（-14 LUFS 口径）")
    _add_target_args(p_mx)  # 复用响度口径参数（--preset/--target-lufs 等，仅 --normalize 时生效）
    p_mx.add_argument("--out", default=None, help="输出 JSON 回执路径")
    p_mx.add_argument("--report", default=None, help="输出可读文本回执路径")
    p_mx.set_defaults(func=_cmd_bgm_mix)

    # mux-video：混音封装回视频（阶段 19，画面不重编码）
    p_mux = sub.add_parser("mux-video", help="混音音频封装回视频：视频流原样拷贝，音频编码 AAC")
    p_mux.add_argument("--video", required=True, help="原视频路径（须含视频流，mp4/m4v/mkv）")
    p_mux.add_argument("--audio", required=True, help="已验收的混音音频路径")
    p_mux.add_argument("--out-file", dest="out_file", required=True, help="输出视频路径（mp4/m4v/mkv）")
    p_mux.add_argument("--tolerance", type=float, default=0.25, help="音画时长允许偏差秒数（默认 0.25）")
    p_mux.add_argument("--out", default=None, help="输出 JSON 回执路径")
    p_mux.add_argument("--report", default=None, help="输出可读文本回执路径")
    p_mux.set_defaults(func=_cmd_mux_video)

    # avatar：照片角落出镜（阶段 20）
    p_av = sub.add_parser("avatar", help="上传照片在视频角落出镜，口型/声波随音轨能量同步")
    p_av.add_argument("--video", required=True, help="已成片 mp4（音轨与字幕同源）")
    p_av.add_argument("--photo", required=True, help="用户照片路径（PNG/JPG/WebP）")
    p_av.add_argument("--out-file", dest="out_file", default=None, help="输出 mp4（缺省覆盖原视频，失败不损坏原件）")
    p_av.add_argument("--corner", choices=["top_left", "top_right", "bottom_left", "bottom_right"], default=None)
    p_av.add_argument("--mode", choices=["mouth", "wave"], default=None, help="mouth=口型+声波，wave=仅声波")
    p_av.add_argument("--shape", choices=["rounded", "circle"], default=None)
    p_av.add_argument("--size-ratio", dest="size_ratio", type=float, default=None, help="头像边长占画面高度比例（默认 0.20）")
    p_av.add_argument("--fps", type=int, default=None, help="动效帧率（默认 12）")
    p_av.add_argument("--mouth-x", dest="mouth_x", type=float, default=None, help="嘴部锚点 X（0.1~0.9，默认 0.5）")
    p_av.add_argument("--mouth-y", dest="mouth_y", type=float, default=None, help="嘴部锚点 Y（0.1~0.9，默认 0.72）")
    p_av.add_argument("--mouth-scale", dest="mouth_scale", type=float, default=None, help="口型开合幅度倍率（默认 1.0）")
    p_av.add_argument("--probe", action="store_true", help="只统计音轨能量与帧数，不渲染")
    p_av.add_argument("--out", default=None, help="输出 JSON 回执路径")
    p_av.add_argument("--report", default=None, help="输出可读文本回执路径")
    p_av.set_defaults(func=_cmd_avatar)

    # lipsync：照片真口型角落出镜（阶段 21）
    p_ls = sub.add_parser("lipsync", help="Wav2Lip ONNX 音频驱动真口型照片角落出镜")
    p_ls.add_argument("--video", required=True, help="已成片 mp4（底部字幕与原音轨）")
    p_ls.add_argument("--photo", required=True, help="用户正面照片（PNG/JPG/WebP）")
    p_ls.add_argument("--out-file", dest="out_file", default=None, help="输出 mp4（缺省覆盖原视频）")
    p_ls.add_argument("--audio", default=None, help="可选独立驱动音频（缺省从视频抽音轨）")
    p_ls.add_argument("--corner", choices=["top_left", "top_right", "bottom_left", "bottom_right"], default=None)
    p_ls.add_argument("--shape", choices=["rounded", "circle"], default=None)
    p_ls.add_argument("--fps", type=int, default=None, help="口型帧率（默认 24）")
    p_ls.add_argument("--size-ratio", dest="size_ratio", type=float, default=None)
    p_ls.add_argument("--margin-ratio", dest="margin_ratio", type=float, default=None)
    p_ls.add_argument("--blend-mode", dest="blend_mode", choices=["ellipse", "linear"], default=None,
                      help="贴合羽化：ellipse 口周软边（默认）/ linear 水平渐变")
    p_ls.add_argument("--no-color-match", dest="no_color_match", action="store_true",
                      help="关闭 Lab 色度匹配（默认开启以抑制紫黑唇色）")
    p_ls.add_argument("--sharpness", type=float, default=None, help="锐化强度 0~1（默认 0.35）")
    p_ls.add_argument("--no-tight-box", dest="no_tight_box", action="store_true",
                      help="关闭 YuNet 5 点紧致脸框，使用旧检测框")
    p_ls.add_argument("--no-full-head", dest="no_full_head", action="store_true",
                      help="关闭整头保留，退回只输出紧致脸框的旧卡片")
    p_ls.add_argument("--enhance", choices=["auto", "gfpgan", "none"], default=None,
                      help="面部细节增强后端：auto 权重在就用 GFPGAN（默认）/ gfpgan 强制 / none 关闭")
    p_ls.add_argument("--enhance-mode", dest="enhance_mode", choices=["detail", "blend"], default=None,
                      help="detail 只叠高频细节保口型（默认）/ blend 口周椭圆内融脸")
    p_ls.add_argument("--enhance-strength", dest="enhance_strength", type=float, default=None,
                      help="增强强度 0~1（默认 0.65）")
    p_ls.add_argument("--enhance-model", dest="enhance_model", default=None,
                      help="GFPGAN 权重路径（缺省在模型目录按候选顺序查找）")
    p_ls.add_argument("--adaptive", dest="adaptive", action="store_true",
                      help="启用阶段27自适应增强门控：按真实渲染帧清晰度/脸框分辨率决定是否启用 GFPGAN 与强度")
    p_ls.add_argument("--adaptive-low", dest="adaptive_low", type=float, default=None,
                      help="自适应门控低阈值（拉普拉斯方差，默认 120）")
    p_ls.add_argument("--adaptive-high", dest="adaptive_high", type=float, default=None,
                      help="自适应门控高阈值（默认 900，超过则跳过 GFPGAN 省算力）")
    p_ls.add_argument("--adaptive-min-strength", dest="adaptive_min_strength", type=float, default=None,
                      help="自适应中档保底强度 0~1（默认 0.55）")
    p_ls.add_argument("--adaptive-min-face-px", dest="adaptive_min_face_px", type=float, default=None,
                      help="自适应脸框短边下限像素（默认 80）")
    p_ls.add_argument("--adaptive-samples", dest="adaptive_samples", type=int, default=None,
                      help="自适应均匀采样帧数 1~15（默认 5，中位数防抖）")
    p_ls.add_argument("--recurrent", dest="recurrent", action="store_true",
                      help="启用实验性递推参考帧（默认关闭：长片实测会偏离参考照并提前 5 帧）")
    p_ls.add_argument("--temporal-smooth", dest="temporal_smooth", type=float, default=None,
                      help="零相位双向时域平滑强度 0~1（默认 0.45，0=关）")
    p_ls.add_argument("--no-mel-interp", dest="no_mel_interp", action="store_true",
                      help="关闭 mel 浮点插值取窗（默认开启，消除 3/3/4 帧阶梯跳变）")
    p_ls.add_argument("--model-path", dest="model_path", default=None, help="wav2lip.onnx 路径（缺省用户目录）")
    p_ls.add_argument("--out", default=None, help="输出 JSON 回执路径")
    p_ls.add_argument("--report", default=None, help="输出可读文本回执路径")
    p_ls.set_defaults(func=_cmd_lipsync)

    # audio-check：最终成片音轨门禁（2026-12-31 缺陷回流，拦截无声成片）
    p_ac = sub.add_parser("audio-check", help="实测成片音轨是否存在、非静音、音画同步")
    p_ac.add_argument("--video", required=True, help="最终成片 mp4")
    p_ac.add_argument("--strict", action="store_true", help="警告也判不通过")
    p_ac.add_argument("--min-mean-db", dest="min_mean_db", type=float, default=None)
    p_ac.add_argument("--min-max-db", dest="min_max_db", type=float, default=None)
    p_ac.add_argument("--max-silence-ratio", dest="max_silence_ratio", type=float, default=None)
    p_ac.add_argument("--max-sync-delta", dest="max_sync_delta", type=float, default=None)
    p_ac.add_argument("--out", default=None, help="输出回执（.json 或 .txt）")
    p_ac.add_argument("--report", default=None, help="输出可读文本回执")
    p_ac.set_defaults(func=_cmd_audio_check)

    # readcheck：帧级画面与文字碰撞门禁（阶段 29）
    p_rc = sub.add_parser("readcheck", help="帧级 readcheck：文字框碰撞/边缘 + 空白/冻结/闪烁/重复帧")
    p_rc.add_argument("--video", default=None, help="成片 mp4（跑帧级异常检测）")
    p_rc.add_argument("--boxes", default=None, help="draw 收集的文字框 JSON 文件或内联 JSON")
    p_rc.add_argument("--size", default="16:9", help="文字框所属画幅 16:9/9:16/3:4 或 宽x高")
    p_rc.add_argument("--intentional", default=None, help="意图豁免台账 JSON（每项须带 kind 与 reason）")
    p_rc.add_argument("--crop-subtitle-band", dest="crop_subtitle_band", type=float, default=None,
                      help="冻结检测前裁掉底部字幕带比例（如 0.2），None 用阈值集设定")
    p_rc.add_argument("--strict", action="store_true", help="警告也算不通过")
    p_rc.add_argument("--out", default=None, help="输出回执（.json 或 .txt）")
    p_rc.add_argument("--report", default=None, help="输出可读文本回执")
    p_rc.set_defaults(func=_cmd_readcheck)

    # scene-audio-qc：分场响度与底噪保护门（阶段 30）
    p_sa = sub.add_parser("scene-audio-qc", help="分场响度/2-5kHz刺耳度/底噪/相邻跳变质检")
    p_sa.add_argument("--files", nargs="+", default=None,
                      help="分场音频路径列表（每段即一场）")
    p_sa.add_argument("--audio", default=None,
                      help="单个音频/成片路径（配合 --scenes 切时间窗）")
    p_sa.add_argument("--scenes", default=None,
                      help="分场时间窗 JSON 文件或内联 JSON（时长数组 / [start,end] 数组 / dict 数组）")
    p_sa.add_argument("--target-lufs", dest="target_lufs", type=float, default=None)
    p_sa.add_argument("--max-jump-db", dest="max_jump_db", type=float, default=None)
    p_sa.add_argument("--max-harsh-ratio-db", dest="max_harsh_ratio_db", type=float, default=None)
    p_sa.add_argument("--max-noise-floor-db", dest="max_noise_floor_db", type=float, default=None)
    p_sa.add_argument("--max-gain-up-db", dest="max_gain_up_db", type=float, default=None)
    p_sa.add_argument("--strict", action="store_true", help="警告也算不通过")
    p_sa.add_argument("--out", default=None, help="输出回执（.json 或 .txt）")
    p_sa.add_argument("--report", default=None, help="输出可读文本回执")
    p_sa.set_defaults(func=_cmd_scene_audio_qc)

    # facts-extract / facts-qc：事实清单与版本化出处溯源门禁（阶段 31）
    p_fe = sub.add_parser("facts-extract", help="抽出稿件候选事实句并落 facts.md 表格模板")
    p_fe.add_argument("--text", required=True, help="稿件文本文件（或内联文本）")
    p_fe.add_argument("--out", default=None, help="输出 facts.md 模板路径")
    p_fe.add_argument("--report", default=None, help="输出候选事实句 JSON 回执")
    p_fe.set_defaults(func=_cmd_facts_extract)

    p_fq = sub.add_parser("facts-qc", help="事实清单与出处溯源门禁，退出码 0/1/2")
    p_fq.add_argument("--facts", required=True, help="事实表（facts.md / facts.json / 内联 JSON）")
    p_fq.add_argument("--text", default=None, help="稿件正文（文件或内联文本）")
    p_fq.add_argument("--spec", default=None, help="出图 spec JSON（核对画面数字出处）")
    p_fq.add_argument("--narration", default=None, help="口播稿文本/JSON（核对旁白数字出处）")
    p_fq.add_argument("--max-age-days", dest="max_age_days", type=int, default=None,
                      help="来源日期过期警告阈值（默认 365 天）")
    p_fq.add_argument("--strict", action="store_true", help="警告也算不通过")
    p_fq.add_argument("--out", default=None, help="输出回执（.json 或 .txt）")
    p_fq.add_argument("--report", default=None, help="输出可读文本回执")
    p_fq.set_defaults(func=_cmd_facts_qc)

    # gate：统一交付指标门（汇总各模块实测报告 + 结构化根因分类回执）
    p_gate = sub.add_parser("gate", help="确定性指标门：统一汇总质检并给结构化根因与机械补救")
    p_gate.add_argument("--video", default=None, help="最终成片 mp4（强制实测音轨门禁）")
    p_gate.add_argument("--config", default=None, help="视频配置 JSON（镜头停留时间轴）")
    p_gate.add_argument("--spec", default=None, help="出图 spec JSON（版面/语速/画面质检）")
    p_gate.add_argument("--text", default=None, help="口播文案（节奏检查）")
    p_gate.add_argument("--audio", nargs="+", default=None, help="配音段音频路径（可多个）")
    p_gate.add_argument("--stage-report", action="append", default=None,
                        help="注入外部模块回执 NAME=PATH（可重复，如 subtitle=sub.json）")
    p_gate.add_argument("--readcheck", action="store_true",
                        help="对 --video 额外跑帧级 readcheck 门禁（空白/冻结/闪烁/重复帧）")
    p_gate.add_argument("--boxes", default=None, help="文字框 JSON 文件或内联 JSON（配合 readcheck）")
    p_gate.add_argument("--size", default="16:9", help="文字框所属画幅预设")
    p_gate.add_argument("--intentional", default=None, help="意图豁免台账 JSON 文件或内联 JSON")
    p_gate.add_argument("--scene-files", nargs="+", default=None,
                        help="分场音频路径列表（跑分场响度与底噪保护门）")
    p_gate.add_argument("--facts", default=None, help="事实表（facts.md / facts.json，跑出处溯源门）")
    p_gate.add_argument("--facts-text", default=None, help="事实门禁核对的稿件正文（缺省用 --text）")
    p_gate.add_argument("--facts-spec", default=None, help="事实门禁核对的出图 spec（缺省用 --spec）")
    p_gate.add_argument("--facts-narration", default=None, help="事实门禁核对的口播稿")
    p_gate.add_argument("--strict", action="store_true", help="警告也算不通过")
    p_gate.add_argument("--out", default=None, help="输出回执（.json 或 .txt）")
    p_gate.add_argument("--report", default=None, help="输出可读文本回执")
    p_gate.set_defaults(func=_cmd_gate)

    args = p.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    # 直接 python -m viralpipe.cli 也能跑，退出码透传给 shell
    sys.exit(main())
