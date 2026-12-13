"""FR-08 控制闸门的纯决策逻辑（含 D-22 林内集成使用约束）。

闸门只决定「是否下发、下发什么」，一次最多产生一个写操作；真正的服务调用、
回读等待由集成层执行，并通过 :func:`check_feedback` 判断结果。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any

from .models import Advice, AdviceKind
from .params import (
    DEVICE_FLOW_STEP,
    DEVICE_MAX_FLOW,
    DEVICE_MIN_FLOW,
    DEVICE_MIN_HEATING_FLOW,
    FALLBACK_FLOW_C,
    validate_params,
)

CLOCK_SKEW = timedelta(minutes=2)
WRITE_WINDOW = timedelta(hours=24)

HVAC_HEAT = "heat"
HVAC_OFF = "off"


class Preset(StrEnum):
    NORMAL = "normal"
    ENERGY_SAVING = "energy_saving"
    OUTDOOR = "outdoor"
    RAPID = "rapid"


WRITABLE_PRESETS = (Preset.NORMAL, Preset.ENERGY_SAVING)
PRESET_NAMES = {Preset.NORMAL: "普通", Preset.ENERGY_SAVING: "节能", Preset.OUTDOOR: "户外", Preset.RAPID: "快速"}


class ActionKind(StrEnum):
    HVAC_ON = "hvac_on"
    HVAC_OFF = "hvac_off"
    SET_FLOW = "set_flow"
    SET_PRESET = "set_preset"


ACTION_LABELS = {
    ActionKind.HVAC_ON: "恢复采暖",
    ActionKind.HVAC_OFF: "停止供暖需求（采暖关闭）",
    ActionKind.SET_FLOW: "设定出水温度",
    ActionKind.SET_PRESET: "切换采暖预设",
}


@dataclass(frozen=True)
class WriteAction:
    """HVAC_ON / HVAC_OFF 带 preset 时表示经预设切换启停（户外模式即停供，D-27）。"""

    kind: ActionKind
    value: int | None = None
    preset: Preset | None = None

    def describe(self) -> str:
        if self.kind is ActionKind.SET_FLOW:
            return f"{ACTION_LABELS[self.kind]} {self.value}°C"
        if self.preset is None:
            return ACTION_LABELS[self.kind]
        name = PRESET_NAMES[self.preset]
        if self.kind is ActionKind.HVAC_OFF:
            return f"停止供暖需求（切到{name}模式）"
        if self.kind is ActionKind.HVAC_ON:
            return f"恢复采暖（户外→{name}模式）"
        return f"{ACTION_LABELS[self.kind]}为{name}模式"


@dataclass(frozen=True)
class BoilerSnapshot:
    """经验证可读取的锅炉状态。None 表示无法确认。"""

    available: bool
    hvac_mode: str | None
    preset: Preset | None
    setpoint_readback: float | None
    """当前预设模式对应的独立设定回读（非 climate 乐观值）。"""
    setpoint_reported_at: datetime | None
    normal_setpoint_readback: float | None
    """普通模式设定回读，用于恢复采暖前核实原设定（FR-08）。"""
    fault: bool
    mode_changed_at: datetime | None
    eco_setpoint_readback: float | None = None
    burner_burning: bool | None = None
    """燃烧状态实体显示采暖燃烧中；None 表示未配置或状态未知。"""
    burner_since: datetime | None = None

    @property
    def stopped(self) -> bool:
        """采暖关闭或处于户外（防冻）模式，均视为已停供。"""
        return self.hvac_mode == HVAC_OFF or (self.hvac_mode == HVAC_HEAT and self.preset is Preset.OUTDOOR)

    def preset_readback(self, preset: Preset) -> float | None:
        if preset is Preset.ENERGY_SAVING:
            return self.eco_setpoint_readback
        if preset is Preset.NORMAL:
            return self.normal_setpoint_readback
        return None

    def describe(self) -> dict[str, Any]:
        return {
            "available": self.available,
            "hvac_mode": self.hvac_mode,
            "preset": str(self.preset) if self.preset else None,
            "setpoint_readback": self.setpoint_readback,
            "normal_setpoint_readback": self.normal_setpoint_readback,
            "eco_setpoint_readback": self.eco_setpoint_readback,
            "burner_burning": self.burner_burning,
            "fault": self.fault,
        }


@dataclass(frozen=True)
class GateContext:
    season_on: bool | None
    manual_on: bool | None
    authorized: bool
    """采暖季已按 FR-17 接管，自动控制获授权。"""
    authorization_note: str = ""
    inputs_ok: bool = True
    inputs_reason: str | None = None
    outdoor_stop: bool = False
    """停供时切户外模式而非关闭采暖（D-27）。"""


@dataclass
class GateState:
    last_advice_id: str | None = None
    last_advice_at: datetime | None = None
    write_log: list[datetime] = field(default_factory=list)
    last_on_at: datetime | None = None
    last_off_at: datetime | None = None
    consecutive_failures: int = 0
    writes_paused: bool = False
    pending: dict[str, Any] | None = None
    burn_defer_since: datetime | None = None
    """燃烧保护首次推迟停供的时间（X-32 从此计时）。"""

    def prune(self, now: datetime) -> None:
        self.write_log = [t for t in self.write_log if now - t < WRITE_WINDOW]

    def as_dict(self) -> dict[str, Any]:
        def iso(v: datetime | None) -> str | None:
            return v.isoformat() if v else None

        return {
            "last_advice_id": self.last_advice_id,
            "last_advice_at": iso(self.last_advice_at),
            "write_log": [t.isoformat() for t in self.write_log],
            "last_on_at": iso(self.last_on_at),
            "last_off_at": iso(self.last_off_at),
            "consecutive_failures": self.consecutive_failures,
            "writes_paused": self.writes_paused,
            "burn_defer_since": iso(self.burn_defer_since),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> GateState:
        data = data or {}

        def ts(v: str | None) -> datetime | None:
            return datetime.fromisoformat(v) if v else None

        return cls(
            last_advice_id=data.get("last_advice_id"),
            last_advice_at=ts(data.get("last_advice_at")),
            write_log=[datetime.fromisoformat(v) for v in data.get("write_log", [])],
            last_on_at=ts(data.get("last_on_at")),
            last_off_at=ts(data.get("last_off_at")),
            consecutive_failures=int(data.get("consecutive_failures", 0)),
            writes_paused=bool(data.get("writes_paused", False)),
            burn_defer_since=ts(data.get("burn_defer_since")),
        )


@dataclass
class GateDecision:
    accepted: bool
    """建议是否通过校验（第 1～6 项）。"""
    action: WriteAction | None = None
    """应立即下发的写操作；None 表示维持现状。"""
    reason: str | None = None
    alert: str | None = None
    alert_key: str | None = None
    observed_action: WriteAction | None = None
    """观察模式或被限制时「本应执行」的动作，仅记录。"""


def _reject(reason: str, alert_key: str | None = None, *, alert: bool = True) -> GateDecision:
    return GateDecision(False, reason=reason, alert=reason if alert else None,
                        alert_key=alert_key if alert else None)


def _later(*values: datetime | None) -> datetime | None:
    known = [v for v in values if v is not None]
    return max(known) if known else None


def write_permit(state: GateState, params: dict[str, float], now: datetime) -> tuple[bool, str | None, bool]:
    """D-22 写入许可：返回 (允许, 原因, 是否需要通知)。无任何例外。"""
    state.prune(now)
    if state.writes_paused:
        return False, "连续失败已暂停自动写入，待用户处理", True
    interval = timedelta(minutes=params["rinnai_min_write_interval"])
    if state.write_log:
        last = max(state.write_log)
        if now - last < interval:
            wait = interval - (now - last)
            return False, f"距上次写操作不足 P-15（还需约 {int(wait.total_seconds() // 60) + 1} 分钟）", False
    if len(state.write_log) >= int(params["rinnai_max_writes_per_day"]):
        return False, f"滚动 24 小时写操作已达 P-16 上限 {int(params['rinnai_max_writes_per_day'])} 次", True
    return True, None, False


def flow_in_limits(value: Any, params: dict[str, float]) -> bool:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return False
    if not math.isfinite(value) or value != int(value) or (int(value) - DEVICE_MIN_FLOW) % DEVICE_FLOW_STEP:
        return False
    return (
        params["flow_min"] <= value <= params["flow_max"]
        and DEVICE_MIN_HEATING_FLOW <= value <= DEVICE_MAX_FLOW
    )


def evaluate(
    advice: Advice,
    ctx: GateContext,
    boiler: BoilerSnapshot,
    params: dict[str, float],
    state: GateState,
    now: datetime,
) -> GateDecision:
    """按 FR-08 顺序校验建议，并决定本次最多一个写操作。"""
    fallback = advice.kind is AdviceKind.FALLBACK

    # 1. 采暖季
    if ctx.season_on is not True:
        return _reject("采暖季总控关闭或状态未知，忽略建议", alert=False)
    # 2. 暂停自动控制
    if ctx.manual_on is None:
        return _reject("暂停自动控制开关状态无法确定，忽略建议", "manual_unknown")
    if ctx.manual_on:
        return _reject("暂停自动控制已开启，不介入", alert=False)
    if errors := validate_params(params):
        return _reject("参数无效，拒绝自动下发：" + "；".join(errors), "invalid_params")
    # 3. 输入与设备
    if not fallback and not ctx.inputs_ok:
        return _reject(f"常规调节输入无效：{ctx.inputs_reason}", "inputs_invalid")
    if not boiler.available:
        return _reject("锅炉实体不可用", "boiler_unavailable")
    if boiler.fault:
        return _reject("锅炉报告错误状态，不下发", "boiler_fault")
    # 4. 建议字段
    if not advice.advice_id or advice.generated_at.tzinfo is None:
        return _reject("建议字段无效", "advice_invalid")
    if advice.advice_id == state.last_advice_id:
        return _reject("重复建议", "advice_invalid")
    if advice.generated_at > now + CLOCK_SKEW:
        return _reject("建议时间异常（晚于当前时间）", "advice_invalid")
    if now - advice.generated_at > timedelta(minutes=params["advice_timeout_min"]):
        return _reject("建议已超时", "advice_invalid")
    if state.last_advice_at and advice.generated_at < state.last_advice_at:
        return _reject("建议早于已处理的建议", "advice_invalid")
    if not isinstance(advice.heat_demand, bool):
        return _reject("建议的供暖需求字段无效", "advice_invalid")
    try:
        desired_preset = Preset(advice.preset) if advice.preset is not None else None
    except ValueError:
        desired_preset = None
    if advice.preset is not None and desired_preset not in WRITABLE_PRESETS:
        return _reject(f"建议的预设 {advice.preset} 无效", "advice_invalid")
    # 5. 出水范围（越界拒绝，不截断）
    if advice.heat_demand and not flow_in_limits(advice.flow_setpoint_c, params):
        return _reject(
            f"建议出水 {advice.flow_setpoint_c} 超出"
            f" [{max(int(params['flow_min']), DEVICE_MIN_HEATING_FLOW)}, {int(params['flow_max'])}]"
            " 或不是设备步长整数，拒绝（程序错误）",
            "flow_out_of_range",
        )
    if fallback and advice.flow_setpoint_c != FALLBACK_FLOW_C:
        return _reject("回退建议必须为 45°C", "advice_invalid")
    # 6. 锅炉模式
    if boiler.hvac_mode not in (HVAC_HEAT, HVAC_OFF):
        return _reject("锅炉采暖模式无法确认", "boiler_mode_unknown")
    if boiler.hvac_mode == HVAC_HEAT and not boiler.stopped:
        if boiler.preset not in WRITABLE_PRESETS:
            return _reject(
                f"锅炉处于 {boiler.preset or '未知'} 模式（固定温度或无法识别），不继续常规调节",
                "boiler_preset_unsupported",
            )
        switching = advice.heat_demand and desired_preset not in (None, boiler.preset)
        if not switching and boiler.setpoint_readback is None:
            return _reject("无法读取当前出水设定回读，无法确认", "setpoint_unknown")
        if not switching and not flow_in_limits(boiler.setpoint_readback, params):
            return _reject(
                f"锅炉当前出水设定 {boiler.setpoint_readback}°C 超出配置上下限，不继续常规调节",
                "setpoint_out_of_range",
            )

    state.last_advice_id = advice.advice_id
    state.last_advice_at = advice.generated_at

    if state.pending:
        return GateDecision(True, reason="上一写操作仍在等待反馈")

    desired, hold_reason, alert_reason, alert_key = _desired_action(
        advice, desired_preset, ctx, boiler, params, state, now,
    )
    if not ctx.authorized:
        note = alert_reason or hold_reason or "无需动作"
        return GateDecision(True, reason=f"观察模式，不下发（{ctx.authorization_note}）；{note}",
                            observed_action=desired)
    if alert_reason:
        return GateDecision(True, reason=alert_reason, alert=alert_reason, alert_key=alert_key,
                            observed_action=desired)
    if desired is None:
        return GateDecision(True, reason=hold_reason)

    allowed, why, notify = write_permit(state, params, now)
    if not allowed:
        return GateDecision(True, reason=why, alert=why if notify else None,
                            alert_key="write_limited" if notify else None, observed_action=desired)
    return GateDecision(True, action=desired, reason=hold_reason)


def _unsafe_preset(preset: Preset, readback: float | None, params: dict[str, float]) -> tuple[str, str] | None:
    if readback is not None and flow_in_limits(readback, params):
        return None
    key = "normal_setpoint_unsafe" if preset is Preset.NORMAL else "preset_setpoint_unsafe"
    return f"{PRESET_NAMES[preset]}模式原设定 {readback} 未知或超出上下限", key


def _burn_guard(
    boiler: BoilerSnapshot, params: dict[str, float], state: GateState, now: datetime,
) -> tuple[bool, str | None]:
    """停供前的燃烧保护：返回 (是否推迟, 说明)。只在确认采暖燃烧中且本段不足 X-31 时推迟。"""
    guard = timedelta(minutes=params["burn_guard_minutes"])
    if not guard or boiler.burner_burning is not True or boiler.burner_since is None:
        return False, None
    burned = now - boiler.burner_since
    if burned >= guard:
        return False, None
    burned_min = int(burned.total_seconds() // 60)
    state.burn_defer_since = state.burn_defer_since or now
    waited = now - state.burn_defer_since
    waited_min = int(waited.total_seconds() // 60)
    max_delay = int(params["burn_guard_max_delay"])
    if waited < timedelta(minutes=max_delay):
        return True, (
            f"锅炉采暖燃烧中（本段已燃烧 {burned_min} 分钟，不足 X-31 {int(params['burn_guard_minutes'])} 分钟），"
            f"推迟停供（已推迟 {waited_min} 分钟，最多 X-32 {max_delay} 分钟）"
        )
    return False, f"燃烧保护已推迟 {waited_min} 分钟达到 X-32 上限，照常停供（本段已燃烧 {burned_min} 分钟）"


def _desired_action(
    advice: Advice,
    desired_preset: Preset | None,
    ctx: GateContext,
    boiler: BoilerSnapshot,
    params: dict[str, float],
    state: GateState,
    now: datetime,
) -> tuple[WriteAction | None, str | None, str | None, str | None]:
    """返回 (动作, 维持原因或说明, 告警原因, 告警键)。"""
    min_on = timedelta(minutes=params["min_on_min"])
    min_off = timedelta(minutes=params["min_off_min"])

    if boiler.stopped:
        state.burn_defer_since = None
        if not advice.heat_demand:
            return None, "采暖已停止，与建议一致", None, None
        if boiler.hvac_mode == HVAC_OFF:
            # 林内从待机开启采暖时进入普通模式
            action, resume_preset = WriteAction(ActionKind.HVAC_ON), Preset.NORMAL
        else:
            resume_preset = desired_preset or Preset.NORMAL
            action = WriteAction(ActionKind.HVAC_ON, preset=resume_preset)
        if unsafe := _unsafe_preset(resume_preset, boiler.preset_readback(resume_preset), params):
            return action, None, unsafe[0] + "，不恢复采暖", unsafe[1]
        last_off = _later(state.last_off_at, boiler.mode_changed_at)
        if last_off is None:
            return action, None, "无法确认上次停止时间，不恢复采暖", "switch_time_unknown"
        if now - last_off < min_off:
            return None, "最短停止时间未满足，维持停供", None, None
        return action, None, None, None

    # 采暖开启（普通 / 节能）
    if not advice.heat_demand:
        stop = WriteAction(ActionKind.HVAC_OFF, preset=Preset.OUTDOOR if ctx.outdoor_stop else None)
        last_on = _later(state.last_on_at, boiler.mode_changed_at)
        if last_on is None:
            return stop, None, "无法确认上次开启时间，不关闭", "switch_time_unknown"
        if now - last_on < min_on:
            return None, "最短开启时间未满足，维持开启", None, None
        defer, note = _burn_guard(boiler, params, state, now)
        if defer:
            return None, note, None, None
        return stop, note, None, None

    state.burn_defer_since = None
    if desired_preset is not None and desired_preset != boiler.preset:
        action = WriteAction(ActionKind.SET_PRESET, preset=desired_preset)
        if unsafe := _unsafe_preset(desired_preset, boiler.preset_readback(desired_preset), params):
            return action, None, unsafe[0] + "，不切换预设", unsafe[1]
        return action, None, None, None

    target = int(advice.flow_setpoint_c)
    if abs(target - boiler.setpoint_readback) < params["flow_deadband"]:
        return None, "出水设定变化未达死区，不重复下发", None, None
    return WriteAction(ActionKind.SET_FLOW, target), None, None, None


class FeedbackStatus(StrEnum):
    CONFIRMED = "confirmed"
    WAITING = "waiting"
    TIMEOUT = "timeout"


def check_feedback(
    action: WriteAction,
    started_at: datetime,
    boiler: BoilerSnapshot,
    now: datetime,
    timeout: timedelta,
) -> FeedbackStatus:
    """仅依据独立回读确认；不使用 climate 乐观目标值。"""
    ok = False
    if boiler.available:
        if action.kind is ActionKind.HVAC_ON:
            ok = boiler.hvac_mode == HVAC_HEAT and (
                boiler.preset is action.preset if action.preset else boiler.preset in WRITABLE_PRESETS
            )
        elif action.kind is ActionKind.HVAC_OFF:
            ok = boiler.stopped if action.preset else boiler.hvac_mode == HVAC_OFF
        elif action.kind is ActionKind.SET_PRESET:
            ok = boiler.hvac_mode == HVAC_HEAT and boiler.preset is action.preset
        else:
            ok = (
                boiler.setpoint_readback is not None
                and int(round(boiler.setpoint_readback)) == action.value
                and boiler.setpoint_reported_at is not None
                and boiler.setpoint_reported_at >= started_at
            )
    if ok:
        return FeedbackStatus.CONFIRMED
    if now - started_at >= timeout:
        return FeedbackStatus.TIMEOUT
    return FeedbackStatus.WAITING


def record_write(state: GateState, now: datetime) -> None:
    state.prune(now)
    state.write_log.append(now)


def record_outcome(
    state: GateState,
    action: WriteAction,
    success: bool,
    now: datetime,
    params: dict[str, float],
) -> bool:
    """记录执行结果；返回是否因连续失败而刚刚暂停写入。"""
    state.pending = None
    if success:
        state.consecutive_failures = 0
        if action.kind is ActionKind.HVAC_ON:
            state.last_on_at = now
        elif action.kind is ActionKind.HVAC_OFF:
            state.last_off_at = now
        return False
    state.consecutive_failures += 1
    if state.consecutive_failures >= int(params["max_consecutive_failures"]) and not state.writes_paused:
        state.writes_paused = True
        return True
    return False
