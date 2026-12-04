"""状态变化序列的采样保持工具（Recorder 只记录状态变化，不是等间隔采样）。"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta
from typing import Any

Sample = tuple[datetime, Any]
Series = list[Sample]

GRID_STEP = timedelta(minutes=5)

UNAVAILABLE = ("unavailable", "unknown", "", None)


def to_float(value: Any) -> float | None:
    if value in UNAVAILABLE:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number else None


def to_text(value: Any) -> str | None:
    if value in UNAVAILABLE:
        return None
    return str(value)


def to_bool(value: Any) -> bool | None:
    if value in UNAVAILABLE:
        return None
    if isinstance(value, bool):
        return value
    text = str(value).lower()
    if text in ("on", "true", "heat", "1", "open"):
        return True
    if text in ("off", "false", "0", "closed"):
        return False
    return None


def grid(start: datetime, end: datetime, step: timedelta = GRID_STEP) -> list[datetime]:
    points = []
    t = start
    while t < end:
        points.append(t)
        t += step
    return points


def resample(series: Sequence[Sample], points: Sequence[datetime], convert=to_float) -> list[Any]:
    """在每个时间点取最近一次（含）状态；之前无记录则为 None。"""
    ordered = sorted(series, key=lambda s: s[0])
    times = [s[0] for s in ordered]
    values = [convert(s[1]) for s in ordered]
    out = []
    for p in points:
        i = bisect_right(times, p) - 1
        out.append(values[i] if i >= 0 else None)
    return out


def coverage(values: Iterable[Any]) -> float:
    values = list(values)
    if not values:
        return 0.0
    return sum(v is not None for v in values) / len(values)


def gaps(points: Sequence[datetime], values: Sequence[Any], step: timedelta = GRID_STEP) -> list[tuple[datetime, datetime]]:
    """返回值缺失的连续区间。"""
    result: list[tuple[datetime, datetime]] = []
    start = None
    for p, v in zip(points, values):
        if v is None and start is None:
            start = p
        elif v is not None and start is not None:
            result.append((start, p))
            start = None
    if start is not None and points:
        result.append((start, points[-1] + step))
    return result


def weighted_room(
    sensors: dict[str, tuple[float, list[float | None]]],
    n: int,
) -> list[float | None]:
    """按每个时间点有效传感器归一化的加权室温。"""
    out: list[float | None] = []
    for i in range(n):
        num = den = 0.0
        for weight, values in sensors.values():
            v = values[i]
            if v is not None and weight > 0:
                num += v * weight
                den += weight
        out.append(num / den if den > 0 else None)
    return out


def counter_delta(values: Sequence[float | None]) -> tuple[float | None, int]:
    """累计表读数差；跳过归零 / 换表（下降）区间。返回 (差值, 跳过次数)。"""
    total = 0.0
    skipped = 0
    prev = None
    seen = False
    for v in values:
        if v is None:
            continue
        if prev is not None:
            diff = v - prev
            if diff >= 0:
                total += diff
            else:
                skipped += 1
        prev = v
        seen = True
    return (total if seen else None), skipped


def in_intervals(t: datetime, intervals: Iterable[tuple[datetime, datetime]]) -> bool:
    return any(a <= t < b for a, b in intervals)
