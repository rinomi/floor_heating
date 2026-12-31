"""FR-01 模式与目标室温、12 小时目标轨迹（纯热模型版，已移除旧 P-10 预热）。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, tzinfo

from .models import Mode
from .params import MORNING_WARMUP_EXTEND_MIN, PREHEAT_LOOKAHEAD_H
from .series import GRID_STEP

MORNING_MAX_MINUTES = 120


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


def morning_window_minutes(cfg: ScheduleConfig) -> int:
    """睡眠结束至工作日离家开始的分钟差（可为负、0 或正数）。"""
    return (cfg.away_start.hour * 60 + cfg.away_start.minute) - (
        cfg.sleep_end.hour * 60 + cfg.sleep_end.minute
    )


def is_short_morning_window(cfg: ScheduleConfig) -> bool:
    """睡眠结束至工作日离家开始之间是否构成短晨间窗口（0 < 间隔 ≤ 2 小时）。"""
    return 0 < morning_window_minutes(cfg) <= MORNING_MAX_MINUTES


def _is_short_morning_window(cfg: ScheduleConfig) -> bool:
    """兼容旧内部名称。"""
    return is_short_morning_window(cfg)


def morning_window_notice(cfg: ScheduleConfig) -> str | None:
    """当晨间时段配置无效或超过 2 小时上限时，返回面向用户的中文提示。"""
    gap = morning_window_minutes(cfg)
    if gap <= 0:
        return (
            f"当前「睡眠结束」（{cfg.sleep_end.strftime('%H:%M')}）不早于"
            f"「工作日离家开始」（{cfg.away_start.strftime('%H:%M')}），短晨间窗口未生效，"
            "晨间目标室温与晨间短时暖地均不会触发。"
        )
    if gap > MORNING_MAX_MINUTES:
        hours, mins = divmod(gap, 60)
        span = f"{hours} 小时" if mins == 0 else f"{hours} 小时 {mins} 分钟"
        return (
            f"当前「睡眠结束」（{cfg.sleep_end.strftime('%H:%M')}）至"
            f"「工作日离家开始」（{cfg.away_start.strftime('%H:%M')}）间隔 {span}，"
            f"超过 {MORNING_MAX_MINUTES // 60} 小时上限。工作日早晨将按舒适目标运行，"
            "晨间目标室温与晨间短时暖地均不会触发。"
        )
    return None


def morning_warmup_window_for_day(
    day: date,
    tz: tzinfo | None,
    cfg: ScheduleConfig,
    warmup_min: int,
    workday_fn: Callable[[date], bool | None],
    home_today: bool,
    away_today: bool,
    today: date,
) -> tuple[datetime, datetime] | None:
    """计算指定日期的工作日晨间短时暖地窗口 [start_dt, end_dt)。"""
    if warmup_min <= 0 or not is_short_morning_window(cfg):
        return None
    if away_today and day == today:
        return None
    if workday_fn(day) is not True or (home_today and day == today):
        return None
    sleep_end_dt = datetime.combine(day, cfg.sleep_end, tzinfo=tz)
    away_start_dt = datetime.combine(day, cfg.away_start, tzinfo=tz)
    end_dt = min(sleep_end_dt + timedelta(minutes=MORNING_WARMUP_EXTEND_MIN), away_start_dt)
    start_dt = end_dt - timedelta(minutes=warmup_min)
    return (start_dt, end_dt)


def next_morning_warmup_window(
    now: datetime,
    horizon_steps: int,
    cfg: ScheduleConfig,
    warmup_min: int,
    workday_fn: Callable[[date], bool | None],
    home_today: bool,
    away_today: bool,
) -> tuple[datetime, datetime] | None:
    """返回未来 horizon_steps 步内第一个尚未结束的晨间短时暖地窗口。"""
    if warmup_min <= 0 or not is_short_morning_window(cfg):
        return None
    horizon_end = now + GRID_STEP * horizon_steps
    today = now.date()
    day = today
    while day <= horizon_end.date():
        window = morning_warmup_window_for_day(
            day, now.tzinfo, cfg, warmup_min, workday_fn, home_today, away_today, today
        )
        if window is not None:
            start_dt, end_dt = window
            if end_dt > now and start_dt < horizon_end:
                return window
        day += timedelta(days=1)
    return None


def base_mode(
    at: datetime,
    cfg: ScheduleConfig,
    is_workday: bool | None,
    home_today: bool,
    away_today: bool = False,
) -> Mode:
    """按本地时间判断模式。工作日未知时不进入离家（偏向舒适）。

    「今天离家」使当天睡眠时段以外都按离家目标；睡眠时段仍优先。
    工作日且未开「工作日休假」时，若睡眠结束至离家开始 ≤ 2 小时，该短窗口判为晨间时段。
    """
    t = at.timetz().replace(tzinfo=None)
    if in_window(t, cfg.sleep_start, cfg.sleep_end):
        return Mode.SLEEP
    if away_today:
        return Mode.AWAY
    if is_workday and not home_today:
        if in_window(t, cfg.away_start, cfg.away_end):
            return Mode.AWAY
        if _is_short_morning_window(cfg) and in_window(t, cfg.sleep_end, cfg.away_start):
            return Mode.MORNING
    return Mode.COMFORT


def mode_target(mode: Mode, params: dict[str, float]) -> float:
    return {
        Mode.COMFORT: params["comfort_temp"],
        Mode.MORNING: params["morning_temp"],
        Mode.SLEEP: params["sleep_temp"],
        Mode.AWAY: params["away_temp"],
    }[mode]


def _mode_at(
    at: datetime,
    today: date,
    cfg: ScheduleConfig,
    workday_fn: Callable[[date], bool | None],
    home_today: bool,
    away_today: bool,
) -> Mode:
    d = at.date()
    return base_mode(at, cfg, workday_fn(d), home_today and d == today, away_today and d == today)


def next_rise(
    now: datetime,
    cfg: ScheduleConfig,
    params: dict[str, float],
    workday_fn: Callable[[date], bool | None],
    home_today: bool,
    away_today: bool = False,
    horizon_h: float = PREHEAT_LOOKAHEAD_H,
) -> tuple[datetime, Mode, float] | None:
    """未来 horizon_h 小时内第一个目标高于当前时间表目标的时点。

    「今天离家」开启时不知道回家时间，不为跨日之前的舒适时段提前预热。
    """
    today = now.date()
    current = mode_target(_mode_at(now, today, cfg, workday_fn, home_today, away_today), params)
    horizon = now + timedelta(hours=horizon_h)
    boundaries = sorted({time(), cfg.sleep_start, cfg.sleep_end, cfg.away_start, cfg.away_end})
    found: list[tuple[datetime, Mode, float]] = []
    day = today
    while day <= horizon.date():
        for boundary in boundaries:
            at = datetime.combine(day, boundary, tzinfo=now.tzinfo)
            if now < at <= horizon:
                future = _mode_at(at, today, cfg, workday_fn, home_today, away_today)
                if away_today and day == today and future in (Mode.COMFORT, Mode.MORNING):
                    continue
                if mode_target(future, params) > current:
                    found.append((at, future, mode_target(future, params)))
        day += timedelta(days=1)
    return min(found, key=lambda f: f[0]) if found else None


def last_scheduled_arrival(
    now: datetime,
    cfg: ScheduleConfig,
    params: dict[str, float],
    workday_fn: Callable[[date], bool | None],
    home_today: bool,
    away_today: bool = False,
) -> datetime | None:
    """当前时间表模式最近一次目标升高的整点边界（供上限未达标告警追踪宽限期）。"""
    today = now.date()
    current = _mode_at(now, today, cfg, workday_fn, home_today, away_today)
    current_target = mode_target(current, params)
    boundaries = sorted({time(), cfg.sleep_start, cfg.sleep_end, cfg.away_start, cfg.away_end})
    arrival = None
    day = today - timedelta(days=1)
    while day <= today:
        for boundary in boundaries:
            at = datetime.combine(day, boundary, tzinfo=now.tzinfo)
            if at <= now and _mode_at(at, today, cfg, workday_fn, home_today, away_today) is current:
                prev_m = _mode_at(at - timedelta(microseconds=1), today, cfg, workday_fn, home_today, away_today)
                if mode_target(prev_m, params) < current_target:
                    arrival = at
        day += timedelta(days=1)
    return arrival


def schedule_trajectory(
    now: datetime,
    steps: int,
    cfg: ScheduleConfig,
    params: dict[str, float],
    workday_fn: Callable[[date], bool | None],
    home_today: bool,
    away_today: bool = False,
) -> tuple[list[Mode], list[float]]:
    """生成从 now 起每 5 分钟一步的 (mode_seq, target_seq)。

    「今天离家」开启时，跨日后次日早晨仍按时间表；当天未归时不提前向舒适预热。
    """
    today = now.date()
    modes: list[Mode] = []
    targets: list[float] = []
    for k in range(steps):
        at = now + GRID_STEP * k
        m = _mode_at(at, today, cfg, workday_fn, home_today, away_today)
        modes.append(m)
        targets.append(mode_target(m, params))
    return modes, targets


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
