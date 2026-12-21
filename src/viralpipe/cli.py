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
    out = draw_steps(steps, args.out, size=size_arg)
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


def main(argv: list[str] | None = None) -> int:
    """命令行主入口：argparse 三子命令分发。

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

    args = p.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    # 直接 python -m viralpipe.cli 也能跑，退出码透传给 shell
    sys.exit(main())
