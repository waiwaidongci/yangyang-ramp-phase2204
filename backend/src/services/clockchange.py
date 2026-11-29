"""换钟放单服务编排：事务锁潮次 -> 回放账本 -> 施加操作 -> 差异落库。

偏移、占用、放单/挂起判定全部来自 :mod:`src.domain`；本模块只负责存储适配、
并发口径（潮次行锁）、审计与按单号回读。
"""
import copy

from src.database import pool
from src.domain.clockchange import OffsetRange
from src.domain.ledger import ClockLedger, LedgerError
from src.enums import RunState, Verdict
from src.errors import Problem
from src.models import audit
from src.models.clock_pg import PostgresClockStore
from src.models.clock_store import MemoryClockStore
from src.models import runs as runs_model
from src.services.clock_replay import replay


# 测试或无数据库场景可注入内存仓库；生产默认走 PostgreSQL。
_memory_store = MemoryClockStore()
_USE_MEMORY = False


def use_memory_store(enabled: bool):
    global _USE_MEMORY
    _USE_MEMORY = enabled


class _Tx:
    """统一内存/PG 两种后端的事务上下文。"""

    def __init__(self):
        self.pg_conn = None
        self.store = None

    def __enter__(self):
        if _USE_MEMORY:
            self.store = _memory_store
            return self.store, None
        self.pg_conn = pool.connection().__enter__()
        self.store = PostgresClockStore(self.pg_conn)
        return self.store, self.pg_conn

    def __exit__(self, exc_type, *rest):
        if self.pg_conn is not None:
            return self.pg_conn.__exit__(exc_type, *rest)
        return None


def _load_ledger(store, cycle_id):
    facts = store.load_facts(cycle_id)
    if facts is None:
        raise Problem(404, "cycle_missing", "换钟潮次不存在。")
    return replay(*facts)


def _snapshot(ledger, cycle_id):
    """施加操作前对潮次状态做深拷贝，供差异比对（账本会原地修改状态）。"""
    return copy.deepcopy(ledger._cycle(cycle_id))  # noqa: SLF001


def _backfill_row(cycle_state, backfill_id):
    entry = cycle_state.backfills[backfill_id]
    return {
        "backfill_id": backfill_id,
        "new_minute": entry.new_minute,
        "status": entry.status.value,
        "adjudication": entry.adjudication,
        "order_no": entry.order_no,
    }


def _order_row(cycle_state, order_no):
    order = cycle_state.orders[order_no]
    return {
        "source": order.source,
        "curve_run_id": _uuid(order.curve_ref),
        "new_minute": order.new_minute,
        "occupied_minutes": list(order.occupied_minutes),
        "status": order.status.value,
        "offset_basis": order.offset_basis,
        "backfill_id": order.backfill_id,
        "claimed_by": _uuid(order.claimed_by),
        "claimed_at": order.claimed_at,
        "lineage": order.lineage,
    }


def _uuid(value):
    if value is None:
        return None
    from uuid import UUID
    return value if isinstance(value, UUID) else UUID(value)


def _diff_and_persist(store, conn, cycle_id, before, ledger, actor_id, audit_action):
    state = ledger._cycle(cycle_id)  # noqa: SLF001 - 同服务内取快照
    # 对钟范围增量
    syncs = [
        {"lower_offset": r.lower, "upper_offset": r.upper,
         "actor_id": _uuid(actor_id)}
        for r in state.sync_ranges[len(before.sync_ranges):]
    ]
    # 补录：新增或状态/单号变化
    backfill_upserts = []
    for backfill_id, entry in state.backfills.items():
        previous = before.backfills.get(backfill_id)
        if previous is None or (previous.status != entry.status
                                or previous.order_no != entry.order_no):
            backfill_upserts.append((backfill_id, _backfill_row(state, backfill_id)))
    # 单据：删除被撤回的，新增/更新其余
    removed = [no for no in before.orders if no not in state.orders]
    order_upserts = [
        (no, _order_row(state, no))
        for no, order in state.orders.items()
        if no not in before.orders
        or before.orders[no].status != order.status
        or before.orders[no].occupied_minutes != list(order.occupied_minutes)
    ]
    events = [(len(before.events) + i, ev["event"], ev)
              for i, ev in enumerate(state.events[len(before.events):])]
    store.persist(cycle_id, syncs=syncs, backfill_upserts=backfill_upserts,
                  order_upserts=order_upserts, removed_order_nos=removed, events=events)
    if conn is not None and audit_action:
        audit.record(conn, actor_id, audit_action, cycle_id,
                     {"syncs": len(syncs), "orders": len(order_upserts),
                      "removed": len(removed), "backfills": len(backfill_upserts)})


def _fail(error):
    if isinstance(error, LedgerError):
        return Problem(409, "clock_rule_rejected", str(error))
    return error


# ---- 潮次登记：绑定一条已获批曲线，原量程取曲线观测分钟 --------------------
def create_cycle(cycle_id, curve_run_id, actor_id):
    with _Tx() as (store, conn):
        run = _require_approved_run(store, conn, curve_run_id)
        covered = sorted({r["tide_minute"] for r in run["report"]["artifact"]["records"]})
        try:
            cycle = store.create_cycle(cycle_id, curve_run_id, covered, actor_id)
        except Problem:
            raise
        ledger = ClockLedger()
        ledger.register_cycle(cycle_id, str(curve_run_id), frozenset(covered))
        state = ledger._cycle(cycle_id)  # noqa: SLF001
        store.persist(cycle_id, events=[(1, "cycle.registered", state.events[0])])
        if conn is not None:
            audit.record(conn, actor_id, "clock.cycle_created", cycle_id,
                         {"curve_run_id": str(curve_run_id), "covered": len(covered)})
        return _cycle_view(store, cycle_id)


def _require_approved_run(store, conn, run_id):
    if conn is None:
        # 内存后端无 run 表，调用方（测试）不依赖该路径。
        raise Problem(503, "memory_store_no_runs", "内存仓库不绑定曲线运行。")
    run = runs_model.retrieve(conn, run_id)
    if run is None:
        raise Problem(404, "run_missing", "曲线运行不存在。")
    if run["state"] != RunState.SUCCEEDED:
        raise Problem(409, "curve_not_approved", "只能绑定成功完成的曲线运行。")
    review = conn.execute("SELECT 1 FROM reviews WHERE run_id=%s AND verdict=%s",
                          (run_id, Verdict.APPROVE.value)).fetchone()
    if review is None:
        raise Problem(409, "curve_not_approved", "获批曲线仍认旧钟，需先审核通过该运行。")
    return run


# ---- 迟到对钟记录 --------------------------------------------------------
def record_sync(cycle_id, lower, upper, actor_id):
    with _Tx() as (store, conn):
        ledger = _load_ledger(store, cycle_id)
        before = _snapshot(ledger, cycle_id)
        try:
            ledger.record_sync(cycle_id, OffsetRange(lower, upper), actor=str(actor_id))
        except LedgerError as error:
            raise _fail(error) from None
        _diff_and_persist(store, conn, cycle_id, before, ledger, actor_id,
                          "clock.sync_recorded")
        return _cycle_view(store, cycle_id)


# ---- 旧钟已领复查导入 ----------------------------------------------------
def import_legacy(cycle_id, order_no, minute, actor_id):
    with _Tx() as (store, conn):
        ledger = _load_ledger(store, cycle_id)
        before = _snapshot(ledger, cycle_id)
        try:
            ledger.import_legacy_claim(cycle_id, order_no, minute, actor=str(actor_id))
        except LedgerError as error:
            raise _fail(error) from None
        _diff_and_persist(store, conn, cycle_id, before, ledger, actor_id,
                          "clock.legacy_imported")
        row = store.get_order(cycle_id, order_no)
        return _order_public(row)


# ---- 新钟补录落账 --------------------------------------------------------
def post_backfill(cycle_id, backfill_id, new_minute, actor_id):
    with _Tx() as (store, conn):
        ledger = _load_ledger(store, cycle_id)
        before = _snapshot(ledger, cycle_id)
        try:
            entry = ledger.post_backfill(cycle_id, backfill_id, new_minute,
                                         actor=str(actor_id))
        except LedgerError as error:
            raise _fail(error) from None
        _diff_and_persist(store, conn, cycle_id, before, ledger, actor_id,
                          "clock.backfill_posted")
        return {
            "backfill_id": entry.backfill_id,
            "new_minute": entry.new_minute,
            "status": entry.status.value,
            "order_no": entry.order_no,
            "adjudication": entry.adjudication,
        }


# ---- 领单：落账时再校验并固化曲线/偏移依据 -------------------------------
def claim_order(cycle_id, order_no, actor_id):
    with _Tx() as (store, conn):
        ledger = _load_ledger(store, cycle_id)
        before = _snapshot(ledger, cycle_id)
        try:
            ledger.claim_order(cycle_id, order_no, actor=str(actor_id))
        except LedgerError as error:
            # 即便撤单挂起也要把差异落库，再向调用方报冲突。
            _diff_and_persist(store, conn, cycle_id, before, ledger, actor_id,
                              "clock.claim_suspended")
            raise _fail(error) from None
        _diff_and_persist(store, conn, cycle_id, before, ledger, actor_id,
                          "clock.order_claimed")
        row = store.get_order(cycle_id, order_no)
        return _order_public(row)

# ---- 回读 ----------------------------------------------------------------
def read_order(cycle_id, order_no):
    with _Tx() as (store, _conn):
        row = store.get_order(cycle_id, order_no)
        if row is None:
            raise Problem(404, "order_missing", "单号不存在或已被撤回。")
        return _order_public(row)


def list_orders(cycle_id, status=None, limit=50, offset=0):
    with _Tx() as (store, _conn):
        rows = store.list_orders(cycle_id, status)
        return [_order_public(r) for r in rows[offset:offset + limit]]


def list_backfills(cycle_id):
    with _Tx() as (store, _conn):
        return [
            {
                "backfill_id": r["backfill_id"], "new_minute": r["new_minute"],
                "status": r["status"], "order_no": r["order_no"],
                "adjudication": r["adjudication"],
            }
            for r in store.list_backfills(cycle_id)
        ]


def cycle_view(cycle_id):
    with _Tx() as (store, _conn):
        return _cycle_view(store, cycle_id)


def list_cycles(limit, offset):
    with _Tx() as (store, _conn):
        return [_cycle_summary(c) for c in store.list_cycles(limit, offset)]


def _cycle_view(store, cycle_id):
    facts = store.load_facts(cycle_id)
    if facts is None:
        raise Problem(404, "cycle_missing", "换钟潮次不存在。")
    cycle, _syncs, _backfills, orders = facts
    occupied = sorted({m for row in orders for m in row["occupied_minutes"]})
    ledger = replay(*facts)
    view = ledger.cycle_view(cycle_id)
    return {
        **_cycle_summary(cycle),
        "feasible_offsets": view["feasible_offsets"],
        "sync_ranges": view["sync_ranges"],
        "occupied_minutes": occupied,
        "order_count": view["order_count"],
        "backfill_count": view["backfill_count"],
    }


def _cycle_summary(cycle):
    return {
        "cycle_id": cycle["cycle_id"],
        "curve_run_id": str(cycle["curve_run_id"]),
        "covered_minutes": list(cycle["covered_minutes"]),
        "created_at": cycle["created_at"],
        "updated_at": cycle["updated_at"],
    }


def _order_public(row):
    return {
        "order_no": row["order_no"],
        "cycle_id": row["cycle_id"],
        "source": row["source"],
        "status": row["status"],
        "curve_run_id": str(row["curve_run_id"]),
        "new_minute": row["new_minute"],
        "occupied_minutes": list(row["occupied_minutes"]),
        "offset_basis": row["offset_basis"],
        "backfill_id": row["backfill_id"],
        "claimed_by": str(row["claimed_by"]) if row.get("claimed_by") else None,
        "claimed_at": row["claimed_at"].isoformat()
        if hasattr(row.get("claimed_at"), "isoformat") else row.get("claimed_at"),
        "lineage": row["lineage"],
    }
