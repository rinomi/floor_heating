"""FR-12 停机后恢复的控制状态规则。"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from .control import ControlState

SNAPSHOT_VERSION = 1


@dataclass(frozen=True)
class RestoreOutcome:
    state: ControlState
    rule: str
    downtime: timedelta | None


def season_id(at: datetime) -> str:
    """采暖季标识，例如 2026-2027（7 月起算新采暖季）。"""
    year = at.year if at.month >= 7 else at.year - 1
    return f"{year}-{year + 1}"


def restore_control_state(
    snapshot: dict | None,
    now: datetime,
    current_season: str,
) -> RestoreOutcome:
    if not snapshot or snapshot.get("version") != SNAPSHOT_VERSION:
        return RestoreOutcome(ControlState(), "无快照或格式版本不符，使用默认值", None)
    try:
        state = ControlState.from_dict(snapshot.get("control"))
        saved_at = datetime.fromisoformat(snapshot["saved_at"])
    except (KeyError, TypeError, ValueError):
        return RestoreOutcome(ControlState(), "快照损坏，使用默认值", None)

    if snapshot.get("season_id") != current_season:
        return RestoreOutcome(ControlState(), "新采暖季，使用默认值并清零积分", now - saved_at)

    downtime = max(now - saved_at, timedelta(0))
    if downtime <= timedelta(hours=12):
        integral, rule = state.integral, "停机 ≤ 12 小时，积分照旧"
    elif downtime <= timedelta(days=3):
        integral, rule = state.integral / 2, "停机 12 小时–3 天，积分减半"
    else:
        integral, rule = 0.0, "停机 > 3 天，积分清零"

    freeze = state.freeze_until if state.freeze_until and state.freeze_until > now else None
    if state.freeze_until and freeze is None:
        rule += "；开窗冻结已过期不恢复"
    restored = replace(state, integral=integral, freeze_until=freeze, last_cycle_at=None)
    return RestoreOutcome(restored, rule, downtime)
