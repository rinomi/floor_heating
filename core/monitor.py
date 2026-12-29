"""FR-04 上下限告警。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from .params import (
    LIMIT_HIGH_MINUTES,
    LIMIT_LOW_MINUTES,
    LIMIT_OVERSHOOT_C,
    LIMIT_OVERSHOOT_MINUTES,
)

RECENT_WINDOW = timedelta(hours=2)
MAX_OBSERVATION_GAP = timedelta(minutes=15)


@dataclass(frozen=True)
class AlertChange:
    key: str
    active: bool
    message: str


class LimitMonitor:
    """监测出水已触及上下限但室温仍偏离目标的情况。

    计时只依据本次运行中观察到的状态；重启后从零开始，不假定时长已满足。
    """

    def __init__(self) -> None:
        self._target: float | None = None
        self._target_since: datetime | None = None
        self._at_min_since: datetime | None = None
        self._last_min_run_ok_at: datetime | None = None
        self._over_since: datetime | None = None
        self._at_max_since: datetime | None = None
        self._arrival_at: datetime | None = None
        self._arrival_observed = False
        self._full_target_reached = False
        self._last_update_at: datetime | None = None
        self.active: dict[str, str] = {}

    def reset(self) -> None:
        self.__init__()

    def invalidate(self) -> None:
        active = self.active
        self.__init__()
        self.active = active

    def update(
        self,
        now: datetime,
        target: float,
        room: float,
        confirmed_setpoint: float | None,
        heat_on: bool | None,
        params: dict[str, float],
        arrival_at: datetime | None = None,
        *,
        heat_demand: bool = True,
    ) -> list[AlertChange]:
        if self._target != target:
            self._target, self._target_since = target, now
            self._at_min_since = self._at_max_since = self._over_since = None
            self._last_min_run_ok_at = None
            self._arrival_at = None
            self._arrival_observed = False
            self._full_target_reached = False
            self._last_update_at = None

        if self._last_update_at is not None and (
            now < self._last_update_at or now - self._last_update_at > MAX_OBSERVATION_GAP
        ):
            self._at_min_since = self._at_max_since = self._over_since = None
            self._last_min_run_ok_at = None
            if arrival_at is not None and now >= arrival_at and not self._full_target_reached:
                self._arrival_observed = False
        self._last_update_at = now
        if arrival_at != self._arrival_at:
            self._arrival_at = arrival_at
            self._arrival_observed = arrival_at is not None and now <= arrival_at
            self._full_target_reached = False
        if arrival_at is not None and now >= arrival_at and room >= target:
            self._full_target_reached = True

        lo, hi = params["flow_min"], params["flow_max"]
        at_min = (
            confirmed_setpoint is not None
            and heat_on is True
            and confirmed_setpoint <= lo
            and heat_demand
        )
        at_max = confirmed_setpoint is not None and heat_on is True and confirmed_setpoint >= hi

        self._at_min_since = (self._at_min_since or now) if at_min else None
        if self._at_min_since and now - self._at_min_since >= timedelta(minutes=LIMIT_LOW_MINUTES):
            self._last_min_run_ok_at = now
        if heat_on is False:
            self._at_min_since = None
            self._last_min_run_ok_at = None
        over = room > target + LIMIT_OVERSHOOT_C
        self._over_since = (self._over_since or now) if over else None
        self._at_max_since = (self._at_max_since or now) if at_max else None

        changes: list[AlertChange] = []

        low_cond = (
            self._last_min_run_ok_at is not None
            and now - self._last_min_run_ok_at <= RECENT_WINDOW
            and self._over_since is not None
            and now - self._over_since >= timedelta(minutes=LIMIT_OVERSHOOT_MINUTES)
        )
        changes += self._transition(
            "limit_low_overshoot", low_cond,
            f"出水设定已处于下限 {int(lo)}°C，室温 {room:.1f}°C 仍高于目标 {target:.1f}°C 超过 "
            f"{LIMIT_OVERSHOOT_C}°C，持续 {self._minutes(now, self._over_since)} 分钟，可能过冲",
        )

        below_tolerance = room < target - params["comfort_tolerance"]
        if arrival_at is None:
            due = self._target_since + timedelta(hours=2) if self._target_since else None
            missed = due is not None and now >= due and below_tolerance
            detail = f"低于目标 {target:.1f}°C − {params['comfort_tolerance']}°C"
        else:
            grace_due = arrival_at + timedelta(minutes=params["arrival_grace"])
            missed_at_arrival = now >= arrival_at and below_tolerance
            missed_full_target = (
                now >= grace_due
                and self._arrival_observed
                and not self._full_target_reached
                and room < target
            )
            missed = missed_at_arrival or missed_full_target
            detail = (
                f"到点后超过 {int(params['arrival_grace'])} 分钟仍未达到完整目标 {target:.1f}°C"
                if missed_full_target else f"到点后低于目标 {target:.1f}°C − {params['comfort_tolerance']}°C"
            )
        high_cond = (
            self._at_max_since is not None
            and now - self._at_max_since >= timedelta(minutes=LIMIT_HIGH_MINUTES)
            and missed
        )
        changes += self._transition(
            "limit_high_underheat", high_cond,
            f"出水设定已处于上限 {int(hi)}°C 持续 {self._minutes(now, self._at_max_since)} 分钟，"
            f"室温 {room:.1f}°C，{detail}，回温未达标",
        )
        return changes

    @staticmethod
    def _minutes(now: datetime, since: datetime | None) -> int:
        return int((now - since).total_seconds() // 60) if since else 0

    def _transition(self, key: str, cond: bool, message: str) -> list[AlertChange]:
        if cond and key not in self.active:
            self.active[key] = message
            return [AlertChange(key, True, message)]
        if not cond and key in self.active:
            del self.active[key]
            return [AlertChange(key, False, "已恢复：" + key)]
        return []
