# viralpipe 流水线详解：参数、配置、踩坑

> 本文件是 `D:\abb\教程视频制作神器\viralpipe` 的使用细则与踩坑沉淀。先读 SKILL.md 再按需查这里。

## 1. 环境

- 安装方式：`pip install -e D:\abb\教程视频制作神器\viralpipe --no-build-isolation`（本机构建隔离易超时，必须带该参数）。
- 基础依赖：Pillow / imageio-ffmpeg / edge-tts（本机已装好）。
- 老杨音色可选依赖：`pip install "viralpipe[voiceclone]"` → numpy / soundfile / onnxruntime / sentencepiece。
- 字体：Windows 微软雅黑（msyh.ttc/msyhbd.ttc）→ Mac 苹方 → Linux Noto CJK，逐个探测兜底；可用 `font_path` 参数或环境变量 `VIDEO_CN_FONT` 指定。
- 自检：`python scripts/check_env.py`（技能包 scripts 目录下）+ `viralpipe voice-clone check`（老杨音色五项体检）。

## 2. draw：确定性配图（一稿多尺寸）

| 函数 | 用途 | 关键参数 |
|---|---|---|
| `draw_cover(title, subtitle, steps, out)` | 封面流程总览（1200×675 ≈16:9） | 步骤最多 6 条，标题超宽自动截断加省略号 |
| `draw_steps(steps, out, size="16:9")` | 纵向步骤分解图 | steps=[(标题, 说明), …]；size 预设 16:9 / 9:16 / 3:4 或 (宽,高) 元组 |
| `draw_pitfalls(items, out)` | 避坑提示卡 | 建议正好 3 条，最多两行折行 |
| `draw_all_sizes(data, out_dir)` | 一份步骤数据三版式一次出 9 张图 | 文件名自动带 _16x9/_9x16/_3x4 标签 |

踩坑固化：
- 中文逐字测宽折行（`_wrap`）与截断（`_trunc`），禁止直接画长字符串。
- 逻辑画布绘制后按需 LANCZOS 放大，边缘平滑。
- 颜色默认：封面黄底黑字豆包蓝强调；步骤图浅灰底；避坑卡红强调。可传 `accent` 覆盖。
- 竖版（9:16 / 3:4）标题折行居中、步骤卡纵向列表垂直居中，避免下半留白。

## 3. voice：晓晓语音（默认引擎，断点续传核心）

唯一入口：`synth_batch(cfg_path, prefix)`，对配置里每个 `segments[].narration` 合成 mp3 并把实测时长写回配置。

踩坑固化（改代码前先读）：
- **探活 18s 短超时**：晓晓 WebSocket 时通时断，一次失败不代表永久不通。
- **成功判定 >2000B**：失败会留 0 字节空文件，按大小判成功而不是按存在。
- **8 轮 × 每段 5 次 × 22s 超时**重试，失败先删空文件再续传。
- **独立前缀**：段文件名 `seg_{prefix}_{序号:02d}.mp3`，并行场次必须换前缀防覆盖。
- **实测时长反推**：段落动画时长 = 语音实测时长 + 0.8s 缓冲写回配置，绝不加速语音迁就动画。
- **字级时间戳**：edge-tts 显式 `boundary="WordBoundary"` 白送字级时间戳，写 sidecar `.words.json`，video 字幕按真实发音显形；无 sidecar 降级打字机。
- 写回配置后锁定 `voice_reuse_local=true`：混音阶段零网络依赖。

## 3b. voice_clone：老杨音色（可选引擎，本人声音克隆）

音色名「老杨」= 用户本人录音的零样本克隆（MOSS-TTS-Nano 0.1B，复旦 OpenMOSS，Apache-2.0，CPU 实时，零 API 费）。与 `voice` 同签名，产出 `seg_<prefix>_XX.mp3` 直接被 video 复用。

入口：
- `check_env()` → 五项字典（onnxruntime / model_dir / prompt / ascii_path / runtime / ready）。
- `synth(text, out, max_frames=1000)` → 单段合成 wav。
- `synth_batch(cfg_path, prefix)` → 批量合成，写回 `voice_engine="laoyang"` + `voice_reuse_local=true`。
- CLI：`viralpipe voice-clone check|synth|batch`。

配置（环境变量，零硬编码）：
- `VP_LAOYANG_MODEL_DIR`：模型目录，含 `MOSS-TTS-Nano-100M-ONNX/` 与 `MOSS-Audio-Tokenizer-Nano-ONNX/`（本机缺省 `C:/moss_poc_models_real`）。
- `VP_LAOYANG_PROMPT`：参考音频（本人 15 秒干净 wav），缺省取模型目录下 `laoyang_ref.wav`。

踩坑固化（四坑缺一不可）：
1. **VC++ DLL**：onnxruntime 新版 pyd 依赖 `MSVCP140_1.dll`，系统没有时从 OneDrive/WPS 运行库复制 msvcp140.dll / msvcp140_1.dll / vcruntime140.dll / vcruntime140_1.dll 到 onnxruntime/capi。
2. **中文路径**：官方 `Path.resolve()` 把 junction 解析回中文真实路径，sentencepiece 加载 tokenizer.model 失败——模型必须放真实 ASCII 目录；本模块已自动把运行时脚本复制到 ASCII 临时目录。
3. **可选依赖**：`--disable-wetext-processing` 内置关闭（中文数字读法规范化，Windows 常缺 pynini/tn）。
4. **torch 非必需**：推理链路只在读参考音频用 torchaudio，用 stubs/ 的 numpy+soundfile 顶替，省 200MB PyTorch。
5. **帧上限**：长文本会截断，`synth` 按字数自适应（批量每字 8 帧）。

字幕降级：老杨音色无字级时间戳 sidecar，`video.build` 自动降级打字机（不会崩）。

合规红线：只克隆本人声音或持书面授权样本（《民法典》1023 条声音参照肖像权保护）。

## 4. video：一键出片（配置驱动）

`build(cfg)` 产物：`{output_dir}/{name}_silent.mp4`（无声）、`{name}.mp4`（混音带语音）、`{name}.gif`（560×315 无声，公众号正文可用）。

配置字段速查：

```json
{
  "root": "项目根目录（配置内相对路径的基准）",
  "header": "顶部栏标题",
  "name": "输出文件名主干",
  "width": 1920, "height": 1080, "fps": 24,
  "output_dir": "videos",
  "voice_engine": "xiaoxiao（默认）/ laoyang（本人克隆）/ neural（Google 备选）/ sapi（断网机械音）",
  "voice_reuse_local": true,
  "buffer_sec": 0.8,
  "images": { "imgkey": "相对 root 的图片路径" },
  "segments": [
    { "type": "cover", "lines": ["主标题", "副标题"], "image": "imgkey",
      "subtitle": "口播字幕", "narration": "旁白全文" },
    { "type": "step", "title": "步骤一：XXX", "image": "imgkey", "crop": [x0,y0,x1,y1],
      "subtitle": "打字机字幕", "tip": "小贴士", "badge": "01", "narration": "…" },
    { "type": "image", "title": "…", "image": "imgkey", "box": [x0,y0,x1,y1] },
    { "type": "case", "title": "…", "image": "imgkey", "cmd_title": "可直接复制的指令", "cmd": "命令原文" },
    { "type": "pit", "title": "…", "image": "imgkey", "highlight_count": 3 },
    { "type": "end", "text": "照着做就行", "image": "imgkey" }
  ]
}
```

段落类型六种：cover / step / image / case / pit / end；每种段的专属字段见 `video.py` 的 `draw_segment`。
- 画布逻辑尺寸 1200×676（H 必须偶数，yuv420p 要求），输出 LANCZOS 放大。
- GIF 采样步长 `gif_sample_step`（默认 18 帧），公众号正文过滤 `<video>` 标签，语音只存在于 mp4。
- 无旁白时直接复制无声版为 mp4。

## 5. writer / wechat_draft：写稿与发布

- `writer.write(topic, audience, extra)`：OpenAI 兼容 base_url + api_key（环境变量 WRITER_BASE_URL / WRITER_API_KEY / WRITER_MODEL），教程类六段提示词模板内嵌去 AI 化红线，response_format=json_object 强制结构化 JSON（标题候选 / 段落 / 代码块 / 旁白稿）。
- `wechat_draft`：公众号草稿箱直发三步流水（token → 封面永久素材 → draft/add），凭据走环境变量 WECHAT_APPID / WECHAT_APPSECRET / WECHAT_GH_ID；IP 白名单需放行当前出口 IP（宽带重拨换 IP 会报 40164，重加白名单即可）。

## 6. article：成稿校验与交付

- `gen_filename(title, ts=None)`：清理 `\/:*?"<>|` 及空白、括号、标点后取前 30 字 + `-YYYYMMDD-HHMM`，全非法字符时兜底 `untitled`。
- `verify_html(path)` 八项：data:image 内嵌图 / wx-copy-btn 复制按钮 / `<video>` 标签 / GIF base64 / 17px ≥20 处 / 行高 2.0 ≥20 处 / 两端对齐 ≥20 处 / 无残留本地路径与占位符。任一 FAIL 不可交付。
- `extract_plain_text(path)`：截取 wx-body，深色代码块（background-color:#1e1e1e）文本保留并还原 `&nbsp;`，段落间恰好一个空行，零 markdown 符号。

## 7. 迭代记录（新坑写这里，同步仓库 ROADMAP 缺陷回流）

- 2026-12-20：技能包创建。已知待修（记入仓库 ROADMAP）：① `video.py` 内部仍用 `os` 库（违反禁用 os 规范，属 vendored 遗留代码，待重构）；② `voice.synth_batch` 写出的带前缀段音频与 `video.build` 的 `voice_reuse_local` 复用文件名（无前缀 `seg_XX.mp3`）不对齐，跨模块复用会重新在线合成，待修。
- 2026-12-20（已修 commit 7eb5791）：上两条已修——video.py pathlib 化、音频路径统一走 seg_audio_path() 约定。
- 2026-12-21：新增老杨音色（voice_clone），四坑固化 + 五项自检 + CLI voice-clone 子命令；版本 0.2.0。
