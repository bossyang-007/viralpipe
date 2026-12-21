# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置：教程视频制作神器 exe。

产物：dist/教程视频制作神器/教程视频制作神器.exe
用法：python -m PyInstaller desktop/main.spec --noconfirm --distpath <输出目录>

关键配置：
- datas：把 Web UI 单页打进 exe 解包目录（运行时从 _MEIPASS/web 读取）；
- hiddenimports：PyInstaller 静态分析抓不到的动态导入（viralpipe 子模块、edge-tts、
  onnxruntime、_moss 运行时脚本）必须显式声明，否则打包后 import 失败；
- 老杨音色模型（730MB）不打包，外置走环境变量 VP_LAOYANG_MODEL_DIR。
"""
from pathlib import Path

# 本 spec 所在目录（desktop/）
HERE = Path(SPECPATH)  # noqa: F821 - PyInstaller 注入的全局变量

analysis = Analysis(  # noqa: F821 - PyInstaller 全局
    [str(HERE / "main.py")],
    pathex=[str(HERE), str(HERE.parent / "src")],
    binaries=[],
    # 数据文件：Web UI 单页 + viralpipe 的 _moss 运行时脚本（老杨音色用）
    datas=[
        (str(HERE / "web" / "index.html"), "web"),
        (str(HERE.parent / "src" / "viralpipe" / "_moss"), "viralpipe/_moss"),
    ],
    hiddenimports=[
        # viralpipe 库各模块（动态导入，静态分析抓不到）
        "viralpipe", "viralpipe.draw", "viralpipe.voice", "viralpipe.voice_clone",
        "viralpipe.voice_profile", "viralpipe.quick_video",
        "viralpipe.video", "viralpipe.article", "viralpipe.writer", "viralpipe.cli",
        "viralpipe.wechat_draft", "viralpipe.codeblock", "viralpipe.carddiagram", "viralpipe.embed",
        # _moss 运行时（老杨音色）
        "viralpipe._moss", "viralpipe._moss.infer_onnx", "viralpipe._moss.onnx_tts_runtime",
        "viralpipe._moss.ort_cpu_runtime", "viralpipe._moss.text_normalization_pipeline",
        "viralpipe._moss.tts_robust_normalizer_single_script",
        "viralpipe._moss.moss_tts_nano", "viralpipe._moss.moss_tts_nano.defaults",
        # 第三方动态依赖
        "PIL", "imageio_ffmpeg", "edge_tts", "numpy", "soundfile", "onnxruntime", "sentencepiece",
        # 标准库动态导入
        "http.server", "json", "logging", "subprocess", "pathlib", "tempfile",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)

pyz = PYZ(analysis.pure)  # noqa: F821

exe = EXE(  # noqa: F821
    pyz,
    analysis.scripts,
    [],
    exclude_binaries=True,
    name="教程视频制作神器",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=True,  # 保留控制台，便于看日志排查（小白用户可改 False）
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(  # noqa: F821
    exe,
    analysis.binaries,
    analysis.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name="教程视频制作神器",
)
