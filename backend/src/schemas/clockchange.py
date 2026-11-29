from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.domain.clockchange import OFFSET_MAX, OFFSET_MIN


class CycleCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    cycle_id: str = Field(min_length=2, max_length=64, pattern=r"^[A-Za-z0-9._-]+$")
    curve_run_id: UUID


class SyncInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    lower_offset: int | None = Field(default=None, ge=OFFSET_MIN, le=OFFSET_MAX)
    upper_offset: int | None = Field(default=None, ge=OFFSET_MIN, le=OFFSET_MAX)

    @model_validator(mode="after")
    def _check_bounds(self):
        low = OFFSET_MIN if self.lower_offset is None else self.lower_offset
        high = OFFSET_MAX if self.upper_offset is None else self.upper_offset
        if low > high:
            raise ValueError("对钟偏移下界不能大于上界。")
        return self


class LegacyClaimInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    order_no: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._-]+$")
    minute: int = Field(ge=0, le=744)


class BackfillInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    backfill_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._-]+$")
    new_minute: int = Field(ge=0, le=744)


class CycleSummary(BaseModel):
    cycle_id: str
    curve_run_id: UUID
    covered_minutes: list[int]
    created_at: datetime
    updated_at: datetime


class CycleDetail(CycleSummary):
    feasible_offsets: dict[str, int] | None
    sync_ranges: list[dict[str, int]]
    occupied_minutes: list[int]
    order_count: int
    backfill_count: int


class BackfillResult(BaseModel):
    backfill_id: str
    new_minute: int
    status: str
    order_no: str | None
    adjudication: dict[str, Any]


class BackfillItem(BaseModel):
    backfill_id: str
    new_minute: int
    status: str
    order_no: str | None
    adjudication: dict[str, Any]


class OrderItem(BaseModel):
    order_no: str
    cycle_id: str
    source: str
    status: str
    curve_run_id: UUID
    new_minute: int | None
    occupied_minutes: list[int]
    offset_basis: dict[str, Any] | None
    backfill_id: str | None
    claimed_by: UUID | None
    claimed_at: datetime | None
    lineage: list[dict[str, Any]]
