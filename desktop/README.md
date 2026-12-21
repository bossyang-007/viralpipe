# 教程视频制作神器（桌面软件 MVP）

viralpipe 库的桌面形态：双击 exe 打开浏览器，填表就能出步骤图、合成老杨音色，不用装 Python、不敲命令。

> 当前状态（2026-12-21）：M1 骨架 + M2 打包均完成。exe 已实测打包成功并通过冒烟，
> 产物在 `build_exe/dist/教程视频制作神器/`（双击 exe 即用，无需 Python）。开发态仍可直接跑 Python 启动。

## 开发态运行（无需打包）

```bash
# 在项目根目录
python desktop/main.py
# 浏览器自动打开 http://127.0.0.1:8765/
# 调试：python desktop/main.py --no-browser --port 9000
```

产物写到 `~/desktop_out/`（用户目录，避开 exe 只读目录）。

## 功能

1. **出步骤图**：填步骤（标题::说明）+ 选尺寸（16:9 / 9:16 / 3:4）→ PNG。
2. **音色库**：内置晓晓（联网零配置）/ 老杨（本地克隆）+ 用户自建音色；每个音色可改名、调参数、
   删除、选中。音色档案存在 `~/viralpipe_voices/profiles.json`（用户目录，跨会话持久化）。
3. **合成试听**：选中音色填文本 → 试听（晓晓 mp3 / 克隆 wav）。
4. **录入声音建音色**：浏览器点录音 → 说 10-20 秒 → 命名 → 勾选合规声明 → 一键生成克隆音色。
5. **生成视频**：填标题 + 旁白段落，用**当前选中的音色**配音，生成带字幕的 mp4。

**音色与合规**：晓晓走 edge-tts 联网零配置；克隆音色（含老杨和用户自建）本地推理，
**克隆模型与参考音频不打包进软件**（约 730MB），走外置环境变量
`VP_LAOYANG_MODEL_DIR` / `VP_LAOYANG_PROMPT`。只克隆本人声音或持书面授权样本，建档须勾选声明。
音色参数：晓晓可调语速 rate；克隆音色可调帧上限 max_frames / 采样模式 sample_mode。

## 打包 exe（M2 已完成，2026-12-21 实测）

```bash
pip install pyinstaller
python -m PyInstaller desktop/main.spec --noconfirm
# 产物：dist/教程视频制作神器/教程视频制作神器.exe + _internal/
```

> 打包环境：依赖齐全的 Python（本机用 WorkBuddy Python 3.13.12，PIL/onnxruntime/
> sentencepiece/soundfile 全齐）；本机 conda base 虽装了 PyInstaller 但缺语音依赖，
> 故不在 conda 下打包。产物 exe 14.9MB + `_internal/` 合计约 250MB。

**打包态关键修复**：exe 里 `sys.executable` 指向 exe 自身而非 python，无法像开发态那样
用子进程拉起推理脚本。`voice_clone.synth` 增加 `getattr(sys, "frozen", False)` 分支：
打包态把 ASCII 运行时与 stubs 置于 `sys.path` 最前后，进程内直接调 `infer_onnx.main(cmd[2:])`；
开发态仍走子进程隔离 stub 环境污染。6 项 mock 测试全绿。

**exe 冒烟全通**：health 200 / 首页 200 / 出图 1200×430 PNG / 老杨自检五项全绿 /
进程内真实合成 6.88 秒 1.3MB wav（48kHz）。产物写到 `~/desktop_out/`。

打包要点已写进 `main.spec`：`datas` 内嵌 Web UI 与 _moss 运行时，`hiddenimports` 声明
viralpipe 全模块与第三方动态依赖；老杨音色模型不内嵌（外置走环境变量）。

## 架构

标准库 `http.server` 做本地 API（零外部依赖，规避 FastAPI 未装与打包体积），
前端单页 `web/index.html` 内嵌，业务全调 viralpipe 库 API。详见 `PLAN.md`。

## 合规

老杨音色只克隆本人声音或持书面授权样本；所有计算本地完成，密钥/凭据走环境变量不硬编码。
