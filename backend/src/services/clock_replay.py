"""从已落账的库内行重放出内存账本，保证领域判定只有一份实现。

服务层在每个写事务里先锁潮次行、读出全部事实，调用 :func:`replay` 重建
:class:`~src.domain.ledger.ClockLedger`，施加新操作后再把差异落回库。这样所有
偏移/占用/放单判定都复用同一套领域代码，SQL 只负责持久化。
"""
from src.domain.clockchange import BackfillStatus, OrderStatus, OffsetRange
from src.domain.ledger import ClockLedger


def replay(cycle, syncs, backfills, orders):
    """根据库内事实确定性地重建一个潮次的账本状态。

    参数均为普通 dict（psycopg dict_row 或测试夹具均可），时间戳不参与判定，
    因此无需注入时钟，回放结果与原落账过程一致。
    """
    ledger = ClockLedger()
    ledger.register_cycle(
        cycle["cycle_id"], str(cycle["curve_run_id"]),
        frozenset(cycle["covered_minutes"]),
    )
    state = ledger._cycle(cycle["cycle_id"])  # noqa: SLF001 - 同包回放

    # 对钟范围按落账顺序回放，重建可行偏移交集。
    for sync in sorted(syncs, key=lambda r: r["id"]):
        rng = OffsetRange(sync["lower_offset"], sync["upper_offset"])
        state.sync_ranges.append(rng)
    from src.domain.clockchange import intersect_ranges
    state.feasible = intersect_ranges(state.sync_ranges)

    # 单据（含旧钟复查与放单）按 order_no 回放，重建占用集合与状态。
    for row in sorted(orders, key=lambda r: r["order_no"]):
        state.orders[row["order_no"]] = _replay_order(cycle["cycle_id"],
                                                      str(row["curve_run_id"]), row)

    # 补录按落账顺序回放，状态以库内最新值为准，order_no 与单据对齐。
    for row in sorted(backfills, key=lambda r: r["id"]):
        state.backfills[row["backfill_id"]] = _replay_backfill(row)

    return ledger


def _iso(value):
    """库内行可能是 datetime（PG）或 ISO 字符串（内存仓库），统一成字符串。"""
    if value is None:
        return None
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


def _replay_order(cycle_id, curve_ref, row):
    from src.domain.clockchange import Order
    return Order(
        order_no=row["order_no"], cycle_id=cycle_id, source=row["source"],
        curve_ref=curve_ref, new_minute=row["new_minute"],
        occupied_minutes=tuple(row["occupied_minutes"]),
        status=OrderStatus(row["status"]), offset_basis=row["offset_basis"],
        backfill_id=row["backfill_id"],
        claimed_by=str(row["claimed_by"]) if row.get("claimed_by") else None,
        claimed_at=_iso(row.get("claimed_at")),
        lineage=list(row["lineage"]),
    )


def _replay_backfill(row):
    from src.domain.ledger import BackfillEntry
    return BackfillEntry(
        backfill_id=row["backfill_id"], new_minute=row["new_minute"],
        status=BackfillStatus(row["status"]), adjudication=row["adjudication"],
        order_no=row["order_no"],
        posted_at=_iso(row.get("posted_at")),
        updated_at=_iso(row.get("updated_at")),
    )
