# -*- coding: utf-8 -*-
"""快速视频生成：标题 + 旁白段落 + 音色 ID → 带配音字幕的 mp4。

定位（2026-12-21 用户定案）：桌面软件「生成视频（选音色）」的后端封装。
把 video.build 的复杂配置构造封装起来，调用方只需给最少的输入：
- title：视频标题
- narrations：旁白段落列表（每段一句）
- voice_id：音色库里的音色 ID（晓晓/老杨/自建）
- 可选 steps：步骤图素材；缺省自动用纯文字卡片

流程：
1. 用 draw.draw_steps 出一张步骤图（无步骤时用标题+旁白构造）
2. 用 voice_profile.synthesize 逐段合成音频（音色参数随档案走）
3. 实测每段时长反推 duration（绝不加速语音迁就动画）
4. 构造 video.build 配置并出片

代码规范：逐行注释、多日志、禁用 os 做文件操作（仅 os.environ）。
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

# 日志双份输出
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("viralpipe.quick_video")


def _make_step_image(title: str, narrations: list[str], out: Path, size: str = "16:9") -> Path:
    """生成步骤图素材：标题 + 每段旁白的第一句作为步骤。"""
    from viralpipe.draw import draw_steps
    steps = []
    for i, text in enumerate(narrations):
        # 步骤标题取前 18 字，说明取剩余或简短提示
        short = text[:18]
        steps.append((short, f"第 {i + 1} 段" if len(text) <= 18 else text[18:36]))
    if not steps:
        steps = [(title[:18], "开始")]
    draw_steps(steps, out, size=size)
    log.info("步骤图素材已生成：%s", out)
    return out


def _synthesize_segments(voice_id: str, narrations: list[str], audio_dir: Path,
                         prefix: str = "quick") -> list[float]:
    """逐段合成语音并实测时长，返回每段时长列表。"""
    from viralpipe.voice_clone import _audio_duration, _wav_to_mp3
    from viralpipe.voice_profile import get_profile, synthesize
    audio_dir.mkdir(parents=True, exist_ok=True)
    durations = []
    for i, text in enumerate(narrations):
        # 统一产出 .mp3：video.build 非 sapi 引擎按 .mp3 找复用文件，
        # 克隆音色先合成 wav 再转 mp3，确保下游命中本地复用、不再走 TTS。
        audio = audio_dir / f"seg_{prefix}_{i:02d}.mp3"
        log.info("合成第 %d 段（%d 字）：%s", i + 1, len(text), audio.name)
        kind = get_profile(voice_id)["kind"]
        if kind == "builtin_xiaoxiao":
            # 晓晓：直接出 mp3
            synthesize(voice_id, text, audio)
        else:
            # 克隆：合成 wav → 转 mp3 → 删中间 wav
            from pathlib import Path
            wav = audio.with_suffix(".wav")
            synthesize(voice_id, text, wav)
            _wav_to_mp3(wav, audio)
            wav.unlink(missing_ok=True)
        d = _audio_duration(audio)
        durations.append(d)
        log.info("第 %d 段时长 %.2fs", i + 1, d)
    return durations


def build_video(title: str, narrations: list[str], voice_id: str, out_dir: Path, *,
                size: str = "16:9", avatar=None, avatar_options: dict = None,
                avatar_mode: str = "energy") -> Path:
    """主入口：标题 + 旁白 + 音色 → mp4。

    :param title: 视频标题
    :param narrations: 旁白段落列表（每段一句）
    :param voice_id: 音色 ID（音色库中任一）
    :param out_dir: 输出目录（自动建）
    :param size: 步骤图尺寸（16:9/9:16/3:4）
    :return: 生成的 mp4 路径
    """
    from viralpipe.voice_profile import get_profile
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = __import__("datetime").datetime.now().strftime("%Y%m%d-%H%M%S")
    stem = f"视频-{stamp}"
    video_name = get_profile(voice_id)["name"]
    # 1) 素材图
    images_dir = out_dir / "images"
    images_dir.mkdir(parents=True, exist_ok=True)
    step_img = _make_step_image(title, narrations, images_dir / f"{stem}_steps.png", size=size)
    # 2) 语音合成
    audio_dir = out_dir / "audio"
    durations = _synthesize_segments(voice_id, narrations, audio_dir)
    # 3) 构造 video 配置
    segments = []
    # 封面段（第一段做封面）
    segments.append({
        "type": "cover", "duration": round(durations[0] + 0.8, 2),
        "lines": [title[:20], " viralpipe · 步骤演示", video_name + " 配音", ""],
        "line_y": [140, 210, 280, 340],
        "line_size": [38, 24, 22, 18],
        "line_bold": [True, False, False, False],
        "image": "steps", "subtitle": narrations[0], "narration": narrations[0],
    })
    # 其余段做 step 卡片
    for i in range(1, len(narrations)):
        segments.append({
            "type": "step", "duration": round(durations[i] + 0.8, 2),
            "image": "steps", "crop": [40, 118, 1160, 318],
            "title": f"第 {i + 1} 步",
            "subtitle": narrations[i][:60],
            "tip": f"跟着做：第 {i + 1} / {len(narrations)} 段",
            "badge": f"{i + 1:02d}",
            "narration": narrations[i],
        })
    cfg = {
        "root": str(out_dir), "output_dir": "videos", "name": stem,
        "header": title[:30], "header_tag": "步骤演示",
        "width": 1920, "height": 1080, "fps": 24, "buffer_sec": 0.8,
        # 音频已全部本地化为 mp3，voice_engine 仅作占位（video.build 命中复用后不再调 TTS）
        "voice_engine": "xiaoxiao",
        "voice_reuse_local": True, "audio_dir": str(audio_dir), "audio_prefix": "quick",
        "images": {"steps": str(step_img.relative_to(out_dir)).replace("\\", "/")},
        "colors": {}, "segments": segments,
    }
    cfg_path = out_dir / f"{stem}_config.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    log.info("视频配置已写：%s", cfg_path)
    # 4) 出片
    from viralpipe.video import build
    build(cfg)
    mp4 = out_dir / "videos" / f"{stem}.mp4"
    # 5) 可选照片角落出镜：energy=能量包络节奏动画，lipsync=Wav2Lip 音频驱动真口型
    if avatar:
        log.info("叠加照片角落头像（模式 %s）：%s", avatar_mode, avatar)
        if avatar_mode == "lipsync":
            from viralpipe.lipsync import overlay_lipsync
            overlay_lipsync(mp4, avatar, options=avatar_options)
        else:
            from viralpipe.avatar import overlay_avatar
            overlay_avatar(mp4, avatar, options=avatar_options)
    # 最终成片音轨门禁（2026-12-31 缺陷回流）：桌面端出片同样必须实测有声
    from viralpipe.audio_check import assert_audio_ok
    qc = assert_audio_ok(mp4)
    log.info("成片音轨门禁 PASS：codec=%s mean=%sdB max=%sdB 静音占比=%.1f%%",
             qc["stream"]["codec"], qc["level"]["mean_db"], qc["level"]["max_db"],
             qc["silence"]["ratio"] * 100)
    log.info("视频生成完成：%s", mp4)
    return mp4
