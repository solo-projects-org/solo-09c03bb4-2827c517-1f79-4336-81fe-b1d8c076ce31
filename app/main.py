"""FastAPI 应用：两册（供水/物业）空置住房总数估计。

并发与一致性：
- 每个请求一条连接；查询包在显式读事务里 -> 一次查询看到同一已提交状态。
- 更正用 BEGIN IMMEDIATE 写事务；WAL 模式下查询与更正可并行。
"""
from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from fractions import Fraction

from fastapi import Depends, FastAPI, HTTPException

from .audit import overlap_tail_probability, probability_payload
from .db import connect, init_db
from .estimator import compute_estimate
from .schemas import AuditIn, ConclusionIn, LinkIn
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
        description="供水/物业两册独立等概率不放回抽样，Horvitz–Thompson 估计空置住房总数；"
        "督查核查可据同址清单检验两册抽中名单的重合度并停发出数",
        version="1.1.0",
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

    # ---------- 督查核查：同址清单 + 重合度告警 ----------

    def _audit_payload(row: sqlite3.Row) -> dict:
        """由 audits 行组装响应：计数、概率（分数）、阈值与停发状态。"""
        prob = overlap_tail_probability(
            row["list_size"],
            row["water_sampled"],
            row["property_sampled"],
            row["both_sampled"],
        )
        # 阈值按用户提交的十进制精确化（str 往返），与概率做精确分数比较
        alert = prob < Fraction(str(row["threshold"]))
        passed = bool(row["passed"])
        return {
            "audit_id": row["audit_id"],
            "base_audit_id": row["base_audit_id"],
            "threshold": row["threshold"],
            "list_size": row["list_size"],
            "water_sampled": row["water_sampled"],
            "property_sampled": row["property_sampled"],
            "both_sampled": row["both_sampled"],
            "probability": probability_payload(prob),
            "alert": alert,
            "passed": passed,
            "suspended": alert and not passed,
            "created_at": row["created_at"],
        }

    def _latest_audit(c: sqlite3.Connection) -> sqlite3.Row | None:
        return c.execute(
            "SELECT * FROM audits ORDER BY audit_id DESC LIMIT 1"
        ).fetchone()

    @app.post("/audits", status_code=201)
    def create_audit(body: AuditIn, c: sqlite3.Connection = Depends(get_conn)):
        pairs = body.pairs
        if not pairs:
            raise HTTPException(400, "同址清单至少一对")
        water_ids = [p.water_unit for p in pairs]
        prop_ids = [p.property_unit for p in pairs]
        if len(set(water_ids)) != len(water_ids):
            raise HTTPException(400, "一对一约束：清单内供水编号不得重复")
        if len(set(prop_ids)) != len(prop_ids):
            raise HTTPException(400, "一对一约束：清单内物业编号不得重复")

        with write_txn(c):
            for u in water_ids:
                if not c.execute(
                    "SELECT 1 FROM roster_units WHERE roster = 'water' AND unit_id = ?",
                    (u,),
                ).fetchone():
                    raise HTTPException(404, f"water:{u} 不在供水册中")
            for u in prop_ids:
                if not c.execute(
                    "SELECT 1 FROM roster_units WHERE roster = 'property' AND unit_id = ?",
                    (u,),
                ).fetchone():
                    raise HTTPException(404, f"property:{u} 不在物业册中")

            # 版本校验：提交须基于当前核查号（首次为空）；
            # 同一版并发提交时，只有最先入库的一份生效，其余在此退回。
            current = _latest_audit(c)
            current_id = current["audit_id"] if current else None
            if current_id != body.base_audit_id:
                raise HTTPException(
                    409,
                    detail={
                        "error": "核查版本已变化，本次提交退回，沿用已生效的决定",
                        "current_audit_id": current_id,
                    },
                )

            # 只在清单内计数：两册各自抽中户数与共同抽中户数
            w_sampled = {
                r["unit_id"]
                for r in c.execute(
                    "SELECT unit_id FROM samples WHERE roster = 'water'"
                )
            }
            p_sampled = {
                r["unit_id"]
                for r in c.execute(
                    "SELECT unit_id FROM samples WHERE roster = 'property'"
                )
            }
            a = sum(u in w_sampled for u in water_ids)
            b = sum(u in p_sampled for u in prop_ids)
            k = sum(
                p.water_unit in w_sampled and p.property_unit in p_sampled
                for p in pairs
            )

            cur = c.execute(
                """INSERT INTO audits(base_audit_id, threshold, list_size,
                                      water_sampled, property_sampled, both_sampled)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (body.base_audit_id, body.threshold, len(pairs), a, b, k),
            )
            audit_id = cur.lastrowid
            c.executemany(
                "INSERT INTO audit_pairs(audit_id, water_unit, property_unit)"
                " VALUES (?, ?, ?)",
                [(audit_id, p.water_unit, p.property_unit) for p in pairs],
            )
            row = c.execute(
                "SELECT * FROM audits WHERE audit_id = ?", (audit_id,)
            ).fetchone()
        return _audit_payload(row)

    @app.get("/audits/current")
    def current_audit(c: sqlite3.Connection = Depends(get_conn)):
        with read_txn(c):
            row = _latest_audit(c)
            if row is None:
                raise HTTPException(404, "尚无核查记录")
            return _audit_payload(row)

    @app.get("/audits/{audit_id}")
    def get_audit(audit_id: int, c: sqlite3.Connection = Depends(get_conn)):
        with read_txn(c):
            row = c.execute(
                "SELECT * FROM audits WHERE audit_id = ?", (audit_id,)
            ).fetchone()
            if row is None:
                raise HTTPException(404, f"核查 {audit_id} 不存在")
            pairs = c.execute(
                """SELECT water_unit, property_unit FROM audit_pairs
                   WHERE audit_id = ? ORDER BY water_unit""",
                (audit_id,),
            ).fetchall()
            payload = _audit_payload(row)
            payload["pairs"] = [dict(p) for p in pairs]
            return payload

    @app.post("/audits/{audit_id}/pass")
    def pass_audit(audit_id: int, c: sqlite3.Connection = Depends(get_conn)):
        with write_txn(c):
            cur = c.execute(
                "UPDATE audits SET passed = 1 WHERE audit_id = ?", (audit_id,)
            )
            if cur.rowcount == 0:
                raise HTTPException(404, f"核查 {audit_id} 不存在")
        return {"audit_id": audit_id, "passed": True}

    # ---------- 估计 ----------

    @app.get("/estimate")
    def estimate(c: sqlite3.Connection = Depends(get_conn)):
        with read_txn(c):  # 同一已提交状态：核查结果与停发决定一起生效
            audit = _latest_audit(c)
            result = compute_estimate(c)
        if audit is not None:
            prob = overlap_tail_probability(
                audit["list_size"],
                audit["water_sampled"],
                audit["property_sampled"],
                audit["both_sampled"],
            )
            if prob < Fraction(str(audit["threshold"])) and not audit["passed"]:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "error": "核查告警：清单内两册共同抽中户数的概率低于阈值，暂停出数",
                        "audit_id": audit["audit_id"],
                        "probability": probability_payload(prob),
                        "threshold": audit["threshold"],
                    },
                )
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
