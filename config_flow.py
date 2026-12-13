"""配置流程与选项：实体选择、出水上下限、控制参数、室温传感器、通知（FR-15）。

常用的目标室温、时段边界与校准时段由集成页面上的实体修改（number / time / datetime），不在选项中重复。
"""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import selector

from .const import (
    BASE_PRESETS,
    CONF_BASE_PRESET,
    CONF_BURNER,
    CONF_CLIMATE,
    CONF_ECO_STAGE,
    CONF_GAS,
    CONF_ILLUMINANCE,
    CONF_NOTIFY,
    CONF_OUTDOOR,
    CONF_OUTDOOR_STOP,
    CONF_PARAMS,
    CONF_RETURN_PIPE,
    CONF_ROOM_SENSORS,
    CONF_SETPOINT_ECO,
    CONF_SETPOINT_NORMAL,
    CONF_WEATHER,
    CONF_WINDOW,
    CONF_WORKDAY,
    DOMAIN,
    NAME,
    SCHEDULE_DEFAULTS,
    STOP_MODE_DEFAULTS,
    WORKDAY_INTEGRATIONS,
)
from .core.params import PARAM_SPECS, coerce_params, default_params, validate_params

# 需求 §4.2 已核实的实体，作为默认值（仅当在 HA 中存在时预填；多个候选取第一个存在的）
SUGGESTED: dict[str, str | tuple[str, ...]] = {
    CONF_CLIMATE: "climate.rbs_g56xi_lie_cai_nuan",
    CONF_SETPOINT_NORMAL: "sensor.lin_nei_guo_lu_cai_nuan_she_ding_wen_du_pu_tong_mo_shi",
    CONF_SETPOINT_ECO: "sensor.lin_nei_guo_lu_cai_nuan_she_ding_wen_du_jie_neng_mo_shi",
    CONF_BURNER: "sensor.rbs_g56xi_lie_ran_shao_zhuang_tai",
    CONF_OUTDOOR: "sensor.qweather_pro_wu_zhong_real_time_temperature",
    CONF_WEATHER: "weather.qweather_pro_wu_zhong_weather",
    CONF_GAS: "sensor.chu_fang_ran_qi_biao_ran_qi_biao_du_shu",
    CONF_WORKDAY: ("binary_sensor.cn_workday_today", "binary_sensor.workday"),
    CONF_WINDOW: "binary_sensor.any_window_open",
    CONF_ILLUMINANCE: "sensor.xiao_mi_ren_ti_chuan_gan_qi_2s_yi_dong_jian_ce_chuan_gan_qi_guang_zhao_du",
    CONF_RETURN_PIPE: "sensor.miaomiaoc_cn_blt_3_1nqfvjpb0cg00_t2_temperature_p_2_1",
}
DEFAULT_ROOMS: tuple[tuple[str, str, float], ...] = (
    ("sensor.ke_ting_xiao_ma_ke_ting_wen_du", "客厅", 0.6),
    ("sensor.miaomiaoc_cn_blt_3_1hsk8m4s4kc00_t2_temperature_p_2_1", "主卧", 0.4),
)

# (key, 允许的 domain, 必填)；必填项在前
ENTITY_FIELDS: tuple[tuple[str, list[str], bool], ...] = (
    (CONF_CLIMATE, ["climate"], True),
    (CONF_SETPOINT_NORMAL, ["sensor"], True),
    (CONF_OUTDOOR, ["sensor"], True),
    (CONF_WORKDAY, ["binary_sensor"], False),
    (CONF_WEATHER, ["weather"], False),
    (CONF_SETPOINT_ECO, ["sensor"], False),
    (CONF_BURNER, ["sensor"], False),
    (CONF_GAS, ["sensor"], False),
    (CONF_WINDOW, ["binary_sensor", "input_boolean"], False),
    (CONF_ILLUMINANCE, ["sensor"], False),
    (CONF_RETURN_PIPE, ["sensor"], False),
)
TEMPERATURE_KEYS = (CONF_SETPOINT_NORMAL, CONF_SETPOINT_ECO, CONF_OUTDOOR, CONF_RETURN_PIPE)

STOP_MODE_KEYS = (CONF_ECO_STAGE, CONF_OUTDOOR_STOP, CONF_BASE_PRESET)

# 由集成页面的 number 实体修改（number.py），不出现在选项中
ENTITY_PARAM_KEYS: tuple[str, ...] = ("comfort_temp", "sleep_temp", "away_temp")

PARAM_GROUPS: dict[str, tuple[str, ...]] = {
    "limits": ("flow_min", "flow_max"),
    "control": (
        "curve_base", "curve_slope", "ki", "integral_limit", "heatup_rate", "comfort_tolerance",
        "arrival_grace", "sensor_stale_hours", "target_change_notice",
        "rinnai_min_write_interval", "rinnai_max_writes_per_day",
    ),
}
PARAM_GROUPS["advanced"] = tuple(
    k for k in PARAM_SPECS
    if k not in ENTITY_PARAM_KEYS and not any(k in keys for keys in PARAM_GROUPS.values())
)


def _entity_schema(hass: HomeAssistant, current: dict[str, Any]) -> vol.Schema:
    fields: dict[Any, Any] = {}
    for key, domains, required in ENTITY_FIELDS:
        value = current.get(key)
        if value is None and key not in current:
            candidates = SUGGESTED.get(key) or ()
            if isinstance(candidates, str):
                candidates = (candidates,)
            value = next((c for c in candidates if hass.states.get(c)), None)
        marker = vol.Required if required else vol.Optional
        opts = {"description": {"suggested_value": value}} if value else {}
        if key == CONF_WORKDAY:
            # 未来日期需调用所属集成的 check_date，只允许这两个集成的实体
            config = selector.EntitySelectorConfig(
                filter=[{"integration": i, "domain": "binary_sensor"} for i in WORKDAY_INTEGRATIONS]
            )
        else:
            config = selector.EntitySelectorConfig(domain=domains)
        fields[marker(key, **opts)] = selector.EntitySelector(config)
    return vol.Schema(fields)


def _validate_entities(hass: HomeAssistant, data: dict[str, Any]) -> dict[str, str]:
    errors: dict[str, str] = {}
    for key, domains, required in ENTITY_FIELDS:
        entity_id = data.get(key)
        if not entity_id:
            if required:
                errors[key] = "required"
            continue
        if entity_id.split(".")[0] not in domains:
            errors[key] = "wrong_domain"
            continue
        state = hass.states.get(entity_id)
        if state is None:
            errors[key] = "entity_not_found"
            continue
        if key in TEMPERATURE_KEYS:
            unit = state.attributes.get("unit_of_measurement")
            if unit != "°C":
                errors[key] = "wrong_unit"
    return errors


def _room_dict(entity_id: str, name: str, weight: float, role: str = "control") -> dict[str, Any]:
    return {"entity_id": entity_id, "name": name, "weight": float(weight), "role": role}


def _validate_rooms(hass: HomeAssistant, rooms: list[dict[str, Any]]) -> str | None:
    if not any(r["role"] == "control" and r["weight"] > 0 for r in rooms):
        return "no_control_sensor"
    for room in rooms:
        state = hass.states.get(room["entity_id"])
        if state is None:
            return "entity_not_found"
        unit = state.attributes.get("unit_of_measurement")
        if unit != "°C":
            return "wrong_unit"
    return None


def _number(key: str) -> selector.NumberSelector:
    spec = PARAM_SPECS[key]
    return selector.NumberSelector(selector.NumberSelectorConfig(
        min=spec.minimum, max=spec.maximum, step=spec.step,
        unit_of_measurement=spec.unit, mode=selector.NumberSelectorMode.BOX,
    ))


def _params_schema(keys: tuple[str, ...], params: dict[str, float]) -> dict[Any, Any]:
    return {vol.Required(k, default=params[k]): _number(k) for k in keys}


class FloorHeatingConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 2

    def __init__(self) -> None:
        self._data: dict[str, Any] = {}

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> FloorHeatingOptionsFlow:
        return FloorHeatingOptionsFlow()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = _validate_entities(self.hass, user_input)
            if not errors:
                # 同一台锅炉只允许一个实例控制
                await self.async_set_unique_id(user_input[CONF_CLIMATE])
                self._abort_if_unique_id_configured()
                self._data = {k: v for k, v in user_input.items() if v}
                return await self.async_step_rooms()
        return self.async_show_form(
            step_id="user",
            data_schema=_entity_schema(self.hass, user_input or {}),
            errors=errors,
        )

    async def async_step_rooms(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            defaults = {eid: (name, w) for eid, name, w in DEFAULT_ROOMS}
            chosen: list[str] = user_input["sensors"]
            rooms = []
            for eid in chosen:
                name, weight = defaults.get(eid, (None, None))
                if weight is None:
                    state = self.hass.states.get(eid)
                    name = state.name if state else eid
                    weight = round(1 / len(chosen), 2)
                rooms.append(_room_dict(eid, name, weight))
            if (err := _validate_rooms(self.hass, rooms)) is not None:
                errors["sensors"] = err
            else:
                return self.async_create_entry(
                    title=NAME,
                    data=self._data,
                    options={
                        CONF_ROOM_SENSORS: rooms,
                        CONF_PARAMS: default_params(),
                        **SCHEDULE_DEFAULTS,
                        **STOP_MODE_DEFAULTS,
                    },
                )
        default = [eid for eid, _n, _w in DEFAULT_ROOMS if self.hass.states.get(eid)]
        return self.async_show_form(
            step_id="rooms",
            data_schema=vol.Schema({
                vol.Required("sensors", default=default): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="sensor", device_class="temperature", multiple=True)
                ),
            }),
            errors=errors,
        )


class FloorHeatingOptionsFlow(OptionsFlow):
    """所有修改写入 options，由运行时即时生效并生成参数版本，不重载集成。"""

    def __init__(self) -> None:
        self._room_index: int | None = None

    @property
    def _cfg(self) -> dict[str, Any]:
        return {**self.config_entry.data, **self.config_entry.options}

    @property
    def _params(self) -> dict[str, float]:
        return coerce_params(self._cfg.get(CONF_PARAMS))

    @property
    def _rooms(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self._cfg.get(CONF_ROOM_SENSORS, [])]

    def _save(self, **changes: Any) -> ConfigFlowResult:
        return self.async_create_entry(data={**self.config_entry.options, **changes})

    def _param_step(
        self, step_id: str, keys: tuple[str, ...], user_input: dict[str, Any] | None,
        extra_schema: dict[Any, Any] | None = None, extra_keys: tuple[str, ...] = (),
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        placeholders = {"details": ""}
        if user_input is not None:
            params = coerce_params({**self._params, **{k: user_input[k] for k in keys}})
            problems = validate_params(params)
            if problems:
                errors["base"] = "invalid_params"
                placeholders["details"] = "；".join(problems)
            else:
                extra = {k: user_input[k] for k in extra_keys if k in user_input}
                return self._save(**{CONF_PARAMS: params}, **extra)
        values = {**self._params, **(user_input or {})}
        schema = {**(extra_schema or {}), **_params_schema(keys, values)}
        return self.async_show_form(
            step_id=step_id, data_schema=vol.Schema(schema), errors=errors,
            description_placeholders=placeholders,
        )

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_show_menu(
            step_id="init",
            menu_options=["limits", "control", "advanced", "sensors", "entities", "notify"],
        )

    async def async_step_limits(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self._param_step("limits", PARAM_GROUPS["limits"], user_input)

    async def async_step_control(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        cfg = {**STOP_MODE_DEFAULTS, **self._cfg}
        extra = {
            vol.Required(CONF_BASE_PRESET, default=cfg[CONF_BASE_PRESET]): selector.SelectSelector(
                selector.SelectSelectorConfig(options=list(BASE_PRESETS), translation_key=CONF_BASE_PRESET)
            ),
            vol.Required(CONF_ECO_STAGE, default=bool(cfg[CONF_ECO_STAGE])): selector.BooleanSelector(),
            vol.Required(CONF_OUTDOOR_STOP, default=bool(cfg[CONF_OUTDOOR_STOP])): selector.BooleanSelector(),
        }
        return self._param_step("control", PARAM_GROUPS["control"], user_input, extra, STOP_MODE_KEYS)

    async def async_step_advanced(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self._param_step("advanced", PARAM_GROUPS["advanced"], user_input)

    async def async_step_entities(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = _validate_entities(self.hass, user_input)
            if not errors and user_input[CONF_CLIMATE] != self.config_entry.unique_id:
                errors[CONF_CLIMATE] = "climate_locked"
            if not errors:
                values = {key: user_input.get(key) for key, _d, _r in ENTITY_FIELDS}
                return self._save(**values)
        return self.async_show_form(
            step_id="entities",
            data_schema=_entity_schema(self.hass, user_input or self._cfg),
            errors=errors,
        )

    async def async_step_notify(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            service = (user_input.get(CONF_NOTIFY) or "").strip().removeprefix("notify.")
            if service and not self.hass.services.has_service("notify", service):
                errors[CONF_NOTIFY] = "service_not_found"
            else:
                return self._save(**{CONF_NOTIFY: f"notify.{service}" if service else None})
        services = sorted(f"notify.{s}" for s in self.hass.services.async_services_for_domain("notify"))
        current = self._cfg.get(CONF_NOTIFY)
        opts = {"description": {"suggested_value": current}} if current else {}
        return self.async_show_form(
            step_id="notify",
            data_schema=vol.Schema({
                vol.Optional(CONF_NOTIFY, **opts): selector.SelectSelector(
                    selector.SelectSelectorConfig(options=services, custom_value=True)
                ),
            }),
            errors=errors,
        )

    # ---------------------------------------------------------------- 室温传感器

    async def async_step_sensors(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        rooms = self._rooms
        lines = [
            f"- {r['name']}（{r['entity_id']}）权重 {r['weight']}，{'控制' if r['role'] == 'control' else '仅监测'}"
            for r in rooms
        ]
        return self.async_show_menu(
            step_id="sensors",
            menu_options=["sensor_add", "sensor_pick", "sensor_remove"] if rooms else ["sensor_add"],
            description_placeholders={"sensors": "\n".join(lines) or "（无）"},
        )

    def _sensor_schema(self, room: dict[str, Any] | None) -> vol.Schema:
        room = room or {}
        fields: dict[Any, Any] = {}
        if not room:
            fields[vol.Required("entity_id")] = selector.EntitySelector(
                selector.EntitySelectorConfig(domain="sensor", device_class="temperature")
            )
        fields[vol.Required("name", default=room.get("name", ""))] = selector.TextSelector()
        fields[vol.Required("weight", default=room.get("weight", 0.5))] = selector.NumberSelector(
            selector.NumberSelectorConfig(min=0, max=1, step=0.05, mode=selector.NumberSelectorMode.BOX)
        )
        fields[vol.Required("role", default=room.get("role", "control"))] = selector.SelectSelector(
            selector.SelectSelectorConfig(options=["control", "monitor"], translation_key="sensor_role")
        )
        return vol.Schema(fields)

    def _save_rooms(self, rooms: list[dict[str, Any]], step_id: str, schema: vol.Schema) -> ConfigFlowResult:
        if (err := _validate_rooms(self.hass, rooms)) is not None:
            return self.async_show_form(step_id=step_id, data_schema=schema, errors={"base": err})
        return self._save(**{CONF_ROOM_SENSORS: rooms})

    async def async_step_sensor_add(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        schema = self._sensor_schema(None)
        if user_input is None:
            return self.async_show_form(step_id="sensor_add", data_schema=schema)
        rooms = self._rooms
        if any(r["entity_id"] == user_input["entity_id"] for r in rooms):
            return self.async_show_form(step_id="sensor_add", data_schema=schema, errors={"base": "duplicate"})
        rooms.append(_room_dict(
            user_input["entity_id"], user_input["name"] or user_input["entity_id"], user_input["weight"],
            user_input["role"],
        ))
        return self._save_rooms(rooms, "sensor_add", schema)

    def _pick_schema(self) -> vol.Schema:
        return vol.Schema({
            vol.Required("sensor"): selector.SelectSelector(selector.SelectSelectorConfig(
                options=[
                    selector.SelectOptionDict(value=str(i), label=f"{r['name']}（{r['entity_id']}）")
                    for i, r in enumerate(self._rooms)
                ]
            )),
        })

    async def async_step_sensor_pick(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is None:
            return self.async_show_form(step_id="sensor_pick", data_schema=self._pick_schema())
        self._room_index = int(user_input["sensor"])
        return await self.async_step_sensor_edit()

    async def async_step_sensor_edit(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        rooms = self._rooms
        assert self._room_index is not None
        room = rooms[self._room_index]
        schema = self._sensor_schema(room)
        if user_input is None:
            return self.async_show_form(
                step_id="sensor_edit", data_schema=schema,
                description_placeholders={"entity_id": room["entity_id"]},
            )
        rooms[self._room_index] = _room_dict(
            room["entity_id"], user_input["name"] or room["entity_id"], user_input["weight"],
            user_input["role"],
        )
        return self._save_rooms(rooms, "sensor_edit", schema)

    async def async_step_sensor_remove(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        schema = self._pick_schema()
        if user_input is None:
            return self.async_show_form(step_id="sensor_remove", data_schema=schema)
        rooms = self._rooms
        del rooms[int(user_input["sensor"])]
        return self._save_rooms(rooms, "sensor_remove", schema)
