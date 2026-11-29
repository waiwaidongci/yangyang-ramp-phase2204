"""换钟放单规则的单元测试：逐条对应换钟放单约定。

运行：backend/ 目录下  python -m pytest tests/test_clockchange.py -q
"""
import threading

import pytest

from src.domain.clockchange import (
    BackfillStatus,
    FeasibleOffsets,
    OFFSET_MAX,
    OFFSET_MIN,
    OffsetRange,
    OffsetVerdict,
    OrderStatus,
    PERIOD_MINUTES,
    adjudicate,
    initial_offsets,
    intersect_ranges,
    judge_offset,
    wrap_minute,
)
from src.domain.ledger import ClockLedger, LedgerError


# ---- 纯函数：回绕与范围交集 ---------------------------------------------
def test_wrap_minute_joins_cycle_seam():
    assert wrap_minute(0) == 0
    assert wrap_minute(744) == 744
    # 跨潮首尾回绕：745 分钟一个周期
    assert wrap_minute(745) == 0
    assert wrap_minute(746) == 1
    assert wrap_minute(-1) == 744
    assert wrap_minute(-745) == 0


def test_intersect_ranges_combines_late_sync_records():
    feasible = intersect_ranges([OffsetRange(-10, 10), OffsetRange(2, 20), OffsetRange(None, 8)])
    assert (feasible.lower, feasible.upper) == (2, 8)
    assert feasible.values() == tuple(range(2, 9))


def test_intersect_ranges_empty_when_no_solution():
    feasible = intersect_ranges([OffsetRange(0, 5), OffsetRange(6, 10)])
    assert feasible.empty
    assert feasible.values() == ()


def test_initial_offsets_cover_full_period():
    assert initial_offsets() == FeasibleOffsets(OFFSET_MIN, OFFSET_MAX)
    assert len(initial_offsets().values()) == 2 * PERIOD_MINUTES - 1


def test_invalid_range_rejected():
    with pytest.raises(ValueError):
        OffsetRange(5, 4)


# ---- 单偏移三态判定 ------------------------------------------------------
def test_judge_offset_in_range_uses_unwrapped_shift():
    covered = {100, 101, 102}
    # 新钟 100 + 偏移 2 = 102，落在原量程内（不回绕判断量程）
    verdict, target, shifted = judge_offset(100, 2, covered, set())
    assert verdict == OffsetVerdict.IN_RANGE and target == 102 and shifted == 102


def test_judge_offset_wraps_around_seam_for_target():
    covered = {0, 1}
    occupied = {2}
    # 744 + 3 = 747 超原量程，回绕到 2，已被领走
    verdict, target, shifted = judge_offset(744, 3, covered, occupied)
    assert verdict == OffsetVerdict.BLOCKED and target == 2 and shifted == 747
    # 744 + 2 = 746 回绕到 1，但 746 本身不在 covered，covered 只有 0、1 是回绕目标
    verdict2, target2, _ = judge_offset(744, 2, {1}, set())
    assert verdict2 == OffsetVerdict.RELEASABLE and target2 == 1


def test_judge_offset_releasable():
    verdict, target, _ = judge_offset(500, 30, {0, 1, 2}, set())
    assert verdict == OffsetVerdict.RELEASABLE and target == 530


# ---- 补录综合判定 --------------------------------------------------------
def test_release_only_when_all_offsets_out_of_range_and_unclaimed():
    feasible = FeasibleOffsets(10, 12)
    # 新钟 700：710..712 都不在 covered={0..600}，回绕目标也未被领
    result = adjudicate(700, feasible, set(range(601)), set())
    assert result.status == BackfillStatus.RELEASED
    assert result.candidate_minutes == (710, 711, 712)


def test_suspended_when_one_offset_lands_in_range():
    # covered 延伸到 711：偏移 10、11 在量程内，偏移 12 超出 -> 分歧挂起
    result = adjudicate(700, FeasibleOffsets(10, 12), set(range(712)), set())
    assert result.status == BackfillStatus.SUSPENDED
    assert "分歧" in result.reason


def test_in_range_when_every_offset_covered():
    result = adjudicate(100, FeasibleOffsets(-2, 2), set(range(50, 150)), set())
    assert result.status == BackfillStatus.IN_RANGE


def test_conflict_when_every_target_occupied():
    feasible = FeasibleOffsets(10, 12)
    occupied = {710, 711, 712}
    result = adjudicate(700, feasible, set(range(601)), occupied)
    assert result.status == BackfillStatus.CONFLICT


def test_suspended_on_split_release_vs_blocked():
    feasible = FeasibleOffsets(10, 12)
    # 只占 712：偏移 10、11 可放，偏移 12 被挡 -> 分歧挂起
    result = adjudicate(700, feasible, set(range(601)), {712})
    assert result.status == BackfillStatus.SUSPENDED


def test_suspended_when_feasible_empty():
    result = adjudicate(10, FeasibleOffsets(5, 4), {0}, set())
    assert result.status == BackfillStatus.SUSPENDED
    assert "无解" in result.reason


def test_wraparound_release_across_seam():
    # 新钟 740，偏移 8..9 -> 748、749 回绕到 3、4；原量程只覆盖 10..700
    feasible = FeasibleOffsets(8, 9)
    result = adjudicate(740, feasible, set(range(10, 701)), set())
    assert result.status == BackfillStatus.RELEASED
    assert result.candidate_minutes == (3, 4)


# ---- 账本：潮次、对钟、旧钟复查、补录、领单 ------------------------------
def _ledger_with_cycle(covered=frozenset(range(100, 200))):
    ledger = ClockLedger()
    ledger.register_cycle("C1", "run-approved-1", covered)
    return ledger


def test_legacy_claim_keeps_original_minute():
    # 旧钟已领复查照做：导入即 claimed，且占住原分钟
    ledger = _ledger_with_cycle()
    order = ledger.import_legacy_claim("C1", "LEG-1", 150)
    assert order.status == OrderStatus.CLAIMED
    assert order.occupied_minutes == (150,)
    view = ledger.read_order("C1", "LEG-1")
    assert view["source"] == "legacy" and view["claimed_at"] is not None
    # 幂等重复导入不报错、不新建
    again = ledger.import_legacy_claim("C1", "LEG-1", 150)
    assert again.order_no == "LEG-1"
    assert len(ledger.list_orders("C1")) == 1


def test_in_range_backfill_creates_no_order():
    ledger = _ledger_with_cycle()
    ledger.record_sync("C1", OffsetRange(5, 5))
    entry = ledger.post_backfill("C1", "B1", 145)   # 150 在 covered(100..199) 内
    assert entry.status == BackfillStatus.IN_RANGE
    assert entry.order_no is None
    assert ledger.list_orders("C1") == []


def test_legacy_claim_occupies_wrapped_target():
    ledger = _ledger_with_cycle(covered=frozenset(range(10, 700)))
    ledger.import_legacy_claim("C1", "LEG-1", 150)
    ledger.record_sync("C1", OffsetRange(151, 151))
    # 新钟 744 + 151 = 895，回绕 150，超原量程且撞旧单 -> conflict
    entry = ledger.post_backfill("C1", "B1", 744)
    assert entry.status == BackfillStatus.CONFLICT
    assert entry.order_no is None


def test_backfill_release_then_claim_snapshots_basis():
    ledger = _ledger_with_cycle(covered=frozenset(range(0, 600)))
    ledger.record_sync("C1", OffsetRange(10, 12))
    entry = ledger.post_backfill("C1", "B1", 700)
    assert entry.status == BackfillStatus.RELEASED and entry.order_no
    order = ledger.claim_order("C1", entry.order_no, actor="reviewer-7")
    assert order.status == OrderStatus.CLAIMED
    view = ledger.read_order("C1", entry.order_no)
    # 按单号回读：曲线与偏移依据齐全
    assert view["curve_ref"] == "run-approved-1"
    assert view["offset_basis"] == {"lower": 10, "upper": 12}
    assert view["claimed_by"] == "reviewer-7"
    claim_event = view["lineage"][-1]
    assert claim_event["event"] == "order.claimed"
    assert claim_event["basis"]["feasible_offsets"] == {"lower": 10, "upper": 12}
    assert set(claim_event["basis"]["candidate_minutes"]) == {710, 711, 712}


def test_double_claim_rejected():
    ledger = _ledger_with_cycle()
    ledger.record_sync("C1", OffsetRange(10, 10))
    entry = ledger.post_backfill("C1", "B1", 700)
    ledger.claim_order("C1", entry.order_no, actor="r1")
    with pytest.raises(LedgerError):
        ledger.claim_order("C1", entry.order_no, actor="r2")


def test_sync_narrows_and_revisits_suspended_backfill():
    ledger = _ledger_with_cycle(covered=frozenset(range(0, 600)))
    # 初始全偏移可行，必然分歧 -> 挂起
    entry = ledger.post_backfill("C1", "B1", 700)
    assert entry.status == BackfillStatus.SUSPENDED
    # 对钟收窄到 10..12，全部超量程且未占 -> 重判放单
    ledger.record_sync("C1", OffsetRange(10, 12))
    view = ledger.list_backfills("C1")[0]
    assert view["status"] == BackfillStatus.RELEASED and view["order_no"]
    order = ledger.read_order("C1", view["order_no"])
    assert order["source"] == "backfill"


def test_sync_makes_feasible_empty_keeps_suspended():
    ledger = _ledger_with_cycle()
    ledger.post_backfill("C1", "B1", 700)
    ledger.record_sync("C1", OffsetRange(0, 5))
    ledger.record_sync("C1", OffsetRange(6, 10))   # 交集为空
    view = ledger.cycle_view("C1")
    assert view["feasible_offsets"] is None
    assert ledger.list_backfills("C1")[0]["status"] == BackfillStatus.SUSPENDED


def test_claim_revalidates_against_latest_offsets_and_suspends():
    ledger = _ledger_with_cycle(covered=frozenset(range(0, 600)))
    ledger.record_sync("C1", OffsetRange(10, 12))
    entry = ledger.post_backfill("C1", "B1", 700)
    order_no = entry.order_no
    # 领单前对钟范围收窄，偏移 10 落入原量程（710 仍 > 600，改用 covered 到 711 的潮次）
    ledger2 = ClockLedger()
    ledger2.register_cycle("C2", "run-2", frozenset(range(0, 712)))
    ledger2.record_sync("C2", OffsetRange(10, 12))
    e2 = ledger2.post_backfill("C2", "B2", 700)   # 710、711 在量程，712 超出 -> 挂起
    assert e2.status == BackfillStatus.SUSPENDED
    # 再收窄到只剩 12：712 超量程可放 -> 重判放单
    ledger2.record_sync("C2", OffsetRange(12, 12))
    e2_view = ledger2.list_backfills("C2")[0]
    assert e2_view["status"] == BackfillStatus.RELEASED
    # 再补一条对钟把偏移拉回 11：711 在量程内 -> 领单复核失败、撤单挂起
    ledger2.record_sync("C2", OffsetRange(11, 11))
    with pytest.raises(LedgerError):
        ledger2.claim_order("C2", e2_view["order_no"], actor="r1")
    assert ledger2.list_backfills("C2")[0]["status"] == BackfillStatus.SUSPENDED
    assert e2_view["order_no"] not in {o["order_no"] for o in ledger2.list_orders("C2")}


def test_concurrent_backfill_and_claim_serialized_by_cycle_lock():
    ledger = _ledger_with_cycle(covered=frozenset(range(0, 600)))
    ledger.record_sync("C1", OffsetRange(10, 12))
    entry = ledger.post_backfill("C1", "B1", 700)
    errors = []

    def claim():
        try:
            ledger.claim_order("C1", entry.order_no, actor="worker-a")
        except LedgerError as exc:
            errors.append(str(exc))

    def backfill():
        try:
            ledger.post_backfill("C1", "B2", 701)
        except LedgerError as exc:
            errors.append(str(exc))

    threads = [threading.Thread(target=claim), threading.Thread(target=backfill)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # 两者都成功落账，无脏写；只有一个领取者
    assert errors == []
    claimed = ledger.list_orders("C1", OrderStatus.CLAIMED)
    assert len(claimed) == 1 and claimed[0]["order_no"] == entry.order_no
    assert len(ledger.list_backfills("C1")) == 2


def test_duplicate_backfill_rejected():
    ledger = _ledger_with_cycle()
    ledger.post_backfill("C1", "B1", 500)
    with pytest.raises(LedgerError):
        ledger.post_backfill("C1", "B1", 501)


def test_unknown_cycle_and_order_raise():
    ledger = ClockLedger()
    with pytest.raises(LedgerError):
        ledger.cycle_view("NOPE")
    ledger.register_cycle("C1", "run-1", frozenset({1}))
    with pytest.raises(LedgerError):
        ledger.read_order("C1", "MISSING")


def test_released_order_withdrawn_when_offsets_become_empty():
    ledger = _ledger_with_cycle(covered=frozenset(range(0, 600)))
    ledger.record_sync("C1", OffsetRange(10, 12))
    entry = ledger.post_backfill("C1", "B1", 700)
    assert entry.status == BackfillStatus.RELEASED
    # 后续对钟让可行偏移无解：已放单必须撤回、补录回挂、原单号不复用
    ledger.record_sync("C1", OffsetRange(0, 5))
    view = ledger.list_backfills("C1")[0]
    assert view["status"] == BackfillStatus.SUSPENDED and view["order_no"] is None
    assert ledger.list_orders("C1") == []
    assert ledger.cycle_view("C1")["feasible_offsets"] is None
    # 撤回的单号不复用：新补录放单时序号继续递增
    ledger2 = ClockLedger()
    ledger2.register_cycle("C1", "run-approved-1", frozenset(range(0, 600)))
    ledger2.record_sync("C1", OffsetRange(10, 12))
    e = ledger2.post_backfill("C1", "B1", 700)
    assert e.order_no == "C1-O0001"


def test_released_order_withdrawn_when_target_minute_gets_occupied():
    ledger = _ledger_with_cycle(covered=frozenset(range(0, 600)))
    ledger.record_sync("C1", OffsetRange(10, 12))
    entry = ledger.post_backfill("C1", "B1", 700)        # 候选 710/711/712
    # 旧钟复查占住 710：三个偏移不再全部可放 -> 分歧，撤单挂起
    ledger.import_legacy_claim("C1", "LEG-1", 710)
    view = ledger.list_backfills("C1")[0]
    assert view["status"] == BackfillStatus.SUSPENDED
    assert ledger.list_orders("C1", OrderStatus.RELEASED) == []


def test_order_numbers_are_cycle_scoped_and_monotonic():
    ledger = _ledger_with_cycle(covered=frozenset(range(0, 100)))
    ledger.record_sync("C1", OffsetRange(50, 50))
    e1 = ledger.post_backfill("C1", "B1", 700)
    e2 = ledger.post_backfill("C1", "B2", 701)
    assert e1.order_no == "C1-O0001"
    assert e2.order_no == "C1-O0002"
