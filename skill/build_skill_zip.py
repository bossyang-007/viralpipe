# -*- coding: utf-8 -*-
"""技能发布包打包脚本：把 viralpipe 技能压成平台可上传的 zip（≤3MB）。

平台要求（2026-12-20 发布页截图）：仅支持 zip，大小不超过 3MB，开包自动解析生成技能ID。
包结构约定：zip 内含 viralpipe/ 目录，SKILL.md 位于该目录根（与 WorkBuddy 技能目录布局一致）。
规范：只用 pathlib/zipfile，禁用 os 库；打包后打印文件清单与体积便于核对。
"""
import zipfile
from pathlib import Path

# 技能源目录（仓库内的 skill/ 为唯一真源，用户技能目录由它同步而来）
SRC = Path(r"D:\abb\教程视频制作神器\viralpipe\skill")
# 输出 zip 路径（带日期，便于区分版本）
OUT = Path(r"D:\abb\教程视频制作神器\viralpipe-skill-20261220.zip")


def main() -> None:
    """递归打包 SRC 下全部文件，arcname 统一加 viralpipe/ 前缀。"""
    # 打包脚本自身不进包（平台只认技能文件，保持包内干净）
    files = sorted(p for p in SRC.rglob("*") if p.is_file() and p.name != "build_skill_zip.py")
    with zipfile.ZipFile(OUT, "w", zipfile.ZIP_DEFLATED) as z:
        for p in files:
            arc = "viralpipe/" + p.relative_to(SRC).as_posix()  # 包内路径固定以 viralpipe/ 开头
            z.write(p, arc)
    # 核对输出：清单 + 总大小，确认满足平台 3MB 限制
    with zipfile.ZipFile(OUT) as z:
        for info in z.infolist():
            print(f"{info.file_size:>8}B  {info.filename}")
    size = OUT.stat().st_size
    print(f"---\n{OUT}\n总大小: {size}B ({size / 1024:.1f} KB)，限制 3MB: {'满足' if size < 3 * 1024 * 1024 else '超限!'}")


if __name__ == "__main__":
    main()
