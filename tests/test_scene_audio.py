# -*- coding: utf-8 -*-
"""阶段30：分场响度与底噪保护门单元测试（逐场LUFS/2-5kHz/底噪/跳变/受限增益/指标门）。"""
from __future__ import annotations

import json
import math
import struct
import wave

import pytest

from viralpipe import gates, scene_audio
from viralpipe.cli import main as cli_main


def _write_wav(path, seconds: float = 1.2, freq: float = 440.0, amp: float = 0.2,
               noise: float = 0.0, sr: int = 16000) -> str:
    """用标准库 wave 生成确定性正弦/噪声 wav 夹具。"""
    n = int(seconds * sr)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        buf = bytearray()
        for i in range(n):
            v = amp * math.sin(2.0 * math.pi * freq * i / sr)
            if noise > 0:
                # 确定性 LCG 噪声，避免 random 引入不可复现
                v += noise * (((i * 1103515245 + 12345) % 65536) / 32768.0 - 0.5)
            buf += struct.pack("<h", max(-32768, min(32767, int(v * 32767))))
        wf.writeframes(bytes(buf))
    return str(path)


def _row(name: str, lufs: float, floor: float = -85.0, harsh: float = -15.0,
         duration: float = 5.0) -> dict:
    """构造实测行夹具，供纯函数判定测试使用。"""
    return {"name": name, "duration_sec": duration, "lufs": lufs,
            "noise_floor_db": floor, "harsh_ratio_db": harsh}


# ===== 阈值与输入归一化 =====

def test_resolve_limits_default_and_override():
    lim = scene_audio.resolve_limits({"target_lufs": -16.0, "max_jump_db": 6.0})
    assert lim["target_lufs"] == -16.0
    assert lim["max_jump_db"] == 6.0
    assert lim["max_noise_floor_db"] == scene_audio.SCENE_LIMITS["max_noise_floor_db"]
    assert scene_audio.SCENE_LIMITS["target_lufs"] == -14.0  # 全局默认不被污染


@pytest.mark.parametrize("bad", [
    {"no_such_key": 1}, {"target_lufs": True}, {"target_lufs": 5.0},
    {"max_jump_db": 0.2}, {"warn_jump_db": 12.0}, {"warn_scene_deviation_lu": 9.0},
    {"warn_harsh_ratio_db": -5.0}, {"warn_noise_floor_db": -40.0},
    {"harsh_low_hz": 6000.0}, {"min_scene_sec": -1.0}, {"max_gain_up_db": float("nan")},
])
def test_resolve_limits_rejects_invalid(bad):
    with pytest.raises(ValueError):
        scene_audio.resolve_limits(bad)


def test_normalize_scenes_multi_files(tmp_path):
    a = _write_wav(tmp_path / "a.wav")
    b = _write_wav(tmp_path / "b.wav")
    norm = scene_audio.normalize_scenes([a, b])
    assert [s["name"] for s in norm] == ["a.wav", "b.wav"]
    assert all(s["start"] is None and s["end"] is None for s in norm)


def test_normalize_scenes_single_file_windows(tmp_path):
    a = _write_wav(tmp_path / "whole.wav", seconds=6.0)
    # 时长列表自动首尾相接
    by_dur = scene_audio.normalize_scenes([2.0, 3.0], single_file=a)
    assert [(s["start"], s["end"]) for s in by_dur] == [(0.0, 2.0), (2.0, 5.0)]
    # [start, end] 与 dict 混用
    by_pair = scene_audio.normalize_scenes([[0.0, 2.0], {"name": "尾", "start": 2.0, "end": 5.0}],
                                           single_file=a)
    assert [s["name"] for s in by_pair] == ["whole_00", "尾"]
    assert by_pair[1]["end"] == 5.0


def test_normalize_scenes_rejects_bad_windows(tmp_path):
    a = _write_wav(tmp_path / "whole.wav", seconds=6.0)
    with pytest.raises(ValueError):
        scene_audio.normalize_scenes([])
    with pytest.raises(ValueError):
        scene_audio.normalize_scenes([[0.0, 3.0], [2.0, 5.0]], single_file=a)  # 重叠
    with pytest.raises(ValueError):
        scene_audio.normalize_scenes([[0.0, -1.0]], single_file=a)
    with pytest.raises(ValueError):
        scene_audio.normalize_scenes([tmp_path / "missing.wav"])
    with pytest.raises(ValueError):
        scene_audio.normalize_scenes([{"start": 0.0, "end": 1.0}], single_file=tmp_path / "missing.wav")


# ===== 纯函数：解析、频谱、增益规划与判定 =====

def test_to_db_and_parse_loudnorm():
    assert scene_audio._to_db(0.0) == -120.0
    assert scene_audio._to_db(1.0) == 0.0
    assert abs(scene_audio._to_db(0.1) + 20.0) < 1e-6
    out = '{\n "input_i" : "-14.79",\n "input_tp" : "-1.75",\n "input_lra" : "2.10",\n "input_thresh" : "-24.50"\n}'
    parsed = scene_audio._parse_loudnorm("noise\n" + out + "\n")
    assert parsed == {"input_i": -14.79, "input_tp": -1.75,
                      "input_lra": 2.10, "input_thresh": -24.50}
    assert scene_audio._parse_loudnorm("no json here") == {}


def test_analyze_band_and_floor_distinguishes_tone_and_noise():
    import array
    sr = 16000
    tone = array.array("h", [int(0.2 * 32767 * math.sin(2 * math.pi * 440 * i / sr))
                             for i in range(sr)])
    hi = array.array("h", [int(0.2 * 32767 * math.sin(2 * math.pi * 3500 * i / sr))
                           for i in range(sr)])
    a = scene_audio._analyze_band_and_floor(tone, sr, scene_audio.resolve_limits())
    b = scene_audio._analyze_band_and_floor(hi, sr, scene_audio.resolve_limits())
    assert a["harsh_ratio_db"] is not None and b["harsh_ratio_db"] is not None
    assert b["harsh_ratio_db"] > a["harsh_ratio_db"] + 20.0  # 3.5kHz 高频能量显著更高
    # 连续纯音没有静音段：底噪显式记不可测，绝不把语音电平误报成底噪
    assert a["noise_floor_db"] is None and a["noise_floor_status"] == "no_silence"
    # 末尾 0.5s 低幅白噪声作为静音段：底噪可测且落在 -50dBFS 以下
    import random
    rng = random.Random(42)
    padded = array.array("h", list(tone) + [int(rng.uniform(-40, 40)) for _ in range(sr // 2)])
    c = scene_audio._analyze_band_and_floor(padded, sr, scene_audio.resolve_limits())
    assert c["noise_floor_status"] == "measured" and c["noise_floor_db"] is not None
    assert c["noise_floor_db"] < -45.0
    assert scene_audio._analyze_band_and_floor(array.array("h"), sr,
                                               scene_audio.resolve_limits())["active_frames"] == 0


def test_plan_scene_gains_noise_protection_and_cap():
    lim = scene_audio.resolve_limits({"max_gain_up_db": 6.0, "max_noise_floor_db": -42.0,
                                      "noise_margin_db": 1.0})
    rows = [
        _row("need_up", -20.0, floor=-45.0),   # 需要 +6，但底噪只允许 +2（-45→-43 不超 -43）
        _row("cap_up", -21.0, floor=-80.0),    # 需 +7，底噪充足但受 max_gain_up_db=6 截断
        _row("need_down", -8.0, floor=-80.0),  # 需要 -6 压低
        _row("unmeasurable", None, floor=-80.0),
    ]
    plan = {p["name"]: p for p in scene_audio.plan_scene_gains(rows, lim)}
    assert plan["need_up"]["clamped_by"] == "noise_floor_protection"
    assert plan["need_up"]["planned_gain_db"] == 2.0
    assert plan["need_up"]["projected_noise_floor_db"] == -43.0
    assert plan["cap_up"]["clamped_by"] == "max_gain_up_db"
    assert plan["cap_up"]["planned_gain_db"] == 6.0
    assert plan["need_down"]["planned_gain_db"] == -6.0
    assert plan["unmeasurable"]["clamped_by"] == "loudness_unmeasurable"


def test_findings_codes_errors_and_warnings():
    lim = scene_audio.resolve_limits()
    rows = [
        _row("too_quiet", -21.0),        # deviation 7 LU → error + cap warn
        _row("jump_target", -16.5),      # 2.5 LU → warn deviation
        _row("harsh", -14.0, harsh=-7.0),  # 2-5k 超硬线
        _row("short", -14.0, duration=0.1),
        _row("no_lufs", None),
        _row("noisy", -14.0, floor=-35.0),
    ]
    plan = scene_audio.plan_scene_gains(rows, lim)
    jumps = [{"from": "too_quiet", "to": "jump_target", "jump_db": 10.0},
             {"from": "jump_target", "to": "harsh", "jump_db": 6.0}]
    errors, warnings = scene_audio._findings(rows, jumps, plan, lim)
    ec = {e["code"] for e in errors}
    wc = {w["code"] for w in warnings}
    assert {"scene_too_short", "scene_loudness_unmeasurable", "scene_deviation_high",
            "scene_jump_high", "scene_harsh_high", "scene_noise_floor_high"} <= ec
    assert {"scene_deviation_warn", "scene_jump_warn", "scene_gain_capped"} <= wc
    # 所有错误码必须在指标门根因目录登记
    for code in ec | wc:
        assert code in gates.CODE_CATALOG
        assert gates.classify_failure(code)["category"] == "scene_audio"


# ===== 端到端（真实 ffmpeg 测量） =====

def test_check_scene_audio_real_files_pass_and_jump(tmp_path):
    a = _write_wav(tmp_path / "s0.wav", seconds=1.2, amp=0.20)
    b = _write_wav(tmp_path / "s1.wav", seconds=1.2, amp=0.20)
    rec = scene_audio.check_scene_audio([a, b])
    assert rec["schema"] == scene_audio.SCENE_AUDIO_SCHEMA
    assert rec["scene_count"] == 2 and rec["measured_count"] == 2
    assert rec["ok"] and rec["all_ok"]
    assert rec["jumps"][0]["jump_db"] < 1.0
    assert len(rec["gain_plan"]) == 2
    assert "PASS" in scene_audio.format_report(rec)

    # 第三场音量骤降 12dB → 检出相邻跳变超硬线
    c = _write_wav(tmp_path / "s2.wav", seconds=1.2, amp=0.05)
    rec2 = scene_audio.check_scene_audio([a, c])
    assert not rec2["ok"]
    assert any(e["code"] == "scene_jump_high" for e in rec2["errors"])
    assert "scene_jump_high" in [e["code"] for e in rec2["errors"]]


def test_run_scene_audio_qc_single_file_windows(tmp_path):
    a = _write_wav(tmp_path / "whole.wav", seconds=4.0, amp=0.20)
    rec = scene_audio.run_scene_audio_qc(single_file=a, scenes=[2.0, 2.0])
    assert rec["scene_count"] == 2 and rec["measured_count"] == 2
    assert rec["ok"]
    with pytest.raises(ValueError):
        scene_audio.run_scene_audio_qc()  # 未提供 files / single_file
    with pytest.raises(ValueError):
        scene_audio.run_scene_audio_qc(single_file=a, scenes="[not-json")


def test_real_noise_floor_and_gain_protection(tmp_path):
    """真实解码：抬高底噪的对话停顿应触发底噪警告并把增益截断，宁留音量差。"""
    sr, total = 16000, 16000 * 4
    path = tmp_path / "noisy_gaps.wav"
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        buf = bytearray()
        for i in range(total):
            speech = 0.18 * math.sin(2 * math.pi * 440 * i / sr) if (i // sr) % 2 == 0 else 0.0
            noise = 0.007 * ((i * 1103515245 + 12345) % 65536 / 32768.0 - 0.5)
            buf += struct.pack("<h", max(-32768, min(32767, int((speech + noise) * 32767))))
        wf.writeframes(bytes(buf))
    rec = scene_audio.check_scene_audio([path])
    assert rec["scenes"][0]["noise_floor_status"] == "measured"
    assert rec["scenes"][0]["noise_floor_db"] > -48.0
    wc = {w["code"] for w in rec["warnings"]}
    assert "scene_noise_floor_warn" in wc and "scene_gain_limited_by_noise" in wc
    plan = rec["gain_plan"][0]
    assert plan["clamped_by"] == "noise_floor_protection"
    assert plan["projected_noise_floor_db"] <= -43.0 + 1e-6  # 保护线 -42 再留 1dB 余量


def test_dump_report_text_and_json(tmp_path):
    a = _write_wav(tmp_path / "s0.wav", seconds=1.2, amp=0.20)
    rec = scene_audio.check_scene_audio([a])
    j = scene_audio.dump_report(rec, tmp_path / "out.json", as_json=True)
    t = scene_audio.dump_report(rec, tmp_path / "out.txt")
    assert json.loads(j.read_text(encoding="utf-8"))["schema"] == scene_audio.SCENE_AUDIO_SCHEMA
    assert "结论: PASS" in t.read_text(encoding="utf-8")


# ===== CLI 与统一指标门集成 =====

def test_cli_scene_audio_qc_exit_codes(tmp_path, capsys):
    a = _write_wav(tmp_path / "s0.wav", seconds=1.2, amp=0.20)
    b = _write_wav(tmp_path / "s1.wav", seconds=1.2, amp=0.20)
    c = _write_wav(tmp_path / "s2.wav", seconds=1.2, amp=0.03)
    out = tmp_path / "receipt.json"
    assert cli_main(["scene-audio-qc", "--files", a, b, "--out", str(out)]) == 0
    assert json.loads(out.read_text(encoding="utf-8"))["ok"]
    assert cli_main(["scene-audio-qc", "--files", a, c]) == 1
    assert cli_main(["scene-audio-qc", "--files", str(tmp_path / "missing.wav")]) == 2
    assert cli_main(["scene-audio-qc", "--files", a, "--max-jump-db", "0.01"]) == 2


def test_gates_integration_scene_audio(tmp_path):
    a = _write_wav(tmp_path / "s0.wav", seconds=1.2, amp=0.20)
    rec = gates.run_gate(scene_files=[a])
    assert rec["ok"]
    assert any(s["name"] == "scene_audio" and s["ok"] for s in rec["stages"])
    c = _write_wav(tmp_path / "s2.wav", seconds=1.2, amp=0.03)
    bad = gates.run_gate(scene_files=[a, c])
    assert not bad["ok"]
    cats = [d["category"] for d in bad["decisions"]]
    assert "scene_audio" in cats
    assert bad["summary"]["unknown_code_count"] == 0
