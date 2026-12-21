# 教程视频制作神器（桌面软件 MVP）

viralpipe 库的桌面形态：双击 exe 打开浏览器，填表就能出步骤图、合成老杨音色，不用装 Python、不敲命令。

> 当前状态（2026-12-21）：M1 骨架完成（规划 + 可运行 server + Web UI + PyInstaller spec），
> exe 打包待 PyInstaller 安装后实测（M2）。开发态可直接跑 Python 启动。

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
2. **老杨音色自检**：一键检查五项（推理引擎 / 模型 / 参考音频 / ASCII 路径 / 运行时）。
3. **老杨音色合成**：填文本 → wav（浏览器可试听）。

老杨音色前置：模型外置（约 730MB）走环境变量 `VP_LAOYANG_MODEL_DIR` / `VP_LAOYANG_PROMPT`，
详见上层 `README.md` 的「老杨音色」章与 `PLAN.md`。

## 打包 exe（M2 待实测）

> 2026-12-21 实测障碍：本机 Python 3.13.14 下 PyInstaller 装不上——pypi.org 被 TLS 拦截读超时，
> 清华镜像 `from versions: none`（无适配 3.13 的包）。exe 打包暂缓，开发态可直接跑 Python 启动。
> 待环境就绪（换 Python 3.11/3.12 或网络恢复）后再执行下列命令。

```bash
pip install pyinstaller
python -m PyInstaller desktop/main.spec --noconfirm
# 产物：dist/教程视频制作神器/教程视频制作神器.exe
```

打包要点已写进 `main.spec`：`datas` 内嵌 Web UI 与 _moss 运行时，`hiddenimports` 声明
viralpipe 全模块与第三方动态依赖；老杨音色模型不内嵌（外置走环境变量）。

## 架构

标准库 `http.server` 做本地 API（零外部依赖，规避 FastAPI 未装与打包体积），
前端单页 `web/index.html` 内嵌，业务全调 viralpipe 库 API。详见 `PLAN.md`。

## 合规

老杨音色只克隆本人声音或持书面授权样本；所有计算本地完成，密钥/凭据走环境变量不硬编码。
