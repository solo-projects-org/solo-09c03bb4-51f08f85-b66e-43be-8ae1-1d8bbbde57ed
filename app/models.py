"""Pydantic 请求模型与公共题组工具。"""
from __future__ import annotations

import json
from typing import Annotated

from pydantic import BaseModel, Field, field_validator, model_validator

from .config import PAPER_ALIASES, SCORE_MAX, SCORE_MIN, common_questions

Score = Annotated[int, Field(ge=SCORE_MIN, le=SCORE_MAX)]


def normalize_paper(value: str) -> str:
    paper = PAPER_ALIASES.get(value.strip().upper())
    if paper is None:
        raise ValueError("paper 只支持 A/甲卷 或 B/乙卷")
    return paper


def make_group_key(common_scores: dict[str, int]) -> str:
    """公共题得分组键：按配置顺序排列的 (题号, 得分) JSON 元组。"""
    questions = common_questions()
    missing = [q for q in questions if q not in common_scores]
    extra = [q for q in common_scores if q not in questions]
    if missing:
        raise ValueError(f"缺少公共题得分: {', '.join(missing)}")
    if extra:
        raise ValueError(f"存在未配置的公共题: {', '.join(extra)}")
    return json.dumps([(q, common_scores[q]) for q in questions], ensure_ascii=False)


def group_key_to_scores(group_key: str) -> dict[str, int]:
    return {q: s for q, s in json.loads(group_key)}


class RecordIn(BaseModel):
    """录入或更正一名匿名考生的成绩（按考生号 upsert）。"""

    exam_id: Annotated[str, Field(min_length=1, max_length=64)]
    paper: str
    total_score: Score
    common_scores: dict[str, Score]

    @field_validator("paper")
    @classmethod
    def _paper(cls, v: str) -> str:
        return normalize_paper(v)

    @model_validator(mode="after")
    def _check_commons(self) -> "RecordIn":
        make_group_key(self.common_scores)  # 校验题组完整性
        return self


class RefGroup(BaseModel):
    """参考人群中的一个公共题得分组。"""

    common_scores: dict[str, Score]
    reference_count: Annotated[int, Field(ge=0)]

    @model_validator(mode="after")
    def _check_commons(self) -> "RefGroup":
        make_group_key(self.common_scores)
        return self


class TrialIn(BaseModel):
    """换算试算请求。"""

    paper_a_cutoff: Score
    reference_groups: list[RefGroup]

    @model_validator(mode="after")
    def _non_empty(self) -> "TrialIn":
        if not self.reference_groups:
            raise ValueError("reference_groups 不能为空")
        keys = [make_group_key(g.common_scores) for g in self.reference_groups]
        if len(set(keys)) != len(keys):
            raise ValueError("reference_groups 中存在重复的公共题得分组")
        if not any(g.reference_count > 0 for g in self.reference_groups):
            raise ValueError("参考人群总人数必须大于 0")
        return self


class QuestionCheckIn(BaseModel):
    """题项核查查询请求（POST 别名；GET 用同名查询参数 min_samples）。

    每卷最低样本数为正整数；同时接受 min_samples 与 min_samples_per_paper
    两种字段名，二者若同时给出必须一致。
    """

    min_samples: Annotated[int | None, Field(ge=1)] = None
    min_samples_per_paper: Annotated[int | None, Field(ge=1)] = None

    @model_validator(mode="after")
    def _require_threshold(self) -> "QuestionCheckIn":
        if self.min_samples is None and self.min_samples_per_paper is None:
            raise ValueError("必须提供 min_samples（每卷最低样本数，正整数）")
        if (
            self.min_samples is not None
            and self.min_samples_per_paper is not None
            and self.min_samples != self.min_samples_per_paper
        ):
            raise ValueError("min_samples 与 min_samples_per_paper 必须一致")
        return self

    def threshold(self) -> int:
        return (
            self.min_samples
            if self.min_samples is not None
            else int(self.min_samples_per_paper)  # type: ignore[arg-type]
        )
