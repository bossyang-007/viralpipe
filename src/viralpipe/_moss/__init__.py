# -*- coding: utf-8 -*-
"""老杨音色的官方 ONNX 运行时（MOSS-TTS-Nano，Apache-2.0）。

本目录内脚本原样复制自 github.com/OpenMOSS/MOSS-TTS-Nano，一行未改，
仅作随包发布载体；编排逻辑在 ../voice_clone.py。
打包后由 voice_clone._runtime_dir() 复制到 ASCII 临时目录执行，
规避 Windows sentencepiece 中文路径 bug。
"""
