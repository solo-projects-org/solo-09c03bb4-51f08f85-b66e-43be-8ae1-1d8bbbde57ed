"""pytest 公共夹具：每个测试使用独立临时 SQLite 库。"""
from __future__ import annotations

import os
import tempfile

import pytest

_TMP = tempfile.mkdtemp(prefix="equate-test-")
_DB_PATH = os.path.join(_TMP, "test.db")
os.environ["DATABASE_URL"] = _DB_PATH
os.environ["COMMON_QUESTIONS"] = "q1"

from app import config  # noqa: E402

# 多题测试模块可能先被收集并改写环境变量，这里复位并清缓存
config.common_questions.cache_clear()
config.database_url.cache_clear()

from fastapi.testclient import TestClient  # noqa: E402

from app.config import database_url  # noqa: E402
from app.main import app  # noqa: E402


@pytest.fixture()
def client() -> TestClient:
    # 每个测试删除旧库；TestClient 启动事件会调用 init_db 重建表结构
    os.environ["COMMON_QUESTIONS"] = "q1"
    config.common_questions.cache_clear()
    for suffix in ("", "-wal", "-shm"):
        p = database_url() + suffix
        if os.path.exists(p):
            os.remove(p)
    with TestClient(app) as c:
        yield c


def record(client: TestClient, exam_id: str, paper: str, score: int, q1: int) -> object:
    return client.post(
        "/records",
        json={
            "exam_id": exam_id,
            "paper": paper,
            "total_score": score,
            "common_scores": {"q1": q1},
        },
    )


REF_BODY = {
    "paper_a_cutoff": 100,
    "reference_groups": [
        {"common_scores": {"q1": 60}, "reference_count": 1000},
        {"common_scores": {"q1": 90}, "reference_count": 2000},
    ],
}
