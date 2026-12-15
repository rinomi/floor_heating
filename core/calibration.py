"""FR-17 采暖季初始校准：依据用户选择的手动采暖时段生成保守初始参数。"""

from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from statistics import mean
from typing import Any

from .gate import HVAC_HEAT, HVAC_OFF, Preset, WRITABLE_PRESETS
from .params import PARAM_SPECS
from .series import Series, coverage, gaps, grid, resample, to_text, weighted_room

COVERAGE_MIN = 0.9
HEAT_SHARE_MIN = 0.9
MIN_DURATION = timedelta(hours=24)
# 保守：初始 P-04 相对默认值最多偏移的幅度
CURVE_BASE_MAX_SHIFT = 4.0


@dataclass
class CalibrationInputs:
    start: datetime
    end: datetime
    room_sensors: dict[str, tuple[float, Series]]
    outdoor: Series
    gas: Series
    hvac: Series
    preset: Series
    normal_setpoint: Series
    eco_setpoint: Series
    raw_history_start: datetime
    """原始状态历史可用的最早时间（now − purge_keep_days）。"""


@dataclass
class CalibrationResult:
    ok: bool
    reasons: list[str] = field(default_factory=list)
    params: dict[str, float] = field(default_factory=dict)
    evidence: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def calibrate(inputs: CalibrationInputs, params: dict[str, float]) -> CalibrationResult:
    reasons: list[str] = []
    evidence: dict[str, Any] = {
        "range": f"{inputs.start.isoformat()} ~ {inputs.end.isoformat()}",
    }
    if inputs.end <= inputs.start:
        return CalibrationResult(False, ["所选时段无效：结束时间不晚于开始时间"], evidence=evidence)
    if inputs.end - inputs.start < MIN_DURATION:
        reasons.append("所选时段不足 24 小时，数据不足以初始化")
    if inputs.start < inputs.raw_history_start:
        reasons.append(
            "所选时段早于原始状态历史保留期（小时聚合不能冒充高频状态变化），请选择保留期内的时段"
        )

    points = grid(inputs.start, inputs.end)
    rooms = {eid: (w, resample(s, points)) for eid, (w, s) in inputs.room_sensors.items()}
    room = weighted_room(rooms, len(points))
    t_out = resample(inputs.outdoor, points)
    gas = resample(inputs.gas, points)
    hvac = resample(inputs.hvac, points, to_text)
    presets = resample(inputs.preset, points, to_text)
    modes = [
        (preset or "unknown") if h == HVAC_HEAT else HVAC_OFF if h == HVAC_OFF else "unknown"
        for h, preset in zip(hvac, presets)
    ]
    readbacks: dict[str, list[float | None]] = {
        Preset.NORMAL: resample(inputs.normal_setpoint, points),
        Preset.ENERGY_SAVING: resample(inputs.eco_setpoint, points),
    }
    setpoint = [readbacks[mode][i] if mode in readbacks else None for i, mode in enumerate(modes)]

    cov = {
        "室温（加权）": coverage(room),
        "室外温度": coverage(t_out),
        "燃气表": coverage(gas),
        "锅炉采暖模式": coverage(hvac),
        "对应预设的出水设定回读": coverage(setpoint),
    }
    evidence["coverage"] = {k: round(v, 3) for k, v in cov.items()}
    evidence["gaps"] = {
        name: [(a.isoformat(), b.isoformat()) for a, b in gaps(points, values)][:20]
        for name, values in (
            ("室温（加权）", room), ("室外温度", t_out), ("燃气表", gas),
            ("对应预设的出水设定回读", setpoint),
        )
    }
    for name, value in cov.items():
        if value < COVERAGE_MIN:
            reasons.append(f"{name} 覆盖率 {value:.2%} 低于 90%")

    mode_counts = Counter(modes)
    evidence["mode_share"] = {mode: round(count / len(points), 3) for mode, count in mode_counts.items()}
    heat_share = sum(mode_counts[mode] for mode in WRITABLE_PRESETS) / len(points) if points else 0.0
    evidence["heat_share"] = round(heat_share, 3)
    if heat_share < HEAT_SHARE_MIN:
        reasons.append(f"所选时段普通或节能采暖占比 {heat_share:.2%}，不足 90%；户外、关闭、快速和未知模式不计入")

    samples = [
        (r, t, s) for r, t, s in zip(room, t_out, setpoint)
        if r is not None and t is not None and s is not None
    ]
    suggested: dict[str, float] = {}
    if samples:
        r_mean = mean(s[0] for s in samples)
        t_mean = mean(s[1] for s in samples)
        s_mean = mean(s[2] for s in samples)
        evidence.update(
            room_mean=round(r_mean, 2), t_out_mean=round(t_mean, 2), setpoint_mean=round(s_mean, 2),
            t_out_range=(round(min(s[1] for s in samples), 1), round(max(s[1] for s in samples), 1)),
        )
        if not params["flow_min"] <= s_mean <= params["flow_max"]:
            reasons.append(f"手动期间平均出水设定 {s_mean:.1f}°C 不在配置上下限内")
        # 手动设定下的室温偏差折算为出水修正；室外温度覆盖有限，只估计 P-04。
        needed = s_mean - (r_mean - params["comfort_temp"]) * params["target_shift_coef"]
        base = (
            needed
            - params["curve_slope"] * (20 - t_mean)
            - (params["comfort_temp"] - 20) * params["target_shift_coef"]
        )
        default = PARAM_SPECS["curve_base"].default
        spec = PARAM_SPECS["curve_base"]
        base = max(default - CURVE_BASE_MAX_SHIFT, min(default + CURVE_BASE_MAX_SHIFT, base))
        base = max(spec.minimum, min(spec.maximum, round(base * 2) / 2))
        suggested["curve_base"] = base
        evidence["curve_base_note"] = (
            f"按手动期平均设定 {s_mean:.1f}°C、室外 {t_mean:.1f}°C、室温 {r_mean:.1f}°C 估计，"
            f"限制在默认值 ±{CURVE_BASE_MAX_SHIFT}°C 内；P-05 斜率沿用当前值，未据此拟合"
        )
    else:
        reasons.append("没有同时有效的室温、室外温度和出水设定数据")

    return CalibrationResult(not reasons, reasons, suggested, evidence)
