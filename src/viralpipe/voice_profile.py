# -*- coding: utf-8 -*-
"""音色档案库：晓晓 / 老杨 / 用户自建克隆音色统一管理。

设计定位（2026-12-21 用户定案）：
- 音色不再写死两个引擎，而是「可管理的音色库」：内置晓晓、老杨 + 用户录音自建音色；
- 用户录入声音 → 一键生成克隆音色 → 自己命名 → 存进库；
- 每个音色带可调参数（晓晓语速 / 克隆音色帧上限、采样模式等）；
- 合成与视频生成时按音色 ID 选一个，参数随音色走。

存储：用户目录 ~/viralpipe_voices/（避开只读 exe 目录，跨会话持久化）
- profiles.json：音色库清单（id / name / kind / prompt / params / created）
- prompts/：克隆音色的参考音频（ASCII 文件名，规避 sentencepiece 中文路径坑）
- uploads/：原始上传录音（留档，便于重新建档）

内置音色：
- xiaoxiao：晓晓神经女声，edge-tts 联网，零配置（kind=builtin_xiaoxiao）
- laoyang：老杨，MOSS-TTS-Nano 本地克隆，用默认参考音频（kind=builtin_clone）

合规红线：只克隆本人声音或持书面授权样本，建档时须显式声明 consent=True。

代码规范：逐行注释、多日志输出、禁用 os 做文件/进程管理（仅 os.environ 读环境变量）。
"""
from __future__ import annotations

import json
import logging
import shutil
from datetime import datetime
from pathlib import Path

# 日志双份输出（控制台 + logger），便于无人值守排查
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("viralpipe.voice_profile")

# ===== 存储路径（用户目录，跨会话持久化，exe 只读也照样写）=====
VOICE_HOME = Path.home() / "viralpipe_voices"
PROFILES_FILE = VOICE_HOME / "profiles.json"
PROMPTS_DIR = VOICE_HOME / "prompts"
UPLOADS_DIR = VOICE_HOME / "uploads"

# ===== 音色类型 =====
KIND_XIAOXIAO = "builtin_xiaoxiao"  # 晓晓：联网神经语音
KIND_CLONE = "clone"                # 克隆音色：本地 MOSS-TTS-Nano（含内置老杨）

# ===== 内置音色默认参数 =====
DEFAULT_XIAOXIAO_PARAMS = {"rate": "+8%"}  # 晓晓语速（edge-tts rate 字符串）
DEFAULT_CLONE_PARAMS = {                    # 克隆音色参数
    "max_frames": 1000,                     # 帧上限（长文本调大）
    "sample_mode": "fixed",                 # 采样模式 greedy/fixed/full
    "voice_clone_max_text_tokens": 75,      # 长文本分块 token 预算
}

# ===== 内置音色（不可删除，参数可改）=====
BUILTIN_PROFILES = [
    {
        "id": "xiaoxiao", "name": "晓晓", "kind": KIND_XIAOXIAO,
        "prompt": "", "params": dict(DEFAULT_XIAOXIAO_PARAMS),
        "builtin": True, "consent": True,
        "created": "2026-12-21",
    },
    {
        "id": "laoyang", "name": "老杨", "kind": KIND_CLONE,
        "prompt": "",  # 空 = 用 voice_clone.prompt_wav() 默认参考音频
        "params": dict(DEFAULT_CLONE_PARAMS),
        "builtin": True, "consent": True,
        "created": "2026-12-21",
    },
]


def _ensure_dirs() -> None:
    """确保音色库目录齐全（幂等，多次调用无副作用）。"""
    VOICE_HOME.mkdir(parents=True, exist_ok=True)
    PROMPTS_DIR.mkdir(parents=True, exist_ok=True)
    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)


def _default_profiles() -> list[dict]:
    """返回内置音色库的深拷贝（避免调用方改动污染常量）。"""
    return [dict(p, params=dict(p["params"])) for p in BUILTIN_PROFILES]


def load_profiles() -> list[dict]:
    """读取音色库：文件不存在时自动写入内置音色并返回。

    :return: 音色档案列表（含内置 + 自定义）
    """
    _ensure_dirs()
    if not PROFILES_FILE.exists():
        profiles = _default_profiles()
        save_profiles(profiles)
        log.info("音色库首次初始化：%d 个内置音色", len(profiles))
        return profiles
    try:
        data = json.loads(PROFILES_FILE.read_text(encoding="utf-8"))
        # 结构兜底：损坏/空文件时退回内置
        if not isinstance(data, list) or not data:
            raise ValueError("音色库格式异常")
        # 确保内置音色始终存在（老版本库升级兼容）
        ids = {p.get("id") for p in data}
        for b in _default_profiles():
            if b["id"] not in ids:
                data.insert(0, b)
                log.info("补齐内置音色：%s", b["id"])
        return data
    except Exception as e:  # 损坏按空库重建，绝不因配置文件崩掉软件
        log.warning("音色库读取失败（%s），重建内置音色", e)
        profiles = _default_profiles()
        save_profiles(profiles)
        return profiles


def save_profiles(profiles: list[dict]) -> None:
    """写入音色库（原子替换：先写临时文件再改名，防中断写坏）。"""
    _ensure_dirs()
    tmp = PROFILES_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(profiles, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(PROFILES_FILE)
    log.info("音色库已保存：%d 个音色", len(profiles))


def get_profile(profile_id: str) -> dict:
    """按 ID 取音色档案，不存在抛 ValueError。"""
    for p in load_profiles():
        if p.get("id") == profile_id:
            return p
    raise ValueError(f"音色不存在：{profile_id}")


def _safe_id(name: str) -> str:
    """把用户命名的音色名转成 ASCII 安全 ID（路径/文件名用）。"""
    import re
    s = re.sub(r"[^A-Za-z0-9_-]+", "_", name.strip()).strip("_")
    return s or "voice"


def create_clone_profile(name: str, audio_path: Path | str, *,
                         consent: bool = False, params: dict | None = None) -> dict:
    """录入声音 → 一键建克隆音色档案。

    流程：校验同意声明 → 复制录音到 ASCII 文件名 → 建档 → 写回音色库。

    :param name: 用户给音色起的名字（如「我的声音」「小雨」）
    :param audio_path: 用户录制的参考音频（wav/mp3，任意中文路径）
    :param consent: 是否声明为本人声音或授权样本（合规红线，必须 True）
    :param params: 覆盖默认克隆参数（max_frames / sample_mode / voice_clone_max_text_tokens）
    :return: 新建的音色档案 dict
    """
    # 合规校验：未声明同意直接拒绝
    if not consent:
        raise ValueError("合规要求：请确认只克隆本人声音或持书面授权样本")
    name = str(name).strip()
    if not name:
        raise ValueError("音色名称不能为空")
    src = Path(audio_path)
    if not src.exists() or src.stat().st_size < 2000:
        raise ValueError(f"参考音频不存在或过小：{src}")
    _ensure_dirs()
    # 生成唯一 ID：名字 ASCII 化 + 时间戳后缀（防重名覆盖）
    base = _safe_id(name)
    stamp = datetime.now().strftime("%H%M%S")
    pid = f"{base}_{stamp}"
    # 参考音频统一转 wav 44.1k 单声道，存 ASCII 名（sentencepiece 中文路径坑）
    prompt = PROMPTS_DIR / f"{pid}.wav"
    _to_reference_wav(src, prompt)
    # 合并参数：默认 + 用户覆盖
    merged = dict(DEFAULT_CLONE_PARAMS)
    if params:
        for k in DEFAULT_CLONE_PARAMS:
            if k in params:
                merged[k] = params[k]
    # 建档
    profile = {
        "id": pid, "name": name, "kind": KIND_CLONE,
        "prompt": str(prompt), "params": merged,
        "builtin": False, "consent": True,
        "created": datetime.now().strftime("%Y-%m-%d"),
        "source": str(src),
    }
    profiles = load_profiles()
    profiles.append(profile)
    save_profiles(profiles)
    log.info("克隆音色已建档：%s（id=%s）", name, pid)
    return profile


def _to_reference_wav(src: Path, dst: Path) -> None:
    """参考音频统一转 44.1kHz 单声道 wav（用 ffmpeg，零额外依赖）。

    克隆音色对采样率敏感，统一格式可提升稳定性；文件名 ASCII 规避中文路径坑。
    """
    import imageio_ffmpeg
    import subprocess
    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    proc = subprocess.run(
        [ffmpeg, "-y", "-i", str(src), "-ar", "44100", "-ac", "1",
         "-c:a", "pcm_s16le", str(dst)],
        capture_output=True, text=True)
    if proc.returncode != 0 or not dst.exists() or dst.stat().st_size < 2000:
        raise RuntimeError(f"参考音频转换失败：{proc.stderr[-300:]}")
    log.info("参考音频已转 wav：%s（%d B）", dst.name, dst.stat().st_size)


def update_profile(profile_id: str, *, name: str | None = None,
                   params: dict | None = None) -> dict:
    """修改音色：改名 / 调参数（内置音色也可调参数，但不能改类型）。"""
    profiles = load_profiles()
    for p in profiles:
        if p.get("id") != profile_id:
            continue
        if name is not None:
            nm = str(name).strip()
            if not nm:
                raise ValueError("音色名称不能为空")
            p["name"] = nm
        if params:
            # 参数白名单：只更新已知键，防脏数据
            known = DEFAULT_CLONE_PARAMS if p["kind"] == KIND_CLONE else DEFAULT_XIAOXIAO_PARAMS
            for k in known:
                if k in params:
                    p["params"][k] = params[k]
        save_profiles(profiles)
        log.info("音色已更新：%s", profile_id)
        return p
    raise ValueError(f"音色不存在：{profile_id}")


def delete_profile(profile_id: str) -> dict:
    """删除自定义音色（内置音色不可删），同时删除参考音频。"""
    profiles = load_profiles()
    for i, p in enumerate(profiles):
        if p.get("id") != profile_id:
            continue
        if p.get("builtin"):
            raise ValueError("内置音色不可删除")
        # 删参考音频（存在才删）
        if p.get("prompt"):
            Path(p["prompt"]).unlink(missing_ok=True)
        removed = profiles.pop(i)
        save_profiles(profiles)
        log.info("音色已删除：%s", profile_id)
        return removed
    raise ValueError(f"音色不存在：{profile_id}")


def synthesize(profile_id: str, text: str, out_path: Path | str) -> Path:
    """统一合成入口：按音色档案分派到晓晓或克隆引擎，参数随音色走。

    :param profile_id: 音色 ID（load_profiles 中任一）
    :param text: 要念的文本
    :param out_path: 输出路径（晓晓 mp3 / 克隆 wav，由调用方决定后缀）
    :return: 实际输出路径
    """
    p = get_profile(profile_id)
    text = str(text).strip()
    if not text:
        raise ValueError("文本不能为空")
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    if p["kind"] == KIND_XIAOXIAO:
        # 晓晓：联网神经语音，语速参数随音色走
        from viralpipe.voice import synth_text
        rate = str(p["params"].get("rate", "+8%"))
        # synth_text 当前不收 rate，用模块级临时覆盖不安全；直接调 edge-tts 单段
        log.info("晓晓合成：rate=%s，%d 字", rate, len(text))
        return _synth_xiaoxiao_with_rate(text, out, rate=rate)
    # 克隆音色：本地 MOSS-TTS-Nano，参考音频与参数随音色走
    from viralpipe.voice_clone import synth as clone_synth
    params = p["params"]
    prompt = p.get("prompt") or None  # 空 = 用默认（老杨）
    log.info("克隆合成：%s，%d 字，max_frames=%s", p["name"], len(text),
             params.get("max_frames"))
    return clone_synth(
        text, out, prompt=prompt,
        max_frames=int(params.get("max_frames", 1000)),
    )


def _synth_xiaoxiao_with_rate(text: str, out: Path, rate: str) -> Path:
    """晓晓单段合成（带语速参数）：复用 voice 的重试/超时/空文件清理。"""
    import asyncio
    import edge_tts
    from viralpipe.voice import MIN_BYTES, VOICE

    async def one():
        """单次合成：5 次重试 + 22s 超时，成功落盘。"""
        for k in range(5):
            buf = []
            try:
                c = edge_tts.Communicate(text, VOICE, rate=rate)
                async def run():
                    """流式收包：只取 audio 块。"""
                    async for ch in c.stream():
                        if ch["type"] == "audio":
                            buf.append(ch["data"])
                await asyncio.wait_for(run(), timeout=22)
                if len(b"".join(buf)) > MIN_BYTES:
                    out.write_bytes(b"".join(buf))
                    return
            except Exception as e:
                log.warning("晓晓第 %d 次失败：%s", k + 1, e)
            await asyncio.sleep(0.5)
        raise RuntimeError(f"晓晓合成失败（5 次重试）：{out}")

    asyncio.run(one())
    log.info("晓晓合成成功：%s（%d B）", out, out.stat().st_size)
    return out
