"""传感器：运行状态、心跳、室温、目标、建议、执行结果、热模型状态、报告等（FR-15，v0.3 精简版）。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import EntityCategory, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import MODE_OPTIONS, STATUSES
from .core.room import STATUS_LABELS
from .entity import FloorHeatingEntity
from .runtime import FloorHeatingRuntime, mode_label_cn


def _cycle(rt: FloorHeatingRuntime) -> Any:
    return rt.view.get("cycle")


def _room_attrs(rt: FloorHeatingRuntime) -> dict[str, Any]:
    room = rt.view.get("room")
    if room is None:
        return {}
    return {
        "confidence": room.confidence,
        "valid_count": room.valid_count,
        "sensors": [
            {
                "entity_id": d.entity_id,
                "name": d.name,
                "weight": d.weight,
                "role": d.role,
                "status": STATUS_LABELS[d.status],
                "mean_20min": round(d.mean_20min, 2) if d.mean_20min is not None else None,
                "current": d.current,
                "note": d.note,
            }
            for d in room.details
        ],
        "drop_10min": room.drop_10min,
    }


def _status_attrs(rt: FloorHeatingRuntime) -> dict[str, Any]:
    boiler = rt.view.get("boiler")
    return {
        "authorized": rt.view.get("authorized"),
        "authorization": rt.view.get("auth_note"),
        "inputs_problem": rt.view.get("inputs_reason"),
        "last_reason": rt.view.get("last_reason"),
        "alerts": rt.view.get("alerts"),
        "boiler": boiler.describe() if boiler else None,
        "t_out": rt.view.get("t_out"),
        "forecast_12h_range": rt.view.get("forecast_12h_range"),
    }


def _target_attrs(rt: FloorHeatingRuntime) -> dict[str, Any]:
    c = _cycle(rt)
    if c is None:
        return {}
    return {
        "mode": c.target.mode_label,
        "preheat_at": c.target.preheat_at.isoformat() if c.target.preheat_at else None,
        "window_reason": c.window_reason,
        "safety_override": c.safety_override,
    }


def _thermal_attrs(rt: FloorHeatingRuntime) -> dict[str, Any]:
    """FR-20/21 纯热模型状态、在线偏差补偿 d、12h 规划与近期在线评估。"""
    view = rt.view.get("thermal") or {}
    th = rt.store.data.get("thermal") or {}
    return {
        "ready": rt.view.get("authorized", False),
        "decision": view.get("decision"),
        "plan": view.get("plan"),
        "model_state": view.get("state") or th.get("state"),
        "model": th.get("model"),
        "last_update": th.get("last_update"),
        "last_test": th.get("last_test"),
        "recent_tests": (th.get("tests") or [])[-7:],
    }


def _thermal_value(rt: FloorHeatingRuntime) -> float | None:
    plan = (rt.view.get("thermal") or {}).get("plan") or {}
    val = plan.get("pred_at_arrival")
    if val is None:
        val = plan.get("pred_4h")
    return _round(val)


def _round(value: float | None, digits: int = 2) -> float | None:
    return round(value, digits) if value is not None else None


@dataclass(frozen=True, kw_only=True)
class FHSensorDescription(SensorEntityDescription):
    value_fn: Callable[[FloorHeatingRuntime], Any]
    attrs_fn: Callable[[FloorHeatingRuntime], dict[str, Any]] | None = None


TEMP = {
    "device_class": SensorDeviceClass.TEMPERATURE,
    "native_unit_of_measurement": UnitOfTemperature.CELSIUS,
    "state_class": SensorStateClass.MEASUREMENT,
}

SENSORS: tuple[FHSensorDescription, ...] = (
    FHSensorDescription(
        key="status", device_class=SensorDeviceClass.ENUM, options=list(STATUSES),
        value_fn=lambda rt: rt.status, attrs_fn=_status_attrs,
    ),
    FHSensorDescription(
        key="heartbeat", device_class=SensorDeviceClass.TIMESTAMP, entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda rt: rt.heartbeat,
    ),
    FHSensorDescription(
        key="room_temperature", **TEMP,
        value_fn=lambda rt: _round(getattr(rt.view.get("room"), "room_temp", None)), attrs_fn=_room_attrs,
    ),
    FHSensorDescription(
        key="target", **TEMP,
        value_fn=lambda rt: _round(_cycle(rt).target.target) if _cycle(rt) else None, attrs_fn=_target_attrs,
    ),
    FHSensorDescription(
        key="scheduled_target", **TEMP,
        value_fn=lambda rt: _round(_cycle(rt).target.scheduled_target) if _cycle(rt) else None,
    ),
    FHSensorDescription(
        key="mode", device_class=SensorDeviceClass.ENUM, options=list(MODE_OPTIONS),
        value_fn=lambda rt: _cycle(rt).target.mode_label if _cycle(rt) else None,
        attrs_fn=lambda rt: {"label": mode_label_cn(_cycle(rt).target.mode_label)} if _cycle(rt) else {},
    ),
    FHSensorDescription(
        key="advised_flow", **TEMP,
        value_fn=lambda rt: _cycle(rt).advice.flow_setpoint_c if _cycle(rt) else None,
        attrs_fn=lambda rt: {"advice": rt.last_advice.as_dict()} if rt.last_advice else {},
    ),
    FHSensorDescription(
        key="next_control",
        value_fn=lambda rt: rt.next_control_summary()[0],
        attrs_fn=lambda rt: rt.next_control_summary()[1],
    ),
    FHSensorDescription(
        key="recent_control",
        value_fn=lambda rt: rt.recent_control_summary()[0],
        attrs_fn=lambda rt: rt.recent_control_summary()[1],
    ),
    FHSensorDescription(
        key="last_execution", entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda rt: rt.exec_label(),
        attrs_fn=lambda rt: rt.last_execution.as_dict() if rt.last_execution else {},
    ),
    FHSensorDescription(
        key="param_version", entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda rt: rt.param_version,
        attrs_fn=lambda rt: {"params": rt.params, "history": [
            {k: v.get(k) for k in ("version", "at", "source", "changes", "reason")}
            for v in rt.store.param_versions[-10:]
        ]},
    ),
    FHSensorDescription(
        key="writes_24h", state_class=SensorStateClass.MEASUREMENT, entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda rt: len(rt.gate.write_log),
        attrs_fn=lambda rt: {"limit": int(rt.params["rinnai_max_writes_per_day"]),
                             "min_interval_min": int(rt.params["rinnai_min_write_interval"])},
    ),
    FHSensorDescription(
        key="report", entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda rt: rt.report.get("status"),
        attrs_fn=lambda rt: rt.report,
    ),
    FHSensorDescription(
        key="report_error", entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda rt: (rt.report.get("error") or "—")[:250],
    ),
    FHSensorDescription(
        key="thermal_model", **TEMP,
        value_fn=_thermal_value,
        attrs_fn=_thermal_attrs,
    ),
    FHSensorDescription(
        key="last_analysis", entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda rt: ((rt.store.data.get("last_analysis") or {}).get("message")
                             or (rt.store.data.get("last_analysis") or {}).get("error") or "")[:250] or None,
        attrs_fn=lambda rt: {k: v for k, v in (rt.store.data.get("last_analysis") or {}).items() if k != "days"},
    ),
)


async def async_setup_entry(
    hass: HomeAssistant, entry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    runtime: FloorHeatingRuntime = entry.runtime_data
    async_add_entities(FHSensor(runtime, d) for d in SENSORS)


class FHSensor(FloorHeatingEntity, SensorEntity):
    entity_description: FHSensorDescription

    def __init__(self, runtime: FloorHeatingRuntime, description: FHSensorDescription) -> None:
        super().__init__(runtime, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> Any:
        return self.entity_description.value_fn(self.runtime)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        fn = self.entity_description.attrs_fn
        return fn(self.runtime) if fn else None
