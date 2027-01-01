"""FR-05 开窗检测、FR-06 供暖需求、FR-07 单个控制周期（纯热模型唯一调控引擎）。"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from enum import StrEnum
from typing import Any

from .models import Advice, AdviceKind, Mode
from .params import (
    FALLBACK_FLOW_C,
    LIMIT_LOW_MINUTES,
    LIMIT_OVERSHOOT_MINUTES,
)
from .schedule import (
    ScheduleConfig,
    TargetResult,
    base_mode,
    last_scheduled_arrival,
    mode_target,
    next_morning_warmup_window,
    next_rise,
    schedule_trajectory,
)
from .thermal import PLAN_HORIZON_STEPS, PlanResult, ThermalPolicy

CYCLE_MINUTES = 10
WINDOW_MARGIN_FACTOR = 2.0
WINDOW_MARGIN_C = 0.2
COMFORT_OVERHEAT_OFFSET_C = 0.5
SAFETY_UNDERHEAT_OFFSET_C = 0.8


# ---------------------------------------------------------------- FR-05 开窗检测

def normal_drop_10min(room: float, t_out: float, b2: float) -> float:
    """按热模型室外散热系数 b2 估计正常 10 分钟掉温（D-14）。"""
    return max(b2 * (room - t_out), 0.0) * (10 / 60)


def window_threshold(room: float, t_out: float, b2: float, params: dict[str, float]) -> float:
    return max(
        params["window_drop_c"],
        normal_drop_10min(room, t_out, b2) * WINDOW_MARGIN_FACTOR + WINDOW_MARGIN_C,
    )


def detect_window(
    now: datetime,
    window_sensor_open: bool | None,
    drop_10min: float | None,
    room: float,
    t_out: float,
    b2: float,
    params: dict[str, float],
    freeze_until: datetime | None,
    rise_10min: float | None = None,
    drop_sensor: str | None = None,
    rise_sensor: str | None = None,
) -> tuple[datetime | None, str | None]:
    """返回 (新的冻结截止时间, 触发原因)。

    冻结期间暂停热模型偏差观测器 d 更新，避免把开窗通风瞬降当成持续寒潮。
    """
    freeze = timedelta(minutes=params["window_freeze_min"])
    if window_sensor_open:
        return now + freeze, "门窗传感器显示开窗"
    if window_sensor_open is None:
        threshold = window_threshold(room, t_out, b2, params)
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


# ---------------------------------------------------------------- FR-06 / FR-07 控制状态与周期

class DemandStopReason(StrEnum):
    LOW_MODE = "low_mode"
    COMFORT_OVERHEAT = "comfort_overheat"
    MODEL_COAST = "model_coast"


@dataclass
class ControlState:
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

    def as_dict(self) -> dict[str, Any]:
        return {
            "heat_demand": self.heat_demand,
            "freeze_until": self.freeze_until.isoformat() if self.freeze_until else None,
            "last_cycle_at": self.last_cycle_at.isoformat() if self.last_cycle_at else None,
            "last_target": self.last_target,
            "preheat_at": self.preheat_at.isoformat() if self.preheat_at else None,
            "preheat_for": str(self.preheat_for) if self.preheat_for else None,
            "arrival_at": self.arrival_at.isoformat() if self.arrival_at else None,
            "arrival_for": str(self.arrival_for) if self.arrival_for else None,
            "demand_stop_reason": str(self.demand_stop_reason) if self.demand_stop_reason else None,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> ControlState:
        data = data or {}

        def ts(v: str | None) -> datetime | None:
            return datetime.fromisoformat(v) if v else None

        raw_reason = data.get("demand_stop_reason")
        reason = None
        if raw_reason:
            try:
                reason = DemandStopReason(raw_reason)
            except ValueError:
                reason = None

        return cls(
            heat_demand=data.get("heat_demand"),
            freeze_until=ts(data.get("freeze_until")),
            last_cycle_at=ts(data.get("last_cycle_at")),
            last_target=data.get("last_target"),
            preheat_at=ts(data.get("preheat_at")),
            preheat_for=Mode(data["preheat_for"]) if data.get("preheat_for") else None,
            arrival_at=ts(data.get("arrival_at")),
            arrival_for=Mode(data["arrival_for"]) if data.get("arrival_for") else None,
            demand_stop_reason=reason,
        )


@dataclass(frozen=True)
class CycleInputs:
    now: datetime
    room: float
    room_mask_changed: bool
    drop_10min: float | None
    t_out: float
    window_sensor_open: bool | None
    workday_fn: Callable[[date], bool | None]
    home_today: bool
    rise_10min: float | None = None
    drop_sensor: str | None = None
    rise_sensor: str | None = None
    away_today: bool = False
    confirmed_min_flow: bool = False
    boiler_heating: bool | None = None
    boiler_flow: int | None = None
    stop_feedback_pending: bool = False
    can_write_now: bool = True


@dataclass(frozen=True)
class NextControl:
    """经过全部保护层结算后的唯一最终调控预告。"""

    at: datetime | None = None
    action: str | None = None
    flow: int | None = None
    reason: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "next_action_at": self.at.isoformat() if self.at else None,
            "next_action": self.action,
            "next_flow": self.flow,
            "reason": self.reason,
        }


@dataclass
class CycleResult:
    advice: Advice
    state: ControlState
    target: TargetResult
    plan: PlanResult
    window_reason: str | None
    safety_override: str | None = None
    details: dict[str, Any] = field(default_factory=dict)
    next_control: NextControl = field(default_factory=NextControl)

    def decision_summary(self) -> dict[str, Any]:
        return {
            "mode": self.target.mode_label,
            "target": self.target.target,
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
    policy: ThermalPolicy,
) -> CycleResult:
    """运行单个纯热模型控制周期（12 小时 Mini-MPC + 舒适过热停供 + 硬防呆护栏）。"""
    now = inputs.now
    flow_min, flow_max = int(params["flow_min"]), int(params["flow_max"])
    b2 = float(policy.params[3])

    freeze_until, window_reason = detect_window(
        now,
        inputs.window_sensor_open,
        None if inputs.room_mask_changed else inputs.drop_10min,
        inputs.room,
        inputs.t_out,
        b2,
        params,
        state.freeze_until,
        None if inputs.room_mask_changed else inputs.rise_10min,
        None if inputs.room_mask_changed else inputs.drop_sensor,
        None if inputs.room_mask_changed else inputs.rise_sensor,
    )
    frozen = freeze_until is not None and freeze_until > now

    cur_mode = base_mode(now, schedule, inputs.workday_fn(now.date()), inputs.home_today, inputs.away_today)
    sched_target = mode_target(cur_mode, params)
    scheduled_arrival = last_scheduled_arrival(
        now, schedule, params, inputs.workday_fn, inputs.home_today, inputs.away_today
    )
    rise = next_rise(now, schedule, params, inputs.workday_fn, inputs.home_today, inputs.away_today)
    mode_seq, target_seq = schedule_trajectory(
        now, PLAN_HORIZON_STEPS, schedule, params, inputs.workday_fn, inputs.home_today, inputs.away_today
    )

    cur_heating = inputs.boiler_heating if inputs.boiler_heating is not None else (
        state.heat_demand if state.heat_demand is not None else True
    )
    cur_flow = inputs.boiler_flow if inputs.boiler_flow is not None else flow_min

    warmup_window = (
        None
        if frozen
        else next_morning_warmup_window(
            now,
            PLAN_HORIZON_STEPS,
            schedule,
            int(params["morning_warmup_min"]),
            inputs.workday_fn,
            inputs.home_today,
            inputs.away_today,
        )
    )

    plan = policy.plan(
        mode_seq, target_seq, flow_min, flow_max,
        cur_heating=cur_heating,
        cur_flow=cur_flow,
        room_mean=inputs.room,
        min_off_min=int(params["min_off_min"]),
        min_on_min=int(params["min_on_min"]),
        can_write_now=inputs.can_write_now,
        next_rise_info=rise,
        morning_warmup_window=warmup_window,
    )

    # 目标与预热标签
    if plan.preheating and plan.preheat_for is not None and plan.preheat_at is not None and rise is not None:
        target = TargetResult(cur_mode, sched_target, rise[2], plan.preheat_for, plan.preheat_at, scheduled_arrival)
    else:
        target = TargetResult(cur_mode, sched_target, sched_target, scheduled_arrival_at=scheduled_arrival)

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

    comfort_stop_ready = (
        min_since is not None
        and over_since is not None
        and now - min_since >= timedelta(minutes=LIMIT_LOW_MINUTES)
        and now - over_since >= timedelta(minutes=LIMIT_OVERSHOOT_MINUTES)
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

    # 综合 Mini-MPC 计划与 FR-06 舒适过热 / 低目标回差保护
    demand = plan.heat_demand
    flow = plan.flow
    stop_reason: DemandStopReason | None = None

    if effective_mode is Mode.COMFORT:
        if previous_demand is False and previous_reason is DemandStopReason.COMFORT_OVERHEAT:
            if inputs.room <= target.target - params["comfort_tolerance"]:
                demand = True
                stop_reason = None
            else:
                demand = False
                flow = flow_min
                stop_reason = DemandStopReason.COMFORT_OVERHEAT
        elif comfort_overheat:
            if comfort_stop_ready:
                demand = False
                flow = flow_min
                stop_reason = DemandStopReason.COMFORT_OVERHEAT
            else:
                demand = True
                flow = flow_min
        elif not demand:
            stop_reason = DemandStopReason.MODEL_COAST
    elif effective_mode is Mode.MORNING:
        # 晨间短窗口温和控温：由 Mini-MPC 按晨间目标决定开停与滑行，欠温仍受硬防呆护栏保护
        if not demand:
            stop_reason = DemandStopReason.MODEL_COAST
    else:
        # 离家 / 睡眠模式（未处于预热）
        if plan.morning_warmup:
            demand = True
            flow = flow_min
            stop_reason = None
        elif previous_demand is False and previous_reason is DemandStopReason.LOW_MODE and inputs.room > target.target:
            # 维持低目标停供回差，除非模型需要立即启动预热（已在上面转为 preheat->COMFORT）
            demand = False
            flow = flow_min
            stop_reason = DemandStopReason.LOW_MODE
        elif inputs.room > target.target + params["demand_stop_offset"]:
            demand = False
            flow = flow_min
            stop_reason = DemandStopReason.LOW_MODE
        elif not demand:
            stop_reason = DemandStopReason.MODEL_COAST

    # 硬防呆护栏（永不切回旧曲线时的安全底线）：室温严重低于当前排程目标时禁止停供与降档
    safety_override: str | None = None
    if inputs.room < target.scheduled_target - SAFETY_UNDERHEAT_OFFSET_C:
        min_safe_flow = max(flow_min, min(flow_max, cur_flow if cur_heating else flow_min))
        if not demand or (cur_heating and flow < min_safe_flow):
            demand = True
            flow = max(flow, min_safe_flow)
            stop_reason = None
            safety_override = (
                f"室温 {inputs.room:.1f}°C 低于当前目标 {target.scheduled_target:.1f}°C 超过 "
                f"{SAFETY_UNDERHEAT_OFFSET_C}°C，触发防呆护栏禁止停供或降档（维持 {flow}°C）"
            )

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
    )
    advice = Advice(
        advice_id=uuid.uuid4().hex,
        kind=AdviceKind.NORMAL,
        generated_at=now,
        heat_demand=demand,
        flow_setpoint_c=flow,
        param_version=param_version,
        preset="normal",
        reason={
            "strategy": "thermal_rc2",
            "mode": target.mode_label,
            "target": round(target.target, 2),
            "room": round(inputs.room, 2),
            "t_out": round(inputs.t_out, 2),
            "d_est": round(policy.d_est, 4),
            "window": frozen,
            "comfort_overheat": comfort_overheat,
            "overheat_recheck": recheck_overheat,
            "demand_stop_reason": str(stop_reason) if stop_reason else None,
            "confirmed_min_since": min_since.isoformat() if min_since else None,
            "comfort_over_since": over_since.isoformat() if over_since else None,
            "preset": "normal",
            "preheat_at": target.preheat_at.isoformat() if target.preheat_at else None,
            "arrival_at": arrival_at.isoformat() if arrival_at else None,
            "morning_warmup": plan.morning_warmup,
            "safety_override": safety_override,
        },
    )
    next_control = _resolve_next_control(
        now=now,
        plan=plan,
        demand=demand,
        flow=flow,
        cur_heating=cur_heating,
        cur_flow=cur_flow,
        stop_reason=stop_reason,
        comfort_overheat=comfort_overheat,
        safety_override=safety_override,
        target=target,
        comfort_tolerance=params["comfort_tolerance"],
    )
    return CycleResult(
        advice, new_state, target, plan, window_reason, safety_override, plan.as_dict(), next_control
    )


def _resolve_next_control(
    now: datetime,
    plan: PlanResult,
    demand: bool,
    flow: int,
    cur_heating: bool,
    cur_flow: int,
    stop_reason: DemandStopReason | None,
    comfort_overheat: bool,
    safety_override: str | None,
    target: TargetResult,
    comfort_tolerance: float,
) -> NextControl:
    """单一收口函数：若保护层覆写了规划结果，则以最终决策为准生成自洽的调控预告。"""
    overridden = (demand != plan.heat_demand) or (demand and flow != plan.flow)
    if not overridden:
        return NextControl(
            at=plan.next_action_at,
            action=plan.next_action,
            flow=plan.next_flow,
            reason=plan.next_reason,
        )

    if demand and not cur_heating:
        reason = safety_override or (
            "舒适过热观察中，先恢复最低出水温度" if comfort_overheat else "按当前保护策略恢复供暖"
        )
        return NextControl(at=now, action="start_heat", flow=flow, reason=reason)
    if not demand and cur_heating:
        if stop_reason is DemandStopReason.COMFORT_OVERHEAT:
            reason = "舒适过热保护，停止供暖"
        elif stop_reason is DemandStopReason.LOW_MODE:
            reason = f"当前时段室温高于目标 {target.target:.1f}°C，停止供暖"
        else:
            reason = "按当前保护策略停止供暖"
        return NextControl(at=now, action="stop_heat", flow=None, reason=reason)
    if demand and cur_heating and flow != cur_flow:
        reason = safety_override or (
            "舒适过热保护，先降回最低档观察" if comfort_overheat else f"按当前保护策略调整为 {flow}°C"
        )
        return NextControl(at=now, action="set_flow", flow=flow, reason=reason)

    # 最终决策与当前锅炉状态已一致，不再误报规划层的旧动作
    if stop_reason is DemandStopReason.COMFORT_OVERHEAT:
        idle_reason = f"舒适过热停供保护中，待室温回落至 {target.target - comfort_tolerance:.1f}°C 以下恢复"
    elif stop_reason is DemandStopReason.LOW_MODE:
        idle_reason = f"当前时段室温高于目标 {target.target:.1f}°C，保持停供"
    elif safety_override:
        idle_reason = safety_override
    elif comfort_overheat and demand:
        idle_reason = "舒适过热观察中，暂维持最低出水温度"
    else:
        idle_reason = "按当前保护策略维持现有状态"
    return NextControl(at=None, action=None, flow=None, reason=idle_reason)


def fallback_advice(now: datetime, param_version: str, reason: str, boiler_state: dict[str, Any]) -> Advice:
    """FR-09 全部传感器失联时的安全保底建议：请求普通模式供暖并设 45°C，仍须通过闸门。"""
    return Advice(
        advice_id=uuid.uuid4().hex,
        kind=AdviceKind.FALLBACK,
        generated_at=now,
        heat_demand=True,
        flow_setpoint_c=FALLBACK_FLOW_C,
        param_version=param_version,
        preset="normal",
        reason={"fallback_reason": reason, "boiler": boiler_state},
    )
