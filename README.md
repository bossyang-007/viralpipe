# viralpipe

AI 爆文内容生产流水线 Python 库：一条流水线产出「中文步骤图 + 晓晓神经语音演示视频 + 图文一体公众号 HTML」。

## 模块

| 模块 | 功能 |
|---|---|
| `viralpipe.draw` | PIL 中文步骤图（封面/步骤分解/避坑卡），微软雅黑字体自动加载，无乱码无截断 |
| `viralpipe.voice` | edge-tts 晓晓探活（18s 短超时）+ 断点续传批量合成（>2000B 判成功、失败段重试 8 轮）+ 实测时长反推 |
| `viralpipe.video` | 配置驱动一键出片：1080p mp4（带语音）+ 无声 GIF，打字机字幕自适应 |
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

方式三：PyPI（已发布，最简单）：

```bash
pip install viralpipe
```

## 快速开始

```python
from viralpipe import voice, draw, article

# 1. 探活晓晓（18 秒短超时，时通时断勿一次判死）
ok = voice.probe_xiaoxiao()

# 2. 断点续传批量合成语音并按实测时长反推 duration
voice.synth_batch("video_config.json", prefix="dbrec")

# 3. 生成步骤图
draw.draw_steps([("打开技能菜单", "点豆包工作左侧「技能」"), ...], "images/steps.png")

# 4. 校验成稿 + 按命名规则生成文件名
article.verify_html("成稿.html")
name = article.gen_filename("文章标题（清理非法字符前30字）")
```

## 来源

由「爆文工厂」自动化流水线（60+ 篇成稿实战）沉淀而来，踩坑经验固化在代码里：
音频段独立前缀防并行覆盖、探活续传扛 WebSocket 时通时断、时长反推绝不加速语音、画布 H 取偶数 LANCZOS 放大。

## License

MIT
