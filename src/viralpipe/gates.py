# -*- coding: utf-8 -*-
"""确定性指标门 + 结构化根因分类回执：把「感觉不对」翻译成脚本能拦的指标和机械补救动作。

背景（2026-12-31 竞品雷达二十查，借鉴 CineLogic 两层质量架构）：
viralpipe 已有 audio_check / qc / timeline / narration / subtitle / ledger /
mastering / enhance 等十余个质检模块，各模块都能报 FAIL，但存在两个缺口：
1. 没有一道「统一交付门」把分散在各模块的指标汇总成一个结论，方便 CI 与无人值守流水线一票否决；
2. 回执只报错误码与现象，不回答「根因是什么、下一步机械地该执行哪条命令」，
   失败时容易退化为「换个种子重试」，违背确定性生产流水线的定位。

本模块提供第二层治理：
- 第一层（确定性指标门）：收集各既有模块的实测报告，按 error/warning 分级汇总；
- 第二层（结构化根因分类）：把每条失败映射到 8 类根因 + 具体成因 + 机械补救动作 + 复验命令，
  输出可审计 JSON / 纯文本回执，失败不重试、按根因定点修复。

设计约束：逐行注释、多日志、禁用 os 库做文件操作（仅 pathlib/subprocess）、
零新增依赖（复用标准库与各既有质检模块）。
"""
from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path

# 日志双份输出，方便无人值守任务排查
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("viralpipe.gates")

# 回执协议版本（可证伪审计）
GATE_SCHEMA = "viralpipe.gates/1.0"

# 8 类根因目录（CineLogic 风格：确定性问题 → 根因分类 → 机械补救动作）
# 每类含：label 中文名 / root_cause 通用成因 / remedy 机械动作 / verify 复验命令
CATEGORIES = {
    "audio_track": {
        "label": "音轨链路",
        "root_cause": "成片音轨缺失、静音、整体电平过低或音画时长偏差超线",
        "remedy": "检查配音段是否合成成功并用 audio-check 复测；无声则重配音并用 mux-video 无损封装回视频",
        "verify": "python -m viralpipe.cli audio-check --video <成片.mp4>",
    },
    "audio_mastering": {
        "label": "响度与母带",
        "root_cause": "分段响度不达标、真峰值越线、母带不可测或语速超速需保调降速",
        "remedy": "用 loudness-normalize 做 -14 LUFS/-1.5 dBTP 双遍闭环；超速段用 tempo-fix 保调降速或拆句",
        "verify": "python -m viralpipe.cli loudness-qc --audio <段音频>",
    },
    "narration": {
        "label": "口播脚本与配音段",
        "root_cause": "口播句子过短/过长/缺句末标点、配音段削波/断音/静音占比过高",
        "remedy": "按 narration-qc 给出的拆句建议改稿，retry_files 列出的失败段单独重合成",
        "verify": "python -m viralpipe.cli narration-qc --text <稿.txt> --audio <段音频>",
    },
    "subtitle": {
        "label": "首屏钩子与字幕",
        "root_cause": "首句/首画面超时、字幕单块超字数、停留过短或屏幕词与发音词漂移",
        "remedy": "按 split_subtitle 标点优先拆块，压短首句到 8–25 字并补齐 tts 提示层",
        "verify": "python -m viralpipe.cli hook-qc --text <稿.txt> --timeline <时间轴.json>",
    },
    "layout": {
        "label": "版面与安全区",
        "root_cause": "真实字体测量下标题/步骤/避坑文字截断溢出、单字成行、关键文字越出视频号中央 60% 安全区",
        "remedy": "缩短文案或改用 9:16/3:4 对应版式；按 qc 报告逐张修正后再 manifest-render --qc 固化",
        "verify": "python -m viralpipe.cli qc --spec <spec.json> --strict",
    },
    "timeline": {
        "label": "镜头停留与时间轴",
        "root_cause": "末元素停留不足 min_tail_hold_sec 或旁白结束后缓冲不足，容易造成「一闪而过」/语音被硬切",
        "remedy": "用 timeline-plan --mode retime 按实测音频时长反推打字机节奏，不拉长静音尾",
        "verify": "python -m viralpipe.cli timeline-check --config <视频配置.json>",
    },
    "content_ledger": {
        "label": "原文块账本",
        "root_cause": "输入原文块与字幕/口播/图内文字逐块对账时发现漏字、顺序倒置或 Markdown 格式残留",
        "remedy": "按 ledger-qc 报告定位漏字块补齐内容；清理 ** / 反引号 / 尖括号残留后重跑对账",
        "verify": "python -m viralpipe.cli ledger-qc --source <源.txt> --narration <口播.json>",
    },
    "visual_gate": {
        "label": "口型与画质门控",
        "root_cause": "参考图清晰度不足、脸框过小、增强降级或唇音时序抖动/相关性偏低",
        "remedy": "按增强自适应门控建议提高源图清晰度或启用 GFPGAN；口型抖动调 high temporal_smooth",
        "verify": "python -m viralpipe.cli lipsync --config <视频配置.json> --photo <照片.png> --check-only",
    },
    "frame_readcheck": {
        "label": "帧级画面与文字碰撞",
        "root_cause": "文字框距边不足/两两碰撞/越出画布，或成片出现空白帧、冻结段、闪烁、重复帧",
        "remedy": "按 readcheck 报告定位帧区间或文字框，缩短/重排文案或补足画面变化；有意静止写入意图豁免台账（须带理由）",
        "verify": "python -m viralpipe.cli readcheck --video <成片.mp4> --strict",
    },
    "scene_audio": {
        "label": "分场响度与底噪保护",
        "root_cause": "整片响度达标但单场过响/过轻、相邻镜头跳变过大、2–5kHz 齿音刺耳或底噪偏高",
        "remedy": "按 scene-audio-qc 的 gain_plan 逐场按受限增益调整；底噪受限时先降噪/重录，宁留音量差也不把底噪拉爆",
        "verify": "python -m viralpipe.cli scene-audio-qc --files <段音频...>",
    },
    "facts": {
        "label": "事实清单与出处溯源",
        "root_cause": "数字/日期/引文缺出处 URL 或来源日期、状态未核、计算缺算式、稿中事实句无条目或画面数字凭空出现",
        "remedy": "先用 facts-extract 列候选事实句，逐条回源补 facts.md（链接+日期+证据等级），未核实的一律删掉或改成不带数字的说法，再跑 facts-qc 复验",
        "verify": "python -m viralpipe.cli facts-qc --facts <facts.md> --text <稿.txt>",
    },
    "unknown": {
        "label": "未分类问题",
        "root_cause": "尚未登记到根因目录的新错误码，需要人工归因后固化进 CODE_CATALOG",
        "remedy": "查看关联模块原始报告，定位根因后把错误码补进 gates.CODE_CATALOG",
        "verify": "python -m viralpipe.cli gate --stage-report <模块回执.json>",
    },
}

# 精确错误码 → (根因类, 具体成因, 机械补救动作)
# 覆盖现有全部质检模块的错误码；未命中时按 PREFIX_RULES 兜底
CODE_CATALOG = {
    # 成片音轨（audio_check）
    "audio_track_missing": ("audio_track", "成片容器里没有音频流", "检查 video.build 是否传入旁白，必要时 mux-video 封装 AAC 音轨"),
    "audio_duration_mismatch": ("audio_track", "音视频时长偏差超 0.5s", "用 mux-video 重新封装并用 -shortest 截齐，复测音画偏差"),
    "audio_silent": ("audio_track", "音轨实测为静音或峰值低于 -28dB", "重合成配音段后 mux-video 封装回视频，禁止无声成片流出"),
    "audio_too_quiet": ("audio_track", "整体均电平低于 -42dB", "用 loudness-normalize 归一到 -14 LUFS 后重新封装"),
    "audio_clipped": ("audio_track", "峰值超过 -0.1dB 削波线", "降低混音增益或重合成该段，再做 loudness-normalize 限幅闭环"),
    "audio_mostly_silent": ("audio_track", "静音占比超过 85%", "检查配音段是否只读了首句或存在长段空白，补齐后重封装"),
    "audio_long_silence": ("audio_track", "存在超过 5s 的连续静音", "核对脚本停顿与气口，必要时裁切首尾静音保留 0.28–0.45s 气口"),
    # 母带（mastering）
    "normalize_failed": ("audio_mastering", "响度归一渲染阶段失败", "检查源音频可解码性与 ffmpeg 滤镜，剔除损坏段后重跑 normalize_batch"),
    "normalize_out_of_tolerance": ("audio_mastering", "多轮闭环后仍未收敛到目标响度窗口", "检查 PLR 可达性，过动态素材先轻压缩再归一"),
    "loudness_unmeasurable": ("audio_mastering", "loudnorm 无法测出 LUFS/真峰值", "用 narration-qc 检查是否空音或过短，修复后重测"),
    "loudness_silent": ("audio_mastering", "分段实测为静音", "重合成对应配音段，确认音色引擎与文本非空"),
    "loudness_too_quiet": ("audio_mastering", "分段响度低于目标下限", "运行 loudness-normalize 归一到平台预设"),
    "loudness_too_loud": ("audio_mastering", "分段响度高于目标上限", "运行 loudness-normalize 降增益并回测真峰值"),
    "true_peak_exceeded": ("audio_mastering", "真峰值超过 -1.5 dBTP 天花板", "用 alimiter 砖墙限幅闭环重渲，回测有损编码后实际峰值"),
    "tempo_over_limit": ("audio_mastering", "保调降速超过 15% 封顶仍不达标", "按 tempo-fix 建议把长句拆成短句重录，不硬拉 atempo"),
    "tempo_failed": ("audio_mastering", "atempo 保调降速执行失败", "检查 ffmpeg 版本与 0.5–2.0 串联拆节，修复后重跑"),
    # 口播（narration）
    "sentence_over_hard_max": ("narration", "单句超过 40 字硬上限", "按 check_script 给出的拆句建议切为 8–25 字短句"),
    "sentence_too_long": ("narration", "单句超过 25 字节奏线", "在逗号/顿号处拆句，避免一口气念完"),
    "sentence_too_short": ("narration", "多句文案中存在过短碎句", "合并相邻碎句，保持每句 8–25 字"),
    "sentence_missing_end_punct": ("narration", "整段文案缺句末标点", "补齐句号/问号/叹号，TTS 停顿才稳定"),
    "audio_unreadable": ("narration", "音频文件无法解码", "检查文件是否损坏或路径含非法字符，重合成该段"),
    "audio_abrupt_end": ("narration", "尾部探针检测到突断", "重合成尾部或补 0.2s 尾静音，避免硬切"),
    "audio_too_short": ("narration", "配音段时长过短", "核对文本是否漏读，按 retry_files 重做"),
    "audio_silence_ratio": ("narration", "段内静音占比过高", "裁切首尾静音并检查是否读丢字"),
    "audio_pace_too_fast": ("narration", "有效字数语速超 5.2 字/秒", "拆句或按 tempo-fix 保调慢放 ≤15%"),
    # 版面与画面（qc）
    "cover_title_overflow": ("layout", "封面标题在真实字体下截断或溢出", "缩短封面标题或改用竖版折行版式"),
    "cover_subtitle_overflow": ("layout", "封面副标题截断或溢出", "缩短副标题到一行可容纳宽度"),
    "step_title_overflow": ("layout", "步骤短语截断或溢出", "压缩步骤短语，保持编号连续"),
    "step_desc_overflow": ("layout", "步骤说明溢出", "精简说明文字，最多两行"),
    "pitfall_overflow": ("layout", "避坑提示溢出", "精简避坑文字"),
    "step_dropped": ("layout", "步骤条数超出容量被丢弃", "减少步骤数或改用 9:16 竖版纵向列表"),
    "single_char_line": ("layout", "出现单字成行", "微调文案长度或换行位置"),
    "safe_zone_violation": ("layout", "关键文字越出视频号中央 60% 安全区", "把关键文字收进中央安全区后重出图"),
    "image_unreadable": ("layout", "出图文件无法读取", "重跑 draw 出图并确认 PNG 完整"),
    "image_too_small": ("layout", "出图尺寸低于最小要求", "按目标尺寸预设重新出图"),
    "image_blank": ("layout", "出图为纯色空白", "检查字体加载与绘制参数，重跑 manifest-render"),
    # 字幕与首屏钩子（subtitle / qc）
    "hook_first_sentence_slow": ("subtitle", "首句说完超过 5.2s 预算", "压缩首句到 8–25 字，用身份代入或好奇缺口开场"),
    "hook_first_frame_slow": ("subtitle", "首个画面信息出现超过 2.5s", "把封面信息提前到首帧"),
    "hook_static_too_long": ("subtitle", "最长静止画面超过 5s", "拆细镜头或增加逐段画面变化"),
    "subtitle_hard_over": ("subtitle", "单块字幕超过 22 字硬上限", "用 split_subtitle 按标点拆块后重排时间轴"),
    "subtitle_over_limit": ("subtitle", "单块字幕超过 14 字建议线", "按标点拆成 ≤14 字短块，不缩字号硬塞"),
    "subtitle_avg_dwell_short": ("subtitle", "字幕平均停留低于 1.3s", "延长镜头或合并过短字幕块"),
    "subtitle_too_short": ("subtitle", "单条字幕停留低于 0.55s", "延长该条停留或合并相邻字幕"),
    "subtitle_flash_gap": ("subtitle", "字幕间出现小于 0.6s 的闪断", "补齐字幕间隙或延长前一条至衔接"),
    "dual_track_pronunciation": ("subtitle", "屏幕词与发音词对数字/英文读法不一致", "在 tts 提示层写清读法，保持屏幕词简洁"),
    "dual_track_length_mismatch": ("subtitle", "屏幕词与发音词长度漂移", "核对 text 与 tts 双轨文本是否同源"),
    # 镜头停留（timeline）
    "tail_hold_short": ("timeline", "末元素停留低于 1.1s", "运行 timeline-plan --mode retime 按实测时长反推打字机节奏"),
    "narration_buffer_short": ("timeline", "旁白结束后缓冲不足", "增加镜头时长或提前旁白起点，防语音被硬切"),
    "min_dwell_short": ("timeline", "末镜停留低于阈值", "补足末镜时长或 retime 反推打字机填充"),
    # 原文块账本（ledger）
    "ledger_block_missing": ("content_ledger", "产物流整块漏掉原文内容", "按账本定位的块 ID 补齐缺失内容后重跑"),
    "ledger_block_partial": ("content_ledger", "产物流某块漏字（精确指出漏字）", "补全账本报告给出的漏字串后重跑对账"),
    "ledger_coverage_low": ("content_ledger", "有效字覆盖率低于门槛", "核对是否整段未进入该产物流，或显式声明允许省略"),
    "ledger_residual_marker": ("content_ledger", "产物流残留 **/反引号/尖括号格式标记", "清理格式残留后重跑 ledger-qc"),
    # 画质与口型（enhance / lipsync）
    "enhance_model_missing": ("visual_gate", "GFPGAN 权重缺失导致增强降级", "配置 VP_ENHANCE_MODEL 指向外置权重，或显式 enhance=none"),
    "face_too_small": ("visual_gate", "脸框分辨率低于口增强下限", "换更高分辨率源照片或调大 face_box"),
    "mouth_sync_low": ("visual_gate", "唇音相关性偏低或帧间抖动偏大", "提高 temporal_smooth（默认 0.45），核对参考照与音色同源"),
    # 帧级 readcheck（文字框几何 + 成片帧级异常）
    "text_edge_margin": ("frame_readcheck", "文字框距画布边缘小于 14px", "把该文字框收进安全边距内重出图，或在意图豁免台账写明理由"),
    "text_box_overlap": ("frame_readcheck", "两文字框交叠占较小框面积超过 32%", "重排文字位置/缩短文案，或登记带理由的 overlap 豁免"),
    "text_box_out_of_canvas": ("frame_readcheck", "文字框越出画布边界", "缩短文案或改用对应画幅版式重出图"),
    "frame_readcheck_no_frames": ("frame_readcheck", "视频未解码到任何可检查帧", "核对成片编码与分辨率，重出片后复测"),
    "frame_blank": ("frame_readcheck", "出现空白帧（灰度标准差过低或亮度贴黑/贴白）", "定位帧区间补画面内容，或有理有据写入 blank 意图豁免"),
    "frame_frozen": ("frame_readcheck", "画面死帧超过 200ms（像素实质不变）", "定位死帧区间重渲，或有理有据写入 freeze 意图豁免"),
    "frame_static_long": ("frame_readcheck", "低运动静态讲解页超过 200ms（字幕仍有变化）", "确定性教程常见形态；如需持续运动可加镜头变化或写入带理由的 freeze 豁免，--strict 下同样拦截"),
    "frame_flicker": ("frame_readcheck", "5 帧窗口亮度跳变超过 35%", "排查闪白/闪黑帧并重渲该段，或有理有据写入 flicker 意图豁免"),
    "frame_duplicate": ("frame_readcheck", "非相邻 pHash 重复帧超 1%", "核对是否误复用同一帧，重渲重复段"),
    # 分场响度与底噪保护（scene_audio）
    "scene_unreadable": ("scene_audio", "单场音频无法解码或无采样数据", "检查该段文件是否损坏或路径含非法字符，重合成该段后复测"),
    "scene_too_short": ("scene_audio", "单场时长低于 0.4s，EBU R128 测量不可靠", "合并过短场次或补足时长后重测"),
    "scene_loudness_unmeasurable": ("scene_audio", "单场 loudnorm 测不出 LUFS", "检查是否纯静音或过短，重合成该段"),
    "scene_deviation_high": ("scene_audio", "单场响度偏离 -14 LUFS 超过 4 LU", "按 gain_plan 做受限增益修正，超上限先降底噪"),
    "scene_deviation_warn": ("scene_audio", "单场响度偏离目标超过 2 LU", "可用 gain_plan 建议微调，整片合格时非硬性阻断"),
    "scene_jump_high": ("scene_audio", "相邻场次响度跳变超过 8.9 dB", "按相邻两场 gain_plan 收敛音量差，必要时过渡淡入淡出"),
    "scene_jump_warn": ("scene_audio", "相邻场次响度跳变超过 5 dB", "关注观感是否忽大忽小，可用 gain_plan 预对齐"),
    "scene_harsh_high": ("scene_audio", "2–5kHz 相对能量超过 -8 dB（齿音刺耳）", "降 2–5kHz 高频或用 de-esser/均衡压齿音，避免硬抬整体增益"),
    "scene_harsh_warn": ("scene_audio", "2–5kHz 相对能量超过 -11 dB", "试听确认齿音；必要时轻压 3kHz 附近"),
    "scene_noise_floor_high": ("scene_audio", "底噪 10 分位高于 -42 dBFS", "先做降噪或重录干净底材，禁止靠压低语音抬高信噪比"),
    "scene_noise_floor_warn": ("scene_audio", "底噪 10 分位高于 -48 dBFS", "留意底噪是否被后续增益放大，优先在增益规划中截断"),
    "scene_gain_limited_by_noise": ("scene_audio", "为保底噪把单场上调增益截断", "宁留音量差不拉爆底噪；若需继续提亮请先做降噪"),
    "scene_gain_capped": ("scene_audio", "单场上调增益达 6 dB 上限", "先降底噪或重录该段，再按 gain_plan 归一"),
    # 事实清单与出处溯源（facts）
    "fact_claim_empty": ("facts", "事实表条目缺少断言正文", "补齐 claim 正文或删除该空行"),
    "fact_id_duplicate": ("facts", "事实 ID 重复", "合并重复条目或给不同断言单独成行"),
    "fact_status_invalid": ("facts", "事实状态未填或不在允许集合内", "按 verified/secondary/computed/illustrative/opinion/unverified/not_found 填写"),
    "fact_status_missing": ("facts", "事实状态未填", "先逐条回源核查并填状态，禁止留空"),
    "fact_unverified": ("facts", "未核实/未找到出处的断言仍留在稿中", "删掉该断言或改成不带数字的说法，禁止猜测补数"),
    "fact_url_missing": ("facts", "已核/二手条目缺少出处 URL", "打开官方原页或主流媒体报道，把真实链接填进 source_url"),
    "fact_url_invalid": ("facts", "出处不是 http(s) 链接", "填写可访问的原始页面 URL，搜索摘要不算出处"),
    "fact_date_missing": ("facts", "已核/二手条目缺少来源日期或访问日期", "补来源发布/更新日期；页面无日期则写访问日期并在备注注明"),
    "fact_date_invalid": ("facts", "来源日期格式不合法", "改用 YYYY-MM-DD 格式"),
    "fact_date_future": ("facts", "来源日期晚于今天", "核对日期笔误并改正"),
    "fact_formula_missing": ("facts", "计算状态缺算式", "在 formula 写明派生数字的算式与口径"),
    "fact_evidence_invalid": ("facts", "证据等级不在允许集合内", "按 measured/official/conditional/secondary/unverified 填写"),
    "fact_conflict_undocumented": ("facts", "同一断言出现冲突口径且未写分歧说明", "以一手来源为准并在 note 写清冲突点，不取中间值"),
    "fact_claim_uncovered": ("facts", "稿中候选事实句没有事实表条目覆盖", "先用 facts-extract 列全候选句，再逐条回源补进 facts.md"),
    "fact_claim_unmatched": ("facts", "事实表条目在稿中找不到对应", "稿件改了事实表没跟上，删除多余条目或更新断言"),
    "fact_number_unsourced": ("facts", "画面或旁白出现的事实表与原稿均无出处的数字", "把该数字回源登记进 facts.md 或从画面/旁白删掉"),
    "fact_stale_date": ("facts", "来源日期超过时效阈值", "重新打开原页核对是否变化，更新来源日期"),
    "fact_conditional_no_note": ("facts", "条件性事实缺条件说明", "在 note 写清订阅/版本/平台条件，正文紧邻说明"),
}

# 错误码前缀兜底规则（按最长前缀匹配）
PREFIX_RULES = (
    ("audio_", "audio_track"),
    ("loudness_", "audio_mastering"),
    ("normalize_", "audio_mastering"),
    ("tempo_", "audio_mastering"),
    ("sentence_", "narration"),
    ("hook_", "subtitle"),
    ("subtitle_", "subtitle"),
    ("dual_track_", "subtitle"),
    ("ledger_", "content_ledger"),
    ("tail_hold_", "timeline"),
    ("narration_buffer_", "timeline"),
    ("min_dwell_", "timeline"),
    ("image_", "layout"),
    ("cover_", "layout"),
    ("step_", "layout"),
    ("pitfall_", "layout"),
    ("safe_zone_", "layout"),
    ("single_char_", "layout"),
    ("enhance_", "visual_gate"),
    ("face_", "visual_gate"),
    ("mouth_", "visual_gate"),
    ("text_", "frame_readcheck"),
    ("frame_", "frame_readcheck"),
    ("scene_", "scene_audio"),
    ("fact_", "facts"),
    ("facts_", "facts"),
)

# 问题条目里 detail 字段的候选键（兼容各历史模块）
_DETAIL_KEYS = ("detail", "message", "reason", "note")


def classify_failure(code: str, detail: str = "") -> dict:
    """把单个错误码归到结构化根因，给出成因、机械补救动作与复验命令。

    :param code: 错误码（如 audio_track_missing / ledger_block_partial）
    :param detail: 原始现象描述，用于 unknown 类的证据补充
    :return: {"category", "label", "root_cause", "remedy", "verify", "known"}
    """
    code = str(code or "unknown")
    known = code in CODE_CATALOG
    if known:
        cat, cause, remedy = CODE_CATALOG[code]
    else:
        cat = "unknown"
        for prefix, guess in PREFIX_RULES:  # 按注册顺序匹配最长语义前缀
            if code.startswith(prefix):
                cat = guess
                break
        meta = CATEGORIES[cat]
        cause = meta["root_cause"] if cat != "unknown" else f"未登记错误码 {code}：{detail or '无现象描述'}"
        remedy = meta["remedy"]
    meta = CATEGORIES[cat]
    return {
        "category": cat,
        "label": meta["label"],
        "root_cause": cause,
        "remedy": remedy,
        "verify": meta["verify"],
        "known": known,
    }


def _finding_detail(item: dict) -> str:
    """从各模块异构的问题条目中稳定抽取可读现象描述。"""
    for key in _DETAIL_KEYS:  # 优先现成描述
        val = item.get(key)
        if val:
            return str(val)
    # timeline 等模块用结构化字段（index/threshold/required_duration）表达
    parts = [f"{k}={v}" for k, v in item.items() if k not in ("code", "severity")]
    return ", ".join(parts) if parts else "无附加描述"


def normalize_report(stage: str, report: dict) -> list[dict]:
    """把一个既有质检模块的回执归一成统一 findings 列表。

    兼容 errors / warnings / violations 三类桶；缺省 severity 按桶名推断。
    """
    findings = []
    if not isinstance(report, dict):
        return findings
    for bucket, default_sev in (("errors", "error"), ("warnings", "warning"),
                                ("violations", "error")):
        for item in report.get(bucket) or []:
            if not isinstance(item, dict):
                item = {"code": "unknown", "detail": str(item)}
            code = str(item.get("code") or "unknown")
            sev = str(item.get("severity") or default_sev)
            detail = _finding_detail(item)
            cls = classify_failure(code, detail)
            findings.append({
                "stage": stage,
                "severity": sev,
                "code": code,
                "detail": detail,
                "suggestion": item.get("suggestion") or "",
                **cls,
            })
    log.info("指标门归一：stage=%s 问题=%d 条", stage, len(findings))
    return findings


def build_decisions(findings: list[dict]) -> list[dict]:
    """按根因类汇总决策：每类给机械补救动作、复验命令与证据摘录。"""
    grouped: dict[str, dict] = {}
    for f in findings:
        cat = f["category"]
        if cat not in grouped:
            meta = CATEGORIES[cat]
            grouped[cat] = {
                "category": cat, "label": meta["label"],
                "severity": "error" if f["severity"] == "error" else "warning",
                "count": 0, "codes": [], "root_cause": meta["root_cause"],
                "remedy": meta["remedy"], "verify": meta["verify"],
                "evidence": [],
            }
        g = grouped[cat]
        g["count"] += 1
        if f["code"] not in g["codes"]:
            g["codes"].append(f["code"])
        if f["severity"] == "error":
            g["severity"] = "error"
        if len(g["evidence"]) < 3:
            g["evidence"].append({"stage": f["stage"], "code": f["code"],
                                  "detail": f["detail"], "cause": f["root_cause"],
                                  "remedy": f["remedy"]})
    return list(grouped.values())


def _load_json_arg(value, label: str):
    """读取路径或解析 JSON 字符串/字典；异常统一归 ValueError。"""
    if isinstance(value, dict):
        return value
    if isinstance(value, (str, Path)):
        p = Path(value)
        if p.exists():
            try:
                return json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError) as e:
                raise ValueError(f"{label} 读取/解析失败：{p} ({e})") from e
        try:
            return json.loads(str(value))
        except ValueError as e:
            raise ValueError(f"{label} 既不是存在的文件也不是合法 JSON：{value}") from e
    raise ValueError(f"{label} 类型不支持：{type(value).__name__}")


def run_gate(*, video=None, config=None, spec=None, narration=None, audio=None,
             audio_texts=None, strict: bool = False, limits: dict | None = None,
             stages: dict | None = None, readcheck: bool = False, boxes=None,
             size="16:9", intentional=None, scene_files=None,
             scene_limits: dict | None = None, facts=None, facts_text=None,
             facts_spec=None, facts_narration=None, facts_limits=None) -> dict:
    """统一交付门：汇总各模块实测报告，输出结构化根因分类回执。

    所有输入都是可选的；传入哪几项就跑哪几道门。另支持 stages 注入外部已跑好的
    模块回执（键为阶段名，值为该模块回执 dict），便于流水线与单测复用。

    :param video: 最终成片 mp4（必跑 audio_check 实测音轨门禁）
    :param config: 视频配置 JSON（跑 timeline.check_timeline）
    :param spec: 出图 spec JSON（跑 qc.run_qc 版面/语速/画面检查）
    :param narration: 口播文案（跑 narration.check_script）
    :param audio: 配音段路径或路径列表（跑 narration.check_audio）
    :param audio_texts: 与 audio 对齐的文案列表（可选，用于语速检查）
    :param strict: True 时警告也算不通过
    :param limits: 透传给 audio_check.resolve_limits 的阈值覆盖
    :param stages: 额外注入的模块回执 {阶段名: 回执 dict}
    :param readcheck: True 时对 video 额外跑帧级 readcheck 门禁（显式开启保向后兼容）
    :param boxes: 受控绘制 API 登记的文字框列表（配合 readcheck 做几何检查）
    :param size: 文字框所属画幅预设（16:9/9:16/3:4）
    :param intentional: 帧级意图豁免台账（须带理由）
    :param scene_files: 分场音频路径列表（跑 scene_audio 分场响度与底噪保护门）
    :param scene_limits: 透传给 scene_audio.resolve_limits 的阈值覆盖
    :param facts: 事实表（facts.md / facts.json / list[dict]），传入即跑出处溯源门禁
    :param facts_text: 事实门禁核对的稿件正文（缺省用 narration 或 spec 兜底）
    :param facts_spec: 事实门禁核对的出图 spec（画面数字溯源）
    :param facts_narration: 事实门禁核对的口播稿（旁白数字溯源）
    :param facts_limits: 透传给 facts.check_facts 的阈值覆盖
    :return: 含 schema/ok/strict/stages/findings/decisions/summary 的结构化回执
    """
    collected: list[tuple[str, dict]] = []
    inputs = {}
    # 1) 最终成片音轨门禁：任何出片相关改动都必须过这道硬门槛
    if video:
        from viralpipe.audio_check import check_video_audio
        inputs["video"] = str(video)
        rec = check_video_audio(video, limits=limits, strict=False)
        collected.append(("audio_check", rec))
        log.info("指标门 audio_check: %s", "PASS" if rec["ok"] else "FAIL")
    # 1b) 帧级 readcheck 门禁（显式开启，与音轨门禁互补）
    if readcheck or boxes is not None:
        from viralpipe.readcheck import run_readcheck
        rc = run_readcheck(video=video if readcheck else None, boxes=boxes,
                           size=size, intentional=intentional, strict=False)
        collected.append(("readcheck", rc))
        log.info("指标门 readcheck: %s", "PASS" if rc["all_ok"] else "FAIL")
    # 2) 镜头停留时间轴
    if config is not None:
        from viralpipe.timeline import check_timeline
        inputs["config"] = str(config) if isinstance(config, (str, Path)) else "<dict>"
        cfg = _load_json_arg(config, "视频配置")
        rec = check_timeline(cfg)
        collected.append(("timeline", rec))
        log.info("指标门 timeline: %s", "PASS" if rec["ok"] else "FAIL")
    # 3) 版面与可证伪指标
    if spec is not None:
        from viralpipe.qc import run_qc
        inputs["spec"] = str(spec) if isinstance(spec, (str, Path)) else "<dict>"
        sp = _load_json_arg(spec, "出图 spec")
        # 显式校验 spec 契约，缺键转 ValueError（CLI 归退出码 2），不裸抛 KeyError
        required = ("cover_title", "cover_subtitle", "cover_steps", "steps", "pitfalls")
        missing = [k for k in required if k not in sp]
        if missing:
            raise ValueError(f"出图 spec 缺少必需键：{missing}")
        rec = run_qc(spec=sp)
        collected.append(("qc", rec))
        log.info("指标门 qc: %s", "PASS" if rec["all_ok"] else "FAIL")
    # 4) 口播脚本节奏
    if narration is not None:
        from viralpipe.narration import check_script
        inputs["narration"] = "<text>" if isinstance(narration, str) else "<list>"
        rec = check_script(narration)
        collected.append(("narration_script", rec))
        log.info("指标门 narration_script: %s", "PASS" if rec["ok"] else "FAIL")
    # 5) 配音段成品实测
    if audio is not None:
        from viralpipe.narration import check_audio
        files = [audio] if isinstance(audio, (str, Path)) else list(audio)
        inputs["audio"] = [str(p) for p in files]
        rec = check_audio(files, texts=audio_texts)
        collected.append(("narration_audio", rec))
        log.info("指标门 narration_audio: %s", "PASS" if rec["ok"] else "FAIL")
    # 5b) 分场响度与底噪保护（显式传入分场音频时执行）
    if scene_files is not None:
        from viralpipe.scene_audio import run_scene_audio_qc
        inputs["scene_files"] = [str(p) for p in (
            [scene_files] if isinstance(scene_files, (str, Path)) else list(scene_files))]
        rec = run_scene_audio_qc(files=scene_files, limits=scene_limits, strict=False)
        collected.append(("scene_audio", rec))
        log.info("指标门 scene_audio: %s", "PASS" if rec["ok"] else "FAIL")
    # 5c) 事实清单与出处溯源（显式传入事实表时执行；稿件缺省用 narration/spec 兜底）
    if facts is not None:
        from viralpipe.facts import run_facts_qc
        inputs["facts"] = str(facts) if isinstance(facts, (str, Path)) else "<dict>"
        ftext = facts_text if facts_text is not None else narration
        fspec = facts_spec if facts_spec is not None else spec
        rec = run_facts_qc(facts, text=ftext, spec=fspec, narration=facts_narration,
                           strict=False, limits=facts_limits)
        collected.append(("facts", rec))
        log.info("指标门 facts: %s", "PASS" if rec["ok"] else "FAIL")
    # 6) 外部模块回执注入（如 subtitle / ledger / mastering / enhance 门控结果）
    if stages:
        for name, rep in stages.items():
            if not isinstance(rep, dict):
                raise ValueError(f"注入阶段回执必须是 dict：{name}")
            collected.append((name, rep))
            log.info("指标门注入外部阶段：%s", name)

    findings, stage_rows = [], []
    for name, rep in collected:
        rows = normalize_report(name, rep)
        findings.extend(rows)
        stage_rows.append({
            "name": name,
            "ok": not any(r["severity"] == "error" for r in rows)
                 and (not strict or not rows),
            "errors": sum(1 for r in rows if r["severity"] == "error"),
            "warnings": sum(1 for r in rows if r["severity"] == "warning"),
            "schema": rep.get("schema"),
        })
    decisions = build_decisions(findings)
    err_n = sum(1 for f in findings if f["severity"] == "error")
    warn_n = len(findings) - err_n
    by_cat: dict[str, int] = {}
    for d in decisions:
        by_cat[d["category"]] = d["count"]
    ok = err_n == 0 and (not strict or warn_n == 0)
    rec = {
        "schema": GATE_SCHEMA,
        "check": "确定性指标门 + 结构化根因分类",
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "tool_version": "viralpipe",
        "inputs": inputs,
        "strict": bool(strict),
        "ok": ok,
        "stages": stage_rows,
        "findings": findings,
        "decisions": decisions,
        "summary": {
            "gate_pass": ok,
            "stage_count": len(stage_rows),
            "error_count": err_n,
            "warning_count": warn_n,
            "root_cause_categories": by_cat,
            "unknown_code_count": sum(1 for f in findings if not f["known"]),
        },
    }
    log.info("指标门总结论：%s（阶段 %d / 错误 %d / 警告 %d / 根因类 %d）",
             "PASS" if ok else "FAIL", len(stage_rows), err_n, warn_n, len(decisions))
    return rec


def assert_gate_ok(*, video=None, config=None, spec=None, narration=None,
                   audio=None, audio_texts=None, strict: bool = False,
                   limits: dict | None = None, stages: dict | None = None,
                   readcheck: bool = False, boxes=None, size="16:9",
                   intentional=None, scene_files=None,
                   scene_limits: dict | None = None, facts=None, facts_text=None,
                   facts_spec=None, facts_narration=None, facts_limits=None) -> dict:
    """交付门断言：任一硬错误直接拒绝交付，并附根因分类与机械补救动作。"""
    rec = run_gate(video=video, config=config, spec=spec, narration=narration,
                   audio=audio, audio_texts=audio_texts, strict=strict,
                   limits=limits, stages=stages, readcheck=readcheck,
                   boxes=boxes, size=size, intentional=intentional,
                   scene_files=scene_files, scene_limits=scene_limits,
                   facts=facts, facts_text=facts_text, facts_spec=facts_spec,
                   facts_narration=facts_narration, facts_limits=facts_limits)
    if not rec["ok"]:
        codes = [f["code"] for f in rec["findings"] if f["severity"] == "error"]
        raise ValueError(f"交付指标门未通过（{','.join(codes[:8])}）：\n{format_report(rec)}")
    return rec


def format_report(rec: dict) -> str:
    """把交付门回执渲染成可读纯文本（含逐条根因与机械补救动作）。"""
    s = rec.get("summary", {})
    lines = [
        "viralpipe 确定性指标门回执",
        f"schema: {rec.get('schema', GATE_SCHEMA)}",
        f"  结论: {'PASS' if rec['ok'] else 'FAIL'}（strict={rec.get('strict')}）",
        f"  阶段: {s.get('stage_count', 0)} / 错误: {s.get('error_count', 0)}"
        f" / 警告: {s.get('warning_count', 0)} / 未登记码: {s.get('unknown_code_count', 0)}",
    ]
    for row in rec.get("stages", []):
        lines.append(f"  [阶段] {row['name']}: {'PASS' if row['ok'] else 'FAIL'}"
                     f" (E{row['errors']}/W{row['warnings']})")
    if rec.get("decisions"):
        lines.append("  结构化根因与机械补救：")
        for d in rec["decisions"]:
            lines.append(f"    - [{d['severity'].upper()}] {d['label']}({d['category']}) ×{d['count']}"
                         f" 码={','.join(d['codes'])}")
            lines.append(f"      成因: {d['root_cause']}")
            lines.append(f"      补救: {d['remedy']}")
            lines.append(f"      复验: {d['verify']}")
    else:
        lines.append("  结构化根因与机械补救：无")
    return "\n".join(lines)


def dump_report(rec: dict, out, *, as_json: bool = False) -> Path:
    """把交付门回执落盘（.json 或可读 .txt）。"""
    p = Path(out)
    p.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(rec, ensure_ascii=False, indent=2) if as_json or p.suffix.lower() == ".json" \
        else format_report(rec)
    p.write_text(text, encoding="utf-8")
    log.info("交付指标门回执已落盘：%s", p)
    return p
