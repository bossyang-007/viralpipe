# -*- coding: utf-8 -*-
"""viralpipe 环境自检脚本：无人值守任务开跑前的第一道关卡。

自检四项：
1. viralpipe 可导入，且解析路径指向迁移后的新仓库；
2. 中文字体可用（微软雅黑/苹方/Noto 至少一个）且中文宽度测量正常；
3. ffmpeg 可用（imageio-ffmpeg 内置或系统 PATH）；
4. edge-tts 可导入（晓晓语音的前置依赖，不联网探测）。

任何一项 FAIL 均以退出码 1 结束，供定时任务判断是否先修环境。
规范：只用 pathlib/subprocess，禁用 os 库；日志逐项输出便于排查。
"""
import sys
from pathlib import Path

# 统一日志格式，无人值守时按时间戳排查
import logging

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("viralpipe.check_env")

# 期望的仓库位置（2026-12-20 迁移定案）
EXPECTED_REPO = Path(r"D:\abb\教程视频制作神器\viralpipe")

results = {}  # 检查项 -> (是否通过, 详情)


def check_import():
    """检查 1：viralpipe 可导入且指向新仓库路径。"""
    try:
        import viralpipe

        p = Path(viralpipe.__file__).resolve()
        ok = EXPECTED_REPO in p.parents or p.parent.parent == EXPECTED_REPO / "src"
        results["viralpipe 安装"] = (ok, str(p))
        return ok
    except Exception as e:  # 导入失败直接判环境不可用
        results["viralpipe 安装"] = (False, f"导入失败: {e}")
        return False


def check_font():
    """检查 2：中文字体加载且中文宽度测量 > 0（缺字时宽度为 0）。"""
    try:
        from viralpipe.draw import load_fonts

        f = load_fonts(32)
        w = f.getlength("测")
        ok = w > 0
        results["中文字体"] = (ok, f"「测」字宽度={w:.1f}px")
        return ok
    except Exception as e:
        results["中文字体"] = (False, str(e))
        return False


def check_ffmpeg():
    """检查 3：ffmpeg 可执行（imageio-ffmpeg 内置优先）。"""
    try:
        import subprocess

        from viralpipe.voice import FFMPEG

        r = subprocess.run([FFMPEG, "-version"], capture_output=True, text=True, timeout=30)
        ok = r.returncode == 0
        first = (r.stdout or r.stderr).splitlines()[0][:60] if (r.stdout or r.stderr) else ""
        results["ffmpeg"] = (ok, first)
        return ok
    except Exception as e:
        results["ffmpeg"] = (False, str(e))
        return False


def check_edge_tts():
    """检查 4：edge-tts 可导入（只查依赖，不联网探测晓晓）。"""
    try:
        import edge_tts  # noqa: F401

        results["edge-tts"] = (True, "可导入")
        return True
    except Exception as e:
        results["edge-tts"] = (False, str(e))
        return False


def main() -> int:
    """逐项执行并汇总，全部 PASS 返回 0，否则 1。"""
    ok_all = True
    # 顺序执行四项检查，逐项记录结果
    for fn in (check_import, check_font, check_ffmpeg, check_edge_tts):
        ok = fn()
        ok_all = ok_all and ok
    # 汇总输出，便于一眼定位失败项
    for name, (ok, detail) in results.items():
        log.info("%s | %s | %s", "PASS" if ok else "FAIL", name, detail)
    log.info("环境自检结论: %s", "全部通过" if ok_all else "存在失败项，先修环境")
    return 0 if ok_all else 1


if __name__ == "__main__":
    sys.exit(main())
