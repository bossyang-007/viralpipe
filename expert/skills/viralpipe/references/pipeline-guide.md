# viralpipe 流水线详解：参数、配置、踩坑

> 本文件是 `D:\abb\教程视频制作神器\viralpipe` 的使用细则与踩坑沉淀。先读 SKILL.md 再按需查这里。

## 1. 环境

- 安装方式：`pip install -e D:\abb\教程视频制作神器\viralpipe --no-build-isolation`（本机构建隔离易超时，必须带该参数）。
- 依赖：Pillow / imageio-ffmpeg / edge-tts（本机已装好）。
- 字体：Windows 微软雅黑（msyh.ttc/msyhbd.ttc）→ Mac 苹方 → Linux Noto CJK，逐个探测兜底；可用 `font_path` 参数或环境变量 `VIDEO_CN_FONT` 指定。
- 自检：`python scripts/check_env.py`（技能包 scripts 目录下）。

## 2. draw：确定性配图

| 函数 | 用途 | 关键参数 |
|---|---|---|
| `draw_cover(title, subtitle, steps, out)` | 封面流程总览（1200×675 ≈16:9） | 步骤最多 6 条，标题超宽自动截断加省略号 |
| `draw_steps(steps, out)` | 纵向步骤分解图 | steps=[(标题, 说明), …]，编号圆圈连续、超宽截断 |
| `draw_pitfalls(items, out)` | 避坑提示卡 | 建议正好 3 条，最多两行折行 |

踩坑固化：
- 中文逐字测宽折行（`_wrap`）与截断（`_trunc`），禁止直接画长字符串。
- 逻辑画布绘制后按需 LANCZOS 放大，边缘平滑。
- 颜色默认：封面黄底黑字豆包蓝强调；步骤图浅灰底；避坑卡红强调。可传 `accent` 覆盖。

## 3. voice：晓晓语音（断点续传核心）

`solo入口：synth_batch(cfg_path, prefix)`，对配置里每个 `segments[].narration` 合成 mp3 并把实测时长写回配置。

踩坑固化（改代码前先读）：
- **探活 18s 短超时**：晓晓 WebSocket 时通时断，一次失败不代表永久不通。
- **成功判定 >2000B**：失败会留 0 字节空文件，按大小判成功而不是按存在。
- **8 轮 × 每段 5 次 × 22s 超时**重试，失败先删空文件再续传。
- **独立前缀**：段文件名 `seg_{prefix}_{序号:02d}.mp3`，并行场次必须换前缀防覆盖。
- **实测时长反推**：段落动画时长 = 语音实测时长 + 0.8s 缓冲写回配置，绝不加速语音迁就动画。
- 写回配置后锁定 `voice_reuse_local=true`：混音阶段零网络依赖。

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
  "voice_engine": "xiaoxiao（默认）/ neural（Google 备选）/ sapi（断网机械音）",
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

## 5. article：成稿校验与交付

- `gen_filename(title, ts=None)`：清理 `\/:*?"<>|` 及空白、括号、标点后取前 30 字 + `-YYYYMMDD-HHMM`，全非法字符时兜底 `untitled`。
- `verify_html(path)` 八项：data:image 内嵌图 / wx-copy-btn 复制按钮 / `<video>` 标签 / GIF base64 / 17px ≥20 处 / 行高 2.0 ≥20 处 / 两端对齐 ≥20 处 / 无残留本地路径与占位符。任一 FAIL 不可交付。
- `extract_plain_text(path)`：截取 wx-body，深色代码块（background-color:#1e1e1e）文本保留并还原 `&nbsp;`，段落间恰好一个空行，零 markdown 符号。

## 6. 迭代记录（新坑写这里，同步仓库 ROADMAP 缺陷回流）

- 2026-12-20：技能包创建。已知待修（记入仓库 ROADMAP）：① `video.py` 内部仍用 `os` 库（违反禁用 os 规范，属 vendored 遗留代码，待重构）；② `voice.synth_batch` 写出的带前缀段音频与 `video.build` 的 `voice_reuse_local` 复用文件名（无前缀 `seg_XX.mp3`）不对齐，跨模块复用会重新在线合成，待修。
