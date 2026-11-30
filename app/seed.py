"""两份固定名册与各自抽中名单的初始化。

仅在数据库为空时写入；抽样用固定随机种子，结果可复现。
名册规模/样本量可用环境变量覆盖（WATER_SIZE、WATER_SAMPLE、
PROPERTY_SIZE、PROPERTY_SAMPLE）。
"""
from __future__ import annotations

import os
import random
import sqlite3

ROSTER_SPECS = {
    "water": {"name": "供水", "size": 500, "sample": 60, "prefix": "W"},
    "property": {"name": "物业", "size": 400, "sample": 50, "prefix": "P"},
}


def seed_if_empty(conn: sqlite3.Connection, seed: int = 20240601) -> bool:
    """数据库为空时写入两份固定名册与抽中名单；返回是否执行了初始化。"""
    if conn.execute("SELECT COUNT(*) FROM rosters").fetchone()[0]:
        return False
    rng = random.Random(seed)
    conn.execute("BEGIN IMMEDIATE")
    try:
        for code, spec in ROSTER_SPECS.items():
            size = int(os.environ.get(f"{code.upper()}_SIZE", spec["size"]))
            n = int(os.environ.get(f"{code.upper()}_SAMPLE", spec["sample"]))
            conn.execute(
                "INSERT INTO rosters(code, name) VALUES (?, ?)", (code, spec["name"])
            )
            ids = [f"{spec['prefix']}{i:04d}" for i in range(1, size + 1)]
            conn.executemany(
                "INSERT INTO roster_units(roster, unit_id) VALUES (?, ?)",
                [(code, u) for u in ids],
            )
            # 册内等概率、不放回抽样
            conn.executemany(
                "INSERT INTO samples(roster, unit_id) VALUES (?, ?)",
                [(code, u) for u in rng.sample(ids, n)],
            )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return True
