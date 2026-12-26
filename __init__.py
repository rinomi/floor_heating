"""地暖锅炉自动控制集成（v0.3 纯热模型版）。"""

from __future__ import annotations

import logging
import re
from datetime import datetime

import voluptuous as vol
from aiohttp import web

from homeassistant.components import persistent_notification
from homeassistant.components.http import HomeAssistantView
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import ConfigEntryNotReady, ServiceValidationError
from homeassistant.helpers import config_validation as cv, entity_registry as er
from homeassistant.helpers.http import KEY_HASS
from homeassistant.helpers.typing import ConfigType
from homeassistant.util import dt as dt_util

from .const import (
    CONF_PARAMS,
    CONF_PARAMS_MIGRATION,
    DEPRECATED_ENTITIES,
    DOMAIN,
    SERVICE_GENERATE_REPORT,
    SERVICE_RESUME_WRITES,
    SERVICE_RUN_ANALYSIS,
)
from .core.params import DEVICE_MIN_HEATING_FLOW, coerce_params
from .runtime import FloorHeatingRuntime
from .storage import FloorHeatingStore, ThermalHistoryStore

PLATFORMS = [
    Platform.SENSOR, Platform.BINARY_SENSOR, Platform.BUTTON, Platform.DATETIME, Platform.NUMBER,
    Platform.SWITCH, Platform.TIME,
]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
_LOGGER = logging.getLogger(__name__)

type FloorHeatingConfigEntry = ConfigEntry[FloorHeatingRuntime]

ENTRY_SCHEMA = vol.Schema({vol.Optional("entry_id"): cv.string})

_DEPRECATED_OPTION_KEYS = (
    "illuminance_entity",
    "setpoint_eco_entity",
    "base_preset",
    "eco_stage_enabled",
    "calibration_start",
    "calibration_end",
    "params_migration_v2",
)


def _invalid_params_alert(hass: HomeAssistant, entry: FloorHeatingConfigEntry, error: ValueError) -> None:
    message = f"参数配置无法读取：{error}。自动下发已暂停，请修正配置或恢复备份后重载。"
    _LOGGER.error("%s", message)
    persistent_notification.async_create(
        hass, message, title="地暖参数无效", notification_id=f"{DOMAIN}_{entry.entry_id}_invalid_params"
    )


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    hass.http.register_view(ReportView())
    _register_services(hass)
    return True


async def async_migrate_entry(hass: HomeAssistant, entry: FloorHeatingConfigEntry) -> bool:
    """支持从 v1 / v2 平滑升级到 v3（纯热模型精简版），保留全部有效用户参数（含 flow_max 等）。"""
    if entry.version not in (1, 2):
        return False
    raw = {**entry.data, **entry.options}.get(CONF_PARAMS)
    try:
        if raw is not None and not isinstance(raw, dict):
            raise ValueError("参数配置必须为对象")
        base_seed = {"flow_min": 38, "comfort_tolerance": 0.3, "arrival_grace": 15} if entry.version == 1 else {}
        old = coerce_params({**base_seed, **(raw or {})})
    except ValueError as err:
        _invalid_params_alert(hass, entry, err)
        return False

    if entry.version == 1:
        new = {
            **old,
            "flow_min": max(old["flow_min"], DEVICE_MIN_HEATING_FLOW),
            "comfort_tolerance": 0.5,
            "arrival_grace": 60,
        }
    else:
        new = {**old, "flow_min": max(old["flow_min"], DEVICE_MIN_HEATING_FLOW)}

    cleaned_options = {k: v for k, v in entry.options.items() if k not in _DEPRECATED_OPTION_KEYS}
    cleaned_data = {k: v for k, v in entry.data.items() if k not in _DEPRECATED_OPTION_KEYS}
    cleaned_options[CONF_PARAMS] = new
    cleaned_options[CONF_PARAMS_MIGRATION] = {"from_version": entry.version, "old": old, "new": new}

    hass.config_entries.async_update_entry(
        entry,
        version=3,
        data=cleaned_data,
        options=cleaned_options,
    )
    return True


def _cleanup_deprecated_entities(hass: HomeAssistant, entry_id: str) -> None:
    reg = er.async_get(hass)
    for platform, suffix in DEPRECATED_ENTITIES:
        entity_id = reg.async_get_entity_id(platform, DOMAIN, f"{entry_id}_{suffix}")
        if entity_id:
            reg.async_remove(entity_id)


async def async_setup_entry(hass: HomeAssistant, entry: FloorHeatingConfigEntry) -> bool:
    try:
        coerce_params({**entry.data, **entry.options}.get(CONF_PARAMS))
    except ValueError as err:
        _invalid_params_alert(hass, entry, err)
        raise ConfigEntryNotReady("参数配置无效，自动下发已暂停") from err
    persistent_notification.async_dismiss(hass, f"{DOMAIN}_{entry.entry_id}_invalid_params")
    _cleanup_deprecated_entities(hass, entry.entry_id)
    runtime = FloorHeatingRuntime(hass, entry)
    entry.runtime_data = runtime
    await runtime.async_start()
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: FloorHeatingConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.async_stop()
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: FloorHeatingConfigEntry) -> None:
    await FloorHeatingStore(hass, entry.entry_id).async_remove()
    await ThermalHistoryStore(hass, entry.entry_id).async_remove()


async def _async_options_updated(hass: HomeAssistant, entry: FloorHeatingConfigEntry) -> None:
    await entry.runtime_data.async_options_updated()


def _runtimes(hass: HomeAssistant, call: ServiceCall) -> list[FloorHeatingRuntime]:
    entries = [
        e for e in hass.config_entries.async_loaded_entries(DOMAIN)
        if not call.data.get("entry_id") or e.entry_id == call.data["entry_id"]
    ]
    if not entries:
        raise ServiceValidationError("没有已加载的地暖锅炉自动控制实例")
    return [e.runtime_data for e in entries]


def _register_services(hass: HomeAssistant) -> None:
    from .jobs import async_daily_analysis, async_generate_report

    async def generate_report(call: ServiceCall) -> ServiceResponse:
        runtime = _runtimes(hass, call)[0]
        start: datetime | None = call.data.get("start")
        end: datetime | None = call.data.get("end")
        if start or end:
            await runtime.async_set_report_range(
                dt_util.as_local(start) if start else runtime.report_range[0],
                dt_util.as_local(end) if end else runtime.report_range[1],
            )
        return await async_generate_report(runtime)

    async def run_analysis(call: ServiceCall) -> ServiceResponse:
        return await async_daily_analysis(_runtimes(hass, call)[0])

    async def resume_writes(call: ServiceCall) -> None:
        for runtime in _runtimes(hass, call):
            await runtime.async_resume_writes()

    hass.services.async_register(
        DOMAIN, SERVICE_GENERATE_REPORT, generate_report,
        schema=ENTRY_SCHEMA.extend({vol.Optional("start"): cv.datetime, vol.Optional("end"): cv.datetime}),
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(DOMAIN, SERVICE_RUN_ANALYSIS, run_analysis, schema=ENTRY_SCHEMA,
                                 supports_response=SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, SERVICE_RESUME_WRITES, resume_writes, schema=ENTRY_SCHEMA)


class ReportView(HomeAssistantView):
    """受 HA 身份验证保护的报告下载（FR-18）；支持请求头令牌或 24 小时签名链接。"""

    url = "/api/floor_heating/report/{report_id}"
    name = "api:floor_heating:report"
    requires_auth = True

    async def get(self, request: web.Request, report_id: str) -> web.Response:
        from .jobs import report_path

        if not re.fullmatch(r"[0-9a-f]{32}", report_id):
            return web.Response(status=404)
        hass = request.app[KEY_HASS]
        path = report_path(hass, report_id)

        def _read() -> bytes | None:
            return path.read_bytes() if path.is_file() else None

        body = await hass.async_add_executor_job(_read)
        if body is None:
            return web.Response(status=404, text="报告不存在或已被清理")
        return web.Response(
            body=body,
            content_type="text/markdown",
            charset="utf-8",
            headers={"Content-Disposition": f'attachment; filename="floor_heating_report_{report_id[:8]}.md"'},
        )
