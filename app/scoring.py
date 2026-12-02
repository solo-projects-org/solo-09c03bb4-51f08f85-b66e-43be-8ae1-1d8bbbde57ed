"""换算核心：组占比加权的等百分位（累计占比）换算。

组 = 公共题得分组合。参考人群给出每个组的人数 w_g，组占比 = w_g / Σw。
每卷的总分分布按组分别统计，再以组占比加权得到整卷累计分布：

    F_paper(x) = Σ_g (w_g / W) * (组 g 中总分 ≤ x 的人数 / 组 g 样本人数)

先算甲卷 F_A(cutoff)，再在乙卷整数分 0..150 上找满足
F_B(x) ≥ F_A(cutoff) 的最低 x。全程使用 Fraction 精确分数比较，
仅在输出时转浮点，避免浮点误差导致边界取分错误。
"""
from __future__ import annotations

from fractions import Fraction
from sqlite3 import Connection

from .config import SCORE_MAX, SCORE_MIN
from .models import RefGroup, group_key_to_scores, make_group_key


class MissingSampleError(Exception):
    """参考人数大于 0 的组在某一卷缺样。"""

    def __init__(self, missing: list[dict[str, object]]):
        super().__init__("参考组在部分卷别缺样，本次不出数")
        self.missing = missing


def _group_distribution(conn: Connection, paper: str, group_key: str) -> dict[int, int]:
    rows = conn.execute(
        "SELECT total_score, headcount FROM score_summary "
        "WHERE paper = ? AND group_key = ?",
        (paper, group_key),
    ).fetchall()
    return {int(r["total_score"]): int(r["headcount"]) for r in rows}


def _weighted_cdf(
    dist_by_group: dict[str, dict[int, int]],
    weights: dict[str, Fraction],
    score: int,
) -> Fraction:
    total = Fraction(0, 1)
    for group_key, weight in weights.items():
        dist = dist_by_group[group_key]
        group_total = sum(dist.values())
        below = sum(n for s, n in dist.items() if s <= score)
        total += weight * Fraction(below, group_total)
    return total


def equate(
    conn: Connection,
    cutoff_a: int,
    reference_groups: list[RefGroup],
) -> dict[str, object]:
    # 仅保留参考人数 > 0 的组
    active = [g for g in reference_groups if g.reference_count > 0]
    active_by_key = {make_group_key(g.common_scores): g for g in active}
    total_ref = sum(g.reference_count for g in active)
    weights: dict[str, Fraction] = {
        gk: Fraction(g.reference_count, total_ref) for gk, g in active_by_key.items()
    }

    # 缺样核对：每个有效组在甲、乙两卷都必须有样本
    missing: list[dict[str, object]] = []
    dist: dict[str, dict[str, dict[int, int]]] = {"A": {}, "B": {}}
    for group_key in weights:
        for paper in ("A", "B"):
            group_dist = _group_distribution(conn, paper, group_key)
            if sum(group_dist.values()) == 0:
                missing.append(
                    {
                        "paper": paper,
                        "common_scores": group_key_to_scores(group_key),
                    }
                )
            else:
                dist[paper][group_key] = group_dist
    if missing:
        raise MissingSampleError(missing)

    target = _weighted_cdf(dist["A"], weights, cutoff_a)

    # 乙卷：找 F_B(x) >= target 的最低整数分
    equivalent_score = SCORE_MAX
    for score in range(SCORE_MIN, SCORE_MAX + 1):
        if _weighted_cdf(dist["B"], weights, score) >= target:
            equivalent_score = score
            break

    def cdf_curve(paper: str) -> list[dict[str, object]]:
        return [
            {
                "score": score,
                "cumulative_ratio": float(_weighted_cdf(dist[paper], weights, score)),
            }
            for score in range(SCORE_MIN, SCORE_MAX + 1)
        ]

    return {
        "paper_a_cutoff": cutoff_a,
        "paper_b_equivalent_score": equivalent_score,
        "paper_a_cumulative_ratio": float(target),
        "paper_b_cumulative_ratio_at_equivalent": float(
            _weighted_cdf(dist["B"], weights, equivalent_score)
        ),
        "total_reference_count": total_ref,
        "group_weights": [
            {
                "common_scores": group_key_to_scores(gk),
                "reference_count": active_by_key[gk].reference_count,
                "weight": float(weights[gk]),
            }
            for gk in weights
        ],
        "paper_a_cdf": cdf_curve("A"),
        "paper_b_cdf": cdf_curve("B"),
    }
