"""公共题核查：余分层回填、层内均分差与加权总体分差。

核查口径（教研员核对一道公共题在甲/乙卷上的得分差异）：

1. 指定公共题编号 q，从已有成绩汇总 ``score_summary`` 回填该题摘要
   ``question_check_summary``。回填时把每个汇总格的公共题组键展开，
   取出 q 的得分 s；该考生的余分为 ``r = total_score - s``，
   按 (q, 卷型, r) 累计人数 ``headcount`` 与该题得分合计 ``q_score_sum``。
2. 查询时给定每卷最低样本数 m（正整数），列出每个余分层在甲、乙两卷的人数。
   层内某卷该题均分 = q_score_sum / headcount；
   对两卷人数都 >= m 的达标层，层分差 d(r) = mean_A(r) - mean_B(r)。
3. 总体加权平均分差以该层两卷中较少的人数为权重：
   D = Σ_{达标层} min(n_A, n_B) * d(r) / Σ_{达标层} min(n_A, n_B)。

所有均分/分差/加权全程使用 ``Fraction`` 精确计算，仅输出时转浮点。

一致性：
- 回填在单个 ``BEGIN IMMEDIATE`` 写事务内完成「删旧摘要 -> 重建 -> 置 ready」，
  失败整体回滚，上一份已开放摘要与全部已提交成绩保留，可安全重试。
- 摘要 ready 之后，``repository.upsert_record`` 在同一事务内调用
  ``sync_question_summaries`` 增量移动受影响的余分桶，录分/更正与摘要一起生效。
- 查询只读 ``question_check_summary``（外加 ready 状态行），不碰原记录与旧汇总。
"""
from __future__ import annotations

from fractions import Fraction
from sqlite3 import Connection, Row

from .config import PAPERS, common_questions
from .models import RecordIn, group_key_to_scores


class QuestionSummaryNotReadyError(Exception):
    """该题摘要尚未成功回填（或回填事务从未提交）。"""

    def __init__(self, question_id: str):
        super().__init__(f"题 {question_id} 的核查摘要尚未回填")
        self.question_id = question_id


def aggregate_from_summary(
    conn: Connection, question_id: str
) -> dict[tuple[str, int], tuple[int, int]]:
    """从已有成绩汇总 score_summary 聚合题项余分桶。

    返回 ``{(paper, remainder): (headcount, q_score_sum)}``。
    只读取 score_summary（「从已有成绩汇总回填」），不读取 examinees 原记录。
    """
    rows = conn.execute(
        "SELECT paper, group_key, total_score, headcount FROM score_summary"
    ).fetchall()
    buckets: dict[tuple[str, int], list[int]] = {}
    for row in rows:
        scores = group_key_to_scores(row["group_key"])
        if question_id not in scores:
            # 历史组键可能来自不同的 COMMON_QUESTIONS 配置；与本题无关则跳过。
            continue
        q_score = int(scores[question_id])
        remainder = int(row["total_score"]) - q_score
        key = (str(row["paper"]), remainder)
        headcount = int(row["headcount"])
        bucket = buckets.get(key)
        if bucket is None:
            buckets[key] = [headcount, headcount * q_score]
        else:
            bucket[0] += headcount
            bucket[1] += headcount * q_score
    return {key: (value[0], value[1]) for key, value in buckets.items()}


def replace_question_summary(
    conn: Connection,
    question_id: str,
    buckets: dict[tuple[str, int], tuple[int, int]],
) -> int:
    """在调用方事务内重建某题摘要并置 ready；返回余分层总数。"""
    conn.execute(
        "DELETE FROM question_check_summary WHERE question_id = ?",
        (question_id,),
    )
    conn.executemany(
        """
        INSERT INTO question_check_summary
            (question_id, paper, remainder, headcount, q_score_sum)
        VALUES (?, ?, ?, ?, ?)
        """,
        [
            (question_id, paper, remainder, headcount, q_score_sum)
            for (paper, remainder), (headcount, q_score_sum) in sorted(
                buckets.items(), key=lambda item: (item[0][1], item[0][0])
            )
        ],
    )
    strata_count = len({remainder for (_, remainder) in buckets})
    bucket_count = len(buckets)
    total_headcount = sum(headcount for headcount, _ in buckets.values())
    conn.execute(
        """
        INSERT INTO question_check_state
            (question_id, status, backfilled_at, strata_count, total_headcount, updated_at)
        VALUES (?, 'ready', strftime('%Y-%m-%dT%H:%M:%fZ', 'now'), ?, ?,
                strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
        ON CONFLICT(question_id) DO UPDATE SET
            status = 'ready',
            backfilled_at = excluded.backfilled_at,
            strata_count = excluded.strata_count,
            total_headcount = excluded.total_headcount,
            updated_at = excluded.updated_at
        """,
        (question_id, strata_count, total_headcount),
    )
    return bucket_count


def backfill_question(conn: Connection, question_id: str) -> dict[str, object]:
    """回填入口（须在 write_tx 事务内调用）：聚合 -> 重建 -> 状态，同一事务提交。"""
    buckets = aggregate_from_summary(conn, question_id)
    bucket_count = replace_question_summary(conn, question_id, buckets)

    paper_stats: dict[str, dict[str, int]] = {}
    for paper in PAPERS:
        items = [
            (remainder, headcount)
            for (p, remainder), (headcount, _) in buckets.items()
            if p == paper
        ]
        paper_stats[paper] = {
            "strata": len(items),
            "headcount": sum(headcount for _, headcount in items),
        }

    state = conn.execute(
        "SELECT backfilled_at, strata_count, total_headcount FROM question_check_state "
        "WHERE question_id = ?",
        (question_id,),
    ).fetchone()
    return {
        "question_id": question_id,
        "status": "ready",
        "backfilled_at": state["backfilled_at"],
        "source": "score_summary",
        "layers": int(state["strata_count"]),
        "summary_buckets": bucket_count,
        "total_headcount": int(state["total_headcount"]),
        "papers": paper_stats,
    }


def _shift_bucket(
    conn: Connection,
    question_id: str,
    paper: str,
    remainder: int,
    q_score: int,
    direction: int,
) -> None:
    """移动一个题项余分桶：direction=+1 增加 1 人（其该题得分为 q_score），-1 移除。"""
    row = conn.execute(
        """
        SELECT headcount, q_score_sum FROM question_check_summary
        WHERE question_id = ? AND paper = ? AND remainder = ?
        """,
        (question_id, paper, remainder),
    ).fetchone()

    if direction > 0:
        conn.execute(
            """
            INSERT INTO question_check_summary
                (question_id, paper, remainder, headcount, q_score_sum)
            VALUES (?, ?, ?, 1, ?)
            ON CONFLICT(question_id, paper, remainder) DO UPDATE SET
                headcount = headcount + 1,
                q_score_sum = q_score_sum + excluded.q_score_sum
            """,
            (question_id, paper, remainder, q_score),
        )
        return

    if row is None or int(row["headcount"]) <= 0:
        raise RuntimeError("题项摘要数据不一致，事务回滚以保留原数据")
    if int(row["headcount"]) == 1:
        conn.execute(
            """
            DELETE FROM question_check_summary
            WHERE question_id = ? AND paper = ? AND remainder = ?
            """,
            (question_id, paper, remainder),
        )
    else:
        conn.execute(
            """
            UPDATE question_check_summary
            SET headcount = headcount - 1,
                q_score_sum = q_score_sum - ?
            WHERE question_id = ? AND paper = ? AND remainder = ?
            """,
            (q_score, question_id, paper, remainder),
        )


def sync_question_summaries(
    conn: Connection, record: RecordIn, old: Row | None
) -> None:
    """录分/更正同事务维护已开放（ready）题目的核查摘要。

    未回填的题目没有可维护的摘要，跳过；其数据由之后的回填从 score_summary
    一次性重建（本次 upsert 已在同一事务更新 score_summary）。
    """
    ready = {
        str(row["question_id"])
        for row in conn.execute(
            "SELECT question_id FROM question_check_state WHERE status = 'ready'"
        ).fetchall()
    }
    for question_id in common_questions():
        if question_id not in ready:
            continue
        new_q = int(record.common_scores[question_id])
        _shift_bucket(
            conn,
            question_id,
            record.paper,
            int(record.total_score) - new_q,
            new_q,
            +1,
        )
        if old is not None:
            # examinees.common_json 与 group_key 均存组键 JSON 元组，用统一解码器
            old_common = group_key_to_scores(str(old["group_key"]))
            old_q = int(old_common[question_id])
            _shift_bucket(
                conn,
                question_id,
                str(old["paper"]),
                int(old["total_score"]) - old_q,
                old_q,
                -1,
            )


def _paper_brief(headcount: int, q_score_sum: int) -> dict[str, object]:
    return {
        "headcount": headcount,
        "question_score_sum": q_score_sum,
        "question_score_mean": float(Fraction(q_score_sum, headcount))
        if headcount > 0
        else None,
    }


def run_question_check(
    conn: Connection, question_id: str, min_samples: int
) -> dict[str, object]:
    """只读题项摘要，计算各层两卷人数、达标层分差与加权总体分差。"""
    state = conn.execute(
        "SELECT backfilled_at FROM question_check_state "
        "WHERE question_id = ? AND status = 'ready'",
        (question_id,),
    ).fetchone()
    if state is None:
        raise QuestionSummaryNotReadyError(question_id)

    rows = conn.execute(
        """
        SELECT paper, remainder, headcount, q_score_sum
        FROM question_check_summary
        WHERE question_id = ?
        ORDER BY remainder, paper
        """,
        (question_id,),
    ).fetchall()

    strata: dict[int, dict[str, tuple[int, int]]] = {}
    for row in rows:
        remainder = int(row["remainder"])
        strata.setdefault(remainder, {})[str(row["paper"])] = (
            int(row["headcount"]),
            int(row["q_score_sum"]),
        )

    layers: list[dict[str, object]] = []
    eligible_layers: list[dict[str, object]] = []
    weighted_diff = Fraction(0, 1)
    weight_total = 0

    for remainder in sorted(strata):
        a = strata[remainder].get("A", (0, 0))
        b = strata[remainder].get("B", (0, 0))
        count_a, sum_a = a
        count_b, sum_b = b
        mean_a = Fraction(sum_a, count_a) if count_a else None
        mean_b = Fraction(sum_b, count_b) if count_b else None
        is_eligible = count_a >= min_samples and count_b >= min_samples

        layer: dict[str, object] = {
            "remainder": remainder,
            "paper_a": _paper_brief(count_a, sum_a),
            "paper_b": _paper_brief(count_b, sum_b),
            "min_headcount": min(count_a, count_b),
            "eligible": is_eligible,
            "mean_diff_a_minus_b": None,
            "weight": None,
        }

        if is_eligible and mean_a is not None and mean_b is not None:
            diff = mean_a - mean_b
            weight = min(count_a, count_b)
            weighted_diff += weight * diff
            weight_total += weight
            layer["mean_diff_a_minus_b"] = float(diff)
            layer["weight"] = weight
            eligible_layers.append(
                {
                    "remainder": remainder,
                    "count_a": count_a,
                    "count_b": count_b,
                    "mean_a": float(mean_a),
                    "mean_b": float(mean_b),
                    "mean_diff_a_minus_b": float(diff),
                    "weight": weight,
                }
            )
        layers.append(layer)

    insufficient = not eligible_layers
    return {
        "question_id": question_id,
        "min_samples_per_paper": min_samples,
        "backfilled_at": str(state["backfilled_at"]),
        "weight_basis": "min(headcount_A, headcount_B)",
        "layers": layers,
        "layer_count": len(layers),
        "eligible_layer_count": len(eligible_layers),
        "eligible_layers": eligible_layers,
        "weight_total": weight_total,
        "weighted_mean_diff_a_minus_b": (
            float(weighted_diff / weight_total) if weight_total else None
        ),
        "insufficient_samples": insufficient,
        "message": (
            None
            if not insufficient
            else f"没有任何余分层在甲、乙两卷的人数都达到每卷最低样本数 "
            f"{min_samples}，样本不足，本次不给出加权平均分差；各层两卷人数见 layers。"
        ),
    }
