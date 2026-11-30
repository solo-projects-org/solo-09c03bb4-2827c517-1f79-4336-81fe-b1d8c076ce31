"""Horvitz–Thompson 估计：两册独立等概率不放回抽样 + 同址归户。

规则：
- 名册 r 内单套被抽中的概率 p_r = n_r / N_r（等概率、不放回）。
- 按一对一同址对应归户，每户只计一次；户的入样概率
  pi = 1 - prod(1 - p_r)，其中 r 取该户出现的所有名册
  （即使只在一册抽中，只要同址记录表明它也在另一册，就按两册都算）。
- 估计值 = 已核实为空置的入样户的 1/pi 之和。
- 入样住房缺结论，或同址各册结论相反：列出涉及的抽中编号，暂停出数。
- 只查询入样明细（samples/conclusions）与涉及入样住房的同址记录。
"""
from __future__ import annotations

import sqlite3
from collections import defaultdict


def _label(roster: str, unit_id: str) -> str:
    return f"{roster}:{unit_id}"


class _UnionFind:
    def __init__(self) -> None:
        self.parent: dict[tuple[str, str], tuple[str, str]] = {}

    def find(self, x: tuple[str, str]) -> tuple[str, str]:
        parent = self.parent
        root = x
        while parent.setdefault(root, root) != root:
            root = parent[root]
        while parent[x] != root:
            parent[x], x = root, parent[x]
        return root

    def union(self, a: tuple[str, str], b: tuple[str, str]) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[ra] = rb


def compute_estimate(conn: sqlite3.Connection) -> dict:
    """在调用方持有的读事务内执行，只查入样明细和相关同址记录。"""
    stats: dict[str, dict] = {}
    for row in conn.execute("SELECT code, name FROM rosters ORDER BY code"):
        code = row["code"]
        size = conn.execute(
            "SELECT COUNT(*) AS c FROM roster_units WHERE roster = ?", (code,)
        ).fetchone()["c"]
        sampled_n = conn.execute(
            "SELECT COUNT(*) AS c FROM samples WHERE roster = ?", (code,)
        ).fetchone()["c"]
        stats[code] = {
            "name": row["name"],
            "size": size,
            "sampled": sampled_n,
            "inclusion_p": (sampled_n / size) if size else 0.0,
        }

    # 入样明细
    sampled = {
        (r["roster"], r["unit_id"])
        for r in conn.execute("SELECT roster, unit_id FROM samples")
    }
    conclusions = {
        (r["roster"], r["unit_id"]): bool(r["is_vacant"])
        for r in conn.execute(
            """SELECT c.roster, c.unit_id, c.is_vacant
               FROM conclusions c
               JOIN samples s ON s.roster = c.roster AND s.unit_id = c.unit_id"""
        )
    }
    # 只取涉及入样住房的同址记录
    links = conn.execute(
        """SELECT l.roster_a, l.unit_a, l.roster_b, l.unit_b
           FROM links l
           WHERE EXISTS (SELECT 1 FROM samples s
                         WHERE s.roster = l.roster_a AND s.unit_id = l.unit_a)
              OR EXISTS (SELECT 1 FROM samples s
                         WHERE s.roster = l.roster_b AND s.unit_id = l.unit_b)"""
    ).fetchall()

    # 按同址对应归户
    uf = _UnionFind()
    for unit in sampled:
        uf.find(unit)
    for link in links:
        uf.union(
            (link["roster_a"], link["unit_a"]), (link["roster_b"], link["unit_b"])
        )
    groups: dict[tuple[str, str], list[tuple[str, str]]] = defaultdict(list)
    for unit in list(uf.parent):
        groups[uf.find(unit)].append(unit)

    missing: list[str] = []
    conflicts: list[list[str]] = []
    group_details: list[dict] = []
    estimate = 0.0
    sampled_groups = 0
    vacant_groups = 0

    for members in groups.values():
        sampled_members = sorted(m for m in members if m in sampled)
        if not sampled_members:
            continue  # 未入样的户不参与估计
        sampled_groups += 1

        for m in sampled_members:
            if m not in conclusions:
                missing.append(_label(*m))
        values = {conclusions[m] for m in sampled_members if m in conclusions}
        if len(values) > 1:
            conflicts.append([_label(*m) for m in sampled_members])

        group_rosters = sorted({m[0] for m in members})
        pi = 1.0
        for code in group_rosters:
            pi *= 1.0 - stats[code]["inclusion_p"]
        pi = 1.0 - pi

        vacant = len(values) == 1 and next(iter(values))
        weight = (1.0 / pi) if vacant else 0.0
        if vacant:
            vacant_groups += 1
            estimate += weight
        group_details.append(
            {
                "members": sorted(_label(*m) for m in members),
                "sampled": [_label(*m) for m in sampled_members],
                "rosters": group_rosters,
                "inclusion_pi": pi,
                "vacant": vacant,
                "weight": weight,
            }
        )

    group_details.sort(key=lambda g: g["members"])
    return {
        "ok": not missing and not conflicts,
        "missing": sorted(missing),
        "conflicts": sorted(conflicts),
        "estimate": estimate,
        "sampled_groups": sampled_groups,
        "vacant_groups": vacant_groups,
        "rosters": stats,
        "groups": group_details,
    }
