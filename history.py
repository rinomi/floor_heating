"""通过 HA 支持的 Recorder 历史 / 统计接口读取数据（FR-11）。

所有查询都在 Recorder 的 executor 中执行，不阻塞事件循环；不直接访问数据库。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import Any

from homeassistant.components.recorder import get_instance, history
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.core import HomeAssistant, State
from homeassistant.util import dt as dt_util

from .core.series import Series, to_float
from .core.thermal import CONDITION_CLOUD_MAP

_LOCK_KEY = "floor_heating_history_lock"


def _lock(hass: HomeAssistant) -> asyncio.Semaphore:
    """限制并发，避免占满 Recorder 连接（NFR-08）。"""
    if _LOCK_KEY not in hass.data:
        hass.data[_LOCK_KEY] = asyncio.Semaphore(2)
    return hass.data[_LOCK_KEY]


def raw_history_start(hass: HomeAssistant, now: datetime) -> datetime:
    """原始状态历史的最早可用时间（按 purge_keep_days 估算）。"""
    try:
        keep_days = get_instance(hass).keep_days
    except Exception:  # noqa: BLE001 - recorder 未就绪时保守处理
        keep_days = 10
    return now - timedelta(days=keep_days)


async def async_states(
    hass: HomeAssistant,
    entity_ids: list[str],
    start: datetime,
    end: datetime,
    *,
    attributes: bool = False,
) -> dict[str, list[State]]:
    """读取实体状态变化（含起点前的最后状态）。"""
    entity_ids = sorted({e for e in entity_ids if e})
    if not entity_ids:
        return {}

    def _query() -> dict[str, list[State]]:
        result = history.get_significant_states(
            hass,
            dt_util.as_utc(start),
            dt_util.as_utc(end),
            entity_ids,
            include_start_time_state=True,
            significant_changes_only=False,
            minimal_response=False,
            no_attributes=not attributes,
        )
        return {k: [s for s in v if isinstance(s, State)] for k, v in result.items()}

    async with _lock(hass):
        return await get_instance(hass).async_add_executor_job(_query)


def to_series(states: list[State], attribute: str | None = None) -> Series:
    """转成 (时间, 值) 序列；属性变化不一定更新 last_changed。"""
    out: Series = []
    for st in states:
        if attribute is not None:
            value: Any = st.attributes.get(attribute)
            if st.state in ("unavailable", "unknown"):
                value = None
        else:
            value = st.state
        out.append((st.last_updated if attribute is not None else st.last_changed, value))
    out.sort(key=lambda s: s[0])
    return out


def cloud_series(states: list[State]) -> Series:
    """从天气实体历史提取云量序列（0–100%）：优先读云量属性，缺失按天气状况映射。"""
    out: Series = []
    for st in states:
        val: float | None = None
        if st.state not in ("unavailable", "unknown"):
            for key in ("cloud_coverage", "native_cloud_coverage"):
                v = to_float(st.attributes.get(key))
                if v is not None and 0.0 <= v <= 100.0:
                    val = v
                    break
            if val is None:
                val = CONDITION_CLOUD_MAP.get(st.state.lower())
        out.append((st.last_updated, val))
    out.sort(key=lambda s: s[0])
    return out


async def async_hourly_statistics(
    hass: HomeAssistant,
    statistic_ids: list[str],
    start: datetime,
    end: datetime,
) -> dict[str, list[dict[str, Any]]]:
    """读取小时长期统计（聚合值，不能冒充原始状态变化）。"""
    ids = {s for s in statistic_ids if s}
    if not ids:
        return {}

    def _query() -> dict[str, list[dict[str, Any]]]:
        return statistics_during_period(
            hass,
            dt_util.as_utc(start),
            dt_util.as_utc(end),
            ids,
            "hour",
            None,
            {"mean", "min", "max", "state", "sum"},
        )

    async with _lock(hass):
        return await get_instance(hass).async_add_executor_job(_query)
