"""数值实体：常用的目标室温 P-01～P-03 直接在集成页面修改（FR-01、FR-15）。

写入与选项相同的持久化配置，由选项更新监听即时生效并生成参数版本。
"""

from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import CONF_PARAMS
from .core.params import (
    MORNING_MAX_ABOVE_SLEEP_C,
    PARAM_SPECS,
    coerce_params,
    validate_params,
)
from .entity import FloorHeatingEntity
from .runtime import FloorHeatingRuntime

KEYS = ("comfort_temp", "morning_temp", "sleep_temp", "away_temp")


async def async_setup_entry(
    hass: HomeAssistant, entry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    runtime: FloorHeatingRuntime = entry.runtime_data
    async_add_entities(FHTargetNumber(runtime, key) for key in KEYS)


class FHTargetNumber(FloorHeatingEntity, NumberEntity):
    _attr_mode = NumberMode.BOX

    def __init__(self, runtime: FloorHeatingRuntime, key: str) -> None:
        super().__init__(runtime, key)
        self._key = key
        spec = PARAM_SPECS[key]
        self._attr_native_min_value = spec.minimum
        self._attr_native_max_value = spec.maximum
        self._attr_native_step = spec.step
        self._attr_native_unit_of_measurement = spec.unit

    @property
    def native_min_value(self) -> float:
        if self._key == "morning_temp":
            return self.runtime.params["sleep_temp"]
        return super().native_min_value

    @property
    def native_max_value(self) -> float:
        if self._key == "morning_temp":
            params = self.runtime.params
            spec = PARAM_SPECS[self._key]
            return round(
                min(params["comfort_temp"], params["sleep_temp"] + MORNING_MAX_ABOVE_SLEEP_C, spec.maximum),
                1,
            )
        return super().native_max_value

    @property
    def native_value(self) -> float:
        return self.runtime.params[self._key]

    async def async_set_native_value(self, value: float) -> None:
        rt = self.runtime
        params = coerce_params({**rt.params, self._key: round(value, 1)})
        if problems := validate_params(params):
            raise ServiceValidationError("；".join(problems))
        self.hass.config_entries.async_update_entry(
            rt.entry, options={**rt.entry.options, CONF_PARAMS: params}
        )
