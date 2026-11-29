"""服务编排层测试：用内存仓库验证 锁潮次->回放->落差异->回读 全链路。"""
import pytest

from src.errors import Problem
from src.services import clockchange as service
from src.domain.clockchange import BackfillStatus, OrderStatus


@pytest.fixture(autouse=True)
def memory_store():
    service.use_memory_store(True)
    service._memory_store.reset()
    yield
    service.use_memory_store(False)


ACTOR = "11111111-1111-1111-1111-111111111111"
REVIEWER = "22222222-2222-2222-2222-222222222222"
CURVE = "33333333-3333-3333-3333-333333333333"


def _seed_cycle(cycle_id="C1", covered=range(0, 600)):
    # 内存仓库绕过曲线运行校验，直接登记事实。
    service._memory_store.create_cycle(cycle_id, CURVE, frozenset(covered), ACTOR)
    from src.services.clock_replay import replay
    return replay(*service._memory_store.load_facts(cycle_id))


def test_full_lifecycle_release_claim_and_readback():
    _seed_cycle()
    service.record_sync("C1", 10, 12, ACTOR)
    result = service.post_backfill("C1", "B1", 700, ACTOR)
    assert result["status"] == BackfillStatus.RELEASED.value
    order_no = result["order_no"]
    order = service.claim_order("C1", order_no, REVIEWER)
    # 按单号回读：曲线、偏移依据、占用分钟与线索齐全
    assert order["status"] == OrderStatus.CLAIMED.value
    assert order["curve_run_id"] == CURVE
    assert order["offset_basis"] == {"lower": 10, "upper": 12}
    assert set(order["occupied_minutes"]) == {710, 711, 712}
    assert order["lineage"][-1]["event"] == "order.claimed"
    # 重复领取被拒
    with pytest.raises(Problem) as exc:
        service.claim_order("C1", order_no, REVIEWER)
    assert exc.value.status == 409


def test_suspended_backfill_releases_after_sync_narrows():
    _seed_cycle()
    first = service.post_backfill("C1", "B1", 700, ACTOR)   # 全偏移 -> 分歧挂起
    assert first["status"] == BackfillStatus.SUSPENDED.value
    service.record_sync("C1", 10, 12, ACTOR)
    backfills = service.list_backfills("C1")
    assert backfills[0]["status"] == BackfillStatus.RELEASED.value
    assert backfills[0]["order_no"]
    # 潮次视图汇总可行偏移与占用
    view = service.cycle_view("C1")
    assert view["feasible_offsets"] == {"lower": 10, "upper": 12}


def test_legacy_claim_blocks_wrapped_target_and_is_persisted():
    _seed_cycle(covered=range(10, 700))
    service.import_legacy("C1", "LEG-1", 150, ACTOR)
    service.record_sync("C1", 151, 151, ACTOR)
    result = service.post_backfill("C1", "B1", 744, ACTOR)   # 回绕 150，撞旧单
    assert result["status"] == BackfillStatus.CONFLICT.value
    orders = service.list_orders("C1")
    legacy = next(o for o in orders if o["order_no"] == "LEG-1")
    assert legacy["source"] == "legacy" and legacy["status"] == "claimed"
    assert 150 in service.cycle_view("C1")["occupied_minutes"]


def test_claim_suspends_when_basis_changes_and_order_removed():
    _seed_cycle(covered=range(0, 712))
    service.record_sync("C1", 12, 12, ACTOR)
    result = service.post_backfill("C1", "B1", 700, ACTOR)   # 712 超量程可放
    order_no = result["order_no"]
    # 对钟改为 11：711 在量程内 -> 领单复核失败，撤单挂起
    service.record_sync("C1", 11, 11, ACTOR)
    with pytest.raises(Problem):
        service.claim_order("C1", order_no, REVIEWER)
    assert service.list_backfills("C1")[0]["status"] == BackfillStatus.SUSPENDED.value
    with pytest.raises(Problem) as exc:
        service.read_order("C1", order_no)
    assert exc.value.status == 404


def test_unknown_cycle_and_missing_order_404():
    with pytest.raises(Problem) as exc:
        service.cycle_view("NOPE")
    assert exc.value.status == 404
    _seed_cycle()
    with pytest.raises(Problem) as exc:
        service.read_order("C1", "MISSING")
    assert exc.value.status == 404


def test_duplicate_backfill_rejected():
    _seed_cycle()
    service.post_backfill("C1", "B1", 500, ACTOR)
    with pytest.raises(Problem) as exc:
        service.post_backfill("C1", "B1", 501, ACTOR)
    assert exc.value.status == 409


def test_replay_is_deterministic_across_reload():
    from src.services.clock_replay import replay
    _seed_cycle()
    service.record_sync("C1", 10, 12, ACTOR)
    service.post_backfill("C1", "B1", 700, ACTOR)
    service.import_legacy("C1", "LEG-1", 42, ACTOR)
    facts = service._memory_store.load_facts("C1")
    ledger_a = replay(*facts)
    ledger_b = replay(*facts)
    assert ledger_a.cycle_view("C1") == ledger_b.cycle_view("C1")
    assert {o["order_no"] for o in ledger_a.list_orders("C1")} == \
           {o["order_no"] for o in ledger_b.list_orders("C1")}
