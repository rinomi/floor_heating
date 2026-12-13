"""FR-13 每日分析与调参、FR-14 启停统计、FR-19 日照标记。

固定规则，不依赖大模型。调参前做覆盖率检查、按室外温度 / 温差分档、成因判断及
留出日期验证（D-15）；证据不足时不修改。
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, tzinfo
from statistics import mean, median
from typing import Any

from .params import PARAM_SPECS, param_label
from .series import (
    GRID_STEP,
    Series,
    counter_delta,
    coverage,
    grid,
    in_intervals,
    resample,
    to_bool,
    to_text,
    weighted_room,
)

COVERAGE_MIN = 0.9
ARRIVAL_MISS_MIN = 30
OVERSHOOT_RULE_C = 0.8
INTEGRAL_SATURATION = 0.8
OUTDOOR_BIN_C = 3.0
DELTA_BIN_C = 5.0
SLOPE_SPAN_C = 8.0
SLOPE_MIN_BINS = 3
SLOPE_MIN_CORR = 0.6
SEGMENT_MIN = timedelta(hours=1)
HEATUP_FAST_RATIO = 1.25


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
    integral: Series
    freeze: Series
    hvac: Series
    burner: Series | None = None
    illuminance: Series | None = None
    daylight: list[tuple[datetime, datetime]] = field(default_factory=list)
    excluded: list[tuple[datetime, datetime, str]] = field(default_factory=list)
    preset: Series | None = None
    """锅炉预设（已归一为 normal / energy_saving / outdoor / rapid）。"""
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
    max_overshoot: float | None
    arrival_miss_minutes: int | None
    arrival_deficit_degree_minutes: float | None
    heatup_rates: list[dict[str, float]]
    cooling_k: list[float]
    integral_mean: float | None
    integral_by_outdoor_bin: dict[str, float]
    sun_minutes: int
    excluded_minutes: dict[str, int]
    demand_switches: int
    hvac_switches: int
    burner_starts: int | None
    burner_minutes: float | None
    short_cycles: int | None
    transition_day: bool
    burner_runs: list[float] = field(default_factory=list)
    arrival_below_tolerance_minutes: int | None = None
    full_target_late_minutes: int | None = None
    arrival_criteria: dict[str, float] | None = None
    preset_stats: dict[str, dict[str, float | None]] = field(default_factory=dict)
    """按锅炉实际模式（off / normal / energy_saving / outdoor …）分组的时长与燃烧启停统计。"""

    def coverage_ok(self) -> bool:
        return bool(self.coverage) and min(self.coverage.values()) >= COVERAGE_MIN

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def bright_intervals(
    illuminance: Series | None,
    daylight: list[tuple[datetime, datetime]],
    start: datetime,
    end: datetime,
    params: dict[str, float],
) -> list[tuple[datetime, datetime]]:
    """FR-19：白天照度持续达到阈值的时段，记为「可能有日照得热」。夜间灯光不计。"""
    if not illuminance:
        return []
    points = grid(start, end)
    values = resample(illuminance, points)
    min_len = timedelta(minutes=params["bright_min_minutes"])
    result: list[tuple[datetime, datetime]] = []
    seg_start = None
    for p, v in zip(points, values):
        bright = v is not None and v >= params["bright_lux"] and in_intervals(p, daylight)
        if bright and seg_start is None:
            seg_start = p
        elif not bright and seg_start is not None:
            if p - seg_start >= min_len:
                result.append((seg_start, p))
            seg_start = None
    if seg_start is not None and end - seg_start >= min_len:
        result.append((seg_start, end))
    return result


def _segments(flags: list[bool]) -> list[tuple[int, int]]:
    segs = []
    start = None
    for i, f in enumerate(flags):
        if f and start is None:
            start = i
        elif not f and start is not None:
            segs.append((start, i))
            start = None
    if start is not None:
        segs.append((start, len(flags)))
    return segs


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


def _arrival_flags(points, room, sched, freeze, sun, excluded, params):
    """分别标记到点容差和完整目标的未达时段；None 表示证据不足。"""
    floor_flags: list[bool | None] = []
    full_flags: list[bool | None] = []
    previous = None
    arrival = None
    floor_pending = full_pending = False
    floor_uncertain = full_uncertain = False
    for i, now in enumerate(points):
        goal = sched[i]
        valid = (
            room[i] is not None
            and freeze[i] is False
            and not in_intervals(now, sun)
            and not any(a <= now < b for a, b, _ in excluded)
        )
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
    integral = resample(inputs.integral, points)
    freeze = resample(inputs.freeze, points, to_bool)
    hvac = _effective_mode(
        resample(inputs.hvac, points, to_text),
        resample(inputs.preset, points, to_text) if inputs.preset else None,
    )
    burner = resample(inputs.burner, points, to_text) if inputs.burner else None
    sun = bright_intervals(inputs.illuminance, inputs.daylight, inputs.start, inputs.end, params)
    arrival_floor, arrival_full = _arrival_flags(points, room, sched, freeze, sun, inputs.excluded, params)

    by_day: dict[date, list[int]] = defaultdict(list)
    for i, p in enumerate(points):
        by_day[p.astimezone(inputs.tz).date()].append(i)

    summaries = []
    for day, idx in sorted(by_day.items()):
        summaries.append(
            _summarize_day(day, idx, points, room, t_out, gas, sched, target, mode, demand,
                           integral, freeze, hvac, burner, sun, inputs, params, step_min,
                           arrival_floor, arrival_full)
        )
    return summaries


def _effective_mode(hvac: list[str | None], preset: list[str | None] | None) -> list[str | None]:
    """锅炉实际模式：off，或 heat 下的预设；无预设数据时为 heat。"""
    out: list[str | None] = []
    for i, h in enumerate(hvac):
        if h == "heat":
            out.append((preset[i] if preset else None) or "heat")
        else:
            out.append(h)
    return out


def _stopped(mode: str | None) -> bool | None:
    """停供（关机或户外防冻）视为停止供暖需求。"""
    if mode is None:
        return None
    return mode in ("off", "outdoor")


def _summarize_day(day, idx, points, room, t_out, gas, sched, target, mode, demand,
                   integral, freeze, hvac, burner, sun, inputs, params, step_min,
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
    transition_day = any(
        "目标" in why and a <= points[idx[-1]] and b > points[idx[0]]
        for a, b, why in inputs.excluded
    )
    for i in idx:
        p = points[i]
        reason = None
        if freeze[i]:
            reason = "开窗冻结"
        elif in_intervals(p, sun):
            reason = "可能日照得热"
        else:
            for a, b, why in inputs.excluded:
                if a <= p < b:
                    reason = why
                    break
        excluded.append(reason)
        if reason:
            excluded_min[reason] += int(step_min)

    day_gas = [gas[i] for i in idx]
    # 用次日首个点补齐当天最后一段累计差
    if idx[-1] + 1 < len(gas):
        day_gas.append(gas[idx[-1] + 1])
    gas_m3, resets = counter_delta(day_gas)

    outs = [t_out[i] for i in idx if t_out[i] is not None]
    t_mean = mean(outs) if outs else None
    dd = max(params["degree_day_base"] - t_mean, 0.0) if t_mean is not None else None
    gas_per_dd = gas_m3 / dd if gas_m3 is not None and dd else None

    rooms = [room[i] for i in idx if room[i] is not None]
    overs = [
        room[i] - target[i]
        for k, i in enumerate(idx)
        if room[i] is not None and target[i] is not None and excluded[k] is None
    ]

    # 到点达标（按计划目标的升高时刻判断，P-11 / P-12）
    miss_minutes = 0
    deficit = 0.0
    grace = timedelta(minutes=params["arrival_grace"])
    tol = params["comfort_tolerance"]
    for i in range(1, idx[-1] + 1):
        if sched[i] is None or sched[i - 1] is None or sched[i] <= sched[i - 1]:
            continue
        goal = sched[i]
        arrival = points[i]
        j = i
        while j <= idx[-1] and sched[j] == goal:
            if points[j] >= arrival + grace and room[j] is not None:
                if room[j] >= goal - tol:
                    break
                if j >= idx[0] and excluded[j - idx[0]] is None:
                    miss_minutes += int(step_min)
                    deficit += (goal - tol - room[j]) * step_min
            j += 1

    heatup = []
    preheat_flags = [
        (mode[i] or "").startswith("preheat") and demand[i] is True and room[i] is not None
        and excluded[k] is None
        for k, i in enumerate(idx)
    ]
    for a, b in _segments(preheat_flags):
        if (b - a) * GRID_STEP < SEGMENT_MIN:
            continue
        i0, i1 = idx[a], idx[b - 1]
        hours = (points[i1] - points[i0]).total_seconds() / 3600
        deltas = [target[i] - t_out[i] for i in idx[a:b] if target[i] is not None and t_out[i] is not None]
        if hours > 0 and deltas:
            heatup.append({"rate": (room[i1] - room[i0]) / hours, "delta": mean(deltas)})

    cooling = []
    off_flags = [
        demand[i] is False and room[i] is not None and t_out[i] is not None and excluded[k] is None
        for k, i in enumerate(idx)
    ]
    for a, b in _segments(off_flags):
        if (b - a) * GRID_STEP < SEGMENT_MIN:
            continue
        i0, i1 = idx[a], idx[b - 1]
        hours = (points[i1] - points[i0]).total_seconds() / 3600
        diff = mean(room[i] - t_out[i] for i in idx[a:b])
        drop = room[i0] - room[i1]
        if hours > 0 and diff > 3 and drop > 0:
            cooling.append(drop / hours / diff)

    ints = [integral[i] for k, i in enumerate(idx) if integral[i] is not None and excluded[k] is None]
    bins: dict[str, list[float]] = defaultdict(list)
    for k, i in enumerate(idx):
        if integral[i] is not None and t_out[i] is not None and excluded[k] is None:
            bins[_bin_label(t_out[i], OUTDOOR_BIN_C)].append(integral[i])

    burner_starts = burner_minutes = short_cycles = None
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
        short = 0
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
                if params["short_cycle_minutes"] > 0 and duration < params["short_cycle_minutes"]:
                    short += 1
                run = None
            if s is None:
                run = None
            prev = s
        if any(s is not None for s in states):
            burner_starts = starts
            burner_minutes = minutes
            short_cycles = short if params["short_cycle_minutes"] > 0 else None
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
        max_overshoot=round(max(overs), 2) if overs else None,
        arrival_miss_minutes=miss_minutes if floor_minutes is not None and full_minutes is not None else None,
        arrival_deficit_degree_minutes=round(deficit, 1) if floor_minutes is not None and full_minutes is not None else None,
        heatup_rates=heatup,
        cooling_k=[round(k, 4) for k in cooling],
        integral_mean=round(mean(ints), 3) if ints else None,
        integral_by_outdoor_bin={k: round(mean(v), 3) for k, v in sorted(bins.items())},
        sun_minutes=sum(int(step_min) for k, i in enumerate(idx) if excluded[k] == "可能日照得热"),
        excluded_minutes=dict(excluded_min),
        demand_switches=_transitions([demand[i] for i in idx]),
        hvac_switches=_transitions([_stopped(m) for m in modes]),
        burner_starts=burner_starts,
        burner_minutes=burner_minutes,
        short_cycles=short_cycles,
        transition_day=transition_day,
        burner_runs=burner_runs,
        arrival_below_tolerance_minutes=floor_minutes,
        full_target_late_minutes=full_minutes,
        arrival_criteria={"comfort_tolerance": tol, "arrival_grace": params["arrival_grace"]},
        preset_stats=preset_stats,
    )


def _bin_label(value: float, width: float) -> str:
    lo = int((value // width) * width)
    return f"{lo}~{lo + int(width)}"


def _bin_mid(label: str) -> float:
    lo, hi = label.split("~")
    return (float(lo) + float(hi)) / 2


def _corr(xs: list[float], ys: list[float]) -> float | None:
    if len(xs) < 2:
        return None
    mx, my = mean(xs), mean(ys)
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    if sxx == 0 or syy == 0:
        return None
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / (sxx * syy) ** 0.5


@dataclass
class TuningDecision:
    key: str | None
    old: float | None = None
    new: float | None = None
    rule: str = ""
    evidence: list[str] = field(default_factory=list)
    skipped_reason: str | None = None
    curve_delta_at: dict[str, float] = field(default_factory=dict)
    absorb: bool = False
    """吸收积分：曲线变化应同时从积分中扣除，使当前出水不跳变。"""

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _validate_heldout(
    direction: int, heldout: list[DailySummary], params: dict[str, float]
) -> str | None:
    """留出日期验证：提高供热（+1）时留出日不得已过冲；降低供热（−1）时不得已偏冷。"""
    if not heldout:
        return "没有可用于样本外验证的留出日期"
    limit = params["integral_limit"]
    for d in heldout:
        if direction > 0:
            if d.max_overshoot is None:
                return f"留出日期 {d.day} 过冲数据不足，不能验证增加供热"
            if d.max_overshoot is not None and d.max_overshoot > OVERSHOOT_RULE_C:
                return f"留出日期 {d.day} 已有过冲 {d.max_overshoot}°C，增加供热可能变差"
            if d.integral_mean is not None and d.integral_mean < -INTEGRAL_SATURATION * limit / 2:
                return f"留出日期 {d.day} 积分偏低，增加供热可能变差"
        else:
            if d.arrival_below_tolerance_minutes is None or d.full_target_late_minutes is None:
                return f"留出日期 {d.day} 到点数据不足，不能验证降低供热"
            if _has_arrival_miss(d):
                return f"留出日期 {d.day} 到点未达标，降低供热可能变差"
            if d.integral_mean is not None and d.integral_mean > INTEGRAL_SATURATION * limit / 2:
                return f"留出日期 {d.day} 积分偏高，降低供热可能变差"
    return None


def _step(key: str, params: dict[str, float], delta: float) -> tuple[float, float] | None:
    spec = PARAM_SPECS[key]
    old = params[key]
    new = round(old + delta, 4)
    if not spec.minimum <= new <= spec.maximum:
        return None
    return old, new


def _curve_choice(days: list[DailySummary]) -> tuple[str, float | None, str]:
    """判断偏差是整体偏移（P-04）还是斜率（P-05）。返回 (参数, 相关系数, 说明)。"""
    merged: dict[str, list[float]] = defaultdict(list)
    for d in days:
        for label, value in d.integral_by_outdoor_bin.items():
            merged[label].append(value)
    if len(merged) < SLOPE_MIN_BINS:
        return "curve_base", None, f"仅覆盖 {len(merged)} 个室外温度档，不调整斜率"
    mids = [_bin_mid(k) for k in merged]
    span = max(mids) - min(mids)
    if span < SLOPE_SPAN_C:
        return "curve_base", None, f"室外温度跨度 {span:.0f}°C 不足 {SLOPE_SPAN_C:.0f}°C，不调整斜率"
    xs = mids
    ys = [mean(v) for v in merged.values()]
    corr = _corr(xs, ys)
    if corr is not None and abs(corr) >= SLOPE_MIN_CORR:
        return "curve_slope", corr, f"积分与室外温度相关系数 {corr:.2f}，判断为斜率偏差"
    return "curve_base", corr, "积分在各室外温度档基本一致，判断为整体偏移"


def _has_arrival_miss(day: DailySummary) -> bool:
    return any(
        value is not None and value > ARRIVAL_MISS_MIN
        for value in (day.arrival_below_tolerance_minutes, day.full_target_late_minutes)
    )


def _arrival_evidence(day: DailySummary) -> str:
    floor = day.arrival_below_tolerance_minutes
    full = day.full_target_late_minutes
    return (
        f"{day.day} 到点低于容差 {floor if floor is not None else '未知'} 分钟，"
        f"宽限后未达完整目标 {full if full is not None else '未知'} 分钟"
    )


def decide_tuning(
    summaries: list[DailySummary],
    params: dict[str, float],
    current_t_out_eff: float | None = None,
    baseline: dict[str, float] | None = None,
) -> TuningDecision:
    """每次最多修改一个参数；证据不足、验证不通过或超出累计变化上限时不修改。

    baseline 为最近一次用户手动设定或初始校准产生的参数值；自动调整相对它的累计变化不得超过 ParamSpec.auto_drift。
    """
    decision = _decide(summaries, params, current_t_out_eff)
    if decision.key is None or baseline is None or decision.key not in baseline:
        return decision
    drift = PARAM_SPECS[decision.key].auto_drift
    base = baseline[decision.key]
    if drift is not None and abs(decision.new - base) > drift + 1e-9:
        return TuningDecision(
            None, rule=decision.rule, evidence=decision.evidence,
            skipped_reason=(f"{param_label(decision.key)} 自动调整已达累计上限 ±{drift}"
                            f"（用户设定值 {base}，当前 {decision.old}），请结合报告人工评估"),
        )
    return decision


def _decide(
    summaries: list[DailySummary],
    params: dict[str, float],
    current_t_out_eff: float | None,
) -> TuningDecision:
    if not summaries:
        return TuningDecision(None, skipped_reason="没有可分析的日期")
    low = [d for d in summaries if not d.coverage_ok()]
    if low:
        detail = "；".join(
            f"{d.day} " + "、".join(f"{k} {v:.0%}" for k, v in d.coverage.items() if v < COVERAGE_MIN)
            for d in low
        )
        return TuningDecision(None, skipped_reason=f"数据覆盖率低于 90%，跳过调参：{detail}")

    usable = [d for d in summaries if not d.transition_day]
    if len(usable) < 2:
        return TuningDecision(None, skipped_reason="排除目标变更过渡期后有效天数不足 2 天")

    misses = [d for d in usable if _has_arrival_miss(d)]
    over = [d for d in usable if d.max_overshoot is not None and d.max_overshoot > OVERSHOOT_RULE_C]
    if misses and over:
        evidence = [_arrival_evidence(d) for d in misses]
        evidence += [f"{d.day} 过冲 {d.max_overshoot}°C" for d in over]
        return TuningDecision(None, rule="回温不足与过冲并存", evidence=evidence,
                              skipped_reason="回温不足与过冲证据冲突，无法可靠判断调整方向")
    incomplete = [
        d for d in usable
        if d.arrival_below_tolerance_minutes is None or d.full_target_late_minutes is None or d.max_overshoot is None
    ]
    if incomplete:
        return TuningDecision(None, skipped_reason="到点或过冲数据不足，无法平衡评估：" + "、".join(d.day for d in incomplete))

    # 规则 1：同一温差档连续多日到点未达标 → P-10 −0.05
    by_bin: dict[str, list[DailySummary]] = defaultdict(list)
    for d in misses:
        if d.t_out_mean is not None:
            by_bin[_bin_label(params["comfort_temp"] - d.t_out_mean, DELTA_BIN_C)].append(d)
    for label, days in by_bin.items():
        if _has_consecutive(days):
            evidence = [f"{_arrival_evidence(d)}（温差档 {label}°C）" for d in days]
            heldout = [d for d in usable if d not in days]
            if why := _validate_heldout(+1, heldout, params):
                return TuningDecision(None, rule="回温不足", evidence=evidence, skipped_reason=why)
            step = _step("heatup_rate", params, -PARAM_SPECS["heatup_rate"].auto_step)
            if step is None:
                return TuningDecision(None, rule="回温不足", evidence=evidence,
                                      skipped_reason="P-10 已到允许范围下限")
            return TuningDecision("heatup_rate", step[0], step[1], "同一温差档连续多日到点未达标，提前预热", evidence)

    # 规则 2：同一室外温度档多日过冲（已排除日照、开窗、目标变更过渡期）→ P-04 / P-05 降低
    over_bins: dict[str, list[DailySummary]] = defaultdict(list)
    for d in over:
        if d.t_out_mean is not None:
            over_bins[_bin_label(d.t_out_mean, OUTDOOR_BIN_C)].append(d)
    for label, days in over_bins.items():
        if len(days) >= 2:
            evidence = [f"{d.day} 过冲 {d.max_overshoot}°C（室外档 {label}°C）" for d in days]
            return _curve_decision(-1, days, usable, params, "多日过冲", evidence, current_t_out_eff)

    # 规则 3：积分长期接近上限 → 吸收进曲线
    ints = [d.integral_mean for d in usable if d.integral_mean is not None]
    limit = params["integral_limit"]
    if ints and limit > 0 and abs(mean(ints)) > INTEGRAL_SATURATION * limit:
        direction = 1 if mean(ints) > 0 else -1
        evidence = [f"近 {len(ints)} 天积分均值 {mean(ints):.2f}°C，超过上限 {limit}°C 的 80%"]
        days = [d for d in usable if d.integral_mean is not None and abs(d.integral_mean) > INTEGRAL_SATURATION * limit]
        return _curve_decision(direction, days or usable, usable, params, "积分长期接近上限", evidence,
                               current_t_out_eff, absorb=True)

    # 规则 4：连续多日实测回温明显快于 P-10 且无到点未达标 → P-10 +0.05，推迟预热以节能
    fast = _fast_heatup_days(usable, params)
    if not misses and _has_consecutive(fast):
        step = _step("heatup_rate", params, PARAM_SPECS["heatup_rate"].auto_step)
        if step is not None:
            evidence = [f"{d.day} 实测回温（按温差归一）中位数 {median(_normalized_heatup(d, params)):.2f}°C/h"
                        for d in fast]
            evidence.append(f"均不低于 P-10×{HEATUP_FAST_RATIO}，且期间无到点未达标")
            return TuningDecision("heatup_rate", step[0], step[1], "连续多日回温快于估计，推迟预热", evidence)

    return TuningDecision(None, skipped_reason="未发现需要调整的系统性偏差")


def _normalized_heatup(day: DailySummary, params: dict[str, float]) -> list[float]:
    """把实测回温速度折算到 X-19 参考温差下，与 P-10 同口径（与预热规划使用同一温差修正）。"""
    out = []
    for item in day.heatup_rates:
        factor = min(max(params["heatup_ref_delta"] / max(item["delta"], 1.0), 0.5), 1.25)
        out.append(item["rate"] / factor)
    return out


def _fast_heatup_days(days: list[DailySummary], params: dict[str, float]) -> list[DailySummary]:
    threshold = params["heatup_rate"] * HEATUP_FAST_RATIO
    return [d for d in days if d.heatup_rates and median(_normalized_heatup(d, params)) >= threshold]


def _has_consecutive(days: list[DailySummary]) -> bool:
    dates = sorted(date.fromisoformat(d.day) for d in days)
    return any((b - a).days == 1 for a, b in zip(dates, dates[1:]))


def _curve_decision(direction, evidence_days, usable, params, rule, evidence, t_eff, absorb=False) -> TuningDecision:
    key, corr, why = _curve_choice(usable)
    evidence = [*evidence, why]
    heldout = [d for d in usable if d not in evidence_days]
    if absorb:
        # 吸收积分不改变当前输出，验证改为要求留出日期的偏差方向一致
        same_sign = [d for d in heldout if d.integral_mean is not None and d.integral_mean * direction > 0]
        if not heldout or len(same_sign) < len(heldout):
            return TuningDecision(None, rule=rule, evidence=evidence,
                                  skipped_reason="留出日期不足或偏差方向不一致，样本外验证不通过")
    elif why_not := _validate_heldout(direction, heldout, params):
        return TuningDecision(None, rule=rule, evidence=evidence, skipped_reason=why_not)

    if key == "curve_slope":
        # 积分随室外变冷而升高（负相关）说明斜率偏低
        delta = PARAM_SPECS["curve_slope"].auto_step * (1 if (corr or 0) < 0 else -1)
        if absorb is False and delta * direction < 0:
            return TuningDecision(None, rule=rule, evidence=evidence,
                                  skipped_reason="斜率方向与现象不一致，不修改")
    else:
        delta = PARAM_SPECS["curve_base"].auto_step * direction
    step = _step(key, params, delta)
    if step is None:
        return TuningDecision(None, rule=rule, evidence=evidence,
                              skipped_reason=f"{param_label(key)} 已到允许范围边界")
    decision = TuningDecision(key, step[0], step[1], rule, evidence, absorb=absorb)
    if t_eff is not None:
        curve_change = delta if key == "curve_base" else delta * (20 - t_eff)
        decision.curve_delta_at = {"t_out_eff": t_eff, "curve_change": curve_change}
    return decision
