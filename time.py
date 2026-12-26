"""时间实体：睡眠与工作日离家时段边界直接在集成页面修改（FR-01、FR-15）。"""

from __future__ import annotations

from datetime import time

from homeassistant.components.time import TimeEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import CONF_AWAY_END, CONF_AWAY_START, CONF_SLEEP_END, CONF_SLEEP_START
from .entity import FloorHeatingEntity
from .runtime import FloorHeatingRuntime

KEYS = (CONF_SLEEP_START, CONF_SLEEP_END, CONF_AWAY_START, CONF_AWAY_END)


async def async_setup_entry(
    hass: HomeAssistant, entry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    runtime: FloorHeatingRuntime = entry.runtime_data
    async_add_entities(FHScheduleTime(runtime, key) for key in KEYS)


class FHScheduleTime(FloorHeatingEntity, TimeEntity):
    def __init__(self, runtime: FloorHeatingRuntime, key: str) -> None:
        super().__init__(runtime, key)
        self._key = key
        self._attr_entity_category = EntityCategory.CONFIG

    @property
    def native_value(self) -> time:
        return getattr(self.runtime.schedule, self._key)

    async def async_set_value(self, value: time) -> None:
        rt = self.runtime
        self.hass.config_entries.async_update_entry(
            rt.entry, options={**rt.entry.options, self._key: f"{value.hour:02d}:{value.minute:02d}"}
        )
