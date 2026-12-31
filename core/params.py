"""参数定义与校验（需求 §7，v0.3 纯热模型精简版）。

保留核心安全、舒适与设备保护参数；原气候补偿曲线、积分、P-10 预热、照度及极少改动的
工程内部阈值已移除或固化为内部常量，不向用户暴露冗余配置。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

# 林内型号 0F06000C 的 climate 接口范围与步长（§4.3），不代表地暖安全范围。
DEVICE_MIN_FLOW = 35
DEVICE_MAX_FLOW = 85
DEVICE_FLOW_STEP = 1

# 用户已通过锅炉面板确认的最低采暖设定，不同于 HA 接口范围。
DEVICE_MIN_HEATING_FLOW = 45

# FR-09 全部传感器失联时的固定安全保底出水设定。
FALLBACK_FLOW_C = 45

# D-22：P-15 不得低于 5 分钟（默认 20 分钟），P-16 不得高于 24 次。
RINNAI_MIN_WRITE_INTERVAL_FLOOR = 5
RINNAI_MAX_WRITES_CEILING = 24

# 固化为内部工程常量（原 X-06/10/11/12/13/14/15/16/17/28/29）
INPUT_STALE_MIN = 30
ADVICE_TIMEOUT_MIN = 20
FEEDBACK_TIMEOUT_MIN = 10
MAX_CONSECUTIVE_FAILURES = 3
LIMIT_LOW_MINUTES = 30
LIMIT_OVERSHOOT_C = 0.5
LIMIT_OVERSHOOT_MINUTES = 30
LIMIT_HIGH_MINUTES = 120
DEGREE_DAY_BASE = 18.0
WEATHER_MIN_C = -30.0
WEATHER_MAX_C = 45.0
PREHEAT_LOOKAHEAD_H = 12
MORNING_MAX_ABOVE_SLEEP_C = 1.0
MORNING_DEFAULT_ABOVE_SLEEP_C = 0.5
MORNING_WARMUP_EXTEND_MIN = 10


@dataclass(frozen=True)
class ParamSpec:
    key: str
    code: str
    label: str
    default: float
    unit: str
    minimum: float
    maximum: float
    step: float
    integer: bool = False


_SPECS: tuple[ParamSpec, ...] = (
    ParamSpec("comfort_temp", "P-01", "舒适目标室温", 20.5, "°C", 15.0, 30.0, 0.1),
    ParamSpec("morning_temp", "P-17", "晨间目标室温", 18.5, "°C", 15.0, 22.0, 0.1),
    ParamSpec("morning_warmup_min", "P-18", "晨间短时暖地时长", 60, "min", 0, 120, 5, integer=True),
    ParamSpec("sleep_temp", "P-02", "睡眠目标室温", 18.0, "°C", 15.0, 21.0, 0.1),
    ParamSpec("away_temp", "P-03", "离家目标室温", 17.0, "°C", 15.0, 21.0, 0.1),
    # P-04~P-07（气候补偿曲线与积分）、P-10（常数回温速度）、P-14（曲线目标变化提示）已移除，编号不复用。
    ParamSpec("flow_min", "P-08", "出水下限", 45, "°C", DEVICE_MIN_HEATING_FLOW, DEVICE_MAX_FLOW, 1, integer=True),
    ParamSpec("flow_max", "P-09", "出水上限", 48, "°C", DEVICE_MIN_HEATING_FLOW, DEVICE_MAX_FLOW, 1, integer=True),
    ParamSpec("comfort_tolerance", "P-11", "到点容差及过热恢复偏移", 0.5, "°C", 0.0, 1.0, 0.1),
    ParamSpec("arrival_grace", "P-12", "完整目标宽限时间", 60, "min", 0, 120, 5, integer=True),
    ParamSpec("sensor_stale_hours", "P-13", "室温读数不变判定疑似异常", 6, "h", 1, 48, 1, integer=True),
    ParamSpec(
        "rinnai_min_write_interval", "P-15", "林内写操作最短间隔", 20, "min",
        RINNAI_MIN_WRITE_INTERVAL_FLOOR, 1440, 1, integer=True,
    ),
    ParamSpec(
        "rinnai_max_writes_per_day", "P-16", "滚动 24 小时写操作上限", 24, "次",
        1, RINNAI_MAX_WRITES_CEILING, 1, integer=True,
    ),
    # 核心保护与行为阈值（其余 X-xx 已移除或固化为内部常量，编号不复用）
    ParamSpec("window_drop_c", "X-02", "开窗 / 关窗判定 10 分钟温度变化", 0.5, "°C", 0.2, 3.0, 0.1),
    ParamSpec("window_freeze_min", "X-03", "开窗冻结时长", 30, "min", 5, 240, 5, integer=True),
    ParamSpec("demand_stop_offset", "X-04", "离家/睡眠停供阈值", 0.8, "°C", 0.2, 3.0, 0.1),
    ParamSpec("min_on_min", "X-07", "供暖需求最短开启", 30, "min", 0, 240, 5, integer=True),
    ParamSpec("min_off_min", "X-08", "供暖需求最短停止", 20, "min", 0, 240, 5, integer=True),
    ParamSpec("flow_deadband", "X-09", "出水设定死区", 1, "°C", 1, 5, 1, integer=True),
    ParamSpec("burn_guard_minutes", "X-31", "停供前本段燃烧至少时长（0 为不保护）", 30, "min", 0, 60, 1, integer=True),
    ParamSpec("burn_guard_max_delay", "X-32", "燃烧保护最多延迟停供", 10, "min", 0, 30, 1, integer=True),
)

PARAM_SPECS: dict[str, ParamSpec] = {spec.key: spec for spec in _SPECS}


def default_params() -> dict[str, float]:
    return {spec.key: spec.default for spec in _SPECS}


def coerce_params(values: dict[str, Any] | None) -> dict[str, float]:
    """补齐默认值并转换数值类型；忽略已废弃的旧键，不做范围修正。"""
    if values is not None and not isinstance(values, dict):
        raise ValueError("参数配置必须为对象")
    result = default_params()
    for key, value in (values or {}).items():
        spec = PARAM_SPECS.get(key)
        if spec is None:
            continue
        try:
            if isinstance(value, bool):
                raise ValueError
            number = float(value)
        except (TypeError, ValueError, OverflowError) as err:
            raise ValueError(f"{spec.code} {spec.label} 必须为数字") from err
        if not math.isfinite(number):
            raise ValueError(f"{spec.code} {spec.label} 必须为有限数值")
        result[key] = int(number) if spec.integer and number.is_integer() else number
    if not values or "morning_temp" not in values:
        spec = PARAM_SPECS["morning_temp"]
        inferred = round(
            min(result["comfort_temp"], result["sleep_temp"] + MORNING_DEFAULT_ABOVE_SLEEP_C, spec.maximum),
            1,
        )
        result["morning_temp"] = max(result["sleep_temp"], inferred)
    return result


def validate_params(values: dict[str, float]) -> list[str]:
    """返回校验错误（中文说明）；空列表表示通过。"""
    errors: list[str] = []
    for key, spec in PARAM_SPECS.items():
        value = values.get(key)
        if value is None:
            errors.append(f"{spec.code} {spec.label} 缺失")
            continue
        if not math.isfinite(value):
            errors.append(f"{spec.code} {spec.label} 必须为有限数值")
            continue
        if not spec.minimum <= value <= spec.maximum:
            errors.append(
                f"{spec.code} {spec.label}={value} 超出允许范围 {spec.minimum}–{spec.maximum}{spec.unit}"
            )
        if spec.integer and value != int(value):
            errors.append(f"{spec.code} {spec.label} 必须为整数")
    flow_min = values.get("flow_min")
    flow_max = values.get("flow_max")
    if flow_min is not None and flow_max is not None and math.isfinite(flow_min) and math.isfinite(flow_max):
        if flow_min > flow_max:
            errors.append("P-08 出水下限不得高于 P-09 出水上限")
        for name, value in (("P-08", flow_min), ("P-09", flow_max)):
            if (value - DEVICE_MIN_FLOW) % DEVICE_FLOW_STEP:
                errors.append(f"{name} 必须是设备步长 {DEVICE_FLOW_STEP}°C 的整数倍")
    if values.get("sleep_temp", 0) > values.get("comfort_temp", 99):
        errors.append("P-02 睡眠目标不应高于 P-01 舒适目标")
    if values.get("away_temp", 0) > values.get("comfort_temp", 99):
        errors.append("P-03 离家目标不应高于 P-01 舒适目标")
    morning_t = values.get("morning_temp")
    sleep_t = values.get("sleep_temp")
    comfort_t = values.get("comfort_temp")
    if (
        morning_t is not None
        and sleep_t is not None
        and comfort_t is not None
        and all(math.isfinite(v) for v in (morning_t, sleep_t, comfort_t))
    ):
        if morning_t < sleep_t - 1e-9:
            errors.append("P-17 晨间目标室温不应低于 P-02 睡眠目标")
        if morning_t > comfort_t + 1e-9:
            errors.append("P-17 晨间目标室温不应高于 P-01 舒适目标")
        if morning_t > sleep_t + MORNING_MAX_ABOVE_SLEEP_C + 1e-9:
            cap = min(comfort_t, sleep_t + MORNING_MAX_ABOVE_SLEEP_C)
            errors.append(
                f"P-17 晨间目标室温不应高于 P-02 睡眠目标 +{MORNING_MAX_ABOVE_SLEEP_C:g}°C"
                f"（当前上限 {cap:.1f}°C）"
            )
    return errors


def fallback_available(values: dict[str, float]) -> bool:
    """FR-09：45°C 安全保底仅在当前上下限内可用。"""
    return values["flow_min"] <= FALLBACK_FLOW_C <= values["flow_max"]


def param_label(key: str) -> str:
    spec = PARAM_SPECS[key]
    return f"{spec.code} {spec.label}"
