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
