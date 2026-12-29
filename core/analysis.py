"""FR-13 每日运行汇总、FR-14 启停与控温误差统计（纯热模型精简版）。

已移除原气候补偿曲线规则调参（P-04/P-05/P-10）、积分均值统计与照度标记（FR-19）。
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, tzinfo
from statistics import mean
from typing import Any

from .params import DEGREE_DAY_BASE
from .series import (
    GRID_STEP,
    Series,
    counter_delta,
    coverage,
    grid,
    resample,
    to_bool,
    to_text,
    weighted_room,
)

COVERAGE_MIN = 0.9


@dataclass
class AnalysisInputs:
    start: datetime
    end: datetime
    tz: tzinfo
    room_sensors: dict[str, tuple[float, Series]]
    outdoor: Series
    gas: Series
    scheduled_target: Series
    target: Series
    mode: Series
    demand: Series
    freeze: Series
    hvac: Series
    burner: Series | None = None
    preset: Series | None = None
    burner_burning_states: tuple[str, ...] = ("Burning", "燃烧中", "32")


@dataclass
class DailySummary:
    day: str
    coverage: dict[str, float]
    gas_m3: float | None
    gas_resets_skipped: int
    degree_days: float | None
    gas_per_degree_day: float | None
    t_out_mean: float | None
    room_mean: float | None
    comfort_p95_error: float | None
    """舒适时段（排除开窗冻结）室温偏离目标的 95% 分位绝对误差（°C）。"""
    max_overshoot: float | None
    arrival_below_tolerance_minutes: int | None
    full_target_late_minutes: int | None
    arrival_criteria: dict[str, float] | None
    excluded_minutes: dict[str, int]
    demand_switches: int
    hvac_switches: int
    burner_starts: int | None
    burner_minutes: float | None
    burner_runs: list[float] = field(default_factory=list)
    preset_stats: dict[str, dict[str, float | None]] = field(default_factory=dict)

    def coverage_ok(self) -> bool:
        return bool(self.coverage) and min(self.coverage.values()) >= COVERAGE_MIN

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _transitions(values: list[Any]) -> int:
    count = 0
    prev = None
    for v in values:
        if v is None:
            continue
        if prev is not None and v != prev:
            count += 1
        prev = v
    return count


def _p95(values: list[float]) -> float | None:
    if not values:
        return None
    s = sorted(values)
    return round(s[int(0.95 * (len(s) - 1))], 3)


def _arrival_flags(points, room, sched, freeze, params):
    """分别标记到点容差和完整目标的未达时段；None 表示证据不足。"""
    floor_flags: list[bool | None] = []
    full_flags: list[bool | None] = []
    previous = None
    arrival = None
    floor_pending = full_pending = False
    floor_uncertain = full_uncertain = False
    for i, now in enumerate(points):
        goal = sched[i]
        valid = room[i] is not None and freeze[i] is False
        if goal is None:
            floor_flags.append(None)
            full_flags.append(None)
            previous = None
            continue
        if previous is None:
            arrival = None
            floor_pending = not valid or room[i] < goal - params["comfort_tolerance"]
            full_pending = not valid or room[i] < goal
            floor_uncertain, full_uncertain = floor_pending, full_pending
        elif goal != previous:
            arrival = now if goal > previous else None
            floor_pending = full_pending = arrival is not None
            floor_uncertain = full_uncertain = False
        previous = goal

        floor_flag: bool | None = False
        if floor_pending:
            if not valid:
                floor_uncertain = True
                floor_flag = None
            elif room[i] >= goal - params["comfort_tolerance"]:
                floor_pending = False
            else:
                floor_flag = None if floor_uncertain or arrival is None else True

        full_flag: bool | None = False
        if full_pending:
            if not valid:
                full_uncertain = True
            elif room[i] >= goal:
                full_pending = False
            if full_pending and (arrival is None or now >= arrival + timedelta(minutes=params["arrival_grace"])):
                full_flag = None if full_uncertain or arrival is None else True

        floor_flags.append(floor_flag)
        full_flags.append(full_flag)
    return floor_flags, full_flags


def _effective_mode(hvac: list[str | None], preset: list[str | None] | None) -> list[str | None]:
    out: list[str | None] = []
    for i, h in enumerate(hvac):
        if h == "heat":
            out.append((preset[i] if preset else None) or "heat")
        else:
            out.append(h)
    return out


def _stopped(mode: str | None) -> bool | None:
    if mode is None:
        return None
    return mode in ("off", "outdoor")


def summarize(inputs: AnalysisInputs, params: dict[str, float]) -> list[DailySummary]:
    points = grid(inputs.start, inputs.end)
    if not points:
        return []
    n = len(points)
    step_min = GRID_STEP.total_seconds() / 60

    room_by_sensor = {
        eid: (w, resample(series, points)) for eid, (w, series) in inputs.room_sensors.items()
    }
    room = weighted_room(room_by_sensor, n)
    t_out = resample(inputs.outdoor, points)
    gas = resample(inputs.gas, points)
    sched = resample(inputs.scheduled_target, points)
    target = resample(inputs.target, points)
    mode = resample(inputs.mode, points, to_text)
    demand = resample(inputs.demand, points, to_bool)
    freeze = resample(inputs.freeze, points, to_bool)
    hvac = _effective_mode(
        resample(inputs.hvac, points, to_text),
        resample(inputs.preset, points, to_text) if inputs.preset else None,
    )
    burner = resample(inputs.burner, points, to_text) if inputs.burner else None
    arrival_floor, arrival_full = _arrival_flags(points, room, sched, freeze, params)

    by_day: dict[date, list[int]] = defaultdict(list)
    for i, p in enumerate(points):
        by_day[p.astimezone(inputs.tz).date()].append(i)

    summaries = []
    for day, idx in sorted(by_day.items()):
        summaries.append(
            _summarize_day(day, idx, room, t_out, gas, target, mode, demand,
                           freeze, hvac, burner, inputs, params, step_min,
                           arrival_floor, arrival_full)
        )
    return summaries


def _summarize_day(day, idx, room, t_out, gas, target, mode, demand,
                   freeze, hvac, burner, inputs, params, step_min,
                   arrival_floor, arrival_full) -> DailySummary:
    cov = {
        "室温（加权）": coverage(room[i] for i in idx),
        "室外温度": coverage(t_out[i] for i in idx),
        "燃气表": coverage(gas[i] for i in idx),
        "目标室温": coverage(target[i] for i in idx),
        "锅炉采暖": coverage(hvac[i] for i in idx),
    }

    excluded_min: dict[str, int] = defaultdict(int)
    excluded = []
    for i in idx:
        reason = "开窗冻结" if freeze[i] else None
        excluded.append(reason)
        if reason:
            excluded_min[reason] += int(step_min)

    day_gas = [gas[i] for i in idx]
    if idx[-1] + 1 < len(gas):
        day_gas.append(gas[idx[-1] + 1])
    gas_m3, resets = counter_delta(day_gas)

    outs = [t_out[i] for i in idx if t_out[i] is not None]
    t_mean = mean(outs) if outs else None
    dd = max(DEGREE_DAY_BASE - t_mean, 0.0) if t_mean is not None else None
    gas_per_dd = gas_m3 / dd if gas_m3 is not None and dd else None

    rooms = [room[i] for i in idx if room[i] is not None]
    overs = [
        room[i] - target[i]
        for k, i in enumerate(idx)
        if room[i] is not None
        and target[i] is not None
        and excluded[k] is None
        and (
            (mode[i] or "").startswith("preheat")
            or mode[i] == "comfort"
            or demand[i] is True
        )
    ]
    comfort_abs_errs = [
        abs(room[i] - target[i])
        for k, i in enumerate(idx)
        if room[i] is not None and target[i] is not None and excluded[k] is None and mode[i] == "comfort"
    ]

    burner_starts = burner_minutes = None
    burner_runs: list[float] = []
    modes = [hvac[i] for i in idx]
    per_mode: dict[str, dict[str, Any]] = {}
    for k, m in enumerate(modes):
        if m is None:
            continue
        st = per_mode.setdefault(m, {"minutes": 0.0, "outdoor": [], "starts": 0, "burn": 0.0, "runs": []})
        st["minutes"] += step_min
        if t_out[idx[k]] is not None:
            st["outdoor"].append(t_out[idx[k]])
    if burner is not None:
        states = [
            (b in inputs.burner_burning_states) if b is not None else None for b in (burner[i] for i in idx)
        ]
        starts = 0
        minutes = 0.0
        prev = None
        run = None
        run_mode = None
        for s, m in zip(states, modes):
            st = per_mode.get(m) if m is not None else None
            if s is True and prev is False:
                starts += 1
                run = 0
                run_mode = m
                if st is not None:
                    st["starts"] += 1
            if s is True:
                minutes += step_min
                if st is not None:
                    st["burn"] += step_min
                if run is not None:
                    run += 1
            if s is False and prev is True and run is not None:
                duration = run * step_min
                burner_runs.append(duration)
                if run_mode in per_mode:
                    per_mode[run_mode]["runs"].append(duration)
                run = None
            if s is None:
                run = None
            prev = s
        if any(s is not None for s in states):
            burner_starts = starts
            burner_minutes = minutes

    has_burner = burner_starts is not None
    preset_stats = {
        m: {
            "minutes": st["minutes"],
            "t_out_mean": round(mean(st["outdoor"]), 2) if st["outdoor"] else None,
            "burner_starts": st["starts"] if has_burner else None,
            "starts_per_hour": round(st["starts"] / (st["minutes"] / 60), 2)
            if has_burner and st["minutes"] else None,
            "burn_minutes": st["burn"] if has_burner else None,
            "mean_run_minutes": round(mean(st["runs"]), 1) if has_burner and st["runs"] else None,
            "mean_idle_minutes": round((st["minutes"] - st["burn"]) / st["starts"], 1)
            if has_burner and st["starts"] else None,
        }
        for m, st in sorted(per_mode.items())
    }

    floor_minutes = None if any(arrival_floor[i] is None for i in idx) else sum(
        int(step_min) for i in idx if arrival_floor[i]
    )
    full_minutes = None if any(arrival_full[i] is None for i in idx) else sum(
        int(step_min) for i in idx if arrival_full[i]
    )
    return DailySummary(
        day=day.isoformat(),
        coverage={k: round(v, 3) for k, v in cov.items()},
        gas_m3=round(gas_m3, 3) if gas_m3 is not None else None,
        gas_resets_skipped=resets,
        degree_days=round(dd, 2) if dd is not None else None,
        gas_per_degree_day=round(gas_per_dd, 4) if gas_per_dd is not None else None,
        t_out_mean=round(t_mean, 2) if t_mean is not None else None,
        room_mean=round(mean(rooms), 2) if rooms else None,
        comfort_p95_error=_p95(comfort_abs_errs),
        max_overshoot=round(max(overs), 2) if overs else None,
        arrival_below_tolerance_minutes=floor_minutes,
        full_target_late_minutes=full_minutes,
        arrival_criteria={"comfort_tolerance": params["comfort_tolerance"], "arrival_grace": params["arrival_grace"]},
        excluded_minutes=dict(excluded_min),
        demand_switches=_transitions([demand[i] for i in idx]),
        hvac_switches=_transitions([_stopped(m) for m in modes]),
        burner_starts=burner_starts,
        burner_minutes=burner_minutes,
        burner_runs=burner_runs,
        preset_stats=preset_stats,
    )
