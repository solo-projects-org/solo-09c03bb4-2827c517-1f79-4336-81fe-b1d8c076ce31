"""FastAPI 应用：两册（供水/物业）空置住房总数估计。

并发与一致性：
- 每个请求一条连接；查询包在显式读事务里 -> 一次查询看到同一已提交状态。
- 更正用 BEGIN IMMEDIATE 写事务；WAL 模式下查询与更正可并行。
"""
from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager

from fastapi import Depends, FastAPI, HTTPException

from .db import connect, init_db
from .estimator import compute_estimate
from .schemas import ConclusionIn, LinkIn
from .seed import seed_if_empty


def create_app(db_path: str | None = None, seed: bool = True) -> FastAPI:
    db_path = db_path or os.environ.get("DB_PATH") or "./data/vacancy.db"
    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)

    conn = connect(db_path)
    try:
        init_db(conn)
        if seed:
            seed_if_empty(conn, seed=int(os.environ.get("SEED", "20240601")))
    finally:
        conn.close()

    app = FastAPI(
        title="两册空置住房估计",
        description="供水/物业两册独立等概率不放回抽样，Horvitz–Thompson 估计空置住房总数",
        version="1.0.0",
    )

    def get_conn():
        c = connect(db_path)
        try:
            yield c
        finally:
            c.close()

    @contextmanager
    def read_txn(c: sqlite3.Connection):
        """只读快照：事务内所有查询看到同一已提交状态。"""
        c.execute("BEGIN")
        try:
            yield
        finally:
            c.execute("ROLLBACK")

    @contextmanager
    def write_txn(c: sqlite3.Connection):
        c.execute("BEGIN IMMEDIATE")
        try:
            yield
        except Exception:
            c.execute("ROLLBACK")
            raise
        c.execute("COMMIT")

    # ---------- 名册与抽中名单（固定数据，只读） ----------

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.get("/rosters")
    def list_rosters(c: sqlite3.Connection = Depends(get_conn)):
        with read_txn(c):
            rows = c.execute(
                """SELECT r.code, r.name,
                          (SELECT COUNT(*) FROM roster_units u WHERE u.roster = r.code) AS size,
                          (SELECT COUNT(*) FROM samples s WHERE s.roster = r.code) AS sampled
                   FROM rosters r ORDER BY r.code"""
            ).fetchall()
        return {
            "rosters": [
                {
                    "code": r["code"],
                    "name": r["name"],
                    "size": r["size"],
                    "sampled": r["sampled"],
                    "inclusion_p": (r["sampled"] / r["size"]) if r["size"] else None,
                }
                for r in rows
            ]
        }

    @app.get("/samples/{roster}")
    def list_samples(roster: str, c: sqlite3.Connection = Depends(get_conn)):
        with read_txn(c):
            if not c.execute(
                "SELECT 1 FROM rosters WHERE code = ?", (roster,)
            ).fetchone():
                raise HTTPException(404, f"名册 {roster} 不存在")
            rows = c.execute(
                """SELECT s.unit_id, c.is_vacant, c.updated_by, c.updated_at
                   FROM samples s
                   LEFT JOIN conclusions c
                     ON c.roster = s.roster AND c.unit_id = s.unit_id
                   WHERE s.roster = ? ORDER BY s.unit_id""",
                (roster,),
            ).fetchall()
        return {
            "roster": roster,
            "count": len(rows),
            "units": [
                {
                    "unit_id": r["unit_id"],
                    "is_vacant": None if r["is_vacant"] is None else bool(r["is_vacant"]),
                    "updated_by": r["updated_by"],
                    "updated_at": r["updated_at"],
                }
                for r in rows
            ],
        }

    # ---------- 空置结论的录入 / 更正 / 清除 ----------

    @app.put("/conclusions/{roster}/{unit_id}")
    def put_conclusion(
        roster: str,
        unit_id: str,
        body: ConclusionIn,
        c: sqlite3.Connection = Depends(get_conn),
    ):
        with write_txn(c):
            if not c.execute(
                "SELECT 1 FROM samples WHERE roster = ? AND unit_id = ?",
                (roster, unit_id),
            ).fetchone():
                raise HTTPException(404, f"{roster}:{unit_id} 不在抽中名单内，不能录入结论")
            c.execute(
                """INSERT INTO conclusions(roster, unit_id, is_vacant, updated_by)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(roster, unit_id) DO UPDATE SET
                     is_vacant = excluded.is_vacant,
                     updated_by = excluded.updated_by,
                     updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')""",
                (roster, unit_id, int(body.is_vacant), body.investigator),
            )
        return {"roster": roster, "unit_id": unit_id, "is_vacant": body.is_vacant}

    @app.delete("/conclusions/{roster}/{unit_id}")
    def delete_conclusion(
        roster: str, unit_id: str, c: sqlite3.Connection = Depends(get_conn)
    ):
        with write_txn(c):
            cur = c.execute(
                "DELETE FROM conclusions WHERE roster = ? AND unit_id = ?",
                (roster, unit_id),
            )
            if cur.rowcount == 0:
                raise HTTPException(404, f"{roster}:{unit_id} 没有已录入的结论")
        return {"roster": roster, "unit_id": unit_id, "deleted": True}

    # ---------- 一对一同址对应的补登 / 撤销 ----------

    @app.get("/links")
    def list_links(c: sqlite3.Connection = Depends(get_conn)):
        with read_txn(c):
            rows = c.execute(
                """SELECT roster_a, unit_a, roster_b, unit_b, created_at
                   FROM links ORDER BY roster_a, unit_a"""
            ).fetchall()
        return {"count": len(rows), "links": [dict(r) for r in rows]}

    @app.post("/links", status_code=201)
    def create_link(body: LinkIn, c: sqlite3.Connection = Depends(get_conn)):
        (ra, ua), (rb, ub) = sorted(
            [(body.roster1, body.unit1), (body.roster2, body.unit2)]
        )
        if ra == rb:
            raise HTTPException(400, "同址对应必须跨两个名册")
        with write_txn(c):
            for r, u in ((ra, ua), (rb, ub)):
                if not c.execute(
                    "SELECT 1 FROM roster_units WHERE roster = ? AND unit_id = ?",
                    (r, u),
                ).fetchone():
                    raise HTTPException(404, f"{r}:{u} 不在名册中")
            clash = c.execute(
                """SELECT roster_a, unit_a, roster_b, unit_b FROM links
                   WHERE (roster_a = ? AND unit_a = ?) OR (roster_b = ? AND unit_b = ?)""",
                (ra, ua, rb, ub),
            ).fetchall()
            if clash:
                raise HTTPException(
                    409,
                    detail={
                        "error": "一对一约束：其中一方已存在同址对应",
                        "existing": [dict(x) for x in clash],
                    },
                )
            c.execute(
                "INSERT INTO links(roster_a, unit_a, roster_b, unit_b) VALUES (?, ?, ?, ?)",
                (ra, ua, rb, ub),
            )
        return {"roster_a": ra, "unit_a": ua, "roster_b": rb, "unit_b": ub}

    @app.delete("/links/{roster}/{unit_id}")
    def delete_link(
        roster: str, unit_id: str, c: sqlite3.Connection = Depends(get_conn)
    ):
        with write_txn(c):
            cur = c.execute(
                """DELETE FROM links
                   WHERE (roster_a = ? AND unit_a = ?) OR (roster_b = ? AND unit_b = ?)""",
                (roster, unit_id, roster, unit_id),
            )
            if cur.rowcount == 0:
                raise HTTPException(404, f"{roster}:{unit_id} 没有同址对应")
        return {"roster": roster, "unit_id": unit_id, "revoked": True}

    # ---------- 估计 ----------

    @app.get("/estimate")
    def estimate(c: sqlite3.Connection = Depends(get_conn)):
        with read_txn(c):  # 同一已提交状态
            result = compute_estimate(c)
        if not result["ok"]:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "存在缺结论或同址结论相反的入样住房，暂停出数",
                    "missing_conclusions": result["missing"],
                    "conflicts": result["conflicts"],
                },
            )
        return {
            "estimate_vacant_total": result["estimate"],
            "sampled_groups": result["sampled_groups"],
            "vacant_groups": result["vacant_groups"],
            "rosters": result["rosters"],
            "groups": result["groups"],
        }

    return app
