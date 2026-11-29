"""HTTP 端到端：FastAPI 路由 + 内存仓库 + 鉴权依赖覆盖，验证完整换钟放单流程。"""
import pytest
from fastapi.testclient import TestClient

from src.app import app
from src.domain.clockchange import BackfillStatus
from src.principal import current_user, require
from src.services import clockchange as service


ANALYST = {"id": "11111111-1111-1111-1111-111111111111", "role": "analyst",
           "username": "analyst"}
REVIEWER = {"id": "22222222-2222-2222-2222-222222222222", "role": "reviewer",
            "username": "reviewer"}


@pytest.fixture()
def client(monkeypatch):
    service.use_memory_store(True)
    service._memory_store.reset()
    monkeypatch.setattr("src.routes.clockchange.write_allowed", lambda *a, **k: True)

    def fake_current():
        return ANALYST

    def fake_require(role):
        def _check():
            if ANALYST["role"] != role:
                from src.errors import Problem
                raise Problem(403, "forbidden", f"requires {role}")
            return ANALYST
        return _check

    app.dependency_overrides[current_user] = fake_current
    app.dependency_overrides[require] = fake_require
    yield TestClient(app)
    app.dependency_overrides.clear()
    service.use_memory_store(False)


def _seed_cycle(client, covered):
    # 直接经内存仓库登记，绕过 PG 曲线运行校验。
    service._memory_store.create_cycle("C1", "33333333-3333-3333-3333-333333333333",
                                       frozenset(covered), ANALYST["id"])


def test_backfill_release_claim_readback_over_http(client):
    _seed_cycle(client, range(0, 600))
    r = client.post("/api/clock-cycles/C1/syncs", json={"lower_offset": 10, "upper_offset": 12})
    assert r.status_code == 201, r.text
    assert r.json()["feasible_offsets"] == {"lower": 10, "upper": 12}

    r = client.post("/api/clock-cycles/C1/backfills",
                    json={"backfill_id": "B1", "new_minute": 700})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["status"] == BackfillStatus.RELEASED.value
    order_no = body["order_no"]

    # 按单号回读领单前的单据（released）
    r = client.get(f"/api/clock-cycles/C1/orders/{order_no}")
    assert r.status_code == 200
    assert r.json()["status"] == "released"

    # 审核员领单
    app.dependency_overrides[current_user] = lambda: REVIEWER
    app.dependency_overrides[require] = lambda role: (
        lambda: REVIEWER if REVIEWER["role"] == role else pytest.fail("role mismatch"))
    r = client.post(f"/api/clock-cycles/C1/orders/{order_no}/claim")
    assert r.status_code == 200, r.text
    claimed = r.json()
    assert claimed["status"] == "claimed"
    assert claimed["offset_basis"] == {"lower": 10, "upper": 12}
    assert set(claimed["occupied_minutes"]) == {710, 711, 712}
    assert claimed["lineage"][-1]["event"] == "order.claimed"

    # 再领一次冲突
    r = client.post(f"/api/clock-cycles/C1/orders/{order_no}/claim")
    assert r.status_code == 409


def test_suspended_then_released_and_legacy_conflict(client):
    _seed_cycle(client, range(10, 700))
    # 旧钟复查导入，占住原分钟 150
    r = client.post("/api/clock-cycles/C1/legacy-claims",
                    json={"order_no": "LEG-1", "minute": 150})
    assert r.status_code == 201 and r.json()["source"] == "legacy"

    # 无对钟时全偏移可行 -> 分歧挂起
    r = client.post("/api/clock-cycles/C1/backfills",
                    json={"backfill_id": "B1", "new_minute": 700})
    assert r.json()["status"] == BackfillStatus.SUSPENDED.value

    # 收窄到 151：744+151 回绕 150 撞旧单 -> conflict（这条用 744）
    client.post("/api/clock-cycles/C1/syncs", json={"lower_offset": 151, "upper_offset": 151})
    r = client.post("/api/clock-cycles/C1/backfills",
                    json={"backfill_id": "B2", "new_minute": 744})
    assert r.json()["status"] == BackfillStatus.CONFLICT.value

    # 回读潮次视图，占用含 150
    view = client.get("/api/clock-cycles/C1").json()
    assert 150 in view["occupied_minutes"]
    assert view["feasible_offsets"] == {"lower": 151, "upper": 151}


def test_validation_errors_and_unknown_resources(client):
    # 偏移下界大于上界 -> 422
    r = client.post("/api/clock-cycles/C1/syncs", json={"lower_offset": 9, "upper_offset": 2})
    assert r.status_code == 422
    # 越界分钟 -> 422
    r = client.post("/api/clock-cycles/C1/backfills",
                    json={"backfill_id": "B1", "new_minute": 745})
    assert r.status_code == 422
    # 未知潮次 -> 404
    assert client.get("/api/clock-cycles/NOPE").status_code == 404
    _seed_cycle(client, range(0, 10))
    assert client.get("/api/clock-cycles/C1/orders/MISSING").status_code == 404


def test_listing_endpoints(client):
    _seed_cycle(client, range(0, 100))
    client.post("/api/clock-cycles/C1/syncs", json={"lower_offset": 50, "upper_offset": 50})
    client.post("/api/clock-cycles/C1/backfills",
                json={"backfill_id": "B1", "new_minute": 700})
    cycles = client.get("/api/clock-cycles").json()
    assert len(cycles) == 1 and cycles[0]["cycle_id"] == "C1"
    backfills = client.get("/api/clock-cycles/C1/backfills").json()
    assert backfills[0]["backfill_id"] == "B1"
    orders = client.get("/api/clock-cycles/C1/orders").json()
    assert len(orders) == 1 and orders[0]["status"] == "released"
