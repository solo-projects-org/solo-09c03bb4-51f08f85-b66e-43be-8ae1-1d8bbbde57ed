"""公共题核查 API 端到端测试。

覆盖：
- 回填从 score_summary 聚合余分层，手算层内均分差与 min(nA,nB) 加权总差；
- 回填前查询 409、未知题号/非法 min_samples 422、无达标层提示样本不足；
- 回填后更正跨余分层，摘要在同一事务内移动，查询结果随之变化；
- 回填前的更正已被重建包含；
- 回填失败回滚、可重试；对已 ready 的题再次回填失败保留上一份摘要；
- 回填慢期间并发改分：回填成功、更正成功，最终摘要反映改分结果；
- 多公共题配置下按指定题号独立回填。
"""
from __future__ import annotations

import os
import tempfile
import threading
import time

import pytest

_TMP = tempfile.mkdtemp(prefix="question-check-test-")
_DB = os.path.join(_TMP, "qc.db")
_MULTI_DB = os.path.join(_TMP, "qc-multi.db")

from app import config  # noqa: E402
from app import question_check as qc  # noqa: E402

config.common_questions.cache_clear()
config.database_url.cache_clear()

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402


def _wipe(db_path: str) -> None:
    for suffix in ("", "-wal", "-shm"):
        path = db_path + suffix
        if os.path.exists(path):
            os.remove(path)


@pytest.fixture()
def qc_client() -> TestClient:
    os.environ["COMMON_QUESTIONS"] = "q1"
    os.environ["DATABASE_URL"] = _DB
    config.common_questions.cache_clear()
    config.database_url.cache_clear()
    _wipe(_DB)
    with TestClient(app) as client:
        yield client


@pytest.fixture()
def qc_multi_client() -> TestClient:
    os.environ["COMMON_QUESTIONS"] = "q1,q2"
    os.environ["DATABASE_URL"] = _MULTI_DB
    config.common_questions.cache_clear()
    config.database_url.cache_clear()
    _wipe(_MULTI_DB)
    with TestClient(app) as client:
        yield client
    os.environ["COMMON_QUESTIONS"] = "q1"
    config.common_questions.cache_clear()


def rec_q1(client: TestClient, exam_id: str, paper: str, total: int, q1: int):
    return client.post(
        "/records",
        json={
            "exam_id": exam_id,
            "paper": paper,
            "total_score": total,
            "common_scores": {"q1": q1},
        },
    )


def seed_cohort(client: TestClient) -> None:
    """38 人专用核查数据集，手算口径见模块内断言。

    余分 r = total - q1：
      r=10  A: (q70,T80)x2 (q80,T90)x2        n=4 sum=300 mean=75
            B: (q60,T70)x1 (q70,T80)x2        n=3 sum=200 mean=200/3
      r=20  A: (q60,T80)x3 (q70,T90)x3        n=6 sum=390 mean=65
            B: (q60,T80)x5                    n=5 sum=300 mean=60
      r=30  A: (q80,T110)x5                  n=5 sum=400 mean=80
            B: (q70,T100)x4                    n=4 sum=280 mean=70
      r=40  A: (q90,T130)x2                  n=2 sum=180 mean=90（低于 m=3）
            B: (q80,T120)x6                    n=6 sum=480 mean=80
      r=50  A: (q100,T150)x3                 n=3 sum=300 mean=100（B 缺层）
    """
    # 甲卷 20 人
    for eid, total, q in [
        ("QCA01", 80, 70), ("QCA02", 80, 70),
        ("QCA03", 90, 80), ("QCA04", 90, 80),
        ("QCA05", 80, 60), ("QCA06", 80, 60), ("QCA07", 80, 60),
        ("QCA08", 90, 70), ("QCA09", 90, 70), ("QCA10", 90, 70),
    ]:
        assert rec_q1(client, eid, "A", total, q).status_code == 200
    for i in range(11, 16):
        assert rec_q1(client, f"QCA{i}", "A", 110, 80).status_code == 200
    for i in (16, 17):
        assert rec_q1(client, f"QCA{i}", "A", 130, 90).status_code == 200
    for i in (18, 19, 20):
        assert rec_q1(client, f"QCA{i}", "A", 150, 100).status_code == 200
    # 乙卷 18 人
    assert rec_q1(client, "QCB01", "B", 70, 60).status_code == 200
    for eid in ("QCB02", "QCB03"):
        assert rec_q1(client, eid, "B", 80, 70).status_code == 200
    for i in range(4, 9):
        assert rec_q1(client, f"QCB{i}", "B", 80, 60).status_code == 200
    for i in range(9, 13):
        assert rec_q1(client, f"QCB{i}", "B", 100, 70).status_code == 200
    for i in range(13, 19):
        assert rec_q1(client, f"QCB{i}", "B", 120, 80).status_code == 200


def layers_by_remainder(body: dict) -> dict[int, dict]:
    return {layer["remainder"]: layer for layer in body["layers"]}


def test_backfill_and_hand_calculated_weighted_diff(qc_client):
    seed_cohort(qc_client)

    bf = qc_client.post("/questions/q1/backfill")
    assert bf.status_code == 200, bf.text
    bf_body = bf.json()
    assert bf_body == {
        "question_id": "q1",
        "status": "ready",
        "backfilled_at": bf_body["backfilled_at"],
        "source": "score_summary",
        "layers": 5,
        "summary_buckets": 9,
        "total_headcount": 38,
        "papers": {
            "A": {"strata": 5, "headcount": 20},
            "B": {"strata": 4, "headcount": 18},
        },
    }
    assert bf_body["backfilled_at"]

    listed = qc_client.get("/questions")
    assert listed.status_code == 200
    qinfo = listed.json()["questions"]
    assert qinfo[0]["question_id"] == "q1"
    assert qinfo[0]["status"] == "ready"

    resp = qc_client.get("/questions/q1/check", params={"min_samples": 3})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["question_id"] == "q1"
    assert body["min_samples_per_paper"] == 3
    assert body["insufficient_samples"] is False
    assert body["eligible_layer_count"] == 3
    assert body["weight_total"] == 12
    # 7.5 = (3 * 25/3 + 5 * 5 + 4 * 10) / 12 = 90/12
    assert body["weighted_mean_diff_a_minus_b"] == pytest.approx(7.5)

    layers = layers_by_remainder(body)
    assert set(layers) == {10, 20, 30, 40, 50}

    l10 = layers[10]
    assert l10["paper_a"] == {
        "headcount": 4,
        "question_score_sum": 300,
        "question_score_mean": pytest.approx(75.0),
    }
    assert l10["paper_b"]["headcount"] == 3
    assert l10["paper_b"]["question_score_sum"] == 200
    assert l10["paper_b"]["question_score_mean"] == pytest.approx(200 / 3)
    assert l10["eligible"] is True
    assert l10["weight"] == 3
    assert l10["mean_diff_a_minus_b"] == pytest.approx(25 / 3)

    l20 = layers[20]
    assert l20["paper_a"]["headcount"] == 6
    assert l20["paper_a"]["question_score_mean"] == pytest.approx(65.0)
    assert l20["paper_b"]["headcount"] == 5
    assert l20["paper_b"]["question_score_mean"] == pytest.approx(60.0)
    assert l20["mean_diff_a_minus_b"] == pytest.approx(5.0)
    assert l20["weight"] == 5

    l30 = layers[30]
    assert l30["paper_a"]["question_score_mean"] == pytest.approx(80.0)
    assert l30["paper_b"]["question_score_mean"] == pytest.approx(70.0)
    assert l30["mean_diff_a_minus_b"] == pytest.approx(10.0)
    assert l30["weight"] == 4

    # 两卷未同时达标：仍列出人数，但不出层分差/权重
    l40 = layers[40]
    assert l40["paper_a"]["headcount"] == 2
    assert l40["paper_b"]["headcount"] == 6
    assert l40["eligible"] is False
    assert l40["mean_diff_a_minus_b"] is None
    assert l40["weight"] is None

    l50 = layers[50]
    assert l50["paper_a"]["headcount"] == 3
    assert l50["paper_b"] == {
        "headcount": 0,
        "question_score_sum": 0,
        "question_score_mean": None,
    }
    assert l50["eligible"] is False

    # 达标层明细按余分升序
    assert [item["remainder"] for item in body["eligible_layers"]] == [10, 20, 30]

    # POST JSON 别名与 GET 同口径
    post_resp = qc_client.post(
        "/questions/q1/check", json={"min_samples": 3}
    )
    assert post_resp.status_code == 200
    assert post_resp.json()["weighted_mean_diff_a_minus_b"] == pytest.approx(7.5)
    post_alias = qc_client.post(
        "/questions/q1/check", json={"min_samples_per_paper": 3}
    )
    assert post_alias.json()["weighted_mean_diff_a_minus_b"] == pytest.approx(7.5)


def test_min_samples_boundary_uses_greater_equal(qc_client):
    seed_cohort(qc_client)
    qc_client.post("/questions/q1/backfill")

    # m=4：r10 乙卷仅 3 人被排除；r20(6,5)、r30(5,4 恰好达标) 入选
    resp = qc_client.get("/questions/q1/check", params={"min_samples": 4})
    body = resp.json()
    assert body["eligible_layer_count"] == 2
    assert [item["remainder"] for item in body["eligible_layers"]] == [20, 30]
    # (5*5 + 4*10) / (5+4) = 65/9
    assert body["weighted_mean_diff_a_minus_b"] == pytest.approx(65 / 9)


def test_check_requires_backfill_and_validates_input(qc_client):
    # 未回填 -> 409 明确提示先回填
    resp = qc_client.get("/questions/q1/check", params={"min_samples": 1})
    assert resp.status_code == 409
    assert resp.json()["error"] == "question_summary_not_ready"

    # 未知题号 -> 422（与公共题校验口径一致）
    assert qc_client.post("/questions/q9/backfill").status_code == 422
    assert (
        qc_client.get("/questions/q9/check", params={"min_samples": 1}).status_code
        == 422
    )

    # min_samples 必须是正整数
    assert qc_client.get("/questions/q1/check").status_code == 422
    assert (
        qc_client.get("/questions/q1/check", params={"min_samples": 0}).status_code
        == 422
    )
    assert (
        qc_client.get("/questions/q1/check", params={"min_samples": -3}).status_code
        == 422
    )
    assert (
        qc_client.get("/questions/q1/check", params={"min_samples": "abc"}).status_code
        == 422
    )
    assert qc_client.post("/questions/q1/check", json={}).status_code == 422
    assert (
        qc_client.post("/questions/q1/check", json={"min_samples": 0}).status_code
        == 422
    )
    conflict = qc_client.post(
        "/questions/q1/check",
        json={"min_samples": 2, "min_samples_per_paper": 3},
    )
    assert conflict.status_code == 422


def test_insufficient_samples_lists_layers_with_message(qc_client):
    rec_q1(qc_client, "X1", "A", 80, 70)  # r=10
    rec_q1(qc_client, "Y1", "B", 70, 60)  # r=10
    assert qc_client.post("/questions/q1/backfill").status_code == 200

    resp = qc_client.get("/questions/q1/check", params={"min_samples": 5})
    assert resp.status_code == 200
    body = resp.json()
    assert body["insufficient_samples"] is True
    assert body["eligible_layers"] == []
    assert body["eligible_layer_count"] == 0
    assert body["weighted_mean_diff_a_minus_b"] is None
    assert "样本不足" in body["message"]
    # 各层两卷人数仍然列出
    layers = layers_by_remainder(body)
    assert layers[10]["paper_a"]["headcount"] == 1
    assert layers[10]["paper_b"]["headcount"] == 1


def test_correction_crosses_layer_updates_summary_atomically(qc_client):
    seed_cohort(qc_client)
    qc_client.post("/questions/q1/backfill")
    before = qc_client.get("/questions/q1/check", params={"min_samples": 3}).json()
    assert before["weighted_mean_diff_a_minus_b"] == pytest.approx(7.5)

    # 更正 QCA05：总分 80 -> 90，本题 q1 仍 60；余分 20 -> 30，跨层移动
    resp = rec_q1(qc_client, "QCA05", "A", 90, 60)
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["corrected"] is True
    assert payload["previous"] == {
        "paper": "A",
        "total_score": 80,
        "group_key": payload["previous"]["group_key"],
    }

    got = qc_client.get("/records/QCA05").json()
    assert got["total_score"] == 90

    after = qc_client.get("/questions/q1/check", params={"min_samples": 3}).json()
    layers = layers_by_remainder(after)
    # r20 甲：6 人/390 分 -> 5 人/330 分，均分 66，层差 6，权重 5
    assert layers[20]["paper_a"]["headcount"] == 5
    assert layers[20]["paper_a"]["question_score_sum"] == 330
    assert layers[20]["paper_a"]["question_score_mean"] == pytest.approx(66.0)
    assert layers[20]["mean_diff_a_minus_b"] == pytest.approx(6.0)
    assert layers[20]["weight"] == 5
    # r30 甲：5 人/400 分 -> 6 人/460 分，均分 230/3，层差 20/3，权重 4
    assert layers[30]["paper_a"]["headcount"] == 6
    assert layers[30]["paper_a"]["question_score_sum"] == 460
    assert layers[30]["paper_a"]["question_score_mean"] == pytest.approx(230 / 3)
    assert layers[30]["mean_diff_a_minus_b"] == pytest.approx(20 / 3)
    assert layers[30]["weight"] == 4
    # r10 不变
    assert layers[10]["mean_diff_a_minus_b"] == pytest.approx(25 / 3)
    # D' = (3*25/3 + 5*6 + 4*20/3) / 12 = 245/36
    assert after["weighted_mean_diff_a_minus_b"] == pytest.approx(245 / 36)

    # 人数守恒：原记录与 score_summary 同步
    summary = qc_client.get("/summary").json()
    assert summary["examinee_count"] == 38
    assert sum(item["headcount"] for item in summary["items"]) == 38

    # 原换算试算在核查功能上线后仍可正常使用（q1=70/80 组两卷均有样本）
    equate = qc_client.post(
        "/trials/equate",
        json={
            "paper_a_cutoff": 100,
            "reference_groups": [
                {"common_scores": {"q1": 70}, "reference_count": 1000},
                {"common_scores": {"q1": 80}, "reference_count": 2000},
            ],
        },
    )
    assert equate.status_code == 200, equate.text


def test_correction_before_backfill_is_included_by_rebuild(qc_client):
    # 先录入并更正（此时从未回填，增量钩子跳过），再回填
    assert rec_q1(qc_client, "QCA01", "A", 80, 60).status_code == 200
    assert rec_q1(qc_client, "QCA01", "A", 90, 70).status_code == 200  # 更正
    assert rec_q1(qc_client, "QCA02", "A", 90, 70).status_code == 200
    assert rec_q1(qc_client, "QCB01", "B", 90, 70).status_code == 200

    assert qc_client.post("/questions/q1/backfill").status_code == 200
    body = qc_client.get("/questions/q1/check", params={"min_samples": 1}).json()
    layers = layers_by_remainder(body)
    # 最终状态：r=20 甲 2 人（q=70）合计 140；乙 1 人（q=70）合计 70
    assert set(layers) == {20}
    assert layers[20]["paper_a"]["headcount"] == 2
    assert layers[20]["paper_a"]["question_score_sum"] == 140
    assert layers[20]["paper_b"]["headcount"] == 1
    assert layers[20]["paper_b"]["question_score_sum"] == 70
    assert body["weighted_mean_diff_a_minus_b"] == pytest.approx(0.0)


def test_backfill_failure_rolls_back_and_retry_succeeds(qc_client, monkeypatch):
    rec_q1(qc_client, "A1", "A", 90, 60)
    rec_q1(qc_client, "B1", "B", 80, 60)

    def boom(conn, question_id):
        raise RuntimeError("simulated backfill failure")

    monkeypatch.setattr(qc, "aggregate_from_summary", boom)
    resp = qc_client.post("/questions/q1/backfill")
    assert resp.status_code == 500
    assert resp.json()["error"] == "backfill_failed"

    # 回填未提交：摘要仍不可查；已提交成绩原样保留
    assert (
        qc_client.get("/questions/q1/check", params={"min_samples": 1}).status_code
        == 409
    )
    summary = qc_client.get("/summary").json()
    assert summary["examinee_count"] == 2
    assert qc_client.get("/records/A1").json()["total_score"] == 90

    monkeypatch.undo()
    retry = qc_client.post("/questions/q1/backfill")
    assert retry.status_code == 200, retry.text
    body = qc_client.get("/questions/q1/check", params={"min_samples": 1}).json()
    # r=30（A:90-60）与 r=20（B:80-60）各自只有一卷，m=1 仍无两卷达标层
    assert body["insufficient_samples"] is True
    assert {layer["remainder"] for layer in body["layers"]} == {30, 20}


def test_failed_rebackfill_keeps_last_ready_summary(qc_client, monkeypatch):
    seed_cohort(qc_client)
    assert qc_client.post("/questions/q1/backfill").status_code == 200
    good = qc_client.get("/questions/q1/check", params={"min_samples": 3}).json()
    assert good["weighted_mean_diff_a_minus_b"] == pytest.approx(7.5)
    original_at = good["backfilled_at"]

    real_replace = qc.replace_question_summary

    def fail_after_write(conn, question_id, buckets):
        # 写操作已在事务内执行，但提交前模拟失败 -> write_tx 整体回滚
        real_replace(conn, question_id, buckets)
        raise RuntimeError("simulated persistence failure before commit")

    monkeypatch.setattr(qc, "replace_question_summary", fail_after_write)
    failed = qc_client.post("/questions/q1/backfill")
    assert failed.status_code == 500
    assert failed.json()["error"] == "backfill_failed"

    # 上一份 ready 摘要继续可查且内容/回填时间不变
    still = qc_client.get("/questions/q1/check", params={"min_samples": 3}).json()
    assert still["weighted_mean_diff_a_minus_b"] == pytest.approx(7.5)
    assert still["backfilled_at"] == original_at

    monkeypatch.undo()
    again = qc_client.post("/questions/q1/backfill")
    assert again.status_code == 200
    assert (
        qc_client.get("/questions/q1/check", params={"min_samples": 3}).json()[
            "weighted_mean_diff_a_minus_b"
        ]
        == pytest.approx(7.5)
    )


def test_correction_during_slow_backfill_is_reflected(qc_client, monkeypatch):
    """回填聚合被注入延迟（持有写事务），期间并发更正跨层 + 并发换算读。

    串行化下更正要么被重建包含、要么在回填提交后由同事务增量钩子并入；
    无论哪种顺序，摘要开放后的最终结果必须等于改分后的手算值 245/36。
    """
    seed_cohort(qc_client)
    real_aggregate = qc.aggregate_from_summary

    def slow_aggregate(conn, question_id):
        time.sleep(0.5)
        return real_aggregate(conn, question_id)

    monkeypatch.setattr(qc, "aggregate_from_summary", slow_aggregate)

    outcomes: dict[str, object] = {}

    def backfill_worker():
        outcomes["backfill"] = qc_client.post("/questions/q1/backfill")

    def correction_worker():
        outcomes["correction"] = rec_q1(qc_client, "QCA05", "A", 90, 60)

    def equate_reader():
        try:
            r = qc_client.post(
                "/trials/equate",
                json={
                    "paper_a_cutoff": 100,
                    "reference_groups": [
                        {"common_scores": {"q1": 70}, "reference_count": 1000},
                        {"common_scores": {"q1": 80}, "reference_count": 2000},
                    ],
                },
            )
            outcomes["equate_status"] = r.status_code
        except Exception as exc:  # noqa: BLE001
            outcomes["equate_error"] = exc

    t_bf = threading.Thread(target=backfill_worker)
    t_corr = threading.Thread(target=correction_worker)
    t_eq = threading.Thread(target=equate_reader)

    t_bf.start()
    time.sleep(0.15)  # 确保回填已进入慢聚合（持写锁）
    t_corr.start()
    t_eq.start()

    t_bf.join(timeout=15)
    t_corr.join(timeout=15)
    t_eq.join(timeout=15)
    assert not t_bf.is_alive() and not t_corr.is_alive() and not t_eq.is_alive()

    assert outcomes["backfill"].status_code == 200  # type: ignore[attr-defined]
    assert outcomes["correction"].status_code == 200  # type: ignore[attr-defined]
    assert outcomes["correction"].json()["corrected"] is True  # type: ignore[attr-defined]
    assert "equate_error" not in outcomes
    assert outcomes["equate_status"] == 200

    # 回填中改分的最终结果：QCA05 已从 r20 跨到 r30，D' = 245/36
    final = qc_client.get("/questions/q1/check", params={"min_samples": 3}).json()
    assert final["weighted_mean_diff_a_minus_b"] == pytest.approx(245 / 36)
    layers = layers_by_remainder(final)
    assert layers[20]["paper_a"]["headcount"] == 5
    assert layers[30]["paper_a"]["headcount"] == 6

    # 成绩本身保留且可查
    assert qc_client.get("/records/QCA05").json()["total_score"] == 90


def test_question_check_with_multiple_common_questions(qc_multi_client):
    c = qc_multi_client

    def rec(eid, paper, total, q1, q2):
        return c.post(
            "/records",
            json={
                "exam_id": eid,
                "paper": paper,
                "total_score": total,
                "common_scores": {"q1": q1, "q2": q2},
            },
        )

    # 针对 q2 构造 r = total - q2 = 70 的达标层：
    # 甲 2 人 q2 合计 30+40=70（均分 35）；乙 2 人 q2 合计 25+35=60（均分 30）
    assert rec("M1", "A", 100, 50, 30).status_code == 200
    assert rec("M2", "A", 110, 50, 40).status_code == 200
    assert rec("M3", "B", 95, 50, 25).status_code == 200
    assert rec("M4", "B", 105, 50, 35).status_code == 200

    bf2 = c.post("/questions/q2/backfill")
    assert bf2.status_code == 200, bf2.text
    assert bf2.json()["total_headcount"] == 4

    body = c.get("/questions/q2/check", params={"min_samples": 2}).json()
    assert body["eligible_layer_count"] == 1
    layer = body["eligible_layers"][0]
    assert layer["remainder"] == 70
    assert layer["mean_a"] == pytest.approx(35.0)
    assert layer["mean_b"] == pytest.approx(30.0)
    assert layer["mean_diff_a_minus_b"] == pytest.approx(5.0)
    assert layer["weight"] == 2
    assert body["weighted_mean_diff_a_minus_b"] == pytest.approx(5.0)

    # q1 也可独立回填：4 人的 q1 均为 50，但余分各不相同，无两卷同层
    bf1 = c.post("/questions/q1/backfill")
    assert bf1.status_code == 200
    q1_body = c.get("/questions/q1/check", params={"min_samples": 1}).json()
    assert q1_body["insufficient_samples"] is True
    assert q1_body["layer_count"] == 4
