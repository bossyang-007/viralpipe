# -*- coding: utf-8 -*-
"""晓晓神经语音模块：探活 + 断点续传批量合成 + 实测时长反推。

踩坑经验（来自爆文工厂实战）：
- 晓晓 WebSocket 时通时断，须用 18 秒短超时探活，勿一次失败判永久不通；
- 合成失败会留 0 字节空文件，断点续传按「文件大小>2000B」判成功而非文件存在；
- 失败段先删除空文件再重试，8 轮 x 每段 5 次 x 22s 超时可扛住时通时断；
- 音频段文件名必须带本期独立前缀，防止并行场次互相覆盖旁白。
"""
import asyncio
import json
import logging
import re
import subprocess
from pathlib import Path

# 日志双份输出（控制台 + logger），便于无人值守排查
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("viralpipe.voice")

# 默认音色与语速：晓晓微软 WaveNet 神经女声，+8% 语速自然流畅
VOICE = "zh-CN-XiaoxiaoNeural"
RATE = "+8%"
# 成功判定阈值（字节）：低于此值视为空文件/半截文件
MIN_BYTES = 2000
# ffmpeg 可执行文件：优先 imageio-ffmpeg 自带，失败回退系统 PATH
try:
    import imageio_ffmpeg
    FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
except Exception:  # pragma: no cover - 环境兜底
    FFMPEG = "ffmpeg"


def _probe_timeout() -> int:
    """探活超时秒数：18 秒短超时，快速失败快速重试。"""
    return 18


async def probe_xiaoxiao(out_dir: Path | str = "videos/audio") -> bool:
    """探活晓晓 edge-tts WebSocket。

    :param out_dir: 探活临时音频目录（复用正式目录，方便排查）
    :return: True=通了（立刻批量合成），False=不通（降级 neural/sapi）
    """
    import edge_tts  # 延迟导入：探活失败时其他模块仍可用

    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    probe_file = out / "probe_xiaoxiao.mp3"
    try:
        # 18 秒短超时：时通时断的场景下快速探明当前状态
        c = edge_tts.Communicate("测试探活", VOICE, rate=RATE)
        await asyncio.wait_for(c.save(str(probe_file)), timeout=_probe_timeout())
        log.info("PROBE_OK")
        return True
    except Exception as e:  # 网络不通/超时/服务异常统一走这里
        log.warning("PROBE_FAIL: %s %s", type(e).__name__, e)
        return False


async def _synth_one(text: str, path: Path, tries: int = 5) -> None:
    """单段合成：5 次重试，22s 超时，失败删空文件。

    :param text: 本段旁白文本
    :param path: 目标 mp3 路径（含独立前缀）
    :param tries: 单段最大重试次数
    """
    import edge_tts

    last_err = None
    for k in range(tries):
        try:
            # 22 秒超时：超过即认为本次连接挂起，放弃本次
            c = edge_tts.Communicate(text, VOICE, rate=RATE)
            await asyncio.wait_for(c.save(str(path)), timeout=22)
            if path.stat().st_size > MIN_BYTES:
                return  # 成功：文件大小达标
        except Exception as e:  # 记录最后一次错误，供最终报错
            last_err = e
        # 失败清理：删除空文件/半截文件，保证下轮续传重新合成
        if path.exists() and path.stat().st_size <= MIN_BYTES:
            path.unlink()
        await asyncio.sleep(0.5)
    raise RuntimeError(f"TTS failed after {tries} tries: {last_err}")


def mp3_duration(path: Path) -> float:
    """用 ffmpeg 读取 mp3 实测时长（秒），失败抛异常。"""
    p = subprocess.run([FFMPEG, "-i", str(path)], capture_output=True, text=True)
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", p.stderr)
    if not m:
        raise RuntimeError(f"no duration: {path}")
    # hh:mm:ss.ss 拆解为总秒数
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))


async def _synth_batch(cfg_path: Path, prefix: str) -> None:
    """批量合成主流程（async）：断点续传 + 时长反推写回配置。"""
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    audio_dir = cfg_path.parent / "videos/audio"
    audio_dir.mkdir(parents=True, exist_ok=True)
    # 只处理有旁白的段落
    segs = [s for s in cfg["segments"] if s.get("narration")]

    # 第一遍：已锁定的跳过（续传核心），未成功的进待办
    todo = []
    for i, s in enumerate(segs):
        p = audio_dir / f"seg_{prefix}_{i:02d}.mp3"
        if p.exists() and p.stat().st_size > MIN_BYTES:
            log.info("seg_%s_%02d 已锁定 %dB，跳过", prefix, i)
        else:
            todo.append((i, p))

    # 最多 8 轮：每轮把失败段重新入队，扛住时通时断
    for rnd in range(1, 9):
        if not todo:
            break
        log.info("=== 第 %d 轮，待合成 %d 段 ===", rnd, len(todo))
        failed = []
        for i, p in todo:
            try:
                await _synth_one(segs[i]["narration"], p)
                log.info("seg_%s_%02d OK %dB", prefix, i, p.stat().st_size)
            except Exception as e:
                log.error("seg_%s_%02d FAIL: %s", prefix, i, e)
                failed.append((i, p))
        todo = failed

    if todo:
        raise SystemExit("仍有段落未合成成功，中止")

    # 全部成功：实测时长 + 0.8s 缓冲反推 duration 写回配置，绝不加速语音迁就动画
    durs = []
    for i, s in enumerate(segs):
        d = mp3_duration(audio_dir / f"seg_{prefix}_{i:02d}.mp3")
        durs.append(d)
        s["duration"] = round(d + 0.8, 2)      # 段落动画时长 = 语音时长 + 缓冲
        s["narration_sec"] = round(d, 2)       # 实测语音时长（调试用）
    # 锁定本地复用：混音阶段直接用本地 mp3，零网络依赖防断网
    cfg["voice_engine"] = "xiaoxiao"
    cfg["voice_xiaoxiao_rate"] = RATE
    cfg["voice_reuse_local"] = True
    cfg["audio_dir"] = str(audio_dir)
    cfg["audio_prefix"] = prefix
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    log.info("总语音时长: %.2fs", sum(durs))
    log.info("CONFIG_UPDATED")


def synth_batch(cfg_path: Path | str, prefix: str = "vp") -> None:
    """同步入口：断点续传批量合成晓晓语音并写回配置。

    :param cfg_path: 视频配置 JSON 路径（含 segments[].narration）
    :param prefix: 音频段独立前缀，防并行场次覆盖
    """
    asyncio.run(_synth_batch(Path(cfg_path), prefix))
