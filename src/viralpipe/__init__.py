# -*- coding: utf-8 -*-
"""viralpipe：教程类干货内容的确定性生产流水线。

四段流水线：draw（中文步骤图）→ voice（晓晓/老杨语音）→ video（演示视频）→ article（公众号 HTML 交付）。
由「爆文工厂」自动化流水线 60+ 篇成稿实战沉淀，踩坑经验固化在代码里。
"""
# 版本升级 0.1.0 → 0.2.0：新增老杨音色（MOSS-TTS-Nano 零样本克隆，可选引擎）
# 版本升级 0.2.0 → 0.2.1：voice.synth_text 单段合成接口（桌面软件语音引擎双选项）
# 版本升级 0.2.1 → 0.3.0：voice_profile 可管理音色库 + quick_video 选音色出片
# 版本升级 0.3.0 → 0.4.0：多配色主题候选封面（THEME_PRESETS 五套 + draw_all_themes）
# 版本升级 0.4.0 → 0.5.0：确定性可证伪 manifest（render_tracked + verify --rerender）
# 版本升级 0.5.0 → 0.6.0：可证伪质量指标集 + 渲染前/后自动质检（qc 模块）
# 版本升级 0.6.0 → 0.7.0：镜头停留参数化 + 时间轴自动补足（timeline 模块）
# 版本升级 0.7.0 → 0.8.0：口播节奏与配音段成品自检（narration 模块）
# 版本升级 0.8.0 → 0.9.0：首屏钩子预算与字幕块字数双口径质检（subtitle 模块）
# 版本升级 0.9.0 → 0.10.0：原文块账本逐块对账防漏字（ledger 模块）
# 版本升级 0.10.0 → 0.11.0：音频母带——响度归一闭环 + 保调降速 + 成品回测回执（mastering 模块）
# 版本升级 0.11.0 → 0.12.0：配乐闪避混音——旁白+配乐侧链压缩自动压低配乐 + 成品回执（mixing 模块）
# 版本升级 0.12.0 → 0.13.0：混音封装回视频——视频流原样拷贝 + AAC 音轨 + 原子替换与音画回测
# 版本升级 0.13.0 → 0.14.0：照片角落出镜——音频能量驱动口型/声波与字幕同步（avatar 模块）
# 版本升级 0.14.0 → 0.15.0：Wav2Lip ONNX 真口型角落出镜——音频梅尔谱逐帧重绘唇形（lipsync 模块）
# 版本升级 0.17.0 → 0.18.0：GFPGAN 1.4 ONNX 面部细节增强后端——保口型的高频细节叠加（enhance 模块）
# 版本升级 0.18.0 → 0.19.0：最终成片音轨实测门禁——拦截无声/静音成片流出（audio_check 模块）
# 版本升级 0.19.0 → 0.20.0：真口型时序自然度与音字同步——递推参考/零相位平滑/mel插值/字幕实测发声对齐
# 版本升级 0.20.0 → 0.21.0：增强自适应门控——真实渲染帧清晰度/脸框分辨率中位数决策，跳过冗余 GFPGAN
# 版本升级 0.21.0 → 0.22.0：确定性指标门 + 结构化根因分类回执（gates 模块）
# 版本升级 0.22.0 → 0.23.0：帧级 readcheck 门禁（受控文字框碰撞/边缘 + 空白/冻结/闪烁/重复帧）
# 版本升级 0.23.0 → 0.24.0：分场响度与底噪保护门（逐场LUFS/2-5kHz/底噪/跳变 + 受限增益规划）
# 版本升级 0.24.0 → 0.25.0：事实清单与版本化出处溯源门禁（facts 模块）
__version__ = "0.25.0"

# 便捷导出：常用入口一层可达（voice_clone=老杨音色，与 voice=晓晓并列）
from . import article, audio_check, avatar, draw, enhance, facts, gates, ledger, lipsync, manifest, mastering, mixing, narration, qc, readcheck, subtitle, timeline, voice, voice_clone, voice_profile, writer  # noqa: F401

# 多配色主题候选封面（backlog 落地）：常用入口一层可达
from .draw import THEME_ORDER, THEME_PRESETS, draw_all_themes, resolve_theme  # noqa: F401

# 确定性可证伪（阶段11）：常用入口一层可达
from .manifest import normalize_spec, render_tracked, verify  # noqa: F401

# 可证伪质量指标集（阶段12）：常用入口一层可达
from .qc import METRICS, check_layout, check_pace, check_timeline, run_qc  # noqa: F401

# 镜头停留参数化（阶段13）：常用入口一层可达
from .timeline import TIMELINE_SCHEMA, check_timeline as check_video_timeline, plan_timeline  # noqa: F401

# 口播节奏与配音自检（阶段14）：常用入口一层可达
from .narration import NARRATION_SCHEMA, check_audio, check_script, run_narration_qc  # noqa: F401

# 首屏钩子与字幕双口径质检（阶段15）：常用入口一层可达
from .subtitle import HOOK_SCHEMA, HOOK_BUDGET, check_hook, check_subtitle_blocks, run_hook_qc, split_subtitle  # noqa: F401

# 原文块账本（阶段16）：常用入口一层可达
from .ledger import LEDGER_SCHEMA, LEDGER_METRICS, as_blocks, as_chunks, reconcile, run_ledger_qc  # noqa: F401

# 音频母带：响度归一闭环 + 保调降速（阶段17）：常用入口一层可达
from .mastering import (  # noqa: F401
    LOUDNESS_SCHEMA, LOUDNESS_TARGETS, PLATFORM_PRESETS, TEMPO_SCHEMA,
    apply_tempo_batch, change_tempo, measure_loudness, normalize_batch,
    normalize_file, plan_tempo, run_loudness_qc,
)

# 配乐闪避混音（阶段18）：常用入口一层可达
from .mixing import (  # noqa: F401
    MIX_DEFAULTS, MIX_SCHEMA, MUX_SCHEMA, build_filter_graph, mix_file,
    mux_file, resolve_mix_options,
)

# 照片角落出镜（阶段20）：音频能量驱动口型/声波与字幕同步
from .avatar import (  # noqa: F401
    AVATAR_DEFAULTS, AVATAR_SCHEMA, CORNERS, MODES, audio_envelope,
    load_photo, overlay_avatar, resolve_avatar_options,
)

# 照片真口型出镜（阶段21）：Wav2Lip ONNX 音频梅尔谱逐帧重绘唇形
from .lipsync import (  # noqa: F401
    LIPSYNC_DEFAULTS, LIPSYNC_SCHEMA, check_env as lipsync_check_env,
    mel_windows, melspectrogram, mouth_sync_metrics, overlay_lipsync, synth_talking_head,
)

# 面部细节增强（阶段24）：GFPGAN 1.4 ONNX 高频细节叠加，提升唇部细节同时保住口型
from .enhance import (  # noqa: F401
    ADAPTIVE_DEFAULTS, ADAPTIVE_SCHEMA, ENHANCE_DEFAULTS, ENHANCE_SCHEMA,
    check_env as enhance_check_env, decide_enhance, enhance_frame, frame_sharpness,
    merge_blend, merge_detail, resolve_adaptive_options, resolve_enhance_options,
    run_gfpgan, sample_indices,
)

# 最终成片音轨门禁（阶段25）：实测音轨存在/非静音/音画同步，拦截无声成片
from .audio_check import (  # noqa: F401
    AUDIO_CHECK_SCHEMA, AUDIO_LIMITS, assert_audio_ok, check_video_audio,
    dump_report as dump_audio_report, format_report as format_audio_report,
)

# 确定性指标门 + 结构化根因分类回执（阶段28）：统一汇总质检并给机械补救动作
from .gates import (  # noqa: F401
    CATEGORIES, CODE_CATALOG, GATE_SCHEMA, assert_gate_ok, build_decisions,
    classify_failure, dump_report as dump_gate_report, format_report as format_gate_report,
    normalize_report, run_gate,
)

# 帧级 readcheck 门禁（阶段29）：受控文字框碰撞/边缘 + 空白/冻结/闪烁/重复帧
from .readcheck import (  # noqa: F401
    READCHECK_METRICS, READCHECK_SCHEMA, analyze_frames, check_text_boxes,
    check_video, dump_report as dump_readcheck_report, format_report as format_readcheck_report,
    normalize_boxes, normalize_intentional, resolve_metrics, run_readcheck,
)

# 分场响度与底噪保护门（阶段30）：逐场LUFS/2-5kHz/底噪/相邻跳变 + 底噪受限增益规划
from .scene_audio import (  # noqa: F401
    SCENE_AUDIO_SCHEMA, SCENE_LIMITS, check_scene_audio, dump_report as dump_scene_audio_report,
    format_report as format_scene_audio_report, normalize_scenes, plan_scene_gains,
    resolve_limits as resolve_scene_limits, run_scene_audio_qc,
)

# 事实清单与版本化出处溯源门禁（阶段31）：每个数字/日期/引文都能回源
from .facts import (  # noqa: F401
    FACT_LIMITS, FACTS_SCHEMA, STATUS_LABELS, check_facts, dump_report as dump_facts_report,
    extract_claims, format_report as format_facts_report, normalize_facts, run_facts_qc,
)
