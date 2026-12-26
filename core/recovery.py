"""FR-12 停机后恢复的控制状态规则（纯热模型版，已移除旧曲线积分衰减）。"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from .control import ControlState

SNAPSHOT_VERSION = 2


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
    if not snapshot or snapshot.get("version") not in (1, SNAPSHOT_VERSION):
        return RestoreOutcome(ControlState(), "无快照或格式版本不符，使用默认值", None)
    try:
        state = ControlState.from_dict(snapshot.get("control"))
        saved_at = datetime.fromisoformat(snapshot["saved_at"])
    except (KeyError, TypeError, ValueError):
        return RestoreOutcome(ControlState(), "快照损坏，使用默认值", None)

    downtime = max(now - saved_at, timedelta(0))
    if snapshot.get("season_id") != current_season:
        return RestoreOutcome(ControlState(), "新采暖季，重置控制状态", downtime)

    freeze = state.freeze_until if state.freeze_until and state.freeze_until > now else None
    rule = "已恢复供暖需求状态"
    if state.freeze_until and freeze is None:
        rule += "；开窗冻结已过期不恢复"
    elif freeze is not None:
        rule += "；保留未过期的开窗冻结"
    if snapshot.get("version") == 1:
        rule += "（已从 v1 快照升级，忽略旧曲线积分）"
    restored = replace(state, freeze_until=freeze, last_cycle_at=None)
    return RestoreOutcome(restored, rule, downtime)
