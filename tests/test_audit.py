"""督查核查端到端自测：清单校验、计数、分数概率、版本链、停发与恢复。

名册设置（与 test_api.py 相同）：water = {W1..W4} 抽中 {W1, W2}；
property = {P1..P4} 抽中 {P1, P2}。
"""
from __future__ import annotations

import threading

import pytest
from fastapi.testclient import TestClient

from app.audit import overlap_tail_probability
from app.db import connect, init_db
from app.main import create_app

WATER_UNITS = ["W1", "W2", "W3", "W4"]
PROP_UNITS = ["P1", "P2", "P3", "P4"]
WATER_SAMPLE = ["W1", "W2"]
PROP_SAMPLE = ["P1", "P2"]


@pytest.fixture()
def db_path(tmp_path):
    path = str(tmp_path / "test.db")
    conn = connect(path)
    init_db(conn)
    conn.execute("BEGIN IMMEDIATE")
    conn.executemany(
        "INSERT INTO rosters(code, name) VALUES (?, ?)",
        [("water", "供水"), ("property", "物业")],
    )
    conn.executemany(
        "INSERT INTO roster_units(roster, unit_id) VALUES (?, ?)",
        [("water", u) for u in WATER_UNITS] + [("property", u) for u in PROP_UNITS],
    )
    conn.executemany(
        "INSERT INTO samples(roster, unit_id) VALUES (?, ?)",
        [("water", u) for u in WATER_SAMPLE] + [("property", u) for u in PROP_SAMPLE],
    )
    conn.execute("COMMIT")
    conn.close()
    return path


@pytest.fixture()
def client(db_path):
    return TestClient(create_app(db_path, seed=False))


def submit(client: TestClient, pairs, threshold=0.9, base=None):
    return client.post(
        "/audits",
        json={
            "base_audit_id": base,
            "threshold": threshold,
            "pairs": [
                {"water_unit": w, "property_unit": p} for w, p in pairs
            ],
        },
    )


def conclude_all(client: TestClient, vacant: bool = False):
    for roster, units in (("water", WATER_SAMPLE), ("property", PROP_SAMPLE)):
        for u in units:
            r = client.put(
                f"/conclusions/{roster}/{u}",
                json={"is_vacant": vacant, "investigator": "tester"},
            )
            assert r.status_code == 200, r.text


# ---------- 概率函数（分数） ----------


def test_probability_matches_brute_force():
    from fractions import Fraction
    from itertools import combinations

    def brute(n, a, b, k):
        cnt = tot = 0
        for A in combinations(range(n), a):
            for B in combinations(range(n), b):
                tot += 1
                cnt += len(set(A) & set(B)) >= k
        return Fraction(cnt, tot)

    for n, a, b, k in [(4, 2, 2, 1), (4, 2, 2, 2), (6, 3, 3, 3), (5, 3, 2, 0)]:
        assert overlap_tail_probability(n, a, b, k) == brute(n, a, b, k)


def test_probability_edge_cases():
    assert overlap_tail_probability(1, 0, 0, 0) == 1
    assert overlap_tail_probability(1, 1, 1, 1) == 1
    assert overlap_tail_probability(4, 2, 2, 0) == 1
    with pytest.raises(ValueError):
        overlap_tail_probability(0, 0, 0, 0)


# ---------- 提交校验 ----------


def test_audit_requires_at_least_one_pair(client):
    r = submit(client, [])
    assert r.status_code == 400


def test_audit_pairs_must_be_one_to_one(client):
    r = submit(client, [("W1", "P1"), ("W1", "P2")])  # 供水编号重复
    assert r.status_code == 400
    r = submit(client, [("W1", "P1"), ("W2", "P1")])  # 物业编号重复
    assert r.status_code == 400


def test_audit_units_must_be_in_rosters(client):
    assert submit(client, [("W9", "P1")]).status_code == 404
    assert submit(client, [("W1", "P9")]).status_code == 404


def test_audit_threshold_range(client):
    assert submit(client, [("W1", "P1")], threshold=1.5).status_code == 422
    assert submit(client, [("W1", "P1")], threshold=-0.1).status_code == 422


# ---------- 计数与分数概率 ----------


def test_audit_counts_and_fraction(client):
    # n=4：W1,W2 抽中(a=2)；P1,P2 抽中(b=2)；仅 (W1,P1) 两册均抽中(k=1)
    r = submit(client, [("W1", "P1"), ("W2", "P3"), ("W3", "P2"), ("W4", "P4")])
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["audit_id"] == 1
    assert body["base_audit_id"] is None
    assert body["list_size"] == 4
    assert body["water_sampled"] == 2
    assert body["property_sampled"] == 2
    assert body["both_sampled"] == 1
    # P(K>=1) = 1 - C(2,0)C(2,2)/C(4,2) = 5/6
    assert body["probability"]["numerator"] == 5
    assert body["probability"]["denominator"] == 6
    assert abs(body["probability"]["value"] - 5 / 6) < 1e-12
    assert body["alert"] is True  # 5/6 < 0.9
    assert body["suspended"] is True


def test_audit_all_pairs_both_sampled(client):
    r = submit(client, [("W1", "P1"), ("W2", "P2"), ("W3", "P3"), ("W4", "P4")])
    body = r.json()
    assert body["both_sampled"] == 2
    # P(K>=2) = C(2,2)C(2,0)/C(4,2) = 1/6
    assert (body["probability"]["numerator"], body["probability"]["denominator"]) == (1, 6)


def test_audit_no_sampled_pairs(client):
    r = submit(client, [("W3", "P3")])
    body = r.json()
    assert body["list_size"] == 1
    assert body["water_sampled"] == body["property_sampled"] == body["both_sampled"] == 0
    assert (body["probability"]["numerator"], body["probability"]["denominator"]) == (1, 1)


def test_get_audit_by_id_and_current(client):
    assert client.get("/audits/current").status_code == 404  # 尚无核查记录
    assert client.get("/audits/1").status_code == 404

    pairs = [("W1", "P1"), ("W2", "P3"), ("W3", "P2"), ("W4", "P4")]
    assert submit(client, pairs).status_code == 201

    r = client.get("/audits/1")
    assert r.status_code == 200
    body = r.json()
    assert body["threshold"] == 0.9
    assert body["both_sampled"] == 1
    assert (body["probability"]["numerator"], body["probability"]["denominator"]) == (5, 6)
    assert {tuple(sorted(p.values())) for p in body["pairs"]} == {
        tuple(sorted(t)) for t in pairs
    }

    current = client.get("/audits/current").json()
    assert current["audit_id"] == 1
    assert "pairs" not in current  # current 为摘要，不带清单明细


# ---------- 版本链：带当前核查号，首次留空 ----------


def test_audit_version_chain(client):
    pairs = [("W1", "P1")]
    assert submit(client, pairs, base=None).status_code == 201  # 首次留空

    r = submit(client, pairs, base=None)  # 已有核查，不能再留空
    assert r.status_code == 409
    assert r.json()["detail"]["current_audit_id"] == 1

    assert submit(client, pairs, base=1).status_code == 201  # 带当前核查号
    assert client.get("/audits/current").json()["audit_id"] == 2
    assert client.get("/audits/2").json()["base_audit_id"] == 1

    r = submit(client, pairs, base=1)  # 过期版本 -> 退回，已生效决定不变
    assert r.status_code == 409
    assert r.json()["detail"]["current_audit_id"] == 2
    assert client.get("/audits/current").json()["audit_id"] == 2

    assert submit(client, pairs, base=999).status_code == 409  # 不存在的版本


def test_concurrent_same_version_first_commit_wins(db_path):
    """同一版并发提交：只有最先入库的一份生效。"""
    clients = [TestClient(create_app(db_path, seed=False)) for _ in range(2)]
    results = []

    def work(c):
        results.append(submit(c, [("W1", "P1")], base=None).status_code)

    threads = [threading.Thread(target=work, args=(c,)) for c in clients]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sorted(results) == [201, 409]
    assert clients[0].get("/audits/current").json()["audit_id"] == 1


# ---------- 与 /estimate 的联动 ----------


def test_estimate_suspends_on_alert_and_reports_audit_id(client):
    conclude_all(client)
    assert client.get("/estimate").status_code == 200  # 尚无核查记录，照常估算

    pairs = [("W1", "P1"), ("W2", "P3"), ("W3", "P2"), ("W4", "P4")]
    assert submit(client, pairs, threshold=0.9).status_code == 201  # 5/6 < 0.9

    r = client.get("/estimate")
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["audit_id"] == 1
    assert (detail["probability"]["numerator"], detail["probability"]["denominator"]) == (5, 6)
    assert detail["threshold"] == 0.9


def test_estimate_not_suspended_when_probability_above_threshold(client):
    conclude_all(client)
    pairs = [("W1", "P1"), ("W2", "P3"), ("W3", "P2"), ("W4", "P4")]
    assert submit(client, pairs, threshold=0.8).status_code == 201  # 5/6 >= 0.8
    assert client.get("/estimate").status_code == 200


def test_estimate_resumes_after_pass(client):
    conclude_all(client)
    pairs = [("W1", "P1"), ("W2", "P3"), ("W3", "P2"), ("W4", "P4")]
    assert submit(client, pairs, threshold=0.9).status_code == 201
    assert client.get("/estimate").status_code == 409

    assert client.post("/audits/1/pass").status_code == 200
    assert client.post("/audits/1/pass").status_code == 200  # 幂等
    assert client.post("/audits/99/pass").status_code == 404
    assert client.get("/audits/1").json()["passed"] is True
    assert client.get("/estimate").status_code == 200  # 通过核查后原规则放行


def test_after_pass_original_rules_still_apply(client):
    # 结论不全：核查告警优先；通过核查后仍按原规则暂停（缺结论）
    pairs = [("W1", "P1"), ("W2", "P3"), ("W3", "P2"), ("W4", "P4")]
    assert submit(client, pairs, threshold=0.9).status_code == 201
    r = client.get("/estimate")
    assert r.status_code == 409 and "audit_id" in r.json()["detail"]

    assert client.post("/audits/1/pass").status_code == 200
    r = client.get("/estimate")
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert "audit_id" not in detail
    assert detail["missing_conclusions"]  # 回到原估算规则


def test_estimate_uses_latest_stored_audit(client):
    conclude_all(client)
    pairs = [("W1", "P1"), ("W2", "P3"), ("W3", "P2"), ("W4", "P4")]
    assert submit(client, pairs, threshold=0.9).status_code == 201
    assert client.get("/estimate").status_code == 409

    # 新核查入库（阈值放宽）即替换旧决定：结果和停发决定一起生效
    assert submit(client, pairs, threshold=0.5, base=1).status_code == 201
    assert client.get("/estimate").status_code == 200


def test_conclusions_can_be_corrected_while_audit_in_effect(client):
    pairs = [("W1", "P1"), ("W2", "P3"), ("W3", "P2"), ("W4", "P4")]
    assert submit(client, pairs, threshold=0.9).status_code == 201
    # 核查生效期间可继续更正空置结论
    r = client.put("/conclusions/water/W1", json={"is_vacant": True})
    assert r.status_code == 200
    assert client.get("/estimate").status_code == 409  # 停发决定不受影响
    assert client.post("/audits/1/pass").status_code == 200
    r = client.get("/estimate")
    assert r.status_code == 409
    assert r.json()["detail"]["missing_conclusions"]  # 其余结论仍缺
