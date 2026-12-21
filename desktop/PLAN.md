# 教程视频制作神器（桌面软件）MVP 规划

> 阶段 8 规划文档（2026-12-21）。定位：`viralpipe` 库做内核，本地 Web UI 做壳，
> 双击 exe 打开浏览器操作，小白也能用「步骤数据 → 步骤图 + 语音视频 + 公众号成稿」一条龙。
> 本软件是 viralpipe 库的桌面形态，不改变库的定位（库仍是可 pip 安装的 Python 包）。

## 一、为什么这么做

viralpipe 库已经把确定性出图、语音合成、视频出片、成稿校验、老杨音色全做完了，
但目前只有 Python API 和 CLI，普通用户不会用。桌面壳解决三个问题：

1. **零命令行**：双击 exe、浏览器填表，不装 Python、不敲命令。
2. **可视化选择**：语音引擎（晓晓 / 老杨）用下拉框选，不用记环境变量。
3. **本地闭环**：所有计算在本机跑，零 API 费、零积分、数据不出本机（老杨音色模型本地推理）。

## 二、架构（三层）

```
┌─────────────────────────────────────────────┐
│  桌面壳（exe）                                │
│  ├─ 启动器 main.py：起本地 HTTP 服务 + 开浏览器 │
│  ├─ Web UI（HTML/CSS/JS 单页，内嵌进 exe）      │
│  └─ 后端 server.py：标准库 http.server 路由     │
├─────────────────────────────────────────────┤
│  业务层（viralpipe 库 API）                    │
│  draw / voice / voice_clone / video /          │
│  writer / wechat_draft / article               │
├─────────────────────────────────────────────┤
│  资源层                                        │
│  PIL 字体 / imageio-ffmpeg / edge-tts /         │
│  MOSS-TTS-Nano ONNX 模型（老杨音色，可选外置）    │
└─────────────────────────────────────────────┘
```

**为什么用标准库 http.server 而不是 FastAPI**：本机未装 FastAPI/uvicorn，装依赖易踩网络超时；
标准库零外部依赖、PyInstaller 打包体积小、启动快。MVP 阶段够用，后续用户量上来再迁 FastAPI（架构层可替换）。

## 三、MVP 功能边界（第一版只做这三件）

| 功能 | 对应库 API | 输入 | 输出 |
|---|---|---|---|
| 1. 出步骤图 | `draw.draw_steps` | 步骤列表（标题::说明）+ 尺寸 | PNG（16:9/9:16/3:4） |
| 2. 音色库管理 | `voice_profile` | 录音 + 命名 + 参数 | 音色档案（内置 + 自建） |
| 3. 合成试听 | `voice_profile.synthesize` | 选中音色 + 文本 | mp3/wav |
| 4. 录音建音色 | `voice_profile.create_clone_profile` | MediaRecorder 录音 + 名字 + 同意声明 | 自定义克隆音色 |
| 5. 生成视频 | `quick_video.build_video` | 标题 + 旁白段落 + 选中音色 | 带配音字幕 mp4 |

**音色库（2026-12-21 用户定案升级）**：音色从固定两引擎升级为可管理库——内置晓晓（联网零配置）/
老杨（本地克隆）+ 用户录音自建音色；每音色带可调参数（语速/帧上限/采样模式）；录音一键建档、
用户自定义命名；视频生成时从音色库任选一个。音色档案存 `~/viralpipe_voices/profiles.json`，
克隆模型与参考音频不打包进软件，外置走环境变量。合规：只克隆本人声音或授权样本。

暂不做（登记 backlog）：完整视频出片 UI、写稿 UI、草稿箱直发 UI（这些走库 API/CLI 已可用，
桌面壳第一版聚焦「配图 + 音色」两个最高频且能即时看到结果的动作）。

## 四、老杨音色在桌面软件里的接入

- 模型不打包进 exe（730MB，外置）：软件读环境变量 `VP_LAOYANG_MODEL_DIR` / `VP_LAOYANG_PROMPT`。
- UI 上「语音引擎」下拉框：晓晓（默认，无需配置）/ 老杨（需先点自检，五项全绿才能合成）。
- 自检按钮调用 `voice_clone.check_env()`，逐项显示 OK/FAIL，缺项给出中文提示（模型放哪、DLL 怎么补）。
- 合规：UI 明确提示「只克隆本人声音或授权样本」。

## 五、exe 打包方案（PyInstaller）

```bash
pip install pyinstaller
python -m PyInstaller desktop/main.spec --noconfirm
# 产物：dist/教程视频制作神器/教程视频制作神器.exe
```

- `main.spec` 声明：入口 main.py、内嵌 web/ 单页、hiddenimports 含 viralpipe 全模块、
  datas 含字体与 _moss 运行时脚本。
- 老杨音色模型不内嵌，外置由环境变量指定（保持 exe 体积小）。
- 打包后冒烟：双击 exe → 浏览器自动打开 → 出一张步骤图 + 老杨音色自检通过。

## 六、分阶段里程碑

1. **M1（本轮）**：规划文档 + 可运行骨架（标准库 server + Web UI + 三个 MVP 功能）+ PyInstaller spec。
2. **M2（已完成 2026-12-21）**：PyInstaller 打包成功（exe 14.9MB + _internal 约 250MB），修掉打包态 `sys.executable` 指向 exe 自身的坑（voice_clone.synth 加 frozen 分支走进程内推理），exe 冒烟四 API 全通（含进程内真实合成 6.88 秒 wav）。
3. **M3**：补视频出片 UI（配置表单 + 进度条）、写稿结果预览。
4. **M4**：草稿箱直发 UI（凭据配置面板 + 一键发布，遵守渐进式确认）。

## 七、命名与产物规范

- 软件名：教程视频制作神器（与工作区目录同名）。
- 产物命名沿用库规范：标题清理前 30 字 + `-YYYYMMDD-HHMM`。
- 代码规范沿用：逐行注释、多日志、禁用 os 做文件操作（仅 os.environ 读环境变量）、密钥环境变量不硬编码。
