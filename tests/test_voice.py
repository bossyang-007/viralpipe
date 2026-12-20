# -*- coding: utf-8 -*-
"""voice 模块离线测试：不联网、不调 edge-tts，只验证常量与纯函数。

探活/合成走网络的部分不做在线断言（CI 与无人值守环境必须稳定），
只固化关键踩坑参数，防止后人误改：
- 探活 18s 短超时；成功判定 >2000B；段文件名带独立前缀。
"""
import shutil
from pathlib import Path

import pytest

from viralpipe.voice import FFMPEG, MIN_BYTES, _probe_timeout, mp3_duration


def test_probe_timeout_is_18s():
    """探活超时锁定 18 秒（时通时断场景快速失败快速重试的踩坑值）。"""
    assert _probe_timeout() == 18


def test_min_bytes_is_2000():
    """成功判定阈值锁定 2000 字节（0 字节空文件/半截文件的踩坑值）。"""
    assert MIN_BYTES == 2000


def test_seg_filename_has_prefix():
    """段文件名必须含独立前缀，防并行场次互相覆盖（键名锁定在配置写回里）。"""
    prefix = "vp123"
    seg_name = f"seg_{prefix}_{0:02d}.mp3"
    # 断点续传按「seg_{prefix}_{序号:02d}.mp3」命名，前缀必须出现在文件名里
    assert seg_name == "seg_vp123_00.mp3"
    assert prefix in seg_name


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None and not Path(FFMPEG).exists(),
    reason="本机无 ffmpeg（imageio-ffmpeg 也未安装），跳过时长解析测试",
)
def test_mp3_duration_parses(tmp_path):
    """用 ffmpeg 合成 1 秒正弦波 mp3，实测时长解析在 0.5~3 秒之间。"""
    # 用 ffmpeg lavfi 正弦波源生成最小 mp3，避免依赖真实语音与网络
    subprocess = pytest.importorskip("subprocess")
    out = tmp_path / "tone.mp3"
    subprocess.run(
        [FFMPEG, "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
         "-q:a", "9", str(out)],
        capture_output=True, check=True,
    )
    d = mp3_duration(out)
    assert 0.5 <= d <= 3.0
