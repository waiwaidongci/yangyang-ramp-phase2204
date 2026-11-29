"""换钟放单的内存事务账本。

服务层在每个数据库事务开始时对潮次行加锁（``SELECT ... FOR UPDATE``），同一潮次
的补录、对钟、领单被串行化；本类用每潮次一把锁复刻这一并发口径，使领域规则可以
脱离数据库单测。落账结论只取决于进入临界区那一刻的可行偏移集合与占用分钟集合。
"""
import copy
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone

from src.domain.clockchange import (
    BackfillStatus,
    FeasibleOffsets,
    OffsetRange,
    Order,
    OrderStatus,
    adjudicate,
    initial_offsets,
    intersect_ranges,
    validate_minute,
)


class LedgerError(ValueError):
    """规则拒绝的落账请求，由服务层映射为 409/404 等 Problem。"""


def _now():
    return datetime.now(timezone.utc).isoformat()


@dataclass
class BackfillEntry:
    backfill_id: str
    new_minute: int
    status: BackfillStatus
    adjudication: dict
    order_no: str | None = None
    posted_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)


@dataclass
class CycleState:
    cycle_id: str
    curve_ref: str
    covered_minutes: frozenset
    sync_ranges: list = field(default_factory=list)
    feasible: FeasibleOffsets = field(default_factory=initial_offsets)
    orders: dict = field(default_factory=dict)        # order_no -> Order
    backfills: dict = field(default_factory=dict)     # backfill_id -> BackfillEntry
    events: list = field(default_factory=list)
    sequence: int = 0
    lock: threading.RLock = field(default_factory=threading.RLock)

    def __deepcopy__(self, memo):
        # 锁不可拷贝；快照用于差异比对，给副本一把新锁即可。
        clone = CycleState.__new__(CycleState)
        memo[id(self)] = clone
        for name in self.__dataclass_fields__:
            value = getattr(self, name)
            setattr(clone, name, threading.RLock() if name == "lock"
                    else copy.deepcopy(value, memo))
        return clone


class ClockLedger:
    """进程内账本；生产环境由 PostgreSQL 行锁承担同等串行化保证。"""

    def __init__(self):
        self._cycles = {}
        self._registry_lock = threading.Lock()

    # ---- 潮次与原量程 -------------------------------------------------
    def register_cycle(self, cycle_id, curve_ref, covered_minutes):
        with self._registry_lock:
            if cycle_id in self._cycles:
                raise LedgerError("潮次已登记。")
            covered = frozenset(validate_minute(m) for m in covered_minutes)
            state = CycleState(cycle_id=cycle_id, curve_ref=curve_ref, covered_minutes=covered)
            state.events.append({"at": _now(), "event": "cycle.registered",
                                 "curve_ref": curve_ref, "covered_minutes": sorted(covered)})
            self._cycles[cycle_id] = state
            return state

    def _cycle(self, cycle_id):
        try:
            return self._cycles[cycle_id]
        except KeyError:
            raise LedgerError("潮次不存在。") from None

    def _occupied(self, state, exclude_order=None):
        minutes = set()
        for order in state.orders.values():
            if order.order_no != exclude_order:
                minutes.update(order.occupied_minutes)
        return minutes

    def _next_order_no(self, state):
        state.sequence += 1
        return f"{state.cycle_id}-O{state.sequence:04d}"

    # ---- 迟到对钟记录 -------------------------------------------------
    def record_sync(self, cycle_id, offset_range: OffsetRange, actor=None):
        state = self._cycle(cycle_id)
        with state.lock:
            state.sync_ranges.append(offset_range)
            state.feasible = intersect_ranges(state.sync_ranges)
            state.events.append({
                "at": _now(), "event": "sync.recorded", "actor": actor,
                "range": offset_range.bounded(),
                "feasible": None if state.feasible.empty else state.feasible.as_range(),
            })
            self._revisit_pending(state, trigger="sync.recorded")
            return state.feasible

    # ---- 旧钟已领复查导入（照做、占住原分钟） --------------------------
    def import_legacy_claim(self, cycle_id, order_no, minute, actor=None):
        state = self._cycle(cycle_id)
        with state.lock:
            validate_minute(minute)
            if order_no in state.orders:
                return state.orders[order_no]      # 幂等导入
            order = Order(
                order_no=order_no, cycle_id=cycle_id, source="legacy",
                curve_ref=state.curve_ref, new_minute=None,
                occupied_minutes=(minute,), status=OrderStatus.CLAIMED,
                offset_basis=None, backfill_id=None,
                claimed_by=actor, claimed_at=_now(),
                lineage=[{"at": _now(), "event": "legacy.claim.imported",
                          "actor": actor, "minute": minute}],
            )
            state.orders[order_no] = order
            state.events.append({"at": _now(), "event": "legacy.claim.imported",
                                 "actor": actor, "order_no": order_no, "minute": minute})
            self._revisit_pending(state, trigger="legacy.claim.imported")
            return order

    # ---- 新钟补录落账 -------------------------------------------------
    def post_backfill(self, cycle_id, backfill_id, new_minute, actor=None):
        state = self._cycle(cycle_id)
        with state.lock:
            if backfill_id in state.backfills:
                raise LedgerError("补录已落账，请勿重复提交。")
            validate_minute(new_minute)
            result = adjudicate(new_minute, state.feasible,
                                state.covered_minutes, self._occupied(state))
            entry = self._store_backfill(state, backfill_id, new_minute, result, actor)
            state.events.append({"at": _now(), "event": "backfill.posted", "actor": actor,
                                 "backfill_id": backfill_id, "new_minute": new_minute,
                                 "status": result.status.value, "order_no": entry.order_no})
            return entry

    def _store_backfill(self, state, backfill_id, new_minute, result, actor=None):
        order_no = None
        if result.status == BackfillStatus.RELEASED:
            order_no = self._next_order_no(state)
            order = Order(
                order_no=order_no, cycle_id=state.cycle_id, source="backfill",
                curve_ref=state.curve_ref, new_minute=new_minute,
                occupied_minutes=tuple(result.candidate_minutes),
                status=OrderStatus.RELEASED,
                offset_basis=result.feasible.as_range(),
                backfill_id=backfill_id,
                lineage=[{"at": _now(), "event": "order.released", "actor": actor,
                          "feasible_offsets": result.feasible.as_range(),
                          "candidate_minutes": list(result.candidate_minutes),
                          "per_offset": list(result.per_offset)}],
            )
            state.orders[order_no] = order
        entry = BackfillEntry(
            backfill_id=backfill_id, new_minute=new_minute,
            status=result.status, adjudication=result.details(), order_no=order_no,
        )
        state.backfills[backfill_id] = entry
        return entry

    def _withdraw_order(self, state, order, entry, result, trigger, actor=None):
        """偏移收窄/无解或占用变化使原放单失效：撤单、释放预留分钟、补录回挂。"""
        del state.orders[order.order_no]
        if entry is not None:
            entry.order_no = None
            entry.status = result.status
            entry.adjudication = result.details()
            entry.updated_at = _now()
        state.events.append({"at": _now(), "event": "order.withdrawn", "actor": actor,
                             "trigger": trigger, "order_no": order.order_no,
                             "backfill_id": order.backfill_id, "status": result.status.value,
                             "reason": result.reason})

    def _revisit_pending(self, state, trigger):
        """对钟收窄或占用变化后，重判挂起补录并复核已放单。

        可行偏移随对钟记录单调收窄、占用分钟单调增加，因此：
        - 挂起补录可能变为可放单；
        - 已放单可能因偏移无解、判定分歧或新占用而失效，必须撤单回挂。
        """
        for backfill_id, entry in list(state.backfills.items()):
            result = adjudicate(entry.new_minute, state.feasible,
                                state.covered_minutes,
                                self._occupied(state, exclude_order=entry.order_no))
            existing = state.orders.get(entry.order_no) if entry.order_no else None
            if existing is not None:
                # 已放单：落账依据不再成立则撤回，单号不复用。
                if result.status != BackfillStatus.RELEASED:
                    self._withdraw_order(state, existing, entry, result, trigger)
                continue
            if entry.status != BackfillStatus.SUSPENDED:
                # 无单且非挂起（in_range/conflict）：偏移只收窄、占用只增加，结论不会反转。
                continue
            entry.status = result.status
            entry.adjudication = result.details()
            entry.updated_at = _now()
            state.events.append({"at": _now(), "event": "backfill.revisited",
                                 "trigger": trigger, "backfill_id": backfill_id,
                                 "status": result.status.value})
            if result.status == BackfillStatus.RELEASED and entry.order_no is None:
                order_no = self._next_order_no(state)
                order = Order(
                    order_no=order_no, cycle_id=state.cycle_id, source="backfill",
                    curve_ref=state.curve_ref, new_minute=entry.new_minute,
                    occupied_minutes=tuple(result.candidate_minutes),
                    status=OrderStatus.RELEASED,
                    offset_basis=result.feasible.as_range(),
                    backfill_id=backfill_id,
                    lineage=[{"at": _now(), "event": "order.released_after_revisit",
                              "trigger": trigger,
                              "feasible_offsets": result.feasible.as_range(),
                              "candidate_minutes": list(result.candidate_minutes),
                              "per_offset": list(result.per_offset)}],
                )
                state.orders[order_no] = order
                entry.order_no = order_no

    # ---- 领单：按落账时的偏移与占用再校验，并固化依据快照 ---------------
    def claim_order(self, cycle_id, order_no, actor=None):
        state = self._cycle(cycle_id)
        with state.lock:
            order = state.orders.get(order_no)
            if order is None:
                raise LedgerError("单号不存在。")
            if order.status == OrderStatus.CLAIMED:
                raise LedgerError("该单已被领取。")
            # 落账瞬间按当前可行偏移与占用重新判定（排除本单已预留的分钟）。
            result = adjudicate(order.new_minute, state.feasible,
                                state.covered_minutes,
                                self._occupied(state, exclude_order=order_no))
            if result.status != BackfillStatus.RELEASED:
                # 偏移收窄或占用变化导致原结论失效：撤单挂起，释放预留分钟。
                self._withdraw_order(state, order,
                                     state.backfills.get(order.backfill_id),
                                     result, trigger="order.claim_attempt", actor=actor)
                self._revisit_pending(state, trigger="order.claim_suspended")
                raise LedgerError(f"领单时复核未通过，已挂起：{result.reason}")

            basis = {
                "at": _now(),
                "curve_ref": state.curve_ref,
                "feasible_offsets": state.feasible.as_range(),
                "occupied_minutes": sorted(self._occupied(state, exclude_order=order_no)),
                "candidate_minutes": list(order.occupied_minutes),
                "per_offset": list(result.per_offset),
            }
            order.status = OrderStatus.CLAIMED
            order.claimed_by = actor
            order.claimed_at = basis["at"]
            order.offset_basis = basis["feasible_offsets"]
            order.lineage.append({"at": basis["at"], "event": "order.claimed",
                                  "actor": actor, "basis": basis})
            state.events.append({"at": basis["at"], "event": "order.claimed",
                                 "actor": actor, "order_no": order_no})
            return order

    # ---- 回读 ---------------------------------------------------------
    def read_order(self, cycle_id, order_no):
        state = self._cycle(cycle_id)
        with state.lock:
            order = state.orders.get(order_no)
            if order is None:
                raise LedgerError("单号不存在。")
            return self._order_view(state, order)

    def list_orders(self, cycle_id, status=None):
        state = self._cycle(cycle_id)
        with state.lock:
            orders = list(state.orders.values())
            if status is not None:
                orders = [o for o in orders if o.status == status]
            return [self._order_view(state, o) for o in orders]

    def list_backfills(self, cycle_id):
        state = self._cycle(cycle_id)
        with state.lock:
            return [
                {
                    "backfill_id": e.backfill_id, "new_minute": e.new_minute,
                    "status": e.status.value, "order_no": e.order_no,
                    "adjudication": e.adjudication,
                    "posted_at": e.posted_at, "updated_at": e.updated_at,
                }
                for e in state.backfills.values()
            ]

    def cycle_view(self, cycle_id):
        state = self._cycle(cycle_id)
        with state.lock:
            return {
                "cycle_id": state.cycle_id,
                "curve_ref": state.curve_ref,
                "covered_minutes": sorted(state.covered_minutes),
                "feasible_offsets": None if state.feasible.empty else state.feasible.as_range(),
                "sync_ranges": [{"lower": low, "upper": high}
                                for low, high in (r.bounded() for r in state.sync_ranges)],
                "occupied_minutes": sorted(self._occupied(state)),
                "order_count": len(state.orders),
                "backfill_count": len(state.backfills),
            }

    def _order_view(self, state, order: Order):
        return {
            "order_no": order.order_no,
            "cycle_id": order.cycle_id,
            "source": order.source,
            "status": order.status.value,
            "curve_ref": order.curve_ref,
            "new_minute": order.new_minute,
            "occupied_minutes": list(order.occupied_minutes),
            "offset_basis": order.offset_basis,
            "backfill_id": order.backfill_id,
            "claimed_by": order.claimed_by,
            "claimed_at": order.claimed_at,
            "lineage": order.lineage,
        }
