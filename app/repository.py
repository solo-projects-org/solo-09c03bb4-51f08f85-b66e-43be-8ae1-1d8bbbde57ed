"""成绩写入：考生记录与汇总在同一事务内维护。

upsert 规则（更正只改该考生自己的原记录，以及受其影响的汇总格子）：
1. 读出该 exam_id 的旧记录（若有）；
2. 旧 (paper, group, score) 汇总格子 -1，归零即删除；
3. 写入新记录，新 (paper, group, score) 汇总格子 +1；
4. 同一事务提交；任何一步失败整体回滚，保留原数据。
"""
from __future__ import annotations

import sqlite3

from .models import RecordIn, make_group_key
from .question_check import sync_question_summaries


def _decrement_bucket(
    conn: sqlite3.Connection, paper: str, group_key: str, score: int
) -> None:
    row = conn.execute(
        "SELECT headcount FROM score_summary "
        "WHERE paper = ? AND group_key = ? AND total_score = ?",
        (paper, group_key, score),
    ).fetchone()
    if row is None or row["headcount"] <= 0:
        raise RuntimeError("汇总数据不一致，事务回滚以保留原数据")
    if row["headcount"] == 1:
        conn.execute(
            "DELETE FROM score_summary "
            "WHERE paper = ? AND group_key = ? AND total_score = ?",
            (paper, group_key, score),
        )
    else:
        conn.execute(
            "UPDATE score_summary SET headcount = headcount - 1 "
            "WHERE paper = ? AND group_key = ? AND total_score = ?",
            (paper, group_key, score),
        )


def _increment_bucket(
    conn: sqlite3.Connection, paper: str, group_key: str, score: int
) -> None:
    conn.execute(
        """
        INSERT INTO score_summary (paper, group_key, total_score, headcount)
        VALUES (?, ?, ?, 1)
        ON CONFLICT(paper, group_key, total_score)
        DO UPDATE SET headcount = headcount + 1
        """,
        (paper, group_key, score),
    )


def upsert_record(conn: sqlite3.Connection, record: RecordIn) -> dict[str, object]:
    group_key = make_group_key(record.common_scores)
    old = conn.execute(
        "SELECT paper, total_score, common_json, group_key "
        "FROM examinees WHERE exam_id = ?",
        (record.exam_id,),
    ).fetchone()
    corrected = old is not None

    if corrected:
        _decrement_bucket(
            conn, old["paper"], old["group_key"], int(old["total_score"])
        )

    conn.execute(
        """
        INSERT INTO examinees (exam_id, paper, total_score, common_json, group_key, updated_at)
        VALUES (?, ?, ?, ?, ?, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
        ON CONFLICT(exam_id) DO UPDATE SET
            paper = excluded.paper,
            total_score = excluded.total_score,
            common_json = excluded.common_json,
            group_key = excluded.group_key,
            updated_at = excluded.updated_at
        """,
        (
            record.exam_id,
            record.paper,
            record.total_score,
            group_key,
            group_key,
        ),
    )
    _increment_bucket(conn, record.paper, group_key, record.total_score)

    # 已开放（ready）的题项核查摘要与本次录分/更正同事务增量生效；
    # 未回填的题目跳过，留待回填时从 score_summary 重建。
    sync_question_summaries(conn, record, old)

    return {
        "exam_id": record.exam_id,
        "paper": record.paper,
        "total_score": record.total_score,
        "common_scores": record.common_scores,
        "group_key": group_key,
        "corrected": corrected,
        "previous": None
        if not corrected
        else {
            "paper": old["paper"],
            "total_score": int(old["total_score"]),
            "group_key": old["group_key"],
        },
    }
