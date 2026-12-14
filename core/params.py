"""参数定义与校验（需求 §7）。

P-xx 为需求文档中的编号参数；X-xx 为文档列为「待确认或参数化的示意数值」的附加参数，
同样可配置，但不得为灵活性绕过安全约束。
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

# FR-09 异常回退的固定出水设定。
FALLBACK_FLOW_C = 45

# D-22：P-15 不得低于 20 分钟，P-16 不得高于 24 次。
RINNAI_MIN_WRITE_INTERVAL_FLOOR = 20
RINNAI_MAX_WRITES_CEILING = 24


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
    auto_tunable: bool = False
    auto_step: float | None = None
    integer: bool = False
    auto_drift: float | None = None
    """每日分析自动调参相对用户基准值的累计变化上限（FR-13）。"""


_SPECS: tuple[ParamSpec, ...] = (
    ParamSpec("comfort_temp", "P-01", "舒适目标室温", 20.5, "°C", 15.0, 30.0, 0.1),
    ParamSpec("sleep_temp", "P-02", "睡眠目标室温", 18.0, "°C", 15.0, 21.0, 0.1),
    ParamSpec("away_temp", "P-03", "离家目标室温", 17.0, "°C", 15.0, 21.0, 0.1),
    ParamSpec("curve_base", "P-04", "室外 20°C 时的出水温度", 28.0, "°C", 20.0, 45.0, 0.5, True, 1.0,
              auto_drift=3.0),
    ParamSpec("curve_slope", "P-05", "室外每降 1°C 出水升高", 0.8, "°C/°C", 0.2, 2.0, 0.05, True, 0.1,
              auto_drift=0.3),
    ParamSpec("ki", "P-06", "积分系数", 0.5, "°C/(°C·h)", 0.0, 2.0, 0.05),
    ParamSpec("integral_limit", "P-07", "积分上下限", 5.0, "°C", 0.0, 10.0, 0.5),
    ParamSpec("flow_min", "P-08", "出水下限", 45, "°C", DEVICE_MIN_HEATING_FLOW, DEVICE_MAX_FLOW, 1, integer=True),
    ParamSpec("flow_max", "P-09", "出水上限", 48, "°C", DEVICE_MIN_HEATING_FLOW, DEVICE_MAX_FLOW, 1, integer=True),
    ParamSpec("heatup_rate", "P-10", "回温速度", 0.4, "°C/h", 0.1, 2.0, 0.05, True, 0.05, auto_drift=0.2),
    ParamSpec("comfort_tolerance", "P-11", "到点容差及过热恢复偏移", 0.5, "°C", 0.0, 1.0, 0.1),
    ParamSpec("arrival_grace", "P-12", "完整目标宽限时间", 60, "min", 0, 120, 5, integer=True),
    ParamSpec("sensor_stale_hours", "P-13", "室温读数不变判定疑似异常", 6, "h", 1, 48, 1, integer=True),
    ParamSpec("target_change_notice", "P-14", "目标累计变化提示阈值", 1.0, "°C", 0.5, 5.0, 0.1),
    ParamSpec(
        "rinnai_min_write_interval", "P-15", "林内写操作最短间隔", 20, "min",
        RINNAI_MIN_WRITE_INTERVAL_FLOOR, 1440, 1, integer=True,
    ),
    ParamSpec(
        "rinnai_max_writes_per_day", "P-16", "滚动 24 小时写操作上限", 24, "次",
        1, RINNAI_MAX_WRITES_CEILING, 1, integer=True,
    ),
    # 以下为示意值参数化（§7 末段）
    ParamSpec("target_shift_coef", "X-01", "目标平移系数", 1.5, "°C/°C", 0.0, 4.0, 0.1),
    ParamSpec("window_drop_c", "X-02", "开窗 / 关窗判定 10 分钟温度变化", 0.5, "°C", 0.2, 3.0, 0.1),
    ParamSpec("window_freeze_min", "X-03", "开窗冻结时长", 30, "min", 5, 240, 5, integer=True),
    ParamSpec("demand_stop_offset", "X-04", "离家/睡眠停供阈值", 0.8, "°C", 0.2, 3.0, 0.1),
    ParamSpec("preheat_lookahead_h", "X-05", "预热查看时长", 6, "h", 1, 12, 1, integer=True),
    ParamSpec("input_stale_min", "X-06", "必要输入过期时长", 30, "min", 10, 360, 5, integer=True),
    ParamSpec("min_on_min", "X-07", "供暖需求最短开启", 30, "min", 0, 240, 5, integer=True),
    ParamSpec("min_off_min", "X-08", "供暖需求最短停止", 20, "min", 0, 240, 5, integer=True),
    ParamSpec("flow_deadband", "X-09", "出水设定死区", 1, "°C", 1, 5, 1, integer=True),
    ParamSpec("advice_timeout_min", "X-10", "建议超时", 20, "min", 10, 120, 5, integer=True),
    ParamSpec("feedback_timeout_min", "X-11", "设备回读超时", 10, "min", 2, 60, 1, integer=True),
    ParamSpec("max_consecutive_failures", "X-12", "连续失败暂停写入次数", 3, "次", 1, 10, 1, integer=True),
    ParamSpec("limit_low_minutes", "X-13", "确认处于下限时长", 30, "min", 10, 240, 5, integer=True),
    ParamSpec("limit_overshoot_c", "X-14", "下限过冲告警：高于目标", 0.5, "°C", 0.2, 3.0, 0.1),
    ParamSpec("limit_overshoot_minutes", "X-15", "过热持续时长", 30, "min", 10, 240, 5, integer=True),
    ParamSpec("limit_high_minutes", "X-16", "上限未达标告警：处于上限时长", 120, "min", 30, 600, 10, integer=True),
    ParamSpec("degree_day_base", "X-17", "度日基准温度", 18.0, "°C", 10.0, 22.0, 0.5),
    ParamSpec("cooling_k_default", "X-18", "掉温系数回退值", 0.03, "1/h", 0.005, 0.2, 0.005),
    ParamSpec("heatup_ref_delta", "X-19", "回温速度参考室内外温差", 15.0, "°C", 5.0, 30.0, 1.0),
    # X-20～X-22（传感器偏离、局部热源屏蔽）、X-23（低电量提醒）已移除，编号不复用。
    ParamSpec("bright_lux", "X-24", "明亮（可能日照）照度阈值", 900, "lx", 100, 1000, 50, integer=True),
    ParamSpec("bright_min_minutes", "X-25", "明亮持续时长", 30, "min", 5, 240, 5, integer=True),
    # X-26（天气陈旧告警，已由 X-06 覆盖）、X-27（跳变告警）已移除，编号不复用。
    ParamSpec("weather_min_c", "X-28", "室外温度合理下限（超出即视为输入无效）", -30.0, "°C", -60.0, 0.0, 1.0),
    ParamSpec("weather_max_c", "X-29", "室外温度合理上限（超出即视为输入无效）", 45.0, "°C", 20.0, 60.0, 1.0),
    ParamSpec("short_cycle_minutes", "X-30", "短周期判定时长（0 为未定义，Q-16）", 0, "min", 0, 60, 1, integer=True),
    ParamSpec("burn_guard_minutes", "X-31", "停供前本段燃烧至少时长（0 为不保护）", 30, "min", 0, 60, 1,
              integer=True),
    ParamSpec("burn_guard_max_delay", "X-32", "燃烧保护最多延迟停供", 10, "min", 0, 30, 1, integer=True),
)

PARAM_SPECS: dict[str, ParamSpec] = {spec.key: spec for spec in _SPECS}
AUTO_TUNABLE_KEYS: tuple[str, ...] = tuple(s.key for s in _SPECS if s.auto_tunable)


def default_params() -> dict[str, float]:
    return {spec.key: spec.default for spec in _SPECS}


def coerce_params(values: dict[str, Any] | None) -> dict[str, float]:
    """补齐默认值并转换数值类型；不做范围修正。"""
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
    return errors


def fallback_available(values: dict[str, float]) -> bool:
    """FR-09：45°C 回退仅在当前上下限内可用。"""
    return values["flow_min"] <= FALLBACK_FLOW_C <= values["flow_max"]


def param_label(key: str) -> str:
    spec = PARAM_SPECS[key]
    return f"{spec.code} {spec.label}"
