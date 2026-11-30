"""端到端自测：固定小名册，手工可核对期望值。

名册设置：water = {W1..W4} 抽中 {W1, W2}；property = {P1..P4} 抽中 {P1, P2}。
两册 p 均为 2/4 = 0.5；同址户的 pi = 1-(1-0.5)^2 = 0.75。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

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


def conclude(client: TestClient, roster: str, unit: str, vacant: bool):
    r = client.put(
        f"/conclusions/{roster}/{unit}",
        json={"is_vacant": vacant, "investigator": "tester"},
    )
    assert r.status_code == 200, r.text


def link(client: TestClient, r1: str, u1: str, r2: str, u2: str):
    return client.post(
        "/links", json={"roster1": r1, "unit1": u1, "roster2": r2, "unit2": u2}
    )


# ---------- 估计正确性 ----------


def test_estimate_happy_path(client):
    # W1-P1 同址且都判空置：权重 1/0.75 = 4/3；P2 空置：1/0.5 = 2；W2 非空置：0
    assert link(client, "water", "W1", "property", "P1").status_code == 201
    conclude(client, "water", "W1", True)
    conclude(client, "property", "P1", True)
    conclude(client, "water", "W2", False)
    conclude(client, "property", "P2", True)
    r = client.get("/estimate")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["sampled_groups"] == 3
    assert body["vacant_groups"] == 2
    assert abs(body["estimate_vacant_total"] - 10 / 3) < 1e-9


def test_linked_unsampled_member_changes_pi(client):
    # W2 与未抽中的 P3 同址 -> 该户在两册，pi=0.75，权重 4/3
    assert link(client, "water", "W2", "property", "P3").status_code == 201
    conclude(client, "water", "W1", False)
    conclude(client, "property", "P1", False)
    conclude(client, "property", "P2", False)
    conclude(client, "water", "W2", True)
    r = client.get("/estimate")
    assert r.status_code == 200, r.text
    assert abs(r.json()["estimate_vacant_total"] - 4 / 3) < 1e-9


def test_estimate_paused_on_missing_conclusion(client):
    assert link(client, "water", "W1", "property", "P1").status_code == 201
    conclude(client, "water", "W1", True)
    conclude(client, "water", "W2", False)
    conclude(client, "property", "P2", True)
    # property:P1 缺结论
    r = client.get("/estimate")
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["missing_conclusions"] == ["property:P1"]
    assert detail["conflicts"] == []


def test_estimate_paused_on_conflict(client):
    assert link(client, "water", "W1", "property", "P1").status_code == 201
    conclude(client, "water", "W1", True)
    conclude(client, "property", "P1", False)  # 同址结论相反
    conclude(client, "water", "W2", False)
    conclude(client, "property", "P2", True)
    r = client.get("/estimate")
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["conflicts"] == [["property:P1", "water:W1"]]
    assert detail["missing_conclusions"] == []


# ---------- 结论的录入 / 更正 / 清除 ----------


def test_conclusion_upsert_and_correct(client):
    conclude(client, "water", "W1", True)
    conclude(client, "water", "W1", False)  # 更正
    units = {u["unit_id"]: u for u in client.get("/samples/water").json()["units"]}
    assert units["W1"]["is_vacant"] is False
    assert units["W1"]["updated_by"] == "tester"
    assert "W3" not in units  # 未抽中的住房不出现在抽中名单里


def test_conclusion_requires_sampled_unit(client):
    r = client.put("/conclusions/water/W3", json={"is_vacant": True})
    assert r.status_code == 404
    r = client.put("/conclusions/unknown/X1", json={"is_vacant": True})
    assert r.status_code == 404


def test_conclusion_delete(client):
    conclude(client, "water", "W1", True)
    assert client.delete("/conclusions/water/W1").status_code == 200
    assert client.delete("/conclusions/water/W1").status_code == 404


# ---------- 同址对应 ----------


def test_links_one_to_one(client):
    assert link(client, "water", "W1", "property", "P1").status_code == 201
    assert link(client, "water", "W1", "property", "P2").status_code == 409  # W1 已挂
    assert link(client, "water", "W2", "property", "P1").status_code == 409  # P1 已挂


def test_link_validation(client):
    assert link(client, "water", "W1", "water", "W2").status_code == 400  # 同册
    assert link(client, "water", "W1", "property", "P9").status_code == 404  # 不存在
    assert link(client, "water", "W9", "property", "P1").status_code == 404


def test_link_revoke(client):
    assert link(client, "water", "W1", "property", "P1").status_code == 201
    assert client.get("/links").json()["count"] == 1
    assert client.delete("/links/property/P1").status_code == 200  # 任一侧即可撤销
    assert client.get("/links").json()["count"] == 0
    assert client.delete("/links/property/P1").status_code == 404


# ---------- 固定名册与并发一致性 ----------


def test_seed_creates_fixed_rosters(tmp_path):
    c = TestClient(create_app(str(tmp_path / "seed.db"), seed=True))
    rosters = {r["code"]: r for r in c.get("/rosters").json()["rosters"]}
    assert rosters["water"]["size"] == 500 and rosters["water"]["sampled"] == 60
    assert rosters["property"]["size"] == 400 and rosters["property"]["sampled"] == 50
    assert abs(rosters["water"]["inclusion_p"] - 60 / 500) < 1e-12


def test_read_snapshot_isolated_from_concurrent_writes(db_path):
    """WAL 下：读事务进行中，另一连接提交写入，读事务仍看到旧的已提交状态。"""
    writer = connect(db_path)
    writer.execute("BEGIN IMMEDIATE")
    writer.execute(
        "INSERT INTO conclusions(roster, unit_id, is_vacant) VALUES ('water', 'W1', 1)"
    )
    writer.execute("COMMIT")

    reader = connect(db_path)
    reader.execute("BEGIN")
    before = reader.execute("SELECT COUNT(*) FROM conclusions").fetchone()[0]

    writer.execute("BEGIN IMMEDIATE")
    writer.execute(
        "INSERT INTO conclusions(roster, unit_id, is_vacant) VALUES ('water', 'W2', 0)"
    )
    writer.execute("COMMIT")

    during = reader.execute("SELECT COUNT(*) FROM conclusions").fetchone()[0]
    reader.execute("ROLLBACK")
    after = reader.execute("SELECT COUNT(*) FROM conclusions").fetchone()[0]
    writer.close()
    reader.close()

    assert before == during == 1  # 读事务内两次查询看到同一已提交状态
    assert after == 2
