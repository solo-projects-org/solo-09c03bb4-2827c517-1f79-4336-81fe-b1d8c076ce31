"""SQLite 连接与 schema。

一致性设计：
- WAL 模式：读不阻塞写、写不阻塞读，查询与更正可并行。
- isolation_level=None（自动提交），事务全部由代码显式控制：
  查询用 BEGIN ... ROLLBACK（只读快照，保证一次查询看到同一已提交状态）；
  更正用 BEGIN IMMEDIATE ... COMMIT。
"""
from __future__ import annotations

import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS rosters (
    code TEXT PRIMARY KEY,
    name TEXT NOT NULL
);

-- 固定的全量住房编号（每册一份）
CREATE TABLE IF NOT EXISTS roster_units (
    roster  TEXT NOT NULL REFERENCES rosters(code),
    unit_id TEXT NOT NULL,
    PRIMARY KEY (roster, unit_id)
);

-- 固定的抽中名单（册内等概率、不放回抽样的结果）
CREATE TABLE IF NOT EXISTS samples (
    roster  TEXT NOT NULL,
    unit_id TEXT NOT NULL,
    PRIMARY KEY (roster, unit_id),
    FOREIGN KEY (roster, unit_id) REFERENCES roster_units(roster, unit_id)
);

-- 调查员录入/更正的空置结论，仅限抽中名单内的住房
CREATE TABLE IF NOT EXISTS conclusions (
    roster     TEXT NOT NULL,
    unit_id    TEXT NOT NULL,
    is_vacant  INTEGER NOT NULL CHECK (is_vacant IN (0, 1)),
    updated_by TEXT,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    PRIMARY KEY (roster, unit_id),
    FOREIGN KEY (roster, unit_id) REFERENCES samples(roster, unit_id)
);

-- 一对一同址对应：两侧各自唯一（归一化为 roster_a < roster_b 存储）
CREATE TABLE IF NOT EXISTS links (
    roster_a  TEXT NOT NULL,
    unit_a    TEXT NOT NULL,
    roster_b  TEXT NOT NULL,
    unit_b    TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    PRIMARY KEY (roster_a, unit_a),
    UNIQUE (roster_b, unit_b),
    FOREIGN KEY (roster_a, unit_a) REFERENCES roster_units(roster, unit_id),
    FOREIGN KEY (roster_b, unit_b) REFERENCES roster_units(roster, unit_id)
);

-- 督查核查：抽签前核定的同址清单 + 告警阈值，一次入库即生效。
-- base_audit_id 为提交时携带的当前核查号（首次为空），构成版本链；
-- 只有最新一行是"已生效的核查"，估算沿用它决定是否停发。
CREATE TABLE IF NOT EXISTS audits (
    audit_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    base_audit_id    INTEGER REFERENCES audits(audit_id),
    threshold        REAL NOT NULL CHECK (threshold >= 0 AND threshold <= 1),
    list_size        INTEGER NOT NULL,
    water_sampled    INTEGER NOT NULL,
    property_sampled INTEGER NOT NULL,
    both_sampled     INTEGER NOT NULL,
    passed           INTEGER NOT NULL DEFAULT 0 CHECK (passed IN (0, 1)),
    created_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

-- 核查清单明细（一对一同址：两侧各自唯一）
CREATE TABLE IF NOT EXISTS audit_pairs (
    audit_id      INTEGER NOT NULL REFERENCES audits(audit_id),
    water_unit    TEXT NOT NULL,
    property_unit TEXT NOT NULL,
    PRIMARY KEY (audit_id, water_unit),
    UNIQUE (audit_id, property_unit)
);
"""


def connect(db_path: str) -> sqlite3.Connection:
    # check_same_thread=False：FastAPI 的依赖注入与端点可能运行在不同线程，
    # 但每条连接只属于一个请求、请求内串行使用，因此是安全的。
    conn = sqlite3.connect(db_path, timeout=30, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA journal_mode = WAL")
    conn.executescript(SCHEMA)
