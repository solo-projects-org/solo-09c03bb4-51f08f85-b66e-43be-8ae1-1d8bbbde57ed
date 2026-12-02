"""FastAPI 入口：成绩录入/更正、换算试算、只读查询。"""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse

from .config import common_questions
from .db import get_read_conn, init_db, write_tx
from .models import RecordIn, TrialIn, group_key_to_scores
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
