"""多公共题场景：组键为多题得分组合，隔离于默认 q1 单题库。"""
from __future__ import annotations

import os
import tempfile

import pytest

_TMP = tempfile.mkdtemp(prefix="equate-multi-")
os.environ["DATABASE_URL"] = os.path.join(_TMP, "multi.db")
os.environ["COMMON_QUESTIONS"] = "q1,q2"

from app import config  # noqa: E402

config.common_questions.cache_clear()
config.database_url.cache_clear()

from fastapi.testclient import TestClient  # noqa: E402

from app.config import common_questions  # noqa: E402
from app.main import app  # noqa: E402


@pytest.fixture()
def multi_client() -> TestClient:
    # 复位环境与配置缓存，确保不被单题测试模块的导入顺序影响
    os.environ["COMMON_QUESTIONS"] = "q1,q2"
    config.common_questions.cache_clear()
    assert common_questions() == ("q1", "q2")
    for suffix in ("", "-wal", "-shm"):
        p = os.environ["DATABASE_URL"] + suffix
        if os.path.exists(p):
            os.remove(p)
    with TestClient(app) as c:
        yield c
    # 还原默认配置，避免污染后续测试
    os.environ["COMMON_QUESTIONS"] = "q1"
    config.common_questions.cache_clear()


def _rec(client, exam_id, paper, score, q1, q2):
    return client.post(
        "/records",
        json={
            "exam_id": exam_id,
            "paper": paper,
            "total_score": score,
            "common_scores": {"q1": q1, "q2": q2},
        },
    )


def test_multi_question_groups(multi_client):
    # 两个组：(60,70) 与 (80,90)，甲乙两卷各放样本
    for eid in ("A1", "A2"):
        assert _rec(multi_client, eid, "A", 90, 60, 70).status_code == 200
    for eid in ("A3", "A4"):
        assert _rec(multi_client, eid, "A", 120, 80, 90).status_code == 200
    for eid in ("B1", "B2"):
        assert _rec(multi_client, eid, "B", 95, 60, 70).status_code == 200
    for eid in ("B3", "B4"):
        assert _rec(multi_client, eid, "B", 125, 80, 90).status_code == 200

    # 缺一道公共题 -> 422
    bad = multi_client.post(
        "/records",
        json={
            "exam_id": "A9",
            "paper": "A",
            "total_score": 100,
            "common_scores": {"q1": 60},
        },
    )
    assert bad.status_code == 422

    # 多一道未配置的题 -> 422
    bad = multi_client.post(
        "/records",
        json={
            "exam_id": "A9",
            "paper": "A",
            "total_score": 100,
            "common_scores": {"q1": 60, "q2": 70, "q3": 1},
        },
    )
    assert bad.status_code == 422

    body = {
        "paper_a_cutoff": 100,
        "reference_groups": [
            {"common_scores": {"q1": 60, "q2": 70}, "reference_count": 300},
            {"common_scores": {"q1": 80, "q2": 90}, "reference_count": 700},
        ],
    }
    resp = multi_client.post("/trials/equate", json=body)
    assert resp.status_code == 200
    result = resp.json()
    # F_A(100) = 0.3 * 1 + 0.7 * 0 = 0.3；F_B(95) = 0.3*1 + 0.7*0 = 0.3
    assert result["paper_a_cumulative_ratio"] == pytest.approx(0.3)
    assert result["paper_b_equivalent_score"] == 95

    # 某参考组在乙卷缺样 -> 409，明确列出卷型与两题得分
    missing_body = {
        "paper_a_cutoff": 100,
        "reference_groups": [
            {"common_scores": {"q1": 60, "q2": 70}, "reference_count": 300},
            {"common_scores": {"q1": 50, "q2": 50}, "reference_count": 100},
        ],
    }
    resp = multi_client.post("/trials/equate", json=missing_body)
    assert resp.status_code == 409
    missing = resp.json()["missing"]
    assert {"paper": "A", "common_scores": {"q1": 50, "q2": 50}} in missing
    assert {"paper": "B", "common_scores": {"q1": 50, "q2": 50}} in missing
