# -*- coding: utf-8 -*-
"""音色档案库单元测试：mock 掉用户目录与真实合成，只验证编排逻辑。

覆盖率目标：
- 内置音色初始化（晓晓/老杨两条，参数默认）
- 音色库损坏时重建兜底
- 录音建档：合规声明 / 命名 / 参考音频转换 / 参数合并
- 改名 / 调参 / 删除（内置不可删）
- 统一合成入口按音色类型分派（晓晓 / 克隆）
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from viralpipe import voice_profile as vp


@pytest.fixture
def voice_home(tmp_path, monkeypatch):
    """把音色库根目录指向临时目录，隔离真实用户目录。"""
    home = tmp_path / "voices"
    monkeypatch.setattr(vp, "VOICE_HOME", home)
    monkeypatch.setattr(vp, "PROFILES_FILE", home / "profiles.json")
    monkeypatch.setattr(vp, "PROMPTS_DIR", home / "prompts")
    monkeypatch.setattr(vp, "UPLOADS_DIR", home / "uploads")
    return home


def test_load_profiles_initializes_builtins(voice_home):
    """首次加载自动写内置音色：晓晓 + 老杨。"""
    profiles = vp.load_profiles()
    ids = [p["id"] for p in profiles]
    assert ids == ["xiaoxiao", "laoyang"]
    assert profiles[0]["kind"] == vp.KIND_XIAOXIAO
    assert profiles[1]["kind"] == vp.KIND_CLONE
    assert profiles[0]["params"]["rate"] == "+8%"
    assert profiles[1]["params"]["max_frames"] == 1000
    assert vp.PROFILES_FILE.exists()


def test_load_profiles_rebuilds_on_corrupt(voice_home):
    """音色库文件损坏时重建内置，不崩。"""
    voice_home.mkdir(parents=True, exist_ok=True)
    vp.PROFILES_FILE.write_text("not json", encoding="utf-8")
    profiles = vp.load_profiles()
    assert [p["id"] for p in profiles] == ["xiaoxiao", "laoyang"]


def test_load_profiles_adds_missing_builtins(voice_home):
    """旧库缺内置音色时自动补齐（升级兼容）。"""
    vp.save_profiles([{"id": "custom", "name": "自建", "kind": vp.KIND_CLONE,
                       "prompt": "", "params": {}, "builtin": False, "consent": True}])
    profiles = vp.load_profiles()
    ids = [p["id"] for p in profiles]
    assert "xiaoxiao" in ids and "laoyang" in ids and "custom" in ids


def test_create_clone_profile_requires_consent(voice_home, tmp_path):
    """合规红线：未声明同意直接拒绝建档。"""
    audio = tmp_path / "me.wav"
    audio.write_bytes(b"x" * 3000)
    with pytest.raises(ValueError, match="本人声音"):
        vp.create_clone_profile("我的声音", audio, consent=False)


def test_create_clone_profile(voice_home, tmp_path, monkeypatch):
    """录音建档：命名 / 参考音频转换 / 参数合并 / 写回库。"""
    audio = tmp_path / "me.wav"
    audio.write_bytes(b"x" * 3000)
    # mock 转 wav：直接复制假音频到目标
    monkeypatch.setattr(vp, "_to_reference_wav",
                        lambda src, dst: dst.write_bytes(b"w" * 3000))
    p = vp.create_clone_profile("小雨", audio, consent=True,
                                params={"max_frames": 600})
    assert p["name"] == "小雨"
    assert p["builtin"] is False
    assert p["consent"] is True
    assert p["params"]["max_frames"] == 600  # 用户覆盖
    assert p["params"]["sample_mode"] == "fixed"  # 默认保留
    assert Path(p["prompt"]).exists()
    # 库里确实多了一个
    assert len(vp.load_profiles()) == 3


def test_update_profile_params_and_name(voice_home):
    """改名 / 调参：内置音色也能调参数。"""
    vp.update_profile("xiaoxiao", name="晓晓姐", params={"rate": "+20%"})
    p = vp.get_profile("xiaoxiao")
    assert p["name"] == "晓晓姐"
    assert p["params"]["rate"] == "+20%"


def test_delete_profile_keeps_builtin(voice_home, tmp_path, monkeypatch):
    """内置音色不可删；自定义音色可删且参考音频一并清理。"""
    audio = tmp_path / "me.wav"
    audio.write_bytes(b"x" * 3000)
    monkeypatch.setattr(vp, "_to_reference_wav",
                        lambda src, dst: dst.write_bytes(b"w" * 3000))
    p = vp.create_clone_profile("测试音色", audio, consent=True)
    with pytest.raises(ValueError, match="内置音色不可删除"):
        vp.delete_profile("laoyang")
    prompt = Path(p["prompt"])
    vp.delete_profile(p["id"])
    assert not prompt.exists()
    assert [x["id"] for x in vp.load_profiles()] == ["xiaoxiao", "laoyang"]


def test_synthesize_dispatches_by_kind(voice_home, tmp_path, monkeypatch):
    """统一合成入口：晓晓走 synth_text，克隆走 voice_clone.synth。"""
    calls = []
    monkeypatch.setattr(vp, "_synth_xiaoxiao_with_rate",
                        lambda text, out, rate: (calls.append(("xiao", rate)), out)[1])
    import viralpipe.voice_clone as vc
    monkeypatch.setattr(vc, "synth",
                        lambda text, out, **kw: (calls.append(("clone", kw)), out)[1])
    out1 = vp.synthesize("xiaoxiao", "你好", tmp_path / "a.mp3")
    out2 = vp.synthesize("laoyang", "你好", tmp_path / "b.wav")
    assert out1 == tmp_path / "a.mp3" and out2 == tmp_path / "b.wav"
    assert calls[0][0] == "xiao" and calls[0][1] == "+8%"
    assert calls[1][0] == "clone" and calls[1][1]["max_frames"] == 1000


def test_synthesize_unknown_profile(voice_home):
    """不存在的音色 ID 抛明确错误。"""
    with pytest.raises(ValueError, match="音色不存在"):
        vp.synthesize("nope", "你好", Path("x.mp3"))
