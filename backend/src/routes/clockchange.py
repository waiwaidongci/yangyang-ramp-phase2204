from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query

from src.cache import write_allowed
from src.enums import Role
from src.principal import current_user, require
from src.schemas.clockchange import (
    BackfillInput,
    BackfillItem,
    BackfillResult,
    CycleCreate,
    CycleDetail,
    CycleSummary,
    LegacyClaimInput,
    OrderItem,
    SyncInput,
)
from src.services import clockchange


router = APIRouter(tags=["Clock change orders"])


def _writable(user):
    if not write_allowed(f"clock:{user['id']}", 30):
        from src.errors import Problem
        raise Problem(429, "clock_limited", "换钟写操作配额已达上限。")


@router.post("/clock-cycles", response_model=CycleSummary, status_code=201)
def create_cycle(data: CycleCreate, user=Depends(require(Role.ANALYST))):
    _writable(user)
    return clockchange.create_cycle(data.cycle_id, data.curve_run_id, user["id"])


@router.get("/clock-cycles", response_model=list[CycleSummary])
def list_cycles(
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    offset: Annotated[int, Query(ge=0)] = 0,
    _user=Depends(current_user),
):
    return clockchange.list_cycles(limit, offset)


@router.get("/clock-cycles/{cycle_id}", response_model=CycleDetail)
def cycle_view(cycle_id: str, _user=Depends(current_user)):
    return clockchange.cycle_view(cycle_id)


@router.post("/clock-cycles/{cycle_id}/syncs", response_model=CycleDetail, status_code=201)
def record_sync(cycle_id: str, data: SyncInput, user=Depends(require(Role.ANALYST))):
    _writable(user)
    return clockchange.record_sync(cycle_id, data.lower_offset, data.upper_offset, user["id"])


@router.post("/clock-cycles/{cycle_id}/legacy-claims", response_model=OrderItem,
             status_code=201)
def import_legacy(cycle_id: str, data: LegacyClaimInput,
                  user=Depends(require(Role.ANALYST))):
    _writable(user)
    return clockchange.import_legacy(cycle_id, data.order_no, data.minute, user["id"])


@router.post("/clock-cycles/{cycle_id}/backfills", response_model=BackfillResult,
             status_code=201)
def post_backfill(cycle_id: str, data: BackfillInput,
                  user=Depends(require(Role.ANALYST))):
    _writable(user)
    return clockchange.post_backfill(cycle_id, data.backfill_id, data.new_minute, user["id"])


@router.get("/clock-cycles/{cycle_id}/backfills", response_model=list[BackfillItem])
def list_backfills(cycle_id: str, _user=Depends(current_user)):
    return clockchange.list_backfills(cycle_id)


@router.post("/clock-cycles/{cycle_id}/orders/{order_no}/claim", response_model=OrderItem)
def claim_order(cycle_id: str, order_no: str, user=Depends(require(Role.REVIEWER))):
    _writable(user)
    return clockchange.claim_order(cycle_id, order_no, user["id"])


@router.get("/clock-cycles/{cycle_id}/orders/{order_no}", response_model=OrderItem)
def read_order(cycle_id: str, order_no: str, _user=Depends(current_user)):
    return clockchange.read_order(cycle_id, order_no)


@router.get("/clock-cycles/{cycle_id}/orders", response_model=list[OrderItem])
def list_orders(
    cycle_id: str,
    status: Annotated[str | None, Query(pattern="^(released|claimed)$")] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    offset: Annotated[int, Query(ge=0)] = 0,
    _user=Depends(current_user),
):
    return clockchange.list_orders(cycle_id, status, limit, offset)
