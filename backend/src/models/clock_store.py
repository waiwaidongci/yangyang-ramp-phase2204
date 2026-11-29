"""换钟账本的存储仓库。

两个实现共用同一接口，使服务编排逻辑不依赖具体存储：

- :class:`MemoryClockStore`：进程内事实表，用于无数据库单测；
- :class:`PostgresClockStore`：PostgreSQL，事务内对潮次行加锁串行化写操作。

服务层每次写操作都走“锁行 -> 读事实 -> replay 重建账本 -> 施加操作 -> 落差异”，
领域判定始终只有 :mod:`src.domain` 一份实现。
"""
import threading
from datetime import datetime, timezone
from uuid import uuid4


def _now():
    return datetime.now(timezone.utc)


class MemoryClockStore:
    """线程安全的内存事实仓库；接口与 PostgresClockStore 对齐。"""

    def __init__(self):
        self._lock = threading.RLock()
        self.reset()

    def reset(self):
        """清空全部事实（测试隔离用）。"""
        with self._lock:
            self.cycles = {}
            self.syncs = []
            self.backfills = {}
            self.orders = {}
            self.events = []

    def create_cycle(self, cycle_id, curve_run_id, covered_minutes, actor_id):
        with self._lock:
            if cycle_id in self.cycles:
                raise _Conflict("cycle_exists", "潮次已登记。")
            self.cycles[cycle_id] = {
                "cycle_id": cycle_id, "curve_run_id": curve_run_id,
                "covered_minutes": sorted(covered_minutes),
                "created_by": actor_id, "created_at": _now(), "updated_at": _now(),
            }
            return dict(self.cycles[cycle_id])

    def load_cycle(self, cycle_id, lock=False):
        with self._lock:
            cycle = self.cycles.get(cycle_id)
            return None if cycle is None else dict(cycle)

    def load_facts(self, cycle_id):
        with self._lock:
            if cycle_id not in self.cycles:
                return None
            return (
                dict(self.cycles[cycle_id]),
                [dict(r) for r in self.syncs if r["cycle_id"] == cycle_id],
                [dict(r) for r in self.backfills.values() if r["cycle_id"] == cycle_id],
                [dict(r) for r in self.orders.values() if r["cycle_id"] == cycle_id],
            )

    def persist(self, cycle_id, syncs=(), backfill_upserts=(), order_upserts=(),
                removed_order_nos=(), events=()):
        with self._lock:
            self.cycles[cycle_id]["updated_at"] = _now()
            for sync in syncs:
                row = {"id": (max((r["id"] for r in self.syncs), default=0) + 1),
                       "cycle_id": cycle_id, **sync}
                self.syncs.append(row)
            for key, row in backfill_upserts:
                existing = self.backfills.get(key)
                if existing is None:
                    self.backfills[key] = {"id": (max(
                        (r["id"] for r in self.backfills.values()), default=0) + 1),
                        "cycle_id": cycle_id, "posted_at": _now(),
                        "updated_at": _now(), **row}
                else:
                    existing.update(row)
                    existing["updated_at"] = _now()
            for order_no in removed_order_nos:
                self.orders.pop((cycle_id, order_no), None)
            for order_no, row in order_upserts:
                key = (cycle_id, order_no)
                if key not in self.orders:
                    self.orders[key] = {"order_no": order_no, "cycle_id": cycle_id,
                                        "created_at": _now(), **row}
                else:
                    self.orders[key].update(row)
            for seq, event, payload in events:
                self.events.append({"id": (max((r["id"] for r in self.events), default=0) + 1),
                                    "cycle_id": cycle_id, "seq": seq,
                                    "event": event, "payload": payload, "created_at": _now()})

    # ---- 只读查询 -----------------------------------------------------
    def get_order(self, cycle_id, order_no):
        with self._lock:
            row = self.orders.get((cycle_id, order_no))
            return None if row is None else dict(row)

    def list_orders(self, cycle_id, status=None):
        with self._lock:
            rows = [dict(r) for r in self.orders.values() if r["cycle_id"] == cycle_id]
            if status:
                rows = [r for r in rows if r["status"] == status]
            return sorted(rows, key=lambda r: r["order_no"])

    def list_backfills(self, cycle_id):
        with self._lock:
            return [dict(r) for r in self.backfills.values()
                    if r["cycle_id"] == cycle_id]

    def list_cycles(self, limit, offset):
        with self._lock:
            rows = sorted(self.cycles.values(),
                          key=lambda c: c["created_at"], reverse=True)
            return [dict(c) for c in rows[offset:offset + limit]]


class _Conflict(Exception):
    def __init__(self, code, detail):
        self.code = code
        self.detail = detail
