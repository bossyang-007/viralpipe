# ViralPipe 教程视频生产流水线

教程类干货内容的确定性生产专家：PIL 中文步骤图、断点续传晓晓语音演示视频一键出片、公众号 HTML 交付校验。零 token、零积分、全本地、结果确定性可复现。

## 类型

Agent 型（单个 AI 专家）

## 功能

- **产线一·确定性配图**：封面图 / 步骤分解图 / 避坑卡，中文微软雅黑渲染无乱码、文字测宽截断不溢出、步骤编号必连续，同一输入重跑输出一致。
- **产线二·演示视频出片**：edge-tts 晓晓语音（18s 探活 + >2000B 判成功 + 8轮×5次×22s 断点续传），按语音实测时长反推时间轴，逐帧渲染 1080p mp4 + 无声 GIF，绝不加速语音迁就动画。
- **产线三·交付校验**：公众号成稿 HTML 八项结构校验（内嵌图/复制按钮/17px/行高/对齐/无残留路径），不过退出码非 0 自动拦截废稿；纯文本提取、规范命名（标题前 30 字 + -YYYYMMDD-HHMM）。
- **无人值守自检**：安装路径/中文字体/ffmpeg/edge-tts 四项自检脚本，FAIL 先修环境再干活。

底层为本机 `viralpipe` Python 库（pip 安装，PIL + edge-tts + imageio-ffmpeg 全本地渲染），技能包随专家分发：SKILL.md + 产线指南 + 配置模板 + 自检脚本。

## 使用示例

- 我要把一篇教程做成配图和演示视频，先帮我看看环境能不能跑，再给我出图出片的方案
- 按我的配置出一条带晓晓语音和字幕的培训视频，全程本地渲染不调 AI 生成
- 帮我校验这篇公众号成稿 HTML 是否过八项交付检查，并提取纯文本版

## 头像

头像已自动生成在 `avatars/` 目录下。如需替换为自定义头像，要求：
- 格式：PNG（推荐）或 JPG
- 尺寸：512×512 px
- 大小：单张不超过 500KB

## 安装

将专家包目录放到专家目录下：

```
C:\Users\Administrator\.workbuddy\plugins\marketplaces\my-experts\plugins/viralpipe/
```

然后运行注册命令使其可见：

```bash
python3 scripts/register_expert.py <expert-dir>
```

## 打包分享

```bash
zip -r viralpipe.zip viralpipe/
```
