# -*- coding: utf-8 -*-
"""老杨音色：MOSS-TTS-Nano 零样本声音克隆，作为 viralpipe 的默认可选音色引擎。

设计定位（2026-12-21 用户定案）：
- 音色名「老杨」= 用户本人录音的克隆音色，与默认晓晓并列，作为可选引擎；
- _MODEL_DIR / _PROMPT_WAV 一律走环境变量或配置文件，绝不硬编码密钥类信息；
- 与 voice.synth_batch 同签名，产出 seg_<prefix>_XX.mp3 并写回配置，
  下游 video.py 零改动直接复用本地音频（无字级时间戳 sidecar → 自动降级打字机）。

踩坑固化（来自 _poc_moss_clone 实战，缺一不可）：
1. sentencepiece.LoadFromFile 在 Windows 不接受中文路径，且官方 resolve() 会把
   junction 解析回中文真实路径 —— 运行时与模型必须放「真实」纯 ASCII 目录；
2. onnxruntime 新版 pyd 依赖 MSVCP140_1.dll，系统缺时从 OneDrive/WPS 自带
   运行库复制到 onnxruntime/capi 即可（本模块自检给出提示，不自动改系统）；
3. WeTextProcessing 可选依赖（pynini/tn）Windows 常缺，加 --disable-wetext-processing 关闭；
4. torch/torchaudio 在推理链路只用于读参考音频，用 stubs/ 的 numpy+soundfile 顶替，
   省掉 200MB PyTorch 安装；
5. 长文本会截断，必须按字数调大 --max-new-frames；
6. 打包态（exe）下 sys.executable 指向 exe 自身而非 python，无法像开发态那样用子进程拉起
   推理脚本 —— 改为把 ASCII 运行时与 stubs 加入 sys.path 后，进程内直接调 infer_onnx.main()；
7. 合规红线：只克隆本人声音或持书面授权的样本，不克隆他人。

代码规范：逐行注释、多日志输出、禁用 os 做文件/进程管理（仅 os.environ 读环境变量）。
"""
from __future__ import annotations

import logging
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

# 日志双份输出（控制台 + logger），便于无人值守排查
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("viralpipe.voice_clone")

# ===== 音色常量 =====
# 音色引擎标识：写进配置的 voice_engine 字段
VOICE_LAOYANG = "laoyang"
# 展示名：日志与文档里统一叫「老杨」
LAOYANG_LABEL = "老杨"

# ===== 环境变量（配置全部外部化，零硬编码）=====
# 模型目录：含两个 ONNX 子目录（MOSS-TTS-Nano-100M-ONNX / MOSS-Audio-Tokenizer-Nano-ONNX）
ENV_MODEL_DIR = "VP_LAOYANG_MODEL_DIR"
# 参考音频：本人 15 秒干净样本（wav，单一音色），缺省取模型目录下的 laoyang_ref.wav
ENV_PROMPT_WAV = "VP_LAOYANG_PROMPT"
# 缺省模型目录：本机 POC 已下载好的 ASCII 真实目录（可被环境变量覆盖）
DEFAULT_MODEL_DIR = Path("C:/moss_poc_models_real")

# 官方运行时的两个模型子目录名（用于自检）
MODEL_SUBDIRS = ("MOSS-TTS-Nano-100M-ONNX", "MOSS-Audio-Tokenizer-Nano-ONNX")
# 推理用 ffmpeg：优先 imageio-ffmpeg 自带，失败回退系统 PATH
try:
    import imageio_ffmpeg
    FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
except Exception:  # pragma: no cover - 环境兜底
    FFMPEG = "ffmpeg"


def _runtime_dir() -> Path:
    """把官方运行时脚本从库内 _moss/ 复制到 ASCII 临时目录并返回。

    sentencepiece 在 Windows 不接受中文路径，且官方 resolve() 会把 junction 解析回
    中文真实路径。库本身装在中文路径（如 D:/abb/教程视频制作神器/...）时，
    必须把运行时脚本放到 tempfile 的纯 ASCII 目录再从那里执行。

    :return: ASCII 临时运行时目录（含 infer_onnx.py / stubs / moss_tts_nano 包）
    """
    # 源：库内的 _moss 目录（随包发布，官方脚本原样不改）
    src = Path(__file__).resolve().parent / "_moss"
    # 目标：系统临时目录下的固定子目录（Windows 通常为 C:/Users/.../AppData/Local/Temp）
    dst = Path(tempfile.gettempdir()) / "viralpipe_moss_runtime"
    dst.mkdir(parents=True, exist_ok=True)
    # 逐文件复制：比大小决定是否需要更新（库升级后自动刷新）
    for p in src.rglob("*"):
        if not p.is_file():
            continue  # 跳过目录
        rel = p.relative_to(src)
        target = dst / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        # 大小不同才复制，避免每次调用都重写（提速）
        if not target.exists() or target.stat().st_size != p.stat().st_size:
            shutil.copy2(str(p), str(target))
            log.debug("运行时刷新：%s", rel)
    log.info("ASCII 运行时目录就绪：%s", dst)
    return dst


def model_dir() -> Path:
    """读取模型目录：环境变量优先，缺省用本机 POC 目录。"""
    import os  # noqa: E402 - 仅读环境变量副本，未做文件/进程管理
    v = os.environ.get(ENV_MODEL_DIR, "").strip()
    return Path(v) if v else DEFAULT_MODEL_DIR


def prompt_wav() -> Path:
    """读取参考音频：环境变量优先，缺省取模型目录下的 laoyang_ref.wav。"""
    import os  # noqa: E402 - 仅读环境变量副本
    v = os.environ.get(ENV_PROMPT_WAV, "").strip()
    return Path(v) if v else model_dir() / "laoyang_ref.wav"


def check_env() -> dict:
    """环境自检：逐项检查模型/参考音频/onnxruntime/运行时，返回状态字典。

    自检不抛异常，全部以布尔值返回，便于 CLI 与 UI 展示体检表。

    :return: {"onnxruntime": bool, "model_dir": bool, "prompt": bool,
              "ascii_path": bool, "runtime": bool, "ready": bool}
    """
    # 1. onnxruntime 能否导入（缺 VC++ DLL 时这里会失败）
    try:
        import onnxruntime  # noqa: F401
        ort_ok = True
        log.info("CHECK onnxruntime: OK")
    except Exception as e:  # 通常是 MSVCP140_1.dll 缺失
        ort_ok = False
        log.warning("CHECK onnxruntime: FAIL %s（缺 VC++ 运行库时，从 OneDrive/WPS 目录复制 "
                    "msvcp140_1.dll 到 onnxruntime/capi）", e)
    # 2. 模型目录与两个子目录
    md = model_dir()
    model_ok = all((md / name).exists() for name in MODEL_SUBDIRS)
    log.info("CHECK model_dir: %s %s", "OK" if model_ok else "FAIL", md)
    # 3. 参考音频
    pw = prompt_wav()
    prompt_ok = pw.exists()
    log.info("CHECK prompt: %s %s", "OK" if prompt_ok else "FAIL", pw)
    # 4. 模型路径是否纯 ASCII（中文路径会让 sentencepiece 失败）
    ascii_ok = all(ord(ch) < 128 for ch in str(md))
    log.info("CHECK ascii_path: %s %s", "OK" if ascii_ok else "FAIL", md)
    # 5. 运行时脚本是否齐全（能被复制出来）
    rt_ok = (Path(__file__).resolve().parent / "_moss" / "infer_onnx.py").exists()
    log.info("CHECK runtime: %s", "OK" if rt_ok else "FAIL")
    # 汇总：全部就绪才能合成
    ready = all([ort_ok, model_ok, prompt_ok, ascii_ok, rt_ok])
    return {"onnxruntime": ort_ok, "model_dir": model_ok, "prompt": prompt_ok,
            "ascii_path": ascii_ok, "runtime": rt_ok, "ready": ready}


def synth(text: str, out_path: Path | str, *, prompt: Path | str | None = None,
          max_frames: int = 1000, tries: int = 2) -> Path:
    """单段合成：文本 → wav（零样本克隆「老杨」音色）。

    :param text: 要念的中文文本
    :param out_path: 输出 wav 路径（可含中文，内部先写 ASCII 再复制）
    :param prompt: 参考音频路径（缺省用 prompt_wav()）
    :param max_frames: 帧上限，长文本调大（默认 1000 帧≈80 秒）
    :param tries: 失败重试次数（推理偶发失败时重来）
    :return: 实际输出 wav 路径
    """
    # 前置检查：环境是否就绪
    env = check_env()
    if not env["ready"]:
        raise RuntimeError(f"老杨音色环境未就绪：{env}")
    # 路径准备
    dst = Path(out_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    pw = Path(prompt) if prompt else prompt_wav()
    md = model_dir()
    # ASCII 运行时与临时输出：所有 C++ 层路径必须纯 ASCII
    rt = _runtime_dir()
    ascii_out = rt / "vp_clone_out.wav"
    # 文本写入 ASCII 临时文件：避免命令行中文在 Windows 子进程被 GBK 编码搞乱
    text_file = rt / "vp_clone_text.txt"
    text_file.write_text(text, encoding="utf-8")
    # 组装官方命令
    cmd = [
        sys.executable, str(rt / "infer_onnx.py"),
        "--model-dir", str(md),
        "--prompt-audio-path", str(pw),
        "--text-file", str(text_file),
        "--output-audio-path", str(ascii_out),
        "--cpu-threads", "4",
        "--sample-mode", "fixed",
        "--do-sample", "1",
        "--max-new-frames", str(max_frames),
        "--disable-wetext-processing",  # 关闭 Windows 常缺的可选依赖
    ]
    # 环境变量副本：注入 stub 到 PYTHONPATH（不改系统状态）
    import os  # noqa: E402 - 仅读环境变量副本
    child_env = dict(os.environ)
    pp = child_env.get("PYTHONPATH", "")
    child_env["PYTHONPATH"] = f"{rt / 'stubs'}{';' if pp else ''}{pp}"
    child_env["PYTHONWARNINGS"] = "ignore"
    # 是否打包态：exe 里 sys.executable 指向 exe 自身，不能当 python 解释器起子进程
    frozen = bool(getattr(sys, "frozen", False))
    if frozen:
        # 打包态：把 ASCII 运行时与 stubs 放到 sys.path 最前，进程内直接调官方 main()
        # 运行时目录里含 infer_onnx.py / onnx_tts_runtime.py / moss_tts_nano / stubs
        # stubs 放最前，保证 torch/torchaudio 命中 numpy+soundfile 替身而非真包
        for p in (str(rt), str(rt / "stubs")):
            if p in sys.path:
                sys.path.remove(p)
            sys.path.insert(0, p)
        log.info("打包态：进程内调用官方推理（sys.executable=%s）", sys.executable)
    # 重试循环：推理偶发失败时重来
    last_err = None
    for k in range(tries):
        log.info("老杨音色合成第 %d/%d 次（%d 字）", k + 1, tries, len(text))
        if frozen:
            # 进程内调用：main(argv) 只接收参数，不含解释器与脚本路径
            try:
                import infer_onnx  # 从 ASCII 运行时目录加载（已置于 sys.path[0]）
                infer_onnx.main(cmd[2:])
                ok = ascii_out.exists() and ascii_out.stat().st_size > 2000
                log.info("进程内推理返回，输出存在=%s", ok)
            except Exception as e:  # 推理异常按失败处理，进入重试
                ok = False
                last_err = f"进程内推理异常：{type(e).__name__} {e}"
                log.exception("进程内推理异常")
        else:
            # 开发态：子进程拉起推理脚本（隔离 stub 环境污染主进程）
            proc = subprocess.run(cmd, cwd=str(rt), env=child_env)
            log.info("推理退出码：%s", proc.returncode)
            ok = proc.returncode == 0 and ascii_out.exists() and ascii_out.stat().st_size > 2000
            if not ok:
                last_err = f"退出码 {proc.returncode}，输出存在={ascii_out.exists()}"
        if ok:
            # 成功：从 ASCII 临时输出复制回目标（中文路径由 shutil 在 Python 层处理）
            shutil.copy2(str(ascii_out), str(dst))
            size_kb = dst.stat().st_size / 1024
            log.info("老杨音色合成成功：%s（%.1f KB）", dst, size_kb)
            return dst
        log.warning("本次失败：%s", last_err)
    # 全部失败：抛出明确错误
    raise RuntimeError(f"老杨音色合成失败（{tries} 次）：{last_err}")


def _wav_to_mp3(wav: Path, mp3: Path) -> None:
    """把合成 wav 转成 mp3（供 video.py 复用本地音频）。"""
    # ffmpeg 静默转码：覆盖输出、-y 不询问
    proc = subprocess.run(
        [FFMPEG, "-y", "-i", str(wav), "-c:a", "libmp3lame", "-q:a", "2", str(mp3)],
        capture_output=True, text=True)
    if proc.returncode != 0 or not mp3.exists():
        raise RuntimeError(f"wav→mp3 失败：{proc.stderr[-300:]}")
    log.debug("wav→mp3 OK：%s", mp3.name)


def _audio_duration(path: Path) -> float:
    """用 ffmpeg 读音频实测时长（秒），供 duration 反推。"""
    p = subprocess.run([FFMPEG, "-i", str(path)], capture_output=True, text=True)
    import re  # 延迟导入：只有读时长时才用
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", p.stderr)
    if not m:
        raise RuntimeError(f"无法读取时长：{path}")
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))


def synth_batch(cfg_path: Path | str, prefix: str = "vp") -> None:
    """批量合成：与 voice.synth_batch 同签名，产出 seg_<prefix>_XX.mp3 并写回配置。

    :param cfg_path: 视频配置 JSON 路径（含 segments[].narration）
    :param prefix: 音频段独立前缀，防并行场次覆盖
    """
    # 延迟导入 json：只有批量合成时才需要
    import json  # noqa: E402
    cfg_path = Path(cfg_path)
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    # 音频目录：与 voice.synth_batch 一致（配置同目录下 videos/audio）
    audio_dir = cfg_path.parent / "videos/audio"
    audio_dir.mkdir(parents=True, exist_ok=True)
    # 只处理有旁白的段落
    segs = [s for s in cfg["segments"] if s.get("narration")]
    # 断点续传：已锁定（>2000B）的段跳过
    todo = []
    for i, s in enumerate(segs):
        mp3 = audio_dir / f"seg_{prefix}_{i:02d}.mp3"
        if mp3.exists() and mp3.stat().st_size > 2000:
            log.info("seg_%s_%02d 已锁定 %dB，跳过", prefix, i, mp3.stat().st_size)
        else:
            todo.append((i, s, mp3))
    # 逐段合成：wav → mp3 → 实测时长反推 duration
    for i, s, mp3 in todo:
        log.info("老杨音色合成 seg_%s_%02d（%d 字）", prefix, i, len(s["narration"]))
        # 文本越长帧上限越大（每字约 6 帧，下限 500）
        frames = max(500, len(s["narration"]) * 8)
        wav = audio_dir / f"seg_{prefix}_{i:02d}_laoyang.wav"
        synth(s["narration"], wav, max_frames=frames)
        _wav_to_mp3(wav, mp3)
        # 合成成功即删中间 wav，避免占空间（mp3 才是下游产物）
        wav.unlink(missing_ok=True)
        log.info("seg_%s_%02d OK %dB", prefix, i, mp3.stat().st_size)
    # 全部段落实测时长：duration = 语音时长 + 0.8s 缓冲，绝不加速语音迁就动画
    durs = []
    for i, s in enumerate(segs):
        mp3 = audio_dir / f"seg_{prefix}_{i:02d}.mp3"
        d = _audio_duration(mp3)
        durs.append(d)
        s["duration"] = round(d + 0.8, 2)
        s["narration_sec"] = round(d, 2)
    # 写回配置：引擎标记为 laoyang，锁定本地复用（无字级时间戳 → video 自动降级打字机）
    cfg["voice_engine"] = VOICE_LAOYANG
    cfg["voice_reuse_local"] = True
    cfg["audio_dir"] = str(audio_dir)
    cfg["audio_prefix"] = prefix
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    log.info("老杨音色批量完成：%d 段，总时长 %.2fs", len(segs), sum(durs))
    log.info("CONFIG_UPDATED")
