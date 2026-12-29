"""日期时间实体：报告时间范围（FR-15、FR-18；已移除 FR-17 校准时段）。"""

from __future__ import annotations

from datetime import datetime

from homeassistant.components.datetime import DateTimeEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from .entity import FloorHeatingEntity
from .runtime import FloorHeatingRuntime

KEYS = ("report_start", "report_end")


async def async_setup_entry(
    hass: HomeAssistant, entry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    runtime: FloorHeatingRuntime = entry.runtime_data
    async_add_entities(FHDateTime(runtime, key) for key in KEYS)


class FHDateTime(FloorHeatingEntity, DateTimeEntity):
    def __init__(self, runtime: FloorHeatingRuntime, key: str) -> None:
        super().__init__(runtime, key)
        self._key = key
        self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self) -> datetime | None:
        rt = self.runtime
        return rt.report_range[0] if self._key == "report_start" else rt.report_range[1]

    async def async_set_value(self, value: datetime) -> None:
        rt = self.runtime
        value = dt_util.as_local(value)
        if self._key == "report_start":
            await rt.async_set_report_range(value, rt.report_range[1])
        else:
            await rt.async_set_report_range(rt.report_range[0], value)
