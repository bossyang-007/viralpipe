# -*- coding: utf-8 -*-
"""老杨音色模块单元测试：mock 掉真实推理与 ffmpeg，只验证编排逻辑。

覆盖率目标：
- check_env 五项自检汇总（ready = all）
- synth 命令组装（ASCII 路径 / stub 注入 / --disable-wetext-processing / 帧上限）
- synth 失败重试与明确报错
- synth_batch 断点续传（已锁定段跳过）、配置写回（voice_engine=laoyang / 本地复用）
- 逐行注释 + 多日志，禁用 os 做文件操作
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from viralpipe import voice_clone as vc


class _FakeProc:
    """假的 subprocess 完成对象：只提供 returncode/stderr 两字段。"""
    def __init__(self, rc: int = 0, stderr: str = ""):
        self.returncode = rc  # 退出码
        self.stderr = stderr  # ffmpeg 读时长时解析用


def test_voice_constants():
    """音色标识与展示名固定，供配置与 UI 统一引用。"""
    assert vc.VOICE_LAOYANG == "laoyang"
    assert vc.LAOYANG_LABEL == "老杨"


def test_check_env_returns_all_five_keys(monkeypatch):
    """自检返回五项布尔 + ready 汇总，缺一不可。"""
    # mock 两个目录检查：全部通过
    monkeypatch.setattr(vc, "model_dir", lambda: Path("C:/fake/models"))
    monkeypatch.setattr(vc, "prompt_wav", lambda: Path("C:/fake/models/laoyang_ref.wav"))
    # mock Path.exists：让模型子目录/参考音频都存在
    monkeypatch.setattr(Path, "exists", lambda self: True)
    r = vc.check_env()
    # 五个键齐全
    for k in ("onnxruntime", "model_dir", "prompt", "ascii_path", "runtime", "ready"):
        assert k in r
    # ready 必须是所有子项的与（onnxruntime 本机真实已装 → True）
    assert r["ready"] == all([r["onnxruntime"], r["model_dir"], r["prompt"],
                              r["ascii_path"], r["runtime"]])


def test_check_env_detects_non_ascii_path(monkeypatch):
    """中文模型路径必须被 ascii_path 判 False（sentencepiece 中文路径坑）。"""
    monkeypatch.setattr(vc, "model_dir", lambda: Path("D:/abb/教程视频制作神器/models"))
    monkeypatch.setattr(vc, "prompt_wav", lambda: Path("D:/abb/教程视频制作神器/models/ref.wav"))
    r = vc.check_env()
    assert r["ascii_path"] is False
    assert r["ready"] is False


def test_synth_builds_correct_command(monkeypatch, tmp_path):
    """synth 命令含 ASCII 路径 / stub 注入 / 关 WeText / 帧上限。"""
    captured = {}
    # mock 自检通过
    monkeypatch.setattr(vc, "check_env", lambda: {"ready": True})
    # mock 运行时目录：返回 ASCII 临时路径
    rt = tmp_path / "runtime"
    rt.mkdir()
    monkeypatch.setattr(vc, "_runtime_dir", lambda: rt)
    # mock 模型与参考音频（ASCII）
    monkeypatch.setattr(vc, "model_dir", lambda: Path("C:/fake/models"))
    monkeypatch.setattr(vc, "prompt_wav", lambda: Path("C:/fake/models/ref.wav"))
    # mock subprocess.run：记录命令与 cwd，写出假 wav
    def fake_run(cmd, cwd=None, env=None):
        captured["cmd"] = cmd
        captured["cwd"] = cwd
        captured["stub"] = env.get("PYTHONPATH", "") if env else ""
        # 从命令里取 --output-audio-path 写假音频（>2000B）
        out = Path(cmd[cmd.index("--output-audio-path") + 1])
        out.write_bytes(b"x" * 3000)
        return _FakeProc(0)
    monkeypatch.setattr(subprocess, "run", fake_run)
    # 执行
    out = vc.synth("测试文本", tmp_path / "out.wav", max_frames=123)
    # 断言：输出文件生成
    assert out.exists() and out.stat().st_size > 2000
    cmd = captured["cmd"]
    # 断言：关键参数齐全
    assert "--disable-wetext-processing" in cmd
    assert cmd[cmd.index("--max-new-frames") + 1] == "123"
    # Path 在 Windows 会把 / 规范化成 \，断言用 Path 比较避免平台差异
    assert Path(cmd[cmd.index("--model-dir") + 1]) == Path("C:/fake/models")
    assert Path(cmd[cmd.index("--prompt-audio-path") + 1]) == Path("C:/fake/models/ref.wav")
    # 断言：stub 注入 PYTHONPATH
    assert "stubs" in captured["stub"]
    # 断言：文本写入 ASCII 临时文件
    text_file = Path(cmd[cmd.index("--text-file") + 1])
    assert text_file.read_text(encoding="utf-8") == "测试文本"


def test_synth_retries_then_raises(monkeypatch, tmp_path):
    """推理连续失败时按 tries 次数重试，最终抛 RuntimeError。"""
    monkeypatch.setattr(vc, "check_env", lambda: {"ready": True})
    rt = tmp_path / "runtime"
    rt.mkdir()
    monkeypatch.setattr(vc, "_runtime_dir", lambda: rt)
    monkeypatch.setattr(vc, "model_dir", lambda: Path("C:/fake/models"))
    monkeypatch.setattr(vc, "prompt_wav", lambda: Path("C:/fake/models/ref.wav"))
    calls = []
    def fake_run(cmd, cwd=None, env=None):
        calls.append(1)  # 记录调用次数
        return _FakeProc(1)  # 永远失败
    monkeypatch.setattr(subprocess, "run", fake_run)
    # tries=3 → 应调用 3 次后抛错
    with pytest.raises(RuntimeError, match="老杨音色合成失败"):
        vc.synth("测试", tmp_path / "out.wav", tries=3)
    assert len(calls) == 3


def test_synth_batch_skips_locked_and_writes_config(monkeypatch, tmp_path):
    """批量合成：已锁定段跳过，配置写回 laoyang + 本地复用 + duration 反推。"""
    # 构造配置：2 段旁白
    cfg = {"segments": [
        {"narration": "第一段旁白", "subtitle": "第一段"},
        {"narration": "第二段旁白", "subtitle": "第二段"},
    ]}
    cfg_path = tmp_path / "video_config.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    # 音频目录：预置第 0 段已锁定（>2000B），第 1 段待合成
    audio_dir = tmp_path / "videos/audio"
    audio_dir.mkdir(parents=True)
    (audio_dir / "seg_vp_00.mp3").write_bytes(b"x" * 3000)
    # mock synth：只应被调用一次（第 1 段）
    synth_calls = []
    def fake_synth(text, out, **kw):
        synth_calls.append(text)
        Path(out).write_bytes(b"y" * 3000)  # 假 wav
        return Path(out)
    monkeypatch.setattr(vc, "synth", fake_synth)
    # mock wav→mp3：直接写假 mp3
    monkeypatch.setattr(vc, "_wav_to_mp3", lambda wav, mp3: mp3.write_bytes(b"z" * 3000))
    # mock 时长读取：固定 5.0 秒
    monkeypatch.setattr(vc, "_audio_duration", lambda p: 5.0)
    # 执行
    vc.synth_batch(cfg_path, prefix="vp")
    # 断言：只合成第 1 段（第 0 段跳过）
    assert synth_calls == ["第二段旁白"]
    # 读回配置断言
    out_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert out_cfg["voice_engine"] == "laoyang"
    assert out_cfg["voice_reuse_local"] is True
    assert out_cfg["audio_prefix"] == "vp"
    # duration = 实测 5.0 + 0.8 缓冲
    assert out_cfg["segments"][0]["duration"] == 5.8
    assert out_cfg["segments"][1]["narration_sec"] == 5.0
