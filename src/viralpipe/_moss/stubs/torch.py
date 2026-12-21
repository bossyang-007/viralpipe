# -*- coding: utf-8 -*-
"""
极简 torch stub：仅满足 onnx_tts_runtime._load_reference_audio 的调用。
目的：ONNX 推理本不需要 PyTorch，用 numpy 张量顶替，避免 200MB 依赖。
逐行注释 + 多日志，禁用 os 库。
"""
import logging

# 日志器：stub 行为可见，便于确认没有走真 torch
log = logging.getLogger("torch_stub")

# 仅需要一个 dtype 标记常量，float32 用字符串占位
float32 = "float32"
# 兼容 is_tensor 判断（本链路不会调用，但留兜底）
def is_tensor(obj):
    """判断是否为 stub 张量；本项目链路基本不触发。"""
    return isinstance(obj, Tensor)


class Tensor:
    """ numpy 数组包装器，模拟 torch.Tensor 在本链路用到的全部方法。 """
    def __init__(self, data):
        """构造：接收 numpy 数组并存下来。"""
        self._d = data  # 底层 numpy 数组
        log.debug("Tensor 创建 shape=%s", getattr(data, "shape", None))

    @property
    def shape(self):
        """暴露 shape，供代码读取通道数 waveform.shape[0]。"""
        return self._d.shape

    def to(self, dtype):
        """模拟 .to(torch.float32)：本链路输入已是 float32，直接返回自身。"""
        log.debug("Tensor.to(%s) 透传", dtype)
        return self

    def repeat(self, *sizes):
        """模拟 torch.Tensor.repeat(*sizes)：每个 size 是对应维的重复次数。"""
        import numpy as np
        # torch 语义：repeat(2,1) = 第0维重复2次、第1维重复1次，等价于 np.tile
        log.debug("Tensor.repeat(%s)", sizes)
        return Tensor(np.tile(self._d, sizes))

    def mean(self, dim=0, keepdim=False):
        """模拟 waveform.mean(dim=0, keepdim=True)：多声道混单声道。"""
        import numpy as np
        # 按指定维求均值，keepdim 保留该维
        return Tensor(np.mean(self._d, axis=dim, keepdims=keepdim))

    def unsqueeze(self, dim):
        """模拟 waveform.unsqueeze(0)：加 batch 维，供 ONNX 输入。"""
        import numpy as np
        return Tensor(np.expand_dims(self._d, axis=dim))

    def detach(self):
        """模拟 .detach()：无 autograd，直接返回自身。"""
        return self

    def cpu(self):
        """模拟 .cpu()：本就在内存，直接返回自身。"""
        return self

    def numpy(self):
        """模拟 .numpy()：交出底层 numpy 数组。"""
        return self._d
