"""换潮位钟后的偏移、占分钟与放单判定（纯函数，无 IO 依赖）。

规则口径（对应换钟放单约定）：

1. 靠泊班换上新的潮位钟，但已获批的曲线仍按旧钟读数解释，本模块只负责把新钟
   读数换算回旧钟坐标，曲线本身不重算。
2. 同一潮次（tide cycle）共用唯一一个分钟偏移；时钟首尾按一个潮周期回绕
   （``PERIOD_MINUTES`` 分钟）。迟到的每条对钟记录只给出一个偏移范围，所有范围
   取交集，交集即该潮次当前的“可行偏移”。再晚到的对钟记录只会收窄交集。
3. 旧钟已经领走的复查照做，继续占住它原来的分钟；落在原量程内的新钟读数由原
   流程覆盖，不另放单。
4. 新钟分钟只有在“所有可行偏移下都超出原量程、且回绕后的目标分钟都没被领过”
   时才放单。只要某个偏移落在原量程内（由原流程覆盖），或某个偏移回绕到已被
   领走的分钟（与复查撞分钟），就不能放单。
5. 可行偏移无解（交集为空），或各偏移下的判定出现分歧（一部分可放、一部分不可
   放），一律挂起，等待新的对钟记录或占用变化后再判。
6. 补录与领单并发时，以“落账那一刻”的可行偏移集合与占用集合为准；服务层通过
   潮次级行锁把同一潮次的写操作串行化，账本据此给出确定结论。
7. 按单号可回读领单时所依据的曲线、可行偏移依据与占用分钟，作为不可变快照。

偏移定义为：``旧钟分钟 = 回绕(新钟分钟 + 偏移)``。偏移为正表示新钟比旧钟慢。
"""
from dataclasses import dataclass, field
from enum import StrEnum


PERIOD_MINUTES = 745
MINUTE_MIN = 0
MINUTE_MAX = PERIOD_MINUTES - 1  # 潮相分钟合法域 0..744
# 一个周期内的偏移只需落在 [-744, 744]；未给端点的开区间用该界兜底。
OFFSET_MIN = -(PERIOD_MINUTES - 1)
OFFSET_MAX = PERIOD_MINUTES - 1


class OffsetVerdict(StrEnum):
    """单个可行偏移下，对一条新钟补录的判定。"""

    IN_RANGE = "in_range"        # 换算后落在原量程内，由原曲线流程覆盖，不另放单
    BLOCKED = "blocked"          # 超原量程，但回绕目标分钟已被领走
    RELEASABLE = "releasable"    # 超原量程且目标分钟未被领走，可放单


class BackfillStatus(StrEnum):
    RELEASED = "released"        # 已放单
    SUSPENDED = "suspended"      # 挂起（偏移无解或判定分歧）
    IN_RANGE = "in_range"        # 落在原量程内，不另放单
    CONFLICT = "conflict"        # 所有偏移都撞到已领分钟


class OrderStatus(StrEnum):
    RELEASED = "released"        # 已放单、待领取
    CLAIMED = "claimed"          # 已领取，占住目标分钟


@dataclass(frozen=True)
class OffsetRange:
    """迟到对钟记录给出的闭区间偏移范围，``None`` 端点表示不限制该侧。"""

    lower: int | None = None
    upper: int | None = None

    def __post_init__(self):
        low = OFFSET_MIN if self.lower is None else self.lower
        high = OFFSET_MAX if self.upper is None else self.upper
        if low > high:
            raise ValueError("对钟偏移范围的下界不能大于上界。")
        if self.lower is not None:
            object.__setattr__(self, "lower", int(self.lower))
        if self.upper is not None:
            object.__setattr__(self, "upper", int(self.upper))

    def bounded(self):
        return (
            OFFSET_MIN if self.lower is None else self.lower,
            OFFSET_MAX if self.upper is None else self.upper,
        )


@dataclass(frozen=True)
class FeasibleOffsets:
    """同一潮次所有对钟范围的交集。"""

    lower: int
    upper: int

    @property
    def empty(self):
        return self.lower > self.upper

    def values(self):
        return () if self.empty else tuple(range(self.lower, self.upper + 1))

    def as_range(self):
        return {"lower": self.lower, "upper": self.upper}


def wrap_minute(minute):
    """跨潮首尾回绕：把任意整数分钟折回 0..744 的潮相域。"""
    if not isinstance(minute, int):
        raise ValueError("潮相分钟必须是整数。")
    return minute % PERIOD_MINUTES


def validate_minute(minute):
    if not isinstance(minute, int) or not MINUTE_MIN <= minute <= MINUTE_MAX:
        raise ValueError(f"潮相分钟必须落在 {MINUTE_MIN}..{MINUTE_MAX}。")
    return minute


def initial_offsets():
    """尚无对钟记录时，整个周期内的偏移都可行。"""
    return FeasibleOffsets(OFFSET_MIN, OFFSET_MAX)


def intersect_ranges(ranges):
    """把若干（可能开区间的）对钟偏移范围求交集，空交集用 ``empty`` 表达。"""
    lower, upper = OFFSET_MIN, OFFSET_MAX
    for rng in ranges:
        r_low, r_high = rng.bounded()
        lower = max(lower, r_low)
        upper = min(upper, r_high)
    return FeasibleOffsets(lower, upper)


def judge_offset(new_minute, offset, covered_minutes, occupied_minutes):
    """单个偏移下的三态判定（规则 3、4 的最小单元）。"""
    validate_minute(new_minute)
    shifted = new_minute + offset          # 不回绕，用于判断是否“超原量程”
    target = wrap_minute(shifted)          # 回绕后实际落到的潮相分钟
    if shifted in covered_minutes:
        return OffsetVerdict.IN_RANGE, target, shifted
    if target in occupied_minutes:
        return OffsetVerdict.BLOCKED, target, shifted
    return OffsetVerdict.RELEASABLE, target, shifted


@dataclass(frozen=True)
class Adjudication:
    """一条补录在当前可行偏移集合下的完整结论。"""

    status: BackfillStatus
    feasible: FeasibleOffsets
    per_offset: tuple
    candidate_minutes: tuple = ()
    reason: str = ""

    def details(self):
        return {
            "status": self.status.value,
            "reason": self.reason,
            "feasible_offsets": None if self.feasible.empty else self.feasible.as_range(),
            "candidate_minutes": list(self.candidate_minutes),
            "per_offset": list(self.per_offset),
        }


def adjudicate(new_minute, feasible, covered_minutes, occupied_minutes):
    """按落账时的可行偏移与占用集合，对一条新钟补录做出放单/挂起结论。

    ``covered_minutes``：旧钟原量程（原观测覆盖的分钟集合）。
    ``occupied_minutes``：已被领走、占住的分钟集合（含旧钟复查与已领新单）。
    """
    validate_minute(new_minute)
    covered = frozenset(covered_minutes)
    occupied = frozenset(occupied_minutes)

    if feasible.empty:
        return Adjudication(
            BackfillStatus.SUSPENDED, feasible, (), (),
            "对钟偏移范围交集为空，偏移无解。",
        )

    per_offset = []
    verdicts = set()
    candidate_minutes = set()
    for offset in feasible.values():
        verdict, target, shifted = judge_offset(new_minute, offset, covered, occupied)
        verdicts.add(verdict)
        if verdict == OffsetVerdict.RELEASABLE:
            candidate_minutes.add(target)
        per_offset.append({
            "offset": offset,
            "shifted_minute": shifted,
            "target_minute": target,
            "verdict": verdict.value,
        })

    if verdicts == {OffsetVerdict.RELEASABLE}:
        # 所有可行偏移下都超原量程且目标分钟未被领过：放单。
        return Adjudication(
            BackfillStatus.RELEASED, feasible, tuple(per_offset),
            tuple(sorted(candidate_minutes)),
            "全部可行偏移下均超原量程且回绕目标分钟未被占用。",
        )
    if OffsetVerdict.RELEASABLE not in verdicts:
        # 没有任何偏移可放：要么全在原量程内，要么全被占用。分歧不成立。
        if OffsetVerdict.IN_RANGE in verdicts and OffsetVerdict.BLOCKED in verdicts:
            return Adjudication(
                BackfillStatus.SUSPENDED, feasible, tuple(per_offset), (),
                "偏移判定分歧：部分偏移落在原量程内，部分偏移撞到已领分钟。",
            )
        if OffsetVerdict.BLOCKED in verdicts:
            return Adjudication(
                BackfillStatus.CONFLICT, feasible, tuple(per_offset), (),
                "全部可行偏移下回绕目标分钟均已被领走。",
            )
        return Adjudication(
            BackfillStatus.IN_RANGE, feasible, tuple(per_offset), (),
            "全部可行偏移下均落在原量程内，由原曲线流程覆盖。",
        )
    # 同时存在可放与不可放的偏移：判定分歧，挂起。
    blockers = sorted(v for v in verdicts if v != OffsetVerdict.RELEASABLE)
    return Adjudication(
        BackfillStatus.SUSPENDED, feasible, tuple(per_offset), (),
        "偏移判定分歧：可行偏移中既有可放单、又有 " + "、".join(b.value for b in blockers) + "。",
    )


@dataclass
class Order:
    """一张放单（含旧钟复查导入的历史单）。"""

    order_no: str
    cycle_id: str
    source: str                      # 'legacy' 旧钟复查 | 'backfill' 新钟补录
    curve_ref: str                   # 领单依据的获批曲线（run_id 等）
    new_minute: int | None           # 新钟读数；旧钟历史单为 None
    occupied_minutes: tuple          # 本单占住的分钟（旧单为原分钟，新单为候选分钟集）
    status: OrderStatus
    offset_basis: dict | None        # 放单/领单时的可行偏移依据快照
    backfill_id: str | None
    claimed_by: str | None = None
    claimed_at: str | None = None
    lineage: list = field(default_factory=list)  # 不可变事件线索，供按单号回读
