# -*- coding: utf-8 -*-
"""阶段26：真口型时序自然度与音字同步的单元测试。"""
import numpy as np
import pytest

from viralpipe import lipsync as LS
from viralpipe import video as V


def test_new_temporal_options_validation():
    """新增时序参数合法值通过，非法值明确报 ValueError。"""
    o = LS.resolve_lipsync_options({"recurrent": False, "temporal_smooth": 0.6, "mel_interp": False})
    assert o["recurrent"] is False and o["temporal_smooth"] == 0.6 and o["mel_interp"] is False
    d = LS.resolve_lipsync_options()
    assert d["recurrent"] is False and d["temporal_smooth"] == 0.45 and d["mel_interp"] is True
    with pytest.raises(ValueError):
        LS.resolve_lipsync_options({"temporal_smooth": 1.2})
    with pytest.raises(ValueError):
        LS.resolve_lipsync_options({"recurrent": "yes"})


def test_mel_windows_interp_smooth_and_shape():
    """浮点插值取窗：相邻窗口起点按 80/fps 匀速推进，首尾不越界。"""
    mel = np.linspace(-4.0, 4.0, 80 * 100, dtype=np.float32).reshape(80, 100)
    chunks = LS.mel_windows(mel, fps=24, step=16, interp=True)
    assert len(chunks) > 20
    assert all(c.shape == (80, 16) for c in chunks)
    # 线性 mel 下相邻窗口的均值应平滑单调推进（无整数取整的 3/3/4 阶梯跳变）
    means = np.array([float(c.mean()) for c in chunks])
    diffs = np.diff(means)
    assert diffs.min() > 0 and (diffs.max() - diffs.min()) < 0.02
    plain = LS.mel_windows(mel, fps=24, step=16, interp=False)
    assert len(plain) == len(chunks)


def test_zero_phase_smooth_reduces_jitter_without_delay():
    """双向平滑抑制帧间抖动，且不移动脉冲峰值时刻（零相位）。"""
    arr = np.zeros((15, 4, 4, 3), dtype=np.float32)
    # 交替明暗 + 中心脉冲
    for i in range(15):
        arr[i] = 10.0 if i % 2 == 0 else 0.0
    arr[7] = 255.0
    sm = LS._zero_phase_smooth(arr, 0.45)
    jitter_before = float(np.mean(np.abs(np.diff(arr, axis=0))))
    jitter_after = float(np.mean(np.abs(np.diff(sm, axis=0))))
    assert jitter_after < jitter_before * 0.7
    assert int(np.argmax(sm[:, 0, 0, 0])) == 7  # 峰值不移位


def test_speech_bounds_and_type_k_alignment(tmp_path):
    """实测发声区间驱动字幕起止：静音段不显字，发声区间线性推进。"""
    import wave
    sr = 16000
    samples = np.zeros(sr * 3, dtype=np.float32)
    samples[int(0.5 * sr):int(2.5 * sr)] = 0.2 * np.sin(np.linspace(0, 200 * np.pi, sr * 2))
    wav = tmp_path / "speech.wav"
    with wave.open(str(wav), "wb") as wf:
        wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(sr)
        wf.writeframes((samples * 32767).astype(np.int16).tobytes())
    bounds = V.speech_bounds(wav)
    assert bounds is not None
    assert 0.45 <= bounds[0] <= 0.55 and 2.45 <= bounds[1] <= 2.55
    text = "一二三四五六七八九十"
    assert V.type_k(0.4, 0.0, 3.0, text, speech=bounds) == 0
    assert V.type_k(1.5, 0.0, 3.0, text, speech=bounds) == 5
    assert V.type_k(2.6, 0.0, 3.0, text, speech=bounds) == len(text)


def test_mouth_sync_metrics_structure(tmp_path):
    """唇音客观指标返回完整字段（相关性/延迟/抖动）。"""
    import subprocess
    from pathlib import Path
    import imageio_ffmpeg
    ff = imageio_ffmpeg.get_ffmpeg_exe()
    v, a = tmp_path / "v.mp4", tmp_path / "a.wav"
    subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "color=c=white:s=512x512:r=12:d=1",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", str(v)], check=True)
    subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "sine=f=440:d=1",
                    "-ar", "16000", str(a)], check=True)
    m = LS.mouth_sync_metrics(v, a, fps=12)
    assert m["ok"] is True
    assert set(("corr", "lag_frames", "motion")).issubset(m)
