"""二值传感器：供暖需求、开窗冻结、可能日照、输入异常、写入暂停。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from .entity import FloorHeatingEntity
from .runtime import FloorHeatingRuntime


@dataclass(frozen=True, kw_only=True)
class FHBinaryDescription(BinarySensorEntityDescription):
    value_fn: Callable[[FloorHeatingRuntime], bool | None]


def _frozen(rt: FloorHeatingRuntime) -> bool:
    until = rt.control.freeze_until
    return until is not None and until > dt_util.now()


BINARY_SENSORS: tuple[FHBinaryDescription, ...] = (
    FHBinaryDescription(key="heat_demand", device_class=BinarySensorDeviceClass.HEAT,
                        value_fn=lambda rt: rt.control.heat_demand),
    FHBinaryDescription(key="window_frozen", device_class=BinarySensorDeviceClass.WINDOW, value_fn=_frozen),
    FHBinaryDescription(key="sunlight", device_class=BinarySensorDeviceClass.LIGHT,
                        value_fn=lambda rt: rt.view.get("sunlight")),
    FHBinaryDescription(key="inputs_problem", device_class=BinarySensorDeviceClass.PROBLEM,
                        entity_category=EntityCategory.DIAGNOSTIC,
                        value_fn=lambda rt: bool(rt.view.get("inputs_reason"))),
    FHBinaryDescription(key="writes_paused", device_class=BinarySensorDeviceClass.PROBLEM,
                        entity_category=EntityCategory.DIAGNOSTIC,
                        value_fn=lambda rt: rt.gate.writes_paused),
)


async def async_setup_entry(
    hass: HomeAssistant, entry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    runtime: FloorHeatingRuntime = entry.runtime_data
    async_add_entities(FHBinary(runtime, d) for d in BINARY_SENSORS)


class FHBinary(FloorHeatingEntity, BinarySensorEntity):
    entity_description: FHBinaryDescription

    def __init__(self, runtime: FloorHeatingRuntime, description: FHBinaryDescription) -> None:
        super().__init__(runtime, description.key)
        self.entity_description = description

    @property
    def is_on(self) -> bool | None:
        return self.entity_description.value_fn(self.runtime)
