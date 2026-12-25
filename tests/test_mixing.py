# -*- coding: utf-8 -*-
"""mixing 模块测试：配乐闪避混音 + 成品回测回执（阶段 18）。

覆盖：
- 混音参数解析与校验（默认值 / 显式覆盖 / 未知键 / 越界 / 非法类型）；
- 滤镜图拼装（闪避开/关、ratio=1 退化、淡入淡出、静态支路不产生未绑定标签）；
- 混音渲染（时长对齐旁白 / 循环铺满 / 不循环提前断掉警告 / 超短配乐警告 / 响度偏移告警）；
- 闪避有效性（同素材开闪避的成品在说话段能量明显低于关闭闪避）；
- 响度归一联动（normalize=True 成品落进 -14 LUFS 窗口且回执带 loudness_receipt）；
- 错误分支（文件缺失 / 路径冲突 / 输出格式不支持）与报告渲染；
- CLI 退出码契约（0 合格 / 1 不合格 / 2 参数错）。
"""
import array
import json
import math
import wave

import pytest

import viralpipe.mixing as MX
from viralpipe.cli import main as cli_main
from viralpipe.narration import _decode_pcm


def _write_tone(path, seconds=1.0, freq=300, amp=0.2, sr=16000, silent=False):
    """合成 16bit 单声道正弦 wav：silent=True 时写全零采样（测静音分支）。"""
    frames = array.array("h")  # 16bit 采样缓冲
    for i in range(int(sr * seconds)):  # 逐采样生成
        if silent:  # 静音夹具
            frames.append(0)
        else:  # 正弦波
            val = amp * math.sin(2 * math.pi * freq * i / sr)
            frames.append(max(-32767, min(32767, int(val * 32767))))
    with wave.open(str(path), "wb") as w:  # 标准库写 wav
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(frames.tobytes())
    return path


def _rms(path, start_sec=0.2, end_sec=0.8):
    """取成品某段（秒）算 RMS 能量，作为「配乐是否被压下去」的代理指标。"""
    samples, sr = _decode_pcm(path)  # 解码为 16k 单声道
    seg = samples[int(start_sec * sr): int(end_sec * sr)]  # 截取稳态段，避开淡入
    assert seg, "截取段为空"
    return (sum(int(x) * int(x) for x in seg) / len(seg)) ** 0.5


# ---------- 参数解析与校验 ----------

def test_resolve_options_defaults_and_overrides():
    """默认参数齐全；显式覆盖优先，None 值被忽略。"""
    opts = MX.resolve_mix_options()
    assert opts["bgm_gain_db"] == -18.0 and opts["duck_ratio"] == 6.0
    assert opts["fade_in_sec"] == 0.5 and opts["fade_out_sec"] == 1.5
    o2 = MX.resolve_mix_options({"bgm_gain_db": -12.0, "duck_ratio": None})
    assert o2["bgm_gain_db"] == -12.0 and o2["duck_ratio"] == 6.0
    assert MX.MIX_DEFAULTS["bgm_gain_db"] == -18.0  # 默认常量不被调用方污染


@pytest.mark.parametrize("bad", [
    {"nope": 1},                 # 未知键
    {"bgm_gain_db": 3.0},        # 不允许把配乐推大声
    {"duck_ratio": 0.5},         # 压缩比下限 1
    {"fade_in_sec": -0.1},       # 负淡入
    {"max_lufs_shift_lu": 0.0},  # 告警线必须为正
    {"duck_ratio": "abc"},       # 非法类型
])
def test_resolve_options_rejects_bad(bad):
    """未知键/越界/非法类型一律 ValueError，不静默回退。"""
    with pytest.raises(ValueError):
        MX.resolve_mix_options(bad)


# ---------- 滤镜图拼装 ----------

def test_filter_graph_duck_and_static():
    """闪避开启时含 sidechaincompress 与 asplit；关闭或 ratio=1 时不出现侧链且不残留 [sc] 标签。"""
    opts = MX.resolve_mix_options()
    g = MX.build_filter_graph(opts, 3.0, duck=True)
    assert "sidechaincompress" in g and "asplit=2[vo][sc]" in g
    assert "amix=inputs=2:duration=first:normalize=0[out]" in g
    g_off = MX.build_filter_graph(opts, 3.0, duck=False)
    assert "sidechaincompress" not in g_off and "[sc]" not in g_off
    opts_flat = MX.resolve_mix_options({"duck_ratio": 1.0})  # ratio=1 等价于不压缩
    g_flat = MX.build_filter_graph(opts_flat, 3.0, duck=True)
    assert "sidechaincompress" not in g_flat and "[sc]" not in g_flat


def test_filter_graph_fades_and_trim():
    """配乐支路带截齐、增益、淡入淡出；关闭淡入淡出后不再出现 afade。"""
    opts = MX.resolve_mix_options({"bgm_gain_db": -20.0})
    g = MX.build_filter_graph(opts, 4.0, duck=False)
    assert "volume=-20.0dB" in g and "atrim=0:4.000" in g and "asetpts=PTS-STARTPTS" in g
    assert "afade=t=in:st=0:d=0.500" in g and "afade=t=out:st=2.500:d=1.500" in g
    opts_no = MX.resolve_mix_options({"fade_in_sec": 0.0, "fade_out_sec": 0.0})
    g_no = MX.build_filter_graph(opts_no, 4.0, duck=False)
    assert "afade" not in g_no


# ---------- 混音渲染与回执 ----------

def test_mix_basic_loop_and_receipt(tmp_path):
    """配乐短于旁白自动循环铺满：成品时长对齐旁白，回执字段齐全且 PASS。"""
    voice = _write_tone(tmp_path / "voice.wav", seconds=3.0, freq=300, amp=0.2)
    bgm = _write_tone(tmp_path / "bgm.wav", seconds=1.2, freq=800, amp=0.25)
    dst = tmp_path / "out.wav"
    rec = MX.mix_file(voice, bgm, dst, options={"fade_in_sec": 0.0, "fade_out_sec": 0.0})
    assert rec["ok"] and rec["schema"] == MX.MIX_SCHEMA and rec["kind"] == "mix"
    assert rec["looped"] is True and rec["duck"]["enabled"] is True
    assert abs(rec["durations"]["output_sec"] - 3.0) <= 0.15
    assert rec["checks"]["duration_ok"] and rec["checks"]["not_silent"]
    assert dst.exists() and dst.stat().st_size > 0
    assert rec["output"]["lufs"] is not None and rec["lufs_shift"] is not None
    assert "sidechaincompress" in rec["filter_graph"]


def test_mix_duck_reduces_bgm_energy(tmp_path):
    """闪避有效性：同一素材开闪避，说话段成品 RMS 明显低于静态铺底（配乐被压下去）。"""
    voice = _write_tone(tmp_path / "voice.wav", seconds=2.0, freq=300, amp=0.25)
    bgm = _write_tone(tmp_path / "bgm.wav", seconds=2.0, freq=900, amp=0.25)
    opts = {"bgm_gain_db": 0.0, "fade_in_sec": 0.0, "fade_out_sec": 0.0}  # 配乐拉到最大电平，差异才显眼
    r_duck = MX.mix_file(voice, bgm, tmp_path / "duck.wav", options=opts)
    r_flat = MX.mix_file(voice, bgm, tmp_path / "flat.wav", options=opts, duck=False)
    assert r_duck["ok"] and r_flat["ok"]
    assert r_duck["duck"]["enabled"] is True and r_flat["duck"]["enabled"] is False
    assert _rms(tmp_path / "duck.wav") < _rms(tmp_path / "flat.wav") * 0.9  # 至少压低一成能量


def test_mix_warns_bgm_too_loud(tmp_path):
    """配乐拉满且不闪避：响度偏移超告警线，回执给 bgm_too_loud 警告但不判 FAIL。"""
    voice = _write_tone(tmp_path / "voice.wav", seconds=2.0, freq=300, amp=0.2)
    bgm = _write_tone(tmp_path / "bgm.wav", seconds=2.0, freq=900, amp=0.25)
    rec = MX.mix_file(voice, bgm, tmp_path / "out.wav",
                      options={"bgm_gain_db": 0.0, "duck_ratio": 1.0, "max_lufs_shift_lu": 0.5})
    assert rec["ok"] is True  # 警告不阻断
    assert any(w["code"] == "bgm_too_loud" for w in rec["warnings"])
    assert abs(rec["lufs_shift"]) > 0.5


def test_mix_warns_short_bgm_and_no_loop(tmp_path):
    """超短配乐（<1s）循环给 bgm_very_short 警告；关闭循环配乐提前断掉给 bgm_ends_early 警告。"""
    voice = _write_tone(tmp_path / "voice.wav", seconds=2.0, freq=300, amp=0.2)
    short_bgm = _write_tone(tmp_path / "short.wav", seconds=0.4, freq=900, amp=0.2)
    rec1 = MX.mix_file(voice, short_bgm, tmp_path / "o1.wav")
    assert any(w["code"] == "bgm_very_short" for w in rec1["warnings"])
    # 关闭循环：配乐 1.2s 短于旁白 2.0s，配乐放完即止 → 给 bgm_ends_early 警告
    bgm = _write_tone(tmp_path / "b.wav", seconds=1.2, freq=900, amp=0.2)
    rec2 = MX.mix_file(voice, bgm, tmp_path / "o2.wav", loop=False)
    assert rec2["looped"] is False
    assert any(w["code"] == "bgm_ends_early" for w in rec2["warnings"])
    assert rec2["ok"] is True  # 提前断开只是警告不阻断


def test_mix_normalize_engages_loudness_closure(tmp_path):
    """normalize=True：成品落进 -14 LUFS±1 窗口，回执带 loudness_receipt 且 loudness_ok=True。"""
    voice = _write_tone(tmp_path / "voice.wav", seconds=2.5, freq=300, amp=0.2)
    bgm = _write_tone(tmp_path / "bgm.wav", seconds=1.0, freq=800, amp=0.2)
    dst = tmp_path / "out.mp3"  # 顺带覆盖 mp3 有损编码路径
    rec = MX.mix_file(voice, bgm, dst, normalize=True)
    assert rec["ok"] and rec["checks"]["loudness_ok"] is True
    lr = rec["loudness_receipt"]
    assert lr["ok"] is True and lr["output"]["lufs"] == pytest.approx(-14.0, abs=1.0)
    assert dst.exists() and dst.stat().st_size > 0


def test_mix_errors(tmp_path):
    """缺失文件 / 路径冲突 / 不支持的输出格式 一律 ValueError。"""
    voice = _write_tone(tmp_path / "voice.wav", seconds=1.0)
    bgm = _write_tone(tmp_path / "bgm.wav", seconds=1.0)
    with pytest.raises(ValueError, match="旁白音频不存在"):
        MX.mix_file(tmp_path / "no.wav", bgm, tmp_path / "o.wav")
    with pytest.raises(ValueError, match="配乐音频不存在"):
        MX.mix_file(voice, tmp_path / "no.wav", tmp_path / "o.wav")
    with pytest.raises(ValueError, match="不能与旁白或配乐相同"):
        MX.mix_file(voice, bgm, voice)
    with pytest.raises(ValueError, match="不支持的输出格式"):
        MX.mix_file(voice, bgm, tmp_path / "o.ogg")


def test_mix_silent_output_fails(tmp_path):
    """旁白与配乐都是静音：成品不可测响度，判 FAIL 并给出 output_unmeasurable。"""
    voice = _write_tone(tmp_path / "voice.wav", seconds=1.0, silent=True)
    bgm = _write_tone(tmp_path / "bgm.wav", seconds=1.0, silent=True)
    rec = MX.mix_file(voice, bgm, tmp_path / "o.wav")
    assert rec["ok"] is False
    # 静音成品：测量不报错但读数为 None 时落 output_silent，极端坏文件落 output_unmeasurable
    assert any(e["code"] in ("output_silent", "output_unmeasurable") for e in rec["errors"])
    assert "FAIL" in MX.format_report(rec)


def test_mix_report_and_dump(tmp_path):
    """报告渲染含关键信息；dump_report 落盘 JSON 与文本且可反解。"""
    voice = _write_tone(tmp_path / "voice.wav", seconds=1.5)
    bgm = _write_tone(tmp_path / "bgm.wav", seconds=1.0)
    rec = MX.mix_file(voice, bgm, tmp_path / "o.wav")
    text = MX.format_report(rec)
    assert "配乐闪避混音" in text and "闪避" in text
    assert "结论: PASS" in text and "循环铺满" in text
    j, t = tmp_path / "r.json", tmp_path / "r.txt"
    MX.dump_report(rec, out=j, print_report=t)
    assert json.loads(j.read_text(encoding="utf-8"))["ok"] is True
    assert "结论: PASS" in t.read_text(encoding="utf-8")


# ---------- CLI 契约 ----------

def test_cli_exit_codes(tmp_path):
    """CLI：合格 0 / 不合格 1 / 参数错 2，且能落盘回执。"""
    voice = _write_tone(tmp_path / "voice.wav", seconds=1.5)
    bgm = _write_tone(tmp_path / "bgm.wav", seconds=1.0)
    out = tmp_path / "mix.wav"
    j = tmp_path / "rc.json"
    code = cli_main(["bgm-mix", "--voice", str(voice), "--bgm", str(bgm),
                     "--out-file", str(out), "--out", str(j)])
    assert code == 0 and out.exists() and json.loads(j.read_text(encoding="utf-8"))["ok"] is True
    # 参数错：配乐增益给正数（超出 [-40, 0]）→ 退出码 2
    assert cli_main(["bgm-mix", "--voice", str(voice), "--bgm", str(bgm),
                     "--out-file", str(tmp_path / "x.wav"), "--bgm-gain-db", "5"]) == 2
    # 不合格：双静音 → 成品静音 → 退出码 1
    sv = _write_tone(tmp_path / "sv.wav", seconds=1.0, silent=True)
    sb = _write_tone(tmp_path / "sb.wav", seconds=1.0, silent=True)
    assert cli_main(["bgm-mix", "--voice", str(sv), "--bgm", str(sb),
                     "--out-file", str(tmp_path / "silent.wav")]) == 1
