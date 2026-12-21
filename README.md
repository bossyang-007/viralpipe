# viralpipe

教程类干货内容的确定性生产流水线 Python 库：一条流水线产出「中文步骤图 + 神经语音演示视频 + 图文一体公众号 HTML」。

核心卖点：**确定性**（PIL 步骤图编号必连续、文字必准确）+ **零成本**（PIL/edge-tts/本地 ONNX，零 API 费零积分）+ **可克隆音色**（老杨：用本人 15 秒录音克隆，零样本、CPU 实时、Apache-2.0）。

## 模块

| 模块 | 功能 |
|---|---|
| `viralpipe.draw` | PIL 中文步骤图（封面/步骤分解/避坑卡），微软雅黑字体自动加载，无乱码无截断；一稿多尺寸 16:9 / 9:16 / 3:4 |
| `viralpipe.voice` | 默认引擎：edge-tts 晓晓探活（18s 短超时）+ 断点续传批量合成（>2000B 判成功、失败段重试 8 轮）+ 字级时间戳 + 实测时长反推 |
| `viralpipe.voice_clone` | 可选引擎「老杨」：MOSS-TTS-Nano 零样本声音克隆，用本人录音克隆音色；CPU 推理、零 API 费；与 voice 同签名产出 seg 音频供 video 复用 |
| `viralpipe.writer` | LLM 写稿接口：OpenAI 兼容 base_url + api_key（环境变量），教程类六段提示词模板内嵌去 AI 化红线，输出结构化 JSON |
| `viralpipe.wechat_draft` | 公众号草稿箱直发：token → 封面永久素材 → draft/add 三步流水，凭据走环境变量 |
| `viralpipe.video` | 配置驱动一键出片：1080p mp4（带语音）+ 无声 GIF，字级字幕对齐 / 打字机降级 |
| `viralpipe.article` | 公众号 HTML 交付：图片 base64 内嵌、代码块深色渲染、结构校验、纯文本版提取、命名规则 |
| `viralpipe.codeblock` / `viralpipe.carddiagram` / `viralpipe.embed` | 深色代码块 / 多列卡片图 / 图片内嵌（vendored，源自 viral-writing-playbook） |

## 安装

方式一：Gitee 直装（国内直连最快，推荐）：

```bash
pip install git+https://gitee.com/yang-xiao000cc/viralpipe.git
```

方式二：GitHub 直装（海外用户）：

```bash
pip install git+https://github.com/bossyang-007/viralpipe.git
```

方式三：PyPI（最简单）：

```bash
pip install viralpipe
```

启用老杨音色（可选，默认晓晓不需要）：

```bash
pip install "viralpipe[voiceclone]"
```

## 快速开始

```python
from viralpipe import voice, draw, article

# 1. 探活晓晓（18 秒短超时，时通时断勿一次判死）
ok = voice.probe_xiaoxiao()

# 2. 断点续传批量合成语音并按实测时长反推 duration
voice.synth_batch("video_config.json", prefix="dbrec")

# 3. 生成步骤图（一稿多尺寸）
draw.draw_steps([("打开技能菜单", "点豆包工作左侧「技能」"), ...], "images/steps.png", size="16:9")

# 4. 校验成稿 + 按命名规则生成文件名
article.verify_html("成稿.html")
name = article.gen_filename("文章标题（清理非法字符前30字）")
```

## 老杨音色（用自己的声音讲解）

默认晓晓是微软神经女声。若想用**本人声音**讲解，切换到可选引擎「老杨」——MOSS-TTS-Nano 零样本克隆（复旦 OpenMOSS，Apache-2.0，CPU 实时，零 API 费）。

### 第 1 步：准备模型（一次性）

模型约 730MB（TTS 642M + 音频分词器 87M），从 ModelScope 下载到纯 ASCII 目录（Windows 中文路径会让 sentencepiece 失败）：

```bash
# 假设已下载到 C:/moss_poc_models_real/，含两个子目录：
#   MOSS-TTS-Nano-100M-ONNX/  与  MOSS-Audio-Tokenizer-Nano-ONNX/
# 参考音频放同目录 laoyang_ref.wav（本人 15 秒干净录音）
```

### 第 2 步：配置环境变量

```bash
#  PowerShell：$env:VP_LAOYANG_MODEL_DIR = "C:/moss_poc_models_real"
export VP_LAOYANG_MODEL_DIR="C:/moss_poc_models_real"
export VP_LAOYANG_PROMPT="C:/moss_poc_models_real/laoyang_ref.wav"
```

### 第 3 步：自检 + 合成

```bash
viralpipe voice-clone check                       # 五项体检：onnxruntime/模型/参考音频/ASCII路径/运行时
viralpipe voice-clone synth --text "大家好，我是老杨" --out laoyang.wav
viralpipe voice-clone batch --config video_config.json --prefix vp
```

或在 Python 里：

```python
from viralpipe import voice_clone

voice_clone.check_env()                          # 先看是否 ready
voice_clone.synth("大家好，我是老杨", "out.wav")   # 单段合成
voice_clone.synth_batch("video_config.json")      # 批量：写回 voice_engine=laoyang
```

`voice_clone` 与 `voice.synth_batch` 同签名，产出的 `seg_<prefix>_XX.mp3` 直接被 `video.build` 复用。老杨音色无字级时间戳，字幕自动降级为打字机效果（不会崩）。

### 环境踩坑（Windows 必读）

1. **缺 VC++ 运行库**：onnxruntime 的 pyd 依赖 `MSVCP140_1.dll`，系统没有时从 OneDrive/WPS 自带运行库复制 `msvcp140.dll`、`msvcp140_1.dll`、`vcruntime140.dll`、`vcruntime140_1.dll` 到 `onnxruntime/capi/`。
2. **中文路径**：官方 `Path.resolve()` 会把 junction 解析回中文真实路径，sentencepiece 加载 `tokenizer.model` 会失败——模型必须放真实 ASCII 目录（本模块已自动把运行时脚本复制到 ASCII 临时目录）。
3. **可选依赖**：`--disable-wetext-processing` 已内置关闭（中文数字读法规范化，Windows 常缺 pynini/tn）。
4. **帧上限**：长文本会截断，`synth` 的 `max_frames` 按字数自适应（批量模式每字 8 帧）。

### 合规红线

只克隆**本人声音**或持有书面授权的样本。《民法典》第 1023 条将声音保护参照肖像权，未经同意克隆他人声音可构成侵权。官方 VoiceClone 接口本身也有合规校验。

## 来源

由「爆文工厂」自动化流水线（60+ 篇成稿实战）沉淀而来，踩坑经验固化在代码里：
音频段独立前缀防并行覆盖、探活续传扛 WebSocket 时通时断、时长反推绝不加速语音、画布 H 取偶数 LANCZOS 放大、零样本克隆的 ASCII 路径 / stub 顶替 / VC++ DLL 三坑。

## License

MIT（viralpipe 本体）；老杨音色运行时脚本源自 MOSS-TTS-Nano（Apache-2.0，原样复制未改）。
