"""FR-04 出水温度、FR-05 开窗检测、FR-06 供暖需求、FR-07 单个控制周期。"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from enum import StrEnum
from typing import Any

from .models import Advice, AdviceKind, Mode
from .params import DEVICE_FLOW_STEP, FALLBACK_FLOW_C
from .schedule import ScheduleConfig, TargetResult, compute_target, next_rise, preheat_start
from .thermal import ThermalPolicy, shadow_plan

CYCLE_MINUTES = 10
REFERENCE_ROOM = 20.0
WINDOW_MARGIN_FACTOR = 2.0
WINDOW_MARGIN_C = 0.2
COMFORT_OVERHEAT_OFFSET_C = 0.5


# ---------------------------------------------------------------- FR-04

def effective_outdoor(t_out: float, forecast_2h: Sequence[float]) -> float:
    """取当前值与未来 2 小时逐小时预报的平均值，降温和回暖都能提前反映；预报缺失时用当前值。"""
    values = [t_out, *forecast_2h]
    return sum(values) / len(values)


def curve_flow(params: dict[str, float], t_out_eff: float, target: float) -> float:
    """气候补偿 + 目标平移（不含积分）。"""
    return (
        params["curve_base"]
        + params["curve_slope"] * (REFERENCE_ROOM - t_out_eff)
        + (target - REFERENCE_ROOM) * params["target_shift_coef"]
    )


def integral_increment(
    integral: float,
    params: dict[str, float],
    target: float,
    room: float,
    dt_h: float,
    curve_part: float,
) -> float:
    """含防积分饱和的积分增量（Q-25 / D-21）。"""
    inc = params["ki"] * (target - room) * dt_h
    out = curve_part + integral
    lo, hi = params["flow_min"], params["flow_max"]
    if inc > 0 and out + inc > hi:
        inc = max(0.0, hi - out)
    elif inc < 0 and out + inc < lo:
        inc = min(0.0, lo - out)
    return inc


def clamp_integral(value: float, params: dict[str, float]) -> float:
    limit = params["integral_limit"]
    return max(-limit, min(limit, value))


def quantize_flow(raw: float, params: dict[str, float]) -> int:
    """限幅并按设备步长取整；上下限已校验为可表示值。"""
    lo, hi = int(params["flow_min"]), int(params["flow_max"])
    stepped = round(raw / DEVICE_FLOW_STEP) * DEVICE_FLOW_STEP
    return int(max(lo, min(hi, stepped)))


# ---------------------------------------------------------------- FR-05

def normal_drop_10min(room: float, t_out: float, cooling_k: float) -> float:
    """按简化热平衡估计正常 10 分钟掉温（D-14）。"""
    return max(cooling_k * (room - t_out), 0.0) * (10 / 60)


def window_threshold(room: float, t_out: float, cooling_k: float, params: dict[str, float]) -> float:
    return max(
        params["window_drop_c"],
        normal_drop_10min(room, t_out, cooling_k) * WINDOW_MARGIN_FACTOR + WINDOW_MARGIN_C,
    )


def detect_window(
    now: datetime,
    window_sensor_open: bool | None,
    drop_10min: float | None,
    room: float,
    t_out: float,
    cooling_k: float,
    params: dict[str, float],
    freeze_until: datetime | None,
    rise_10min: float | None = None,
    drop_sensor: str | None = None,
    rise_sensor: str | None = None,
) -> tuple[datetime | None, str | None]:
    """返回 (新的冻结截止时间, 触发原因)。

    无门窗传感器时，每个室温传感器只与自身 10 分钟前的读数比较：快速下降视为开窗；
    快速上升视为关窗后的回升（地暖本身达不到这种升温速度），同样冻结积分。
    """
    freeze = timedelta(minutes=params["window_freeze_min"])
    if window_sensor_open:
        return now + freeze, "门窗传感器显示开窗"
    if window_sensor_open is None:
        threshold = window_threshold(room, t_out, cooling_k, params)
        if drop_10min is not None and drop_10min > threshold:
            who = f"{drop_sensor} " if drop_sensor else ""
            return now + freeze, f"{who}10 分钟降温 {drop_10min:.2f}°C 超过阈值 {threshold:.2f}°C，疑似开窗"
        if rise_10min is not None and rise_10min > params["window_drop_c"]:
            who = f"{rise_sensor} " if rise_sensor else ""
            return now + freeze, (
                f"{who}10 分钟升温 {rise_10min:.2f}°C 超过阈值 {params['window_drop_c']:.2f}°C，疑似关窗后回升"
            )
    if freeze_until is not None and freeze_until <= now:
        freeze_until = None
    return freeze_until, None


# ---------------------------------------------------------------- FR-06

class DemandStopReason(StrEnum):
    LOW_MODE = "low_mode"
    COMFORT_OVERHEAT = "comfort_overheat"


def next_heat_demand(
    previous: bool | None,
    previous_stop_reason: DemandStopReason | None,
    mode: Mode,
    room: float,
    target: float,
    params: dict[str, float],
    comfort_stop_ready: bool,
) -> tuple[bool, DemandStopReason | None]:
    """分别保持低目标和舒适过热停供的回差。"""
    if previous is None:
        previous = True
    if mode in (Mode.AWAY, Mode.SLEEP):
        if previous and room > target + params["demand_stop_offset"]:
            return False, DemandStopReason.LOW_MODE
        if not previous and room > target:
            return False, DemandStopReason.LOW_MODE
        return True, None
    if previous:
        if comfort_stop_ready:
            return False, DemandStopReason.COMFORT_OVERHEAT
        return True, None
    resume_at = target - params["comfort_tolerance"] if previous_stop_reason is DemandStopReason.COMFORT_OVERHEAT else target
    if room <= resume_at:
        return True, None
    return False, previous_stop_reason or DemandStopReason.LOW_MODE


# ---------------------------------------------------------------- FR-07

@dataclass
class ControlState:
    integral: float = 0.0
    heat_demand: bool | None = None
    freeze_until: datetime | None = None
    last_cycle_at: datetime | None = None
    last_target: float | None = None
    preheat_at: datetime | None = None
    preheat_for: Mode | None = None
    arrival_at: datetime | None = None
    arrival_for: Mode | None = None
    demand_stop_reason: DemandStopReason | None = None
    confirmed_min_since: datetime | None = None
    comfort_over_since: datetime | None = None
    eco_stage: bool = False
    """舒适过热时已切到节能模式、尚未停供（D-27）。"""
    eco_confirmed_since: datetime | None = None
    model_preheat: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "model_preheat": self.model_preheat,
            "integral": self.integral,
            "heat_demand": self.heat_demand,
            "freeze_until": self.freeze_until.isoformat() if self.freeze_until else None,
            "last_cycle_at": self.last_cycle_at.isoformat() if self.last_cycle_at else None,
            "last_target": self.last_target,
            "preheat_at": self.preheat_at.isoformat() if self.preheat_at else None,
            "preheat_for": str(self.preheat_for) if self.preheat_for else None,
            "arrival_at": self.arrival_at.isoformat() if self.arrival_at else None,
            "arrival_for": str(self.arrival_for) if self.arrival_for else None,
            "demand_stop_reason": str(self.demand_stop_reason) if self.demand_stop_reason else None,
            "eco_stage": self.eco_stage,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> ControlState:
        data = data or {}

        def ts(v: str | None) -> datetime | None:
            return datetime.fromisoformat(v) if v else None

        return cls(
            model_preheat=data.get("model_preheat") is True,
            integral=float(data.get("integral", 0.0)),
            heat_demand=data.get("heat_demand"),
            freeze_until=ts(data.get("freeze_until")),
            last_cycle_at=ts(data.get("last_cycle_at")),
            last_target=data.get("last_target"),
            preheat_at=ts(data.get("preheat_at")),
            preheat_for=Mode(data["preheat_for"]) if data.get("preheat_for") else None,
            arrival_at=ts(data.get("arrival_at")),
            arrival_for=Mode(data["arrival_for"]) if data.get("arrival_for") else None,
            demand_stop_reason=DemandStopReason(data["demand_stop_reason"]) if data.get("demand_stop_reason") else None,
            eco_stage=bool(data.get("eco_stage", False)),
        )


@dataclass(frozen=True)
class CycleInputs:
    now: datetime
    room: float
    room_mask_changed: bool
    drop_10min: float | None
    t_out: float
    forecast_2h: Sequence[float]
    window_sensor_open: bool | None
    workday_fn: Callable[[date], bool | None]
    home_today: bool
    cooling_k: float
    last_execution_failed: bool = False
    rise_10min: float | None = None
    drop_sensor: str | None = None
    rise_sensor: str | None = None
    away_today: bool = False
    confirmed_min_flow: bool = False
    boiler_heating: bool | None = None
    stop_feedback_pending: bool = False
    eco_stage_enabled: bool = False
    base_preset: str = "normal"
    boiler_preset: str | None = None


@dataclass
class CycleResult:
    advice: Advice
    state: ControlState
    target: TargetResult
    t_out_eff: float
    curve_part: float
    window_reason: str | None
    integral_note: str
    details: dict[str, Any] = field(default_factory=dict)

    def decision_summary(self) -> dict[str, Any]:
        return {
            "mode": self.target.mode_label, "target": self.target.target,
            "heat_demand": self.advice.heat_demand,
            "flow": self.advice.flow_setpoint_c if self.advice.heat_demand else None,
            "preset": self.advice.preset if self.advice.heat_demand else None,
        }


def run_cycle(
    inputs: CycleInputs,
    state: ControlState,
    params: dict[str, float],
    schedule: ScheduleConfig,
    param_version: str,
    policy: ThermalPolicy | None = None,
) -> CycleResult:
    now = inputs.now
    t_eff = effective_outdoor(inputs.t_out, inputs.forecast_2h)
    target = compute_target(
        now, inputs.room, t_eff, schedule, params, inputs.workday_fn, inputs.home_today,
        inputs.away_today, None if state.model_preheat else state.preheat_at, state.preheat_for, state.last_target,
    )
    details: dict[str, Any] = {}
    if policy:
        target = TargetResult(target.mode, target.scheduled_target, target.scheduled_target,
                              scheduled_arrival_at=target.scheduled_arrival_at)
        rise = next_rise(now, schedule, params, inputs.workday_fn, inputs.home_today, inputs.away_today)
        if rise:
            arrival, mode, goal = rise
            existing = max(preheat_start(params, inputs.room, goal, t_eff, arrival),
                           arrival - timedelta(hours=params["preheat_lookahead_h"]))
            if inputs.boiler_heating:
                existing = min(existing, now)
            details = shadow_plan(policy.params, policy.state, now, arrival, goal, params["flow_max"], t_eff, existing,
                                  policy.duty, policy.cloud)
            start = datetime.fromisoformat(details["model_start_at"]) if details["model_start_at"] else None
            held = (state.model_preheat and state.preheat_at == arrival
                    and state.preheat_for == mode and state.last_target == goal)
            # 已供暖时，避免停供后受最短停供时间限制而错过启动窗口。
            reserve = CYCLE_MINUTES + (params["min_off_min"] if inputs.boiler_heating else 0)
            if held or start is None or (start < arrival and start <= now + timedelta(minutes=reserve)):
                target = replace(target, target=goal, preheat_for=mode, preheat_at=arrival)

    freeze_until, window_reason = state.freeze_until, None
    if not inputs.room_mask_changed:
        freeze_until, window_reason = detect_window(
            now, inputs.window_sensor_open, inputs.drop_10min, inputs.room,
            inputs.t_out, inputs.cooling_k, params, state.freeze_until,
            inputs.rise_10min, inputs.drop_sensor, inputs.rise_sensor,
        )
    elif freeze_until is not None and freeze_until <= now:
        freeze_until = None
    frozen = freeze_until is not None and freeze_until > now

    effective_mode = target.preheat_for or target.mode
    comfort_overheat = (
        effective_mode is Mode.COMFORT
        and inputs.room > target.target + COMFORT_OVERHEAT_OFFSET_C
    )
    evidence_gap = (
        state.last_cycle_at is None
        or now < state.last_cycle_at
        or now - state.last_cycle_at > timedelta(minutes=CYCLE_MINUTES * 1.5)
        or state.last_target != target.target
        or inputs.room_mask_changed
    )
    min_since = None if evidence_gap else state.confirmed_min_since
    over_since = None if evidence_gap else state.comfort_over_since
    if effective_mode is Mode.COMFORT and inputs.confirmed_min_flow and not inputs.room_mask_changed:
        min_since = min_since or now
    else:
        min_since = None
    if comfort_overheat and not inputs.room_mask_changed:
        over_since = over_since or now
    else:
        over_since = None
    stop_ready = (
        min_since is not None
        and over_since is not None
        and now - min_since >= timedelta(minutes=params["limit_low_minutes"])
        and now - over_since >= timedelta(minutes=params["limit_overshoot_minutes"])
    )
    previous_demand = state.heat_demand
    previous_reason = state.demand_stop_reason
    recheck_overheat = (
        previous_demand is False
        and previous_reason is DemandStopReason.COMFORT_OVERHEAT
        and inputs.boiler_heating is True
        and not inputs.stop_feedback_pending
        and (evidence_gap or state.confirmed_min_since is None or not inputs.confirmed_min_flow)
    )
    if recheck_overheat:
        previous_demand, previous_reason = True, None

    # D-27 节能档：普通基础预设下，舒适过热先切节能模式，节能模式下仍过热满 X-15 才停供
    eco_allowed = inputs.eco_stage_enabled and inputs.base_preset == "normal"
    eco_stage = (
        eco_allowed
        and state.eco_stage
        and effective_mode is Mode.COMFORT
        and previous_demand is not False
        and inputs.room > target.target - params["comfort_tolerance"]
    )
    eco_since = None if evidence_gap or not eco_stage else state.eco_confirmed_since
    if (
        eco_stage
        and inputs.boiler_preset == "energy_saving"
        and inputs.confirmed_min_flow
        and not inputs.room_mask_changed
    ):
        eco_since = eco_since or now
    else:
        eco_since = None
    if eco_stage:
        stop_ready = (
            eco_since is not None
            and over_since is not None
            and now - max(eco_since, over_since) >= timedelta(minutes=params["limit_overshoot_minutes"])
        )
    elif eco_allowed and stop_ready and previous_demand is not False:
        eco_stage, stop_ready = True, False
    demand, stop_reason = next_heat_demand(
        previous_demand, previous_reason, effective_mode, inputs.room, target.target, params, stop_ready,
    )
    if policy and not demand and stop_reason is DemandStopReason.LOW_MODE:
        if target.preheat_for or not policy.can_coast(params["min_off_min"] + CYCLE_MINUTES, target.target):
            demand, stop_reason = True, None
    if not demand:
        eco_stage, eco_since = False, None
    curve = curve_flow(params, t_eff, target.target)

    cycle_h = CYCLE_MINUTES / 60
    if state.last_cycle_at is None:
        dt_h = cycle_h
    else:
        dt_h = min((now - state.last_cycle_at).total_seconds() / 3600, cycle_h * 1.5)
        dt_h = max(dt_h, 0.0)

    integral = state.integral
    if policy:
        note = "热模型调控，保留原曲线积分"
    elif frozen:
        note = "开窗冻结，不累加"
    elif not demand or state.heat_demand is False:
        note = "供暖需求关闭，不累加"
    elif inputs.last_execution_failed:
        note = "上次执行失败，不累加"
    elif inputs.room_mask_changed:
        note = "传感器屏蔽状态变化，本周期不累加"
    else:
        inc = integral_increment(integral, params, target.target, inputs.room, dt_h, curve)
        integral = clamp_integral(integral + inc, params)
        note = f"累加 {inc:+.3f}°C"
    integral = clamp_integral(integral, params)

    flow = (
        int(params["flow_min"]) if comfort_overheat or eco_stage else quantize_flow(curve + integral, params)
    )
    if policy and demand and not comfort_overheat and not eco_stage:
        duration = target.preheat_at - now if target.preheat_at else timedelta(hours=2)
        flow = policy.flow_for(duration, target.target, int(params["flow_min"]), int(params["flow_max"]))

    arrival_at, arrival_for = target.preheat_at, target.preheat_for
    if (
        arrival_at is None
        and state.arrival_at is not None
        and state.arrival_at <= now
        and state.arrival_for is target.mode
        and state.last_target == target.target
        and state.arrival_at.timetz().replace(tzinfo=None) in (
            time(), schedule.sleep_start, schedule.sleep_end, schedule.away_start, schedule.away_end,
        )
    ):
        arrival_at, arrival_for = state.arrival_at, state.arrival_for
    if arrival_at is None and target.scheduled_arrival_at is not None:
        scheduled_at = target.scheduled_arrival_at
        crossed = state.last_cycle_at is not None and state.last_cycle_at < scheduled_at <= now
        fresh_start = state.last_cycle_at is None and not inputs.home_today and not inputs.away_today
        if crossed or fresh_start:
            arrival_at, arrival_for = scheduled_at, target.mode

    new_state = replace(
        state,
        model_preheat=policy is not None and target.preheat_at is not None,
        integral=integral,
        heat_demand=demand,
        freeze_until=freeze_until if frozen else None,
        last_cycle_at=now,
        last_target=target.target,
        preheat_at=target.preheat_at,
        preheat_for=target.preheat_for,
        arrival_at=arrival_at,
        arrival_for=arrival_for,
        demand_stop_reason=stop_reason,
        confirmed_min_since=min_since,
        comfort_over_since=over_since,
        eco_stage=eco_stage,
        eco_confirmed_since=eco_since,
    )
    preset = "energy_saving" if eco_stage else inputs.base_preset
    advice = Advice(
        advice_id=uuid.uuid4().hex,
        kind=AdviceKind.NORMAL,
        generated_at=now,
        heat_demand=demand,
        flow_setpoint_c=flow,
        param_version=param_version,
        preset=preset,
        reason={
            "strategy": "thermal" if policy else "curve",
            "mode": target.mode_label,
            "target": round(target.target, 2),
            "room": round(inputs.room, 2),
            "t_out": round(inputs.t_out, 2),
            "t_out_eff": round(t_eff, 2),
            "integral": round(integral, 3),
            "window": frozen,
            "comfort_overheat": comfort_overheat,
            "overheat_recheck": recheck_overheat,
            "demand_stop_reason": str(stop_reason) if stop_reason else None,
            "confirmed_min_since": min_since.isoformat() if min_since else None,
            "comfort_over_since": over_since.isoformat() if over_since else None,
            "eco_stage": eco_stage,
            "eco_confirmed_since": eco_since.isoformat() if eco_since else None,
            "preset": preset,
            "preheat_at": target.preheat_at.isoformat() if target.preheat_at else None,
            "arrival_at": arrival_at.isoformat() if arrival_at else None,
        },
    )
    return CycleResult(advice, new_state, target, t_eff, curve, window_reason, note, details)


def fallback_advice(now: datetime, param_version: str, reason: str, boiler_state: dict[str, Any]) -> Advice:
    """FR-09 异常回退建议：请求供暖并设 45°C，仍须通过闸门。"""
    return Advice(
        advice_id=uuid.uuid4().hex,
        kind=AdviceKind.FALLBACK,
        generated_at=now,
        heat_demand=True,
        flow_setpoint_c=FALLBACK_FLOW_C,
        param_version=param_version,
        reason={"fallback_reason": reason, "boiler": boiler_state},
    )
