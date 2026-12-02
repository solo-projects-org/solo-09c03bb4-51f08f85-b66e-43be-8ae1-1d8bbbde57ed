"""FastAPI 入口：成绩录入/更正、换算试算、公共题核查回填与只读查询。"""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse

from . import question_check as qc
from .config import common_questions
from .db import get_read_conn, init_db, write_tx
from .models import QuestionCheckIn, RecordIn, TrialIn, group_key_to_scores
from .repository import upsert_record
from .scoring import MissingSampleError, equate


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="甲乙卷分数线换算 API",
    version="1.0.0",
    description="按公共题得分组占比加权的等百分位换算（FastAPI + SQLite）",
    lifespan=lifespan,
)


@app.get("/health")
def health() -> dict[str, object]:
    return {"status": "ok", "common_questions": list(common_questions())}


@app.post("/records")
def create_or_correct_record(record: RecordIn) -> dict[str, object]:
    """录入或更正一名考生的卷型、总分与公共题得分（按匿名考生号 upsert）。"""
    with write_tx() as conn:
        result = upsert_record(conn, record)
    return result


@app.get("/records/{exam_id}")
def get_record(exam_id: str) -> dict[str, object]:
    with get_read_conn() as conn:
        row = conn.execute(
            "SELECT exam_id, paper, total_score, common_json, group_key, updated_at "
            "FROM examinees WHERE exam_id = ?",
            (exam_id,),
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail=f"考生 {exam_id} 不存在")
    return {
        "exam_id": row["exam_id"],
        "paper": row["paper"],
        "total_score": int(row["total_score"]),
        "common_scores": group_key_to_scores(row["group_key"]),
        "updated_at": row["updated_at"],
    }


@app.post("/trials/equate")
def trial(payload: TrialIn) -> JSONResponse:
    """试算：甲卷分数线 -> 乙卷对应最低整数分。

    参考人数大于零的组若在甲卷或乙卷缺样，返回 409 并列出卷型与公共题得分，
    本次不出数。
    """
    with get_read_conn() as conn:
        try:
            result = equate(conn, payload.paper_a_cutoff, payload.reference_groups)
        except MissingSampleError as exc:
            return JSONResponse(
                status_code=409,
                content={
                    "error": "missing_samples",
                    "message": exc.args[0],
                    "missing": exc.missing,
                },
            )
    return JSONResponse(result)


@app.get("/summary")
def get_summary() -> dict[str, object]:
    """只读：当前已生效的汇总分布（卷型 × 公共题组 × 总分 -> 人数）。"""
    with get_read_conn() as conn:
        rows = conn.execute(
            "SELECT paper, group_key, total_score, headcount "
            "FROM score_summary ORDER BY paper, group_key, total_score"
        ).fetchall()
        examinee_count = conn.execute("SELECT COUNT(*) AS c FROM examinees").fetchone()[
            "c"
        ]
    return {
        "examinee_count": int(examinee_count),
        "items": [
            {
                "paper": r["paper"],
                "common_scores": group_key_to_scores(r["group_key"]),
                "total_score": int(r["total_score"]),
                "headcount": int(r["headcount"]),
            }
            for r in rows
        ],
    }


# ---------------------------------------------------------------------------
# 公共题核查：回填题项摘要 -> 按余分分层查询两卷人数与加权分差
# ---------------------------------------------------------------------------


def _unknown_question(question_id: str) -> HTTPException:
    return HTTPException(
        status_code=422,
        detail=(
            f"未配置的公共题编号 {question_id!r}；"
            f"当前 COMMON_QUESTIONS={list(common_questions())}"
        ),
    )


@app.get("/questions")
def list_questions() -> dict[str, object]:
    """列出已配置的公共题及其核查摘要回填状态。"""
    qids = list(common_questions())
    with get_read_conn() as conn:
        rows = conn.execute(
            "SELECT question_id, status, backfilled_at, strata_count, total_headcount "
            "FROM question_check_state"
        ).fetchall()
    states = {str(r["question_id"]): dict(r) for r in rows}
    return {
        "common_questions": qids,
        "questions": [
            states.get(qid)
            or {"question_id": qid, "status": "not_backfilled"}
            for qid in qids
        ],
    }


@app.post("/questions/{question_id}/backfill")
def backfill_question(question_id: str) -> JSONResponse:
    """从已有成绩汇总回填指定公共题的余分层摘要。

    重建在单个写事务内完成，失败回滚且可重试；回填期间录分/更正与换算
    照常可用（写事务经写锁串行化，并发写短暂排队而非报错），读请求走
    WAL 快照不被阻塞。
    """
    if question_id not in common_questions():
        raise _unknown_question(question_id)
    try:
        with write_tx() as conn:
            result = qc.backfill_question(conn, question_id)
    except Exception as exc:  # noqa: BLE001 - 结构化返回回填失败，供调用方重试
        return JSONResponse(
            status_code=500,
            content={
                "error": "backfill_failed",
                "question_id": question_id,
                "message": (
                    f"题 {question_id} 的核查摘要回填失败，事务已回滚，可重试；"
                    f"已提交的成绩保留。原因：{exc}"
                ),
            },
        )
    return JSONResponse(result)


def _question_check_response(question_id: str, min_samples: int) -> JSONResponse:
    if question_id not in common_questions():
        raise _unknown_question(question_id)
    with get_read_conn() as conn:
        try:
            result = qc.run_question_check(conn, question_id, min_samples)
        except qc.QuestionSummaryNotReadyError:
            return JSONResponse(
                status_code=409,
                content={
                    "error": "question_summary_not_ready",
                    "question_id": question_id,
                    "message": (
                        f"题 {question_id} 的核查摘要尚未回填，"
                        f"请先调用 POST /questions/{question_id}/backfill"
                    ),
                },
            )
    return JSONResponse(result)


@app.get("/questions/{question_id}/check")
def question_check_get(
    question_id: str,
    min_samples: int = Query(
        ...,
        ge=1,
        description="每卷最低样本数（正整数）；两卷人数均达到该值的层才计入分差",
    ),
) -> JSONResponse:
    """只读该题摘要：列出各余分层两卷人数，返回达标层均分差与加权总体分差。"""
    return _question_check_response(question_id, min_samples)


@app.post("/questions/{question_id}/check")
def question_check_post(
    question_id: str, payload: QuestionCheckIn
) -> JSONResponse:
    """核查查询的 JSON 别名：body 为 {"min_samples": 3}（或 min_samples_per_paper）。"""
    return _question_check_response(question_id, payload.threshold())
