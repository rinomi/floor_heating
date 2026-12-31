"""内置开关：采暖季总控、暂停自动控制、工作日休假、今天离家、每日自动更新模型。"""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import (
    SWITCH_AWAY_TODAY,
    SWITCH_HOME_TODAY,
    SWITCH_MANUAL,
    SWITCH_MODEL_UPDATE,
    SWITCH_SEASON,
)
from .entity import FloorHeatingEntity
from .runtime import FloorHeatingRuntime

# 固定实体 ID，供看门狗蓝图默认引用
SWITCHES = (SWITCH_SEASON, SWITCH_MANUAL, SWITCH_HOME_TODAY, SWITCH_AWAY_TODAY, SWITCH_MODEL_UPDATE)


async def async_setup_entry(
    hass: HomeAssistant, entry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    runtime: FloorHeatingRuntime = entry.runtime_data
    async_add_entities(FHSwitch(runtime, key) for key in SWITCHES)


class FHSwitch(FloorHeatingEntity, SwitchEntity):
    def __init__(self, runtime: FloorHeatingRuntime, key: str) -> None:
        super().__init__(runtime, key)
        self._key = key
        self.entity_id = f"switch.floor_heating_{key}"
        if key == SWITCH_MODEL_UPDATE:
            self._attr_entity_category = EntityCategory.CONFIG

    @property
    def is_on(self) -> bool:
        return self.runtime.switch_on(self._key)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.runtime.async_set_switch(self._key, True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.runtime.async_set_switch(self._key, False)
