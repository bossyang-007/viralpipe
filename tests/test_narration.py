# -*- coding: utf-8 -*-
"""narration 模块测试：口播短句节奏 + 配音段成品自检（阶段 14）。

覆盖：
- 句切分/拆句建议（标点优先、无标点硬切、不丢字、不切 ASCII 词中间）；
- 文案节奏：过短/过长/超硬上限/缺句末标点，单句成篇不苛责过短；
- 音频自检：正常/削波/空音/过小声/尾部突断/过短/语速超标/不可读；
- 重做清单 retry_files、strict 硬门槛、报告渲染、CLI 退出码契约。
"""
import array
import json
import math
import subprocess
import sys
import wave

import pytest

import viralpipe.narration as N
from viralpipe.cli import main as cli_main

GOOD_TEXT = "打开软件先录一段本人声音。命名之后点保存就能反复用。生成视频时选中刚建的音色。"


def _write_wav(path, seconds=1.0, freq=440, amp=0.5, sr=16000, tail_silence=0.0,
               lead_silence=0.0, square=False):
    """合成 16bit 单声道 wav 测试夹具：可调幅度/首尾静音/方波（测削波用）。"""
    frames = array.array("h")
    n = int(sr * seconds)
    for _ in range(int(sr * lead_silence)):
        frames.append(0)  # 开头静音
    for i in range(n):
        if square:
            val = amp if (i * freq * 2 // sr) % 2 == 0 else -amp  # 方波满幅测削波
        else:
            val = amp * math.sin(2 * math.pi * freq * i / sr)  # 正弦波
        frames.append(max(-32768, min(32767, int(val * 32767))))
    for _ in range(int(sr * tail_silence)):
        frames.append(0)  # 结尾静音
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(frames.tobytes())
    return path


# ---------- 句切分与拆句建议 ----------

def test_split_sentences_keeps_end_punct():
    """句末标点保留在句子里，纯标点碎片被过滤。"""
    parts = N.split_sentences("第一句在这里。第二句在这里！\n第三句、还有；……")
    assert parts[0] == "第一句在这里。"
    assert parts[1] == "第二句在这里！"
    assert all(N._eff_chars(p) > 0 for p in parts)


def test_split_long_sentence_prefers_clause_punct():
    """有逗号时优先在子句边界拆，每块不超上限且不丢字。"""
    s = "打开软件以后先录一段本人声音，命名完成点保存就反复可用，生成视频时再选中刚建好的音色。"
    chunks = N.split_long_sentence(s, max_chars=25)
    assert len(chunks) >= 2
    assert all(N._eff_chars(c) <= 25 for c in chunks)
    assert "".join(chunks) == s


def test_split_long_sentence_hard_cut_no_punct():
    """无标点长句硬切：每块不超上限、拼接还原原文、不切断 ASCII 词。"""
    s = "abc123 def456 xyz789 " * 4  # 有空格边界的 ASCII 长串
    chunks = N.split_long_sentence(s, max_chars=25)
    assert len(chunks) >= 2
    assert all(N._eff_chars(c) <= 25 for c in chunks)
    assert "".join(chunks) == s
    # 切点两侧不同时为 ASCII 字母数字（实际相邻字符不能是半个英文词）
    for a, b in zip(chunks, chunks[1:]):
        assert not (a[-1:].isascii() and a[-1:].isalnum()
                    and b[:1].isascii() and b[:1].isalnum())
    # 连续超长 ASCII 串无边界可退：按上限硬切且不丢字、不死循环
    raw = "abc123def456" * 6
    hard = N.split_long_sentence(raw, max_chars=25)
    assert "".join(hard) == raw and len(hard) >= 3


def test_split_long_sentence_invalid_limit():
    """非法上限报 ValueError，不静默。"""
    with pytest.raises(ValueError):
        N.split_long_sentence("任意文本", max_chars=0)


def test_split_long_sentence_short_returns_self():
    """本来就短的句子原样返回。"""
    assert N.split_long_sentence("短句。", max_chars=25) == ["短句。"]


# ---------- 文案节奏质检 ----------

def test_check_script_good_text_ok():
    """每句 8–25 字、带句末标点 → 零错误零警告。"""
    r = N.check_script(GOOD_TEXT)
    assert r["ok"] is True
    assert r["errors"] == [] and r["warnings"] == []
    assert r["stats"]["count"] >= 3
    assert all(N.RHYTHM["min_chars"] <= s["chars"] <= N.RHYTHM["max_chars"]
               for s in r["sentences"])


def test_check_script_too_long_warns_with_suggestion():
    """26–40 字长句记警告并附拆句建议，建议块均合规且还原原文。"""
    long_sent = "这是一句刻意写得很长很长很长很长很长很长很长很长的口播句子需要拆开读才顺畅。"
    r = N.check_script(long_sent)
    codes = {w["code"] for w in r["warnings"]}
    assert "sentence_too_long" in codes
    assert r["errors"] == []  # 未超硬上限不算错误
    item = next(w for w in r["warnings"] if w["code"] == "sentence_too_long")
    sug = item["suggestion"]
    assert len(sug) >= 2
    assert all(N._eff_chars(c) <= N.RHYTHM["max_chars"] for c in sug)
    assert "".join(sug) == long_sent


def test_check_script_over_hard_max_is_error():
    """超 40 字硬上限直接报错（一口气读不完）。"""
    huge = "这一句口播文案故意写到超过四十个有效汉字的上限用来验证错误分级是否真的生效并且给出建议拆句。" * 2
    r = N.check_script(huge)
    assert r["ok"] is False
    assert any(e["code"] == "sentence_over_hard_max" for e in r["errors"])
    item = next(e for e in r["errors"] if e["code"] == "sentence_over_hard_max")
    assert all(N._eff_chars(c) <= N.RHYTHM["max_chars"] for c in item["suggestion"])


def test_check_script_short_sentence_rules():
    """多句时过短句警告；单句成篇的短文案不苛责。"""
    multi = N.check_script("点保存。然后生成视频的时候选中刚建的音色就可以了。")
    assert any(w["code"] == "sentence_too_short" for w in multi["warnings"])
    single = N.check_script("点保存。")
    assert single["warnings"] == [] and single["ok"] is True


def test_check_script_missing_end_punct():
    """整段输入且句末缺标点 → 警告（列表分段输入不查句末标点）。"""
    r = N.check_script("打开软件先录一段本人声音然后命名保存")
    assert any(w["code"] == "sentence_missing_end_punct" for w in r["warnings"])
    r2 = N.check_script(["打开软件先录一段本人声音然后命名保存"])
    assert not any(w["code"] == "sentence_missing_end_punct" for w in r2["warnings"])


def test_check_script_list_input_and_empty():
    """逐段列表输入带段号；空文案报 ValueError。"""
    r = N.check_script(["第一天先准备录音素材并试听。", "第二天再合成视频看字幕效果。"])
    assert r["ok"] is True and "segment" in r["sentences"][0]
    with pytest.raises(ValueError):
        N.check_script("。。。")


# ---------- 音频成品自检 ----------

def test_check_audio_good_wav_ok(tmp_path):
    """正常正弦波 wav：零错误零警告、指标齐全、重做清单为空。"""
    wav = _write_wav(tmp_path / "seg_01.wav", seconds=1.0, amp=0.5, tail_silence=0.3)
    r = N.check_audio([wav])
    assert r["ok"] is True and r["errors"] == [] and r["warnings"] == []
    rec = r["records"][0]
    assert 0.9 <= rec["duration_sec"] <= 1.35
    assert rec["rms_dbfs"] < 0 and rec["peak_dbfs"] < 0
    assert rec["clip_ratio"] == 0
    assert r["retry_files"] == []


def test_check_audio_clipped_error(tmp_path):
    """满幅方波削波 → audio_clipped 错误并进重做清单。"""
    wav = _write_wav(tmp_path / "seg_clip.wav", seconds=0.8, amp=1.0, square=True)
    r = N.check_audio([wav])
    assert r["ok"] is False
    assert any(e["code"] == "audio_clipped" for e in r["errors"])
    assert str(wav) in r["retry_files"]


def test_check_audio_silent_error(tmp_path):
    """全零空音 → audio_silent 错误。"""
    wav = _write_wav(tmp_path / "seg_empty.wav", seconds=1.2, amp=0.0)
    r = N.check_audio([wav])
    assert r["ok"] is False
    assert any(e["code"] == "audio_silent" for e in r["errors"])
    assert str(wav) in r["retry_files"]


def test_check_audio_quiet_warning_not_error(tmp_path):
    """电平偏小记警告不记错误；strict 模式下才一票否决。"""
    wav = _write_wav(tmp_path / "seg_quiet.wav", seconds=1.0, amp=0.008, tail_silence=0.3)
    a = N.check_audio([wav])
    assert a["ok"] is True
    assert any(w["code"] == "audio_too_quiet" for w in a["warnings"])
    rep = N.run_narration_qc(files=[wav], strict=True)
    assert rep["all_ok"] is False
    assert N.run_narration_qc(files=[wav])["all_ok"] is True


def test_check_audio_abrupt_end_warning(tmp_path):
    """尾部无静音且仍在响 → 疑截断警告；带尾静音则无此警告。"""
    abrupt = _write_wav(tmp_path / "seg_abrupt.wav", seconds=1.0, amp=0.5, tail_silence=0.0)
    normal = _write_wav(tmp_path / "seg_tail.wav", seconds=1.0, amp=0.5, tail_silence=0.3)
    assert any(w["code"] == "audio_abrupt_end" for w in N.check_audio([abrupt])["warnings"])
    codes = {w["code"] for w in N.check_audio([normal])["warnings"]}
    assert "audio_abrupt_end" not in codes


def test_check_audio_too_short_warning(tmp_path):
    """不足 0.4 秒记过短警告。"""
    wav = _write_wav(tmp_path / "seg_short.wav", seconds=0.2, amp=0.5)
    assert any(w["code"] == "audio_too_short" for w in N.check_audio([wav])["warnings"])


def test_check_audio_pace_too_fast(tmp_path):
    """按段匹配文案查语速：30 字塞进 1 秒 → audio_pace_too_fast 错误。"""
    wav = _write_wav(tmp_path / "seg_pace.wav", seconds=1.0, amp=0.5, tail_silence=0.3)
    fast = "这一句口播文案故意写得特别长用来把语速推过每秒五点二个字的上限线。"
    r = N.check_audio([wav], texts=[fast])
    assert any(e["code"] == "audio_pace_too_fast" for e in r["errors"])
    assert r["records"][0]["chars_per_sec"] > 5.2
    # 正常语速文案同音频不报语速错误（4 字 / 1.33s ≈ 3.0 字/秒）
    ok = N.check_audio([wav], texts=["先录声音。"])
    assert not any(e["code"] == "audio_pace_too_fast" for e in ok["errors"])
    with pytest.raises(ValueError):
        N.check_audio([wav], texts=["一", "二"])


def test_check_audio_unreadable_and_missing(tmp_path):
    """缺失/损坏文件归 audio_unreadable 并进重做清单，不中断批量。"""
    bad = tmp_path / "broken.wav"
    bad.write_bytes(b"not an audio file")
    good = _write_wav(tmp_path / "good.wav", seconds=1.0, amp=0.5, tail_silence=0.3)
    r = N.check_audio([tmp_path / "missing.wav", bad, good])
    codes = [e["code"] for e in r["errors"]]
    assert codes.count("audio_unreadable") == 2
    assert len(r["retry_files"]) == 2
    assert r["checked"] == 3  # 坏文件也留记录，便于报告逐段对照


def test_check_audio_mp3_decode(tmp_path):
    """mp3 走 ffmpeg 解码路径可用（ffmpeg 不可用则跳过）。"""
    from viralpipe.narration import _ffmpeg_exe

    wav = _write_wav(tmp_path / "src.wav", seconds=1.0, amp=0.5, tail_silence=0.3)
    mp3 = tmp_path / "src.mp3"
    proc = subprocess.run([_ffmpeg_exe(), "-v", "error", "-y", "-i", str(wav), str(mp3)],
                          capture_output=True)
    if proc.returncode != 0 or not mp3.exists():
        pytest.skip("当前环境 ffmpeg 无法编码 mp3")
    r = N.check_audio([mp3])
    assert r["checked"] == 1 and r["errors"] == []
    assert 0.8 <= r["records"][0]["duration_sec"] <= 1.5


# ---------- 汇总 / 报告 / CLI ----------

def test_run_narration_qc_requires_input():
    """文案与音频都不给时报 ValueError。"""
    with pytest.raises(ValueError):
        N.run_narration_qc()


def test_format_report_and_dump(tmp_path):
    """报告文本含结论/拆句建议/重做清单；dump_report 落两类文件。"""
    wav = _write_wav(tmp_path / "seg_empty.wav", seconds=1.0, amp=0.0)
    long_sent = "这是一句刻意写得很长很长很长很长很长很长很长很长的口播句子需要拆开读才顺畅。"
    report = N.run_narration_qc(text=long_sent, files=[wav])
    text = N.format_report(report)
    assert "FAIL" in text and "建议拆句" in text and "需重做" in text
    out_json = tmp_path / "r.json"
    out_txt = tmp_path / "r.txt"
    N.dump_report(report, out=out_json, print_report=out_txt)
    assert json.loads(out_json.read_text(encoding="utf-8"))["schema"] == N.NARRATION_SCHEMA
    assert "PASS" in out_txt.read_text(encoding="utf-8") or "FAIL" in out_txt.read_text(encoding="utf-8")


def test_cli_narration_qc_exit_codes(tmp_path):
    """CLI：全合格 0；空音 1；strict 警告 1；参数错误 2。"""
    good = _write_wav(tmp_path / "good.wav", seconds=1.0, amp=0.5, tail_silence=0.3)
    empty = _write_wav(tmp_path / "empty.wav", seconds=1.0, amp=0.0)
    txt = tmp_path / "script.txt"
    txt.write_text(GOOD_TEXT, encoding="utf-8")
    out_json = tmp_path / "rep.json"
    out_txt = tmp_path / "rep.txt"
    assert cli_main(["narration-qc", "--text-file", str(txt), "--audio", str(good),
                     "--out", str(out_json), "--report", str(out_txt)]) == 0
    assert json.loads(out_json.read_text(encoding="utf-8"))["all_ok"] is True
    assert "PASS" in out_txt.read_text(encoding="utf-8")
    # 空音 → 1
    assert cli_main(["narration-qc", "--audio", str(empty)]) == 1
    # strict 下警告也算失败 → 1
    quiet = _write_wav(tmp_path / "quiet.wav", seconds=1.0, amp=0.008, tail_silence=0.3)
    assert cli_main(["narration-qc", "--audio", str(quiet)]) == 0
    assert cli_main(["narration-qc", "--audio", str(quiet), "--strict"]) == 1
    # 参数错误 → 2
    assert cli_main(["narration-qc"]) == 2
    assert cli_main(["narration-qc", "--text-file", str(tmp_path / "nope.txt")]) == 2
    assert cli_main(["narration-qc", "--audio", str(good),
                     "--audio-texts", "一", "二"]) == 2
