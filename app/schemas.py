from __future__ import annotations

from pydantic import BaseModel, Field


class ConclusionIn(BaseModel):
    """录入/更正空置结论。"""

    is_vacant: bool
    investigator: str | None = Field(default=None, max_length=64)


class LinkIn(BaseModel):
    """补登一对一同址对应（两侧必须分属不同名册）。"""

    roster1: str
    unit1: str
    roster2: str
    unit2: str


class AuditPairIn(BaseModel):
    """核查清单中的一对同址住房（供水编号 ↔ 物业编号）。"""

    water_unit: str
    property_unit: str


class AuditIn(BaseModel):
    """提交督查核查：抽签前核定的同址清单 + 告警阈值。

    base_audit_id 为当前核查号（乐观并发）：首次提交留空；
    与库中最新核查号不一致时退回（409），已生效的决定不变。
    """

    base_audit_id: int | None = None
    threshold: float = Field(ge=0.0, le=1.0)
    pairs: list[AuditPairIn]
