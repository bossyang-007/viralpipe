# -*- coding: utf-8 -*-
"""mastering 模块测试：响度归一闭环 + 保调降速（阶段 17）。

覆盖：
- 目标解析与校验（预设打底 / 显式覆盖 / 未知键与越界报错）；
- 响度实测（有效读数 / 静音 -inf 记 None / 缺失与坏文件报错）；
- 响度验收（太小声/太大声/真峰值越线/静音/不可读 + strict）；
- 响度归一（闭环达标 / 成品回测过验收 / mp3 有损编码后复核 / 已达标跳过 / 批量 out_dir 与
  in_place「回测不合格不覆盖原件」）；
- 保调降速（plan_tempo 达标/可修/超限三态 / _atempo_chain 分段 / change_tempo 时长与音高保持 / 批量）；
- 报告渲染与 CLI 退出码契约（0 合格 / 1 不合格 / 2 参数错）。
"""
import array
import json
import math
import struct
import wave

import pytest

import viralpipe.mastering as M
from viralpipe.cli import main as cli_main


def _write_wav(path, seconds=1.0, freq=440, amp=0.06, sr=16000, lead=0.0, tail=0.0):
    """合成 16bit 单声道正弦 wav 测试夹具：amp 控电平，lead/tail 补首尾静音。"""
    frames = array.array("h")  # 16bit 采样缓冲
    frames.extend([0] * int(sr * lead))  # 开头静音
    for i in range(int(sr * seconds)):  # 逐采样生成正弦波
        val = amp * math.sin(2 * math.pi * freq * i / sr)  # 线性幅度
        frames.append(max(-32767, min(32767, int(val * 32767))))  # 限幅防溢出
    frames.extend([0] * int(sr * tail))  # 结尾静音
    with wave.open(str(path), "wb") as w:  # 标准库写 wav
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(frames.tobytes())
    return path


def _read_wav_mono(path):
    """读回 16bit 单声道 wav：返回 (采样列表, 采样率)。"""
    with wave.open(str(path), "rb") as w:
        assert w.getsampwidth() == 2  # 我们的成品都是 pcm_s16le
        rate = w.getframerate()
        raw = w.readframes(w.getnframes())
    samples = list(struct.unpack("<" + "h" * (len(raw) // 2), raw))
    return samples, rate


def _zero_cross_freq(path, skip_ratio=0.2):
    """用上升沿过零点估算主频（音高是否保持的代理指标）。"""
    samples, rate = _read_wav_mono(path)
    part = samples[int(len(samples) * skip_ratio): int(len(samples) * (1 - skip_ratio))]  # 掐头去尾避开编码器边缘
    crossings = 0
    for a, b in zip(part, part[1:]):
        if a <= 0 < b:  # 上升沿过零
            crossings += 1
    span = len(part) / float(rate)  # 参与统计的时长
    return crossings / span if span > 0 else 0.0


# ---------- 目标解析与校验 ----------

def test_resolve_targets_defaults_presets_overrides():
    """默认 -14 LUFS ±1 / -1.5 dBTP；预设打底、显式覆盖优先级最高。"""
    t = M.resolve_targets()
    assert t["target_lufs"] == -14.0 and t["tolerance_lu"] == 1.0
    assert t["max_true_peak_dbtp"] == -1.5 and t["max_rounds"] == 5
    p = M.resolve_targets(preset="broadcast")
    assert p["target_lufs"] == -23.0 and p["max_true_peak_dbtp"] == -1.0 and p["tolerance_lu"] == 0.5
    assert p["max_rounds"] == M.LOUDNESS_TARGETS["max_rounds"]  # 预设没声明的键沿用默认
    o = M.resolve_targets({"target_lufs": -16.0, "max_rounds": 3, "tolerance_lu": None}, preset="short_video")
    assert o["target_lufs"] == -16.0 and o["max_rounds"] == 3 and o["tolerance_lu"] == 1.0  # None 被忽略


def test_resolve_targets_invalid_raises():
    """未知预设 / 未知键 / 越界 / 非整数轮数 / 非数值 都报 ValueError，不静默。"""
    with pytest.raises(ValueError):
        M.resolve_targets(preset="tiktok")  # 未知档位
    with pytest.raises(ValueError):
        M.resolve_targets({"target_lufs ": -14.0})  # 拼错的键
    with pytest.raises(ValueError):
        M.resolve_targets({"tolerance_lu": 0.0})  # 容差必须 > 0.1
    with pytest.raises(ValueError):
        M.resolve_targets({"max_true_peak_dbtp": 3.0})  # 天花板不能为正
    with pytest.raises(ValueError):
        M.resolve_targets({"max_rounds": 2.5})  # 轮数必须整数
    with pytest.raises(ValueError):
        M.resolve_targets({"max_tempo_slowdown": 0.9})  # 放慢上限超界
    with pytest.raises(ValueError):
        M.resolve_targets({"target_lufs": "loud"})  # 非数值


# ---------- 响度实测 ----------

def test_measure_loudness_real_reading(tmp_path):
    """正常正弦 wav：给出有限负 LUFS、真峰值不超 0、LRA 非负，且字段齐全。"""
    wav = _write_wav(tmp_path / "tone.wav", seconds=2.0, amp=0.1)
    m = M.measure_loudness(wav)
    assert m["file"] == "tone.wav" and m["silent"] is False
    assert -45.0 < m["lufs"] < -5.0
    assert -25.0 < m["true_peak"] < 0.0  # 0.1 幅值正弦理论峰值约 -20 dBFS
    assert m["lra"] is not None and m["lra"] >= 0.0
    assert m["threshold"] is not None and m["target_offset"] is not None
    # 振幅翻倍 → 响度约 +6 LU
    loud = _write_wav(tmp_path / "loud.wav", seconds=2.0, amp=0.2)
    m2 = M.measure_loudness(loud)
    assert 4.5 <= m2["lufs"] - m["lufs"] <= 7.5


def test_measure_loudness_silence_is_none(tmp_path):
    """全零静音：loudnorm 报 -inf，统一记 lufs=None 且 silent=True。"""
    wav = _write_wav(tmp_path / "zero.wav", seconds=1.0, amp=0.0)
    m = M.measure_loudness(wav)
    assert m["silent"] is True and m["lufs"] is None


def test_measure_loudness_missing_and_broken(tmp_path):
    """缺失文件与损坏文件都报 ValueError。"""
    with pytest.raises(ValueError):
        M.measure_loudness(tmp_path / "nope.wav")
    bad = tmp_path / "broken.wav"
    bad.write_bytes(b"definitely not a wav file")
    with pytest.raises(ValueError):
        M.measure_loudness(bad)


# ---------- 响度验收 ----------

def test_run_loudness_qc_flags_quiet_missing_silent(tmp_path):
    """偏小声 / 缺失 / 静音分别归 loudness_too_quiet / unmeasurable / silent，不中断批量。"""
    quiet = _write_wav(tmp_path / "quiet.wav", seconds=2.0, amp=0.02)
    silent = _write_wav(tmp_path / "silent.wav", seconds=1.0, amp=0.0)
    r = M.run_loudness_qc([quiet, tmp_path / "missing.wav", silent])
    codes = [e["code"] for e in r["errors"]]
    assert "loudness_too_quiet" in codes
    assert "loudness_unmeasurable" in codes
    assert "loudness_silent" in codes
    assert r["all_ok"] is False and r["checks"]["loudness_ok"] is False
    assert len(r["records"]) == 3  # 三条记录都在，占位不丢段
    assert r["records"][1]["error"] == "loudness_unmeasurable"  # 占位记录带错误码
    with pytest.raises(ValueError):
        M.run_loudness_qc([])  # 空列表报错


def test_run_loudness_qc_flags_loud_and_true_peak(tmp_path):
    """接近满幅的响亮音频：同时触发 loudness_too_loud 与 true_peak_exceeded。"""
    loud = _write_wav(tmp_path / "loud.wav", seconds=1.5, amp=0.99)
    r = M.run_loudness_qc([loud])
    codes = {e["code"] for e in r["errors"]}
    assert "loudness_too_loud" in codes and "true_peak_exceeded" in codes
    rec = r["records"][0]
    assert rec["ok"] is False and rec["delta_lu"] > 1.0
    # 抬高天花板到 0 dBTP 后真峰值错误消失（响度仍超窗），证明阈值是活的
    r2 = M.run_loudness_qc([loud], targets={"max_true_peak_dbtp": 0.0})
    assert "true_peak_exceeded" not in {e["code"] for e in r2["errors"]}


# ---------- 响度归一 ----------

def test_normalize_file_converges_and_passes_qc(tmp_path):
    """偏小声 wav → 闭环归一到达标窗口，成品再过一遍响度验收为 PASS。"""
    src = _write_wav(tmp_path / "quiet.wav", seconds=3.0, amp=0.06)
    dst = tmp_path / "out" / "quiet_norm.wav"
    rec = M.normalize_file(src, dst)
    assert rec["ok"] is True and rec["skipped"] is False and rec["error"] is None
    assert dst.exists() and dst.stat().st_size > 1000
    assert abs(rec["output"]["lufs"] - (-14.0)) <= 1.0  # 落进 ±1 LU 窗口
    assert rec["output"]["true_peak"] <= -1.5 + 1e-6  # 真峰值不越天花板
    assert rec["rounds"] == len(rec["history"]) and rec["rounds"] >= 1
    assert rec["history"][-1]["ok"] is True
    assert rec["input"]["lufs"] < -20.0 and rec["delta_lu"] > -1.0  # 输入确实偏小声
    # 成品复核：单独走 loudness-qc 也必须 PASS
    qc = M.run_loudness_qc([dst])
    assert qc["all_ok"] is True, qc["errors"]


def test_normalize_file_mp3_lossy_verified(tmp_path):
    """输出 mp3（有损编码）时以编码后的实际读数为准回测，仍须 PASS。"""
    src = _write_wav(tmp_path / "quiet.wav", seconds=2.5, amp=0.06)
    dst = tmp_path / "quiet_norm.mp3"
    rec = M.normalize_file(src, dst)
    assert rec["ok"] is True
    assert dst.exists() and dst.stat().st_size > 1000
    m = M.measure_loudness(dst)  # 独立复测成品文件
    assert abs(m["lufs"] - (-14.0)) <= 1.0
    assert m["true_peak"] <= -1.5 + 1e-6


def test_normalize_file_skip_when_already_ok(tmp_path):
    """已达标文件默认跳过不重编码：回执 skipped=True、字节级拷贝、rounds=0。"""
    src = _write_wav(tmp_path / "quiet.wav", seconds=2.0, amp=0.06)
    first = tmp_path / "norm.wav"
    assert M.normalize_file(src, first)["ok"] is True  # 先归一出达标件
    again = tmp_path / "again.wav"
    rec = M.normalize_file(first, again)
    assert rec["ok"] is True and rec["skipped"] is True and rec["rounds"] == 0
    assert again.read_bytes() == first.read_bytes()  # 原样拷贝，不重编码
    # skip_if_ok=False 时强制重渲染（仍须达标）
    forced = M.normalize_file(first, tmp_path / "forced.wav", skip_if_ok=False)
    assert forced["skipped"] is False and forced["ok"] is True


def test_normalize_file_attenuates_loud_input(tmp_path):
    """过响素材：闭环往下压到目标窗口，回测 PASS。"""
    src = _write_wav(tmp_path / "loud.wav", seconds=1.5, amp=0.99)
    rec = M.normalize_file(src, tmp_path / "loud_norm.wav")
    assert rec["ok"] is True, rec
    assert rec["output"]["lufs"] < rec["input"]["lufs"]  # 确实被压下来了
    assert abs(rec["output"]["lufs"] - (-14.0)) <= 1.0
    assert rec["output"]["true_peak"] <= -1.5 + 1e-6


def test_normalize_file_rejects_bad_inputs(tmp_path):
    """缺失 / 同路径 / 不支持的后缀 / 静音源 都报 ValueError。"""
    good = _write_wav(tmp_path / "good.wav", seconds=1.0, amp=0.06)
    silent = _write_wav(tmp_path / "silent.wav", seconds=1.0, amp=0.0)
    with pytest.raises(ValueError):
        M.normalize_file(tmp_path / "missing.wav", tmp_path / "o.wav")
    with pytest.raises(ValueError):
        M.normalize_file(good, good)  # 同路径要走 in_place
    with pytest.raises(ValueError):
        M.normalize_file(good, tmp_path / "o.ogg")  # 不支持的输出格式
    with pytest.raises(ValueError):
        M.normalize_file(silent, tmp_path / "o.wav")  # 静音没法归一


def test_normalize_batch_out_dir_and_errors(tmp_path):
    """批量输出目录模式：好文件全部归一，缺失文件记错误但不中断其余文件。"""
    a = _write_wav(tmp_path / "a.wav", seconds=2.0, amp=0.06)
    b = _write_wav(tmp_path / "b.wav", seconds=2.0, amp=0.05)
    out = tmp_path / "normalized"
    res = M.normalize_batch([a, tmp_path / "lost.wav", b], out_dir=out)
    assert res["ok"] is False  # 有缺失文件 → 整体不合格
    assert res["checked"] == 3 and res["normalized"] == 2
    assert (out / "a.wav").exists() and (out / "b.wav").exists()
    assert any(e["code"] == "normalize_failed" for e in res["errors"])
    # 全部合格时 ok=True
    res2 = M.normalize_batch([a, b], out_dir=tmp_path / "ok_out")
    assert res2["ok"] is True and res2["normalized"] == 2 and res2["errors"] == []
    # 已达标再跑一遍：全部跳过
    res3 = M.normalize_batch([out / "a.wav"], out_dir=tmp_path / "skip_out")
    assert res3["ok"] is True and res3["skipped"] == 1 and res3["normalized"] == 0


def test_normalize_batch_in_place(tmp_path):
    """原地模式：PASS 才覆盖原件且不留临时件；回测 FAIL 时保留原件并标记 kept_original。"""
    src = _write_wav(tmp_path / "seg.wav", seconds=2.0, amp=0.06)
    res = M.normalize_batch([src], in_place=True)
    assert res["ok"] is True and res["records"][0]["in_place"] is True
    assert abs(M.measure_loudness(src)["lufs"] - (-14.0)) <= 1.0  # 原件已被替换成达标件
    assert not list(tmp_path.glob("*norm_tmp*"))  # 临时件清理干净
def test_normalize_batch_in_place_failure_keeps_original(tmp_path, monkeypatch):
    """原地模式回测 FAIL：原件一个字节都不动，临时件清理干净，记 kept_original。"""
    src = _write_wav(tmp_path / "seg.wav", seconds=2.0, amp=0.06)
    original = src.read_bytes()
    fake = {"ok": False, "skipped": False, "error": "normalize_out_of_tolerance",
            "input": {"lufs": -20.0, "true_peak": -2.0, "lra": 1.0},
            "output": {"lufs": -15.6, "true_peak": -1.6, "lra": 1.0},
            "rounds": 5, "gain_db": 3.0, "delta_lu": -1.6, "history": []}

    def fake_norm(s, d, targets=None, skip_if_ok=True):
        """伪造失败的归一：先写出一个假临时件，再返回失败回执。"""
        from pathlib import Path
        Path(d).write_bytes(b"half-baked")
        return dict(fake, src=str(s), dst=str(d))

    monkeypatch.setattr(M, "normalize_file", fake_norm)  # 临时替换单文件归一
    res2 = M.normalize_batch([src], in_place=True)
    assert res2["ok"] is False
    rec = res2["records"][0]
    assert rec["kept_original"] is True and rec["error"] == "normalize_out_of_tolerance"
    assert src.read_bytes() == original  # 原件一个字节都没动
    assert not list(tmp_path.glob("*norm_tmp*"))  # 失败临时件已清理


def test_normalize_batch_requires_destination(tmp_path):
    """既没 out_dir 又没 in_place、两者都给、空列表 → 都报 ValueError。"""
    wav = _write_wav(tmp_path / "a.wav", seconds=1.0, amp=0.06)
    with pytest.raises(ValueError):
        M.normalize_batch([wav])
    with pytest.raises(ValueError):
        M.normalize_batch([wav], out_dir=tmp_path / "o", in_place=True)
    with pytest.raises(ValueError):
        M.normalize_batch([], out_dir=tmp_path / "o")


# ---------- 保调降速 ----------

def test_plan_tempo_three_states():
    """达标不动 / 可修给倍率 / 超限不可行并给拆句建议 三态。"""
    ok = M.plan_tempo("先录声音。", 2.0)  # 4 字 / 2s = 2.0 字/秒
    assert ok["needed"] is False and ok["feasible"] is True and ok["factor"] == 1.0
    assert ok["chars"] == 4 and ok["chars_per_sec"] == 2.0
    # 6 字 / 1.0s = 6.0 字/秒 > 5.2；达标倍率 5.2/6.0 = 0.8667 ≥ 0.85 下限 → 可行
    fix = M.plan_tempo("打开软件先录", 1.0)
    assert fix["needed"] is True and fix["feasible"] is True
    assert 0.85 <= fix["factor"] <= 0.8667
    assert fix["post_chars_per_sec"] <= 5.2
    assert fix["new_duration_sec"] == pytest.approx(1.0 / fix["factor"], abs=0.002)
    assert fix["suggestion"] is None
    # 15 字 / 1.0s = 15 字/秒：需 0.3467 倍 < 0.85 → 不可行，给拆句建议且拼回不丢字
    text = "这是一句语速快到离谱的口播文案必须拆成短句然后重新录一遍才行"  # 27 字 > 25 字上限，拆句建议才有意义
    bad = M.plan_tempo(text, 1.0)
    assert bad["needed"] is True and bad["feasible"] is False
    assert bad["factor"] == 0.85  # 给出能放的最大幅度
    assert bad["post_chars_per_sec"] > 5.2  # 放满上限仍超
    assert bad["reason"] and "拆句" in bad["reason"]
    sug = bad["suggestion"]
    assert isinstance(sug, list) and len(sug) >= 2 and "".join(sug) == text


def test_plan_tempo_int_chars_and_invalid():
    """也支持直接传有效字数；非法时长/负字数报 ValueError。"""
    r = M.plan_tempo(62, 10.0)  # 6.2 字/秒 → 需 0.8387 倍 < 0.85 → 不可行（数字输入无拆句建议）
    assert r["needed"] is True and r["feasible"] is False and r["suggestion"] is None
    assert M.plan_tempo("", 1.0)["needed"] is False  # 空文案不苛责
    with pytest.raises(ValueError):
        M.plan_tempo("任意", 0)
    with pytest.raises(ValueError):
        M.plan_tempo(-1, 1.0)


def test_atempo_chain_segments():
    """atempo 倍率串联：单节 0.5–2.0，多节乘积等于目标倍率。"""
    assert M._atempo_chain(0.85) == "atempo=0.85"
    assert M._atempo_chain(1.0) == "atempo=1.0"

    def _product(chain):
        vals = [float(part.split("=")[1]) for part in chain.split(",")]
        assert all(0.5 <= v <= 2.0 for v in vals)  # 每节都在有效区间
        out = 1.0
        for v in vals:
            out *= v
        return out

    assert _product(M._atempo_chain(0.3)) == pytest.approx(0.3)
    assert _product(M._atempo_chain(5.0)) == pytest.approx(5.0)


def test_change_tempo_slows_keeps_pitch(tmp_path):
    """放慢 0.9 倍：时长变长到 1/0.9，主频不变（音高保持）；倍率 1.0 只拷贝不变速。"""
    src = _write_wav(tmp_path / "tone.wav", seconds=1.2, amp=0.3)
    dst = tmp_path / "tone_slow.wav"
    rec = M.change_tempo(src, dst, 0.9)
    assert rec["ok"] is True and rec["changed"] is True and rec["error"] is None
    assert rec["input_duration_sec"] == pytest.approx(1.2, abs=0.02)
    assert rec["output_duration_sec"] == pytest.approx(1.2 / 0.9, abs=0.08)
    assert 425.0 <= _zero_cross_freq(dst) <= 455.0  # 原 440Hz，音高没被改
    # 倍率 1.0：不重编码只拷贝
    same = tmp_path / "same.wav"
    rec2 = M.change_tempo(src, same, 1.0)
    assert rec2["changed"] is False and rec2["ok"] is True
    assert same.read_bytes() == src.read_bytes()
    with pytest.raises(ValueError):
        M.change_tempo(src, tmp_path / "x.wav", -0.5)  # 负倍率非法
    with pytest.raises(ValueError):
        M.change_tempo(tmp_path / "missing.wav", tmp_path / "x.wav", 0.9)


def test_apply_tempo_batch(tmp_path):
    """批量：达标不动、可修降速并回测、超限报 tempo_over_limit + 拆句建议。"""
    normal = _write_wav(tmp_path / "s1.wav", seconds=1.0, amp=0.3)
    fixable = _write_wav(tmp_path / "s2.wav", seconds=1.0, amp=0.3)
    too_fast = _write_wav(tmp_path / "s3.wav", seconds=1.0, amp=0.3)
    texts = ["先录声音。", "打开软件先录", "这是一句语速快到离谱的口播文案需要拆成短句重新录"]
    out = tmp_path / "tempo_out"
    res = M.apply_tempo_batch([normal, fixable, too_fast], texts, out)
    assert res["ok"] is False and res["checked"] == 3 and res["applied"] == 1
    r1, r2, r3 = res["records"]
    assert r1["needed"] is False and r1["applied"] is False and r1["ok"] is True and r1["output"] is None
    assert r2["needed"] is True and r2["feasible"] is True and r2["applied"] is True and r2["ok"] is True
    assert (out / "s2.wav").exists() and not (out / "s1.wav").exists() and not (out / "s3.wav").exists()
    assert r2["output_duration_sec"] == pytest.approx(1.0 / r2["factor"], abs=0.1)
    assert r2["post_chars_per_sec"] <= 5.2
    assert r3["ok"] is False and r3["error"] == "tempo_over_limit" and r3["applied"] is False
    err = next(e for e in res["errors"] if e["code"] == "tempo_over_limit")
    assert err["suggestion"] and "".join(err["suggestion"]) == texts[2]
    # 全部达标 → ok=True
    res_ok = M.apply_tempo_batch([normal], [texts[0]], tmp_path / "o2")
    assert res_ok["ok"] is True and res_ok["applied"] == 0
    with pytest.raises(ValueError):
        M.apply_tempo_batch([normal], [], tmp_path / "o3")  # 段数不齐
    with pytest.raises(ValueError):
        M.apply_tempo_batch([], [], tmp_path / "o3")  # 空列表


# ---------- 报告渲染 / 落盘 / CLI ----------

def test_format_report_all_kinds_and_dump(tmp_path):
    """三类报告都能渲染成可读文本并落 JSON + TXT。"""
    quiet = _write_wav(tmp_path / "quiet.wav", seconds=1.5, amp=0.02)
    qc_rep = M.run_loudness_qc([quiet])  # 响度验收报告
    txt = M.format_report(qc_rep)
    assert "响度验收报告" in txt and "loudness_too_quiet" in txt and "FAIL" in txt
    norm_rep = M.normalize_batch([quiet], out_dir=tmp_path / "n")  # 响度归一报告
    txt2 = M.format_report(norm_rep)
    assert "响度归一报告" in txt2 and "PASS" in txt2 and "quiet.wav" in txt2
    seg = _write_wav(tmp_path / "seg.wav", seconds=1.0, amp=0.3)  # 6 字 / 1s = 6.0 字/秒 → 可修
    tempo_rep = M.apply_tempo_batch([seg], ["打开软件先录"], tmp_path / "t")  # 降速报告
    txt3 = M.format_report(tempo_rep)
    assert "保调降速报告" in txt3 and "已降速" in txt3 and "timeline-plan" in txt3
    out_json, out_txt = tmp_path / "r.json", tmp_path / "r.txt"
    M.dump_report(tempo_rep, out=out_json, print_report=out_txt)
    assert json.loads(out_json.read_text(encoding="utf-8"))["schema"] == M.TEMPO_SCHEMA
    assert "保调降速报告" in out_txt.read_text(encoding="utf-8")
    # 跳过件在归一报告里的呈现
    skip_rep = M.normalize_batch([tmp_path / "n" / "quiet.wav"], out_dir=tmp_path / "n2")
    assert "已达标跳过" in M.format_report(skip_rep)


def test_cli_loudness_qc_exit_codes(tmp_path):
    """CLI loudness-qc：达标 0；偏小声 1；档位/覆盖参数生效；argparse 缺参拦 2。"""
    quiet = _write_wav(tmp_path / "quiet.wav", seconds=2.0, amp=0.02)
    norm = tmp_path / "norm.wav"
    assert M.normalize_file(quiet, norm)["ok"] is True  # 先造一个达标件
    out_json, out_txt = tmp_path / "lq.json", tmp_path / "lq.txt"
    assert cli_main(["loudness-qc", "--files", str(norm), "--out", str(out_json),
                     "--report", str(out_txt)]) == 0
    assert json.loads(out_json.read_text(encoding="utf-8"))["all_ok"] is True
    assert "PASS" in out_txt.read_text(encoding="utf-8")
    assert cli_main(["loudness-qc", "--files", str(quiet)]) == 1  # 偏小声
    assert cli_main(["loudness-qc", "--files", str(tmp_path / "nope.wav")]) == 1  # 缺失也算不合格
    # 换档到播客 -16 LUFS：达标件相对 -16 偏低 2 LU → 1
    assert cli_main(["loudness-qc", "--files", str(norm), "--preset", "podcast"]) == 1
    # 显式覆盖目标到实测值附近 → 0
    lufs = M.measure_loudness(norm)["lufs"]
    assert cli_main(["loudness-qc", "--files", str(norm), "--target-lufs", str(lufs)]) == 0
    with pytest.raises(SystemExit):
        cli_main(["loudness-qc"])  # 缺 --files：argparse 退 2


def test_cli_loudness_normalize_exit_codes(tmp_path):
    """CLI loudness-normalize：出目录 0；去向冲突/缺失 2；原地 1 次成功 0。"""
    quiet = _write_wav(tmp_path / "quiet.wav", seconds=2.0, amp=0.06)
    out_dir = tmp_path / "norm_out"
    rep = tmp_path / "ln.json"
    assert cli_main(["loudness-normalize", "--files", str(quiet), "--out-dir", str(out_dir),
                     "--out", str(rep)]) == 0
    assert (out_dir / "quiet.wav").exists()
    assert json.loads(rep.read_text(encoding="utf-8"))["kind"] == "normalize"
    assert cli_main(["loudness-normalize", "--files", str(quiet)]) == 2  # 没给去向
    assert cli_main(["loudness-normalize", "--files", str(quiet), "--out-dir", str(out_dir),
                     "--in-place"]) == 2  # 两者互斥
    assert cli_main(["loudness-normalize", "--files", str(tmp_path / "missing.wav"),
                     "--out-dir", str(out_dir)]) == 1  # 缺失文件 → 不合格 1
    place = _write_wav(tmp_path / "place.wav", seconds=2.0, amp=0.06)
    assert cli_main(["loudness-normalize", "--files", str(place), "--in-place"]) == 0
    assert abs(M.measure_loudness(place)["lufs"] - (-14.0)) <= 1.0


def test_cli_tempo_fix_exit_codes(tmp_path):
    """CLI tempo-fix：可修 0；超限 1；段数不齐 2。"""
    seg = _write_wav(tmp_path / "seg.wav", seconds=1.0, amp=0.3)
    out_dir = tmp_path / "tf_out"
    rep = tmp_path / "tf.txt"
    assert cli_main(["tempo-fix", "--files", str(seg), "--texts", "打开软件先录",
                     "--out-dir", str(out_dir), "--report", str(rep)]) == 0
    assert (out_dir / "seg.wav").exists()
    assert "已降速" in rep.read_text(encoding="utf-8")
    long_text = "这是一句语速快到离谱的口播文案需要拆成短句重新录"
    assert cli_main(["tempo-fix", "--files", str(seg), "--texts", long_text,
                     "--out-dir", str(tmp_path / "tf2")]) == 1
    assert cli_main(["tempo-fix", "--files", str(seg), "--texts", "一", "二",
                     "--out-dir", str(out_dir)]) == 2  # 段数不齐
