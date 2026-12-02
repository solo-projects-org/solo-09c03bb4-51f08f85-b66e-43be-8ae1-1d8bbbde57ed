"""运行期配置。

公共题编号通过环境变量 COMMON_QUESTIONS 配置（逗号分隔，默认只有 1 道 q1）。
所有公共题得分、总分均为 0~150 的整数。
"""
from __future__ import annotations

import os
from functools import lru_cache

SCORE_MIN = 0
SCORE_MAX = 150
PAPERS = ("A", "B")
PAPER_ALIASES = {
    "A": "A",
    "甲": "A",
    "甲卷": "A",
    "B": "B",
    "乙": "B",
    "乙卷": "B",
}


@lru_cache(maxsize=1)
def common_questions() -> tuple[str, ...]:
    raw = os.environ.get("COMMON_QUESTIONS", "q1")
    questions = tuple(part.strip() for part in raw.split(",") if part.strip())
    if not questions:
        raise RuntimeError("COMMON_QUESTIONS 至少需要配置一道公共题")
    if len(set(questions)) != len(questions):
        raise RuntimeError("COMMON_QUESTIONS 中存在重复的公共题编号")
    return questions


@lru_cache(maxsize=1)
def database_url() -> str:
    return os.environ.get("DATABASE_URL", "/data/scores.db")
