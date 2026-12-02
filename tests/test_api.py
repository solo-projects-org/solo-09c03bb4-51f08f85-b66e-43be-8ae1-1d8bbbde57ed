"""端到端测试：录入、试算、更正、缺样、原子性与并发读。"""
from __future__ import annotations

import threading

import pytest

from conftest import REF_BODY, record


def _seed_both_papers(client):
    """与 scripts/demo.sh 相同的数据集（22 + 22 人）。"""
    # 甲卷 g60：90 分 4 人，110 分 6 人
    for i in range(1, 5):
        assert record(client, f"A{i}", "A", 90, 60).status_code == 200
    for i in range(5, 11):
        assert record(client, f"A{i}", "A", 110, 60).status_code == 200
    # 甲卷 g90：100 分 9 人，120 分 3 人
    for i in range(11, 20):
        assert record(client, f"A{i}", "A", 100, 90).status_code == 200
    for i in range(20, 23):
        assert record(client, f"A{i}", "A", 120, 90).status_code == 200
    # 乙卷 g60：80 分 3 人，100 分 7 人
    for i in range(1, 4):
        assert record(client, f"B{i}", "B", 80, 60).status_code == 200
    for i in range(4, 11):
        assert record(client, f"B{i}", "B", 100, 60).status_code == 200
    # 乙卷 g90：90 分 6 人，110 分 6 人
    for i in range(11, 17):
        assert record(client, f"B{i}", "B", 90, 90).status_code == 200
    for i in range(17, 23):
        assert record(client, f"B{i}", "B", 110, 90).status_code == 200


def test_health(client):
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json()["common_questions"] == ["q1"]


def test_validation_scores_and_paper(client):
    # 总分越界
    resp = client.post(
        "/records",
        json={
            "exam_id": "X1",
            "paper": "A",
            "total_score": 151,
            "common_scores": {"q1": 10},
        },
    )
    assert resp.status_code == 422

    # 公共题得分越界
    resp = client.post(
        "/records",
        json={
            "exam_id": "X1",
            "paper": "A",
            "total_score": 100,
            "common_scores": {"q1": -1},
        },
    )
    assert resp.status_code == 422

    # 卷型非法
    resp = client.post(
        "/records",
        json={
            "exam_id": "X1",
            "paper": "C",
            "total_score": 100,
            "common_scores": {"q1": 10},
        },
    )
    assert resp.status_code == 422

    # 缺公共题
    resp = client.post(
        "/records",
        json={"exam_id": "X1", "paper": "甲", "total_score": 100, "common_scores": {}},
    )
    assert resp.status_code == 422

    # 中文卷型别名合法
    resp = client.post(
        "/records",
        json={
            "exam_id": "X1",
            "paper": "甲",
            "total_score": 100,
            "common_scores": {"q1": 10},
        },
    )
    assert resp.status_code == 200
    assert resp.json()["paper"] == "A"


def test_equate_hand_calculated(client):
    _seed_both_papers(client)
    resp = client.post("/trials/equate", json=REF_BODY)
    assert resp.status_code == 200
    body = resp.json()

    # 手算：F_A(100) = 1/3 * 4/10 + 2/3 * 9/12 = 19/30
    assert body["paper_a_cumulative_ratio"] == pytest.approx(19 / 30)
    # F_B(90)  = 1/3 * 3/10 + 2/3 * 6/12 = 13/30 < 19/30
    # F_B(100) = 1/3 * 10/10 + 2/3 * 6/12 = 20/30 >= 19/30
    cdf_b = {item["score"]: item["cumulative_ratio"] for item in body["paper_b_cdf"]}
    assert cdf_b[90] == pytest.approx(13 / 30)
    assert cdf_b[100] == pytest.approx(20 / 30)
    assert body["paper_b_equivalent_score"] == 100
    assert body["total_reference_count"] == 3000
    weights = {
        tuple(sorted(g["common_scores"].items())): g["weight"]
        for g in body["group_weights"]
    }
    assert weights[(("q1", 60),)] == pytest.approx(1 / 3)
    assert weights[(("q1", 90),)] == pytest.approx(2 / 3)


def test_summary_readonly_view(client):
    _seed_both_papers(client)
    resp = client.get("/summary")
    assert resp.status_code == 200
    body = resp.json()
    assert body["examinee_count"] == 44
    # 汇总人数与录入一致
    assert sum(item["headcount"] for item in body["items"]) == 44
    g60_a = [
        i for i in body["items"]
        if i["paper"] == "A" and i["common_scores"] == {"q1": 60}
    ]
    assert {(i["total_score"], i["headcount"]) for i in g60_a} == {(90, 4), (110, 6)}


def test_correction_moves_summary_and_changes_result(client):
    _seed_both_papers(client)
    before = client.post("/trials/equate", json=REF_BODY).json()
    assert before["paper_b_equivalent_score"] == 100

    # 更正 A01：90 -> 105，跨过 100 分数线
    resp = record(client, "A1", "A", 105, 60)
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["corrected"] is True
    assert payload["previous"]["total_score"] == 90

    # 旧汇总格减 1、新汇总格加 1，总人数不变
    summary = client.get("/summary").json()
    g60_a = {
        i["total_score"]: i["headcount"]
        for i in summary["items"]
        if i["paper"] == "A" and i["common_scores"] == {"q1": 60}
    }
    assert g60_a == {90: 3, 105: 1, 110: 6}
    assert summary["examinee_count"] == 44

    # F_A(100) 从 19/30 降到 18/30，乙卷 90 分（13/30）仍不够，100 分仍是答案边界
    after = client.post("/trials/equate", json=REF_BODY).json()
    assert after["paper_a_cumulative_ratio"] == pytest.approx(18 / 30)
    assert after["paper_b_equivalent_score"] == 100

    # 再把 A2 也移过线：18/30 -> 17/30 < 13/30? 17/30 > 13/30，仍为 100；
    # 连续更正 4 人后 F_A(100)=15/30=0.5，仍 > 13/30；更正到剩余 2 人时 14/30...
    for exam_id in ("A2", "A3", "A4"):
        record(client, exam_id, "A", 105, 60)
    after2 = client.post("/trials/equate", json=REF_BODY).json()
    # 此时 g60 中 <=100 的人数为 0：F_A(100) = 2/3 * 9/12 = 1/2 = 15/30
    assert after2["paper_a_cumulative_ratio"] == pytest.approx(0.5)
    assert after2["paper_b_equivalent_score"] == 100

    # 记录查询反映最新值
    got = client.get("/records/A1").json()
    assert got["total_score"] == 105


def test_missing_sample_lists_paper_and_group(client):
    # 只录甲卷，乙卷整卷缺样
    record(client, "A1", "A", 90, 60)
    record(client, "A2", "A", 100, 90)
    resp = client.post("/trials/equate", json=REF_BODY)
    assert resp.status_code == 409
    body = resp.json()
    assert body["error"] == "missing_samples"
    papers = {(m["paper"], tuple(sorted(m["common_scores"].items()))) for m in body["missing"]}
    assert ("B", (("q1", 60),)) in papers
    assert ("B", (("q1", 90),)) in papers

    # 单组缺样：补乙卷 g60，g90 仍缺
    record(client, "B1", "B", 80, 60)
    resp = client.post("/trials/equate", json=REF_BODY)
    assert resp.status_code == 409
    missing = resp.json()["missing"]
    assert len(missing) == 1
    assert missing[0] == {"paper": "B", "common_scores": {"q1": 90}}

    # 参考人数为 0 的组不参与缺样判断，也不参与加权
    body_with_zero = {
        "paper_a_cutoff": 100,
        "reference_groups": [
            {"common_scores": {"q1": 60}, "reference_count": 1000},
            {"common_scores": {"q1": 75}, "reference_count": 0},
        ],
    }
    resp = client.post("/trials/equate", json=body_with_zero)
    assert resp.status_code == 200


def test_failed_transaction_keeps_original_data(client, monkeypatch):
    record(client, "A1", "A", 90, 60)
    original = client.get("/records/A1").json()

    # 让事务在汇总更新之后、提交之前失败，模拟写入中途出错
    from app import repository

    real_increment = repository._increment_bucket

    def boom(conn, paper, group_key, score):
        real_increment(conn, paper, group_key, score)
        raise RuntimeError("simulated failure before commit")

    monkeypatch.setattr(repository, "_increment_bucket", boom)
    with pytest.raises(RuntimeError):
        record(client, "A1", "A", 120, 90)
    monkeypatch.undo()

    # 原记录与原汇总保持不变
    assert client.get("/records/A1").json() == original
    summary = client.get("/summary").json()
    assert summary["examinee_count"] == 1
    only = summary["items"][0]
    assert only == {
        "paper": "A",
        "common_scores": {"q1": 60},
        "total_score": 90,
        "headcount": 1,
    }

    # 服务仍可正常写入
    assert record(client, "A1", "A", 120, 90).status_code == 200
    summary = client.get("/summary").json()
    assert summary["examinee_count"] == 1
    assert summary["items"][0]["total_score"] == 120


def test_concurrent_corrections_and_reads(client):
    _seed_both_papers(client)
    errors: list[Exception] = []

    def writer():
        try:
            for i in range(1, 11):
                record(client, f"A{i}", "A", 105 if i % 2 else 115, 60)
                record(client, f"A{i}", "A", 90 if i % 2 else 110, 60)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    def reader():
        try:
            for _ in range(30):
                resp = client.post("/trials/equate", json=REF_BODY)
                # 更正期间始终基于已提交数据：要么 200，要么缺样 409，绝不 500
                assert resp.status_code in (200, 409)
                client.get("/summary")
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=writer) for _ in range(3)]
    threads += [threading.Thread(target=reader) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    # 最终状态与单次写入一致：人数守恒
    summary = client.get("/summary").json()
    assert summary["examinee_count"] == 44
    assert sum(i["headcount"] for i in summary["items"]) == 44


def test_trial_payload_validation(client):
    # 分数线越界
    resp = client.post(
        "/trials/equate",
        json={"paper_a_cutoff": 200, "reference_groups": REF_BODY["reference_groups"]},
    )
    assert resp.status_code == 422

    # 参考组重复
    resp = client.post(
        "/trials/equate",
        json={
            "paper_a_cutoff": 100,
            "reference_groups": [
                {"common_scores": {"q1": 60}, "reference_count": 10},
                {"common_scores": {"q1": 60}, "reference_count": 20},
            ],
        },
    )
    assert resp.status_code == 422

    # 全部参考人数为 0
    resp = client.post(
        "/trials/equate",
        json={
            "paper_a_cutoff": 100,
            "reference_groups": [
                {"common_scores": {"q1": 60}, "reference_count": 0}
            ],
        },
    )
    assert resp.status_code == 422


def test_record_not_found(client):
    assert client.get("/records/nobody").status_code == 404
