# -*- coding: utf-8 -*-
"""晓晓神经语音模块：探活 + 断点续传批量合成 + 实测时长反推 + 字级时间戳。

踩坑经验（来自爆文工厂实战）：
- 晓晓 WebSocket 时通时断，须用 18 秒短超时探活，勿一次失败判永久不通；
- 合成失败会留 0 字节空文件，断点续传按「文件大小>2000B」判成功而非文件存在；
- 失败段先删除空文件再重试，8 轮 x 每段 5 次 x 22s 超时可扛住时通时断；
- 音频段文件名必须带本期独立前缀，防止并行场次互相覆盖旁白；
- edge-tts 7.x 默认 boundary="SentenceBoundary"，必须显式传 boundary="WordBoundary"
  才吐字级时间戳（2026-12-20 实测：中文按词吐事件，秒级 offset，标点不单独吐但可顺延）；
- 字级时间戳写进 <段名>.words.json（sidecar），video.py 字幕按真实发音进度显形，
  取代按段长等比例的打字机粗对齐——这是合成时"白送"的对齐，零模型零显卡零额外依赖。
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


async def _synth_one(text: str, path: Path, tries: int = 5):
    """单段合成：5 次重试，22s 超时，失败删空文件；顺路抓字级时间戳。

    :param text: 本段旁白文本
    :param path: 目标 mp3 路径（含独立前缀）
    :param tries: 单段最大重试次数
    :return: 字级时间戳列表 [{"t": 秒, "text": 词}, ...]；抓不到时返回空列表
    """
    import edge_tts

    last_err = None
    for k in range(tries):
        buf = []   # 音频字节缓冲（list 便于内层闭包追加，最后 join）
        words = []  # 字级时间戳缓冲：WordBoundary 事件按序收集
        try:
            # boundary 必须显式 WordBoundary（7.x 默认 SentenceBoundary 不吐字级事件）
            c = edge_tts.Communicate(text, VOICE, rate=RATE, boundary="WordBoundary")

            async def _run():
                # 流式收包：audio 块拼音频，WordBoundary 块记时间戳（offset 单位 100ns）
                async for ch in c.stream():
                    if ch["type"] == "audio":
                        buf.append(ch["data"])
                    elif ch["type"] == "WordBoundary":
                        words.append({"t": round(ch["offset"] / 1e7, 3),
                                      "text": ch["text"]})

            await asyncio.wait_for(_run(), timeout=22)
            if len(b"".join(buf)) > MIN_BYTES:
                path.write_bytes(b"".join(buf))  # 合成即落盘（与 save() 等价的产物）
                return words  # 成功：连同字级时间戳一起交回
            last_err = "small file"
        except Exception as e:  # 记录最后一次错误，供最终报错
            last_err = e
        words = []  # 本轮失败：时间戳作废，重试重来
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
    words_map = {}  # 段序号 -> 字级时间戳列表（本轮新合成的段落才有）
    for rnd in range(1, 9):
        if not todo:
            break
        log.info("=== 第 %d 轮，待合成 %d 段 ===", rnd, len(todo))
        failed = []
        for i, p in todo:
            try:
                w = await _synth_one(segs[i]["narration"], p)
                words_map[i] = w  # 记下字级时间戳，全部成功后统一写 sidecar
                log.info("seg_%s_%02d OK %dB words=%d", prefix, i, p.stat().st_size, len(w))
            except Exception as e:
                log.error("seg_%s_%02d FAIL: %s", prefix, i, e)
                failed.append((i, p))
        todo = failed

    if todo:
        raise SystemExit("仍有段落未合成成功，中止")

    # 字级时间戳 sidecar：写 <段名>.words.json，video.py 字幕逐字对齐用
    # 续传跳过的旧段不补（其 sidecar 若之前已写过仍在，没有就降级打字机）
    for i, w in words_map.items():
        if not w:
            continue  # 抓不到时间戳的段不写空文件，让 video 走降级
        side = audio_dir / f"seg_{prefix}_{i:02d}.words.json"
        side.write_text(
            json.dumps({"text": segs[i]["narration"], "words": w}, ensure_ascii=False),
            encoding="utf-8")
    if words_map:
        log.info("字级时间戳 sidecar 已写 %d 段", len(words_map))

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


def synth_text(text: str, out_path: Path | str, tries: int = 5) -> Path:
    """单段合成：文本 → mp3（晓晓音色，供桌面软件 UI 试听）。

    复用 _synth_one 的重试 / 22s 超时 / 空文件清理逻辑，字级时间戳此处用不到。
    晓晓走 edge-tts 联网合成，网络不通时抛 RuntimeError，由上层 UI 提示。

    :param text: 要念的中文文本
    :param out_path: 目标 mp3 路径（可含中文）
    :param tries: 单段最大重试次数（默认 5）
    :return: 实际输出 mp3 路径
    """
    # 目标目录：不存在则创建（产物写用户目录，避开只读 exe 目录）
    dst = Path(out_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    # 调底层 async 单段合成，丢弃字级时间戳返回值
    asyncio.run(_synth_one(text, dst, tries=tries))
    log.info("晓晓单段合成成功：%s（%d 字）", dst, len(text))
    return dst


def synth_batch(cfg_path: Path | str, prefix: str = "vp") -> None:
    """同步入口：断点续传批量合成晓晓语音并写回配置。

    :param cfg_path: 视频配置 JSON 路径（含 segments[].narration）
    :param prefix: 音频段独立前缀，防并行场次覆盖
    """
    asyncio.run(_synth_batch(Path(cfg_path), prefix))
