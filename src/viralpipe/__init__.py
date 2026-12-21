# -*- coding: utf-8 -*-
"""viralpipe：AI 爆文内容生产流水线。

四段流水线：draw（中文步骤图）→ voice（晓晓神经语音）→ video（演示视频）→ article（公众号 HTML 交付）。
由「爆文工厂」自动化流水线 60+ 篇成稿实战沉淀，踩坑经验固化在代码里。
"""
__version__ = "0.1.0"

# 便捷导出：常用入口一层可达
from . import article, draw, voice, writer  # noqa: F401
