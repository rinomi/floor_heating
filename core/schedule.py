"""FR-01 模式与目标室温、FR-03 预热。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from .models import Mode

@dataclass(frozen=True)
class ScheduleConfig:
    sleep_start: time = time(23, 0)
    sleep_end: time = time(7, 0)
    away_start: time = time(9, 0)
    away_end: time = time(18, 0)


def parse_time(value: str | time) -> time:
    if isinstance(value, time):
        return value
    parts = [int(p) for p in str(value).split(":")]
    return time(parts[0], parts[1] if len(parts) > 1 else 0)


def in_window(t: time, start: time, end: time) -> bool:
    """[start, end) 区间判断，支持跨午夜；start == end 视为空区间。"""
    if start == end:
        return False
    if start < end:
        return start <= t < end
    return t >= start or t < end


def base_mode(
    at: datetime,
    cfg: ScheduleConfig,
    is_workday: bool | None,
    home_today: bool,
    away_today: bool = False,
) -> Mode:
    """按本地时间判断模式。工作日未知时不进入离家（偏向舒适）。

    「今天离家」使当天睡眠时段以外都按离家目标；睡眠时段仍优先。
    """
    t = at.timetz().replace(tzinfo=None)
    if in_window(t, cfg.sleep_start, cfg.sleep_end):
        return Mode.SLEEP
    if away_today:
        return Mode.AWAY
    if is_workday and not home_today and in_window(t, cfg.away_start, cfg.away_end):
        return Mode.AWAY
    return Mode.COMFORT


def mode_target(mode: Mode, params: dict[str, float]) -> float:
    return {
        Mode.COMFORT: params["comfort_temp"],
        Mode.SLEEP: params["sleep_temp"],
        Mode.AWAY: params["away_temp"],
    }[mode]


def effective_heatup_rate(params: dict[str, float], target: float, t_out: float) -> float:
    """D-14：按室内外温差修正回温速度，温差越大越慢；限幅后保守使用。"""
    delta = max(target - t_out, 1.0)
    factor = params["heatup_ref_delta"] / delta
    factor = min(max(factor, 0.5), 1.25)
    return params["heatup_rate"] * factor


def preheat_start(params: dict[str, float], room: float, target: float, t_out_eff: float, at: datetime) -> datetime:
    """按 P-10 常数回温速度估计的预热开始时刻（FR-03）。"""
    rate = effective_heatup_rate(params, target, t_out_eff)
    planned = target - min(params["comfort_tolerance"], rate * params["arrival_grace"] / 60)
    return at - timedelta(hours=max(planned - room, 0.0) / rate)


def next_rise(
    now: datetime,
    cfg: ScheduleConfig,
    params: dict[str, float],
    workday_fn: Callable[[date], bool | None],
    home_today: bool,
    away_today: bool = False,
    horizon_h: float = 12,
) -> tuple[datetime, Mode, float] | None:
    """未来 horizon_h 小时内第一个目标高于当前时间表目标的时点（FR-20 影子预测用）。"""
    today = now.date()

    def mode_at(at: datetime) -> Mode:
        d = at.date()
        return base_mode(at, cfg, workday_fn(d), home_today and d == today, away_today and d == today)

    current = mode_target(mode_at(now), params)
    horizon = now + timedelta(hours=horizon_h)
    boundaries = sorted({time(), cfg.sleep_start, cfg.sleep_end, cfg.away_start, cfg.away_end})
    found: list[tuple[datetime, Mode, float]] = []
    day = today
    while day <= horizon.date():
        for boundary in boundaries:
            at = datetime.combine(day, boundary, tzinfo=now.tzinfo)
            if now < at <= horizon:
                future = mode_at(at)
                if away_today and future is Mode.COMFORT:
                    continue
                if mode_target(future, params) > current:
                    found.append((at, future, mode_target(future, params)))
        day += timedelta(days=1)
    return min(found, key=lambda f: f[0]) if found else None


@dataclass(frozen=True)
class TargetResult:
    mode: Mode
    """当前时间表模式（不含预热）。"""
    scheduled_target: float
    target: float
    preheat_for: Mode | None = None
    preheat_at: datetime | None = None
    scheduled_arrival_at: datetime | None = None

    @property
    def mode_label(self) -> str:
        if self.preheat_for is not None:
            return f"preheat->{self.preheat_for}"
        return str(self.mode)


def compute_target(
    now: datetime,
    room: float,
    t_out_eff: float,
    cfg: ScheduleConfig,
    params: dict[str, float],
    workday_fn: Callable[[date], bool | None],
    home_today: bool,
    away_today: bool = False,
    held_at: datetime | None = None,
    held_mode: Mode | None = None,
    held_target: float | None = None,
) -> TargetResult:
    """计算当前目标，并在未来目标更高且回温时间不足时提前切换（FR-03）。"""
    today = now.date()

    def mode_at(at: datetime) -> Mode:
        d = at.date()
        return base_mode(at, cfg, workday_fn(d), home_today and d == today, away_today and d == today)

    current = mode_at(now)
    current_target = mode_target(current, params)
    boundaries = sorted({time(), cfg.sleep_start, cfg.sleep_end, cfg.away_start, cfg.away_end})
    scheduled_arrival = None
    day = today - timedelta(days=1)
    while day <= today:
        for boundary in boundaries:
            at = datetime.combine(day, boundary, tzinfo=now.tzinfo)
            if at <= now and mode_at(at) is current and mode_target(mode_at(at - timedelta(microseconds=1)), params) < current_target:
                scheduled_arrival = at
        day += timedelta(days=1)
    best: TargetResult = TargetResult(current, current_target, current_target, scheduled_arrival_at=scheduled_arrival)

    horizon = now + timedelta(hours=params["preheat_lookahead_h"])
    day = today
    while day <= horizon.date():
        for boundary in boundaries:
            at = datetime.combine(day, boundary, tzinfo=now.tzinfo)
            if not now < at <= horizon:
                continue
            future = mode_at(at)
            if away_today and future is Mode.COMFORT:
                continue
            future_target = mode_target(future, params)
            if future_target > best.target:
                if preheat_start(params, room, future_target, t_out_eff, at) <= now:
                    best = TargetResult(current, current_target, future_target, future, at, scheduled_arrival)
        day += timedelta(days=1)
    if (
        held_at is not None
        and now < held_at <= horizon
        and held_mode is not None
        and not (away_today and held_mode is Mode.COMFORT)
        and held_target is not None
        and current_target < held_target
        and best.target <= held_target
        and mode_at(held_at) is held_mode
        and mode_at(held_at - timedelta(microseconds=1)) is not held_mode
        and mode_target(held_mode, params) == held_target
    ):
        best = TargetResult(current, current_target, held_target, held_mode, held_at, scheduled_arrival)
    return best
