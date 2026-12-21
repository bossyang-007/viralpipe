---
name: viralpipe
version: 0.2.0
display_name: 教程视频生产流水线
display_name_en: ViralPipe
description_zh: "教程类干货内容的确定性生产流水线：PIL 中文步骤图（封面/步骤分解/避坑卡，一稿多尺寸）、晓晓/老杨(本人克隆)语音演示视频一键出片、LLM写稿与公众号草稿箱直发、HTML 结构校验与纯文本提取。零 token、零积分、全本地运行，结果确定性可复现。触发词：教程配图、步骤图、避坑卡、演示视频、培训视频、出片、克隆声音、老杨音色、公众号校验、viralpipe。"
description_en: "Deterministic production pipeline for tutorial-style content: PIL Chinese step diagrams (multi-size), resumable Xiaoxiao/self-cloned TTS demo video rendering, LLM writing, WeChat draft publishing, and HTML verification. Zero token, zero credit, fully local, deterministic output."
description: "教程类干货内容的确定性生产流水线：PIL 中文步骤图（封面/步骤分解/避坑卡，一稿多尺寸）、晓晓/老杨(本人克隆)语音演示视频出片、LLM写稿与公众号草稿箱直发、HTML 结构校验与纯文本提取。零 token、零积分、全本地、结果确定性可复现。触发词：教程配图、步骤图、避坑卡、演示视频、培训视频、出片、克隆声音、老杨音色、公众号校验、一稿多形态、viralpipe。"
---

# viralpipe：教程类干货确定性生产流水线技能

仓库位置：`D:\abb\教程视频制作神器\viralpipe`（pip 以 editable 方式安装在本机 WorkBuddy Python 里，`import viralpipe` 即用）。

## 为什么用它（先看优势再动手）

1. **零 token**：出图、出片、语音、校验全在本地跑（PIL + edge-tts + imageio-ffmpeg + 本地 ONNX），不调任何生成模型，没有一次模型往返。写一份配置或几行调用就出成品，token 只花在"决定内容是什么"，不花在"把它做出来"。
2. **零积分**：不调 ImageGen/VideoGen/云付费 TTS，一张图、一段片都不扣积分，无人值守定时任务随便跑。
3. **确定性**：步骤图编号由循环顺序保证必连续，文字先测宽再截断必不溢出边框，中文微软雅黑渲染无乱码；同一份输入重跑输出一致。这是对"AI 配图十次十样、文字常错"的正面回答。
4. **断点续传**：晓晓语音按「文件 >2000B 判成功」，失败自动删空文件重试（8 轮 × 每段 5 次 × 22s 超时），时通时断的网络里挂机也能跑完；段文件名带独立前缀防并行场次互相覆盖。
5. **本人音色可选**：「老杨」音色用本人 15 秒录音零样本克隆（MOSS-TTS-Nano，CPU 实时、零 API 费），让视频用自己的声音讲解，晓晓仍是默认备选。
6. **交付即校验**：HTML 成稿过八项结构检查（内嵌图/复制按钮/17px/行高/对齐/无残留路径），不达标退出码非 0，流水线自动拦截废稿。

## 产线一：确定性配图（PIL，一稿多尺寸）

```python
from viralpipe.draw import draw_cover, draw_steps, draw_pitfalls, draw_all_sizes
draw_cover("三步搞定XX", "副标题", ["第一步", "第二步", "第三步"], "out/cover.png")
draw_steps([("打开设置", "点右上角齿轮"), ("新建应用", "选空白模板")], "out/steps.png", size="16:9")
draw_pitfalls(["坑一：别用默认字体", "坑二：先测宽再画字"], "out/pit.png")
draw_all_sizes(data, "out/")   # 一份数据同时出 16:9 / 9:16 / 3:4 三版式
```

`size` 预设 16:9 / 9:16 / 3:4 或 (宽,高) 元组。命令行：`python -m viralpipe.cli draw --steps "标题::说明|标题::说明" --out steps.png --size 16:9`。详见 `references/pipeline-guide.md`。

## 产线二：带语音的演示视频（一键，断点续传）

两步：先写配置 JSON（模板 `scripts/video_config.example.json`），然后：

```python
from viralpipe.voice import synth_batch          # 默认晓晓
from viralpipe.video import build
synth_batch("video_config.json", prefix="vp01")   # 探活+断点续传合成语音，实测时长反推写回配置
build(config)                                      # PIL 逐帧 → 1080p mp4 + 无声 GIF
```

产物：`videos/<name>.mp4`（带语音，供本地 HTML/视频号）+ `videos/<name>.gif`（无声，base64 内嵌公众号正文）。铁律：语音按实测时长反推时间轴，绝不加速语音迁就动画；语音锁定本地后混音零网络依赖。完整配置字段与踩坑见 `references/pipeline-guide.md`。

## 产线二·可选：老杨音色（用自己的声音讲解）

想用本人声音而非晓晓时，切到「老杨」引擎（MOSS-TTS-Nano 零样本克隆，Apache-2.0，CPU 实时、零 API 费）：

```bash
pip install "viralpipe[voiceclone]"     # 一次性装可选依赖
viralpipe voice-clone check             # 五项体检：onnxruntime/模型/参考音频/ASCII路径/运行时
viralpipe voice-clone synth --text "大家好，我是老杨" --out laoyang.wav
viralpipe voice-clone batch --config video_config.json --prefix vp
```

```python
from viralpipe import voice_clone
voice_clone.check_env()
voice_clone.synth_batch("video_config.json")   # 写回 voice_engine=laoyang，video.build 零改动复用
```

配置走环境变量 `VP_LAOYANG_MODEL_DIR`（模型目录，纯 ASCII 路径）+ `VP_LAOYANG_PROMPT`（本人 15 秒干净录音 wav）。老杨音色无字级时间戳，字幕自动降级打字机（不崩）。**合规红线：只克隆本人声音或持书面授权样本。** Windows 三大坑（VC++ DLL / 中文路径 / torch stub）与四步准备见 `references/pipeline-guide.md` 第 3b 节。

## 产线三：写稿 + 成稿交付

```python
from viralpipe import writer
data = writer.write("用AI一句话给娃做3D网页", audience="家长")   # 结构化 JSON，密钥走环境变量

from viralpipe.article import gen_filename, verify_html, extract_plain_text
name = gen_filename("文章标题")            # 标题清理前30字 + -YYYYMMDD-HHMM
checks = verify_html("成稿.html")          # 八项结构校验，全过才可交付
text = extract_plain_text("成稿.html")     # 纯文本版（零markdown、段落空行）
```

命令行：`python -m viralpipe.cli write --topic "主题"`、`verify 成稿.html`（退出码 0=可交付）、`plain 成稿.html --out 纯文本.txt`。

## 产线四：公众号草稿箱直发

`wechat_draft` 三步流水（token → 封面永久素材 → draft/add），凭据走环境变量 WECHAT_APPID / WECHAT_APPSECRET / WECHAT_GH_ID，IP 白名单需放行当前出口 IP。

## 无人值守自检

定时任务/自动化开跑前先执行 `python scripts/check_env.py`（安装路径/字体/ffmpeg/edge-tts 四项）；用老杨音色时再执行 `viralpipe voice-clone check`（五项），任何 FAIL 都先修环境再干活。

## 分工边界（和写作类技能配合）

- 本技能只负责「把已确定的教程内容做成图/片/稿」：步骤拆好了、文案定稿了才进流水线。
- 选题、标题、去 AI 化写作走 `viral-writing-playbook` 技能；本技能产出的图位图随文走，直接喂给 embed_images.py 内嵌。
- 软著客体对应本流水线：教程类干货内容确定性生产流水线软件 V1.0。

## 迭代机制

每轮实战后把新踩的坑写回 `references/pipeline-guide.md` 的「迭代记录」区，并同步到仓库 ROADMAP 的「缺陷回流」节；仓库侧修复后在本文件更新对应描述，保持技能与库不脱节。
