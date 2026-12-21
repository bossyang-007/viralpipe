# -*- coding: utf-8 -*-
"""
极简 torchaudio stub：用 soundfile + numpy 实现 load 与 functional.resample。
只覆盖 onnx_tts_runtime._load_reference_audio 的调用，逐行注释 + 多日志。
"""
import logging

# 导入 numpy 与 soundfile 做实际音频读写
import numpy as np
import soundfile as sf

# 导入可复用的 Tensor 包装器（来自同级 stubs/torch.py）
from torch import Tensor

# 日志器
log = logging.getLogger("torchaudio_stub")


def load(path):
    """读取音频文件，返回 (Tensor[channels, samples], sample_rate)。"""
    # soundfile 读回 (samples, channels) 布局
    data, samplerate = sf.read(str(path), dtype="float32", always_2d=True)
    log.info("torchaudio_stub.load: shape=%s sr=%s", data.shape, samplerate)
    # 转置为 torch 风格 (channels, samples) 并包装成 Tensor
    return Tensor(data.T), samplerate


class _Functional:
    """承载 functional.resample，模拟 torchaudio.functional.resample 命名空间。"""
    @staticmethod
    def resample(tensor, orig_freq, new_freq):
        """按整数比做线性插值重采样；本链路 orig/new 均为 48k 通常不触发。"""
        # 目标样本数按频率比缩放
        tensor_np = tensor.numpy()
        n_steps = int(round(tensor_np.shape[-1] * new_freq / orig_freq))
        log.info("torchaudio_stub.resample: %s -> %s, samples %s -> %s",
                 orig_freq, new_freq, tensor_np.shape[-1], n_steps)
        # 原样返回（48k 场景不重采样）；若比例非 1 用线性插值
        if n_steps == tensor_np.shape[-1]:
            return Tensor(tensor_np)
        x_old = np.linspace(0, 1, tensor_np.shape[-1])
        x_new = np.linspace(0, 1, n_steps)
        resampled = np.stack([
            np.interp(x_new, x_old, channel) for channel in tensor_np
        ], axis=0).astype(np.float32)
        return Tensor(resampled)


# 暴露 functional 命名空间，供 torchaudio.functional.resample 调用
functional = _Functional()
