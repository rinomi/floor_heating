"""按钮：生成报告、运行每日分析、重新校准、解除写入故障暂停。均不直接操作锅炉。"""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .entity import FloorHeatingEntity
from .runtime import FloorHeatingRuntime

BUTTONS = ("generate_report", "run_analysis", "run_calibration", "resume_writes")


async def async_setup_entry(
    hass: HomeAssistant, entry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    runtime: FloorHeatingRuntime = entry.runtime_data
    async_add_entities(FHButton(runtime, key) for key in BUTTONS)


class FHButton(FloorHeatingEntity, ButtonEntity):
    def __init__(self, runtime: FloorHeatingRuntime, key: str) -> None:
        super().__init__(runtime, key)
        self._key = key
        if key in ("run_calibration", "resume_writes"):
            self._attr_entity_category = EntityCategory.CONFIG

    async def async_press(self) -> None:
        from .jobs import async_calibrate, async_daily_analysis, async_generate_report

        rt = self.runtime
        if self._key == "generate_report":
            await async_generate_report(rt)
        elif self._key == "run_analysis":
            await async_daily_analysis(rt)
        elif self._key == "run_calibration":
            rt.store.data.pop("takeover", None)
            await async_calibrate(rt)
        elif self._key == "resume_writes":
            await rt.async_resume_writes()
