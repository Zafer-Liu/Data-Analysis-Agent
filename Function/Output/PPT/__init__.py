# Copyright 2026 Zafer-Liu
# 自然语言交互式经营数据分析软件 V1.0
# Licensed under Apache-2.0 — see LICENSE.
#
"""McKinsey PPT Design Framework — High-level Layout Function Library.

Usage:
    from PPT import MckEngine
    eng = MckEngine(total_slides=30)
    eng.cover(title='My Title', subtitle='Subtitle')
    eng.toc(items=[('1','Topic','Description'), ...])
    eng.save('output/my_deck.pptx')
"""
from .engine import MckEngine
from .constants import *

__version__ = '2.3.0'