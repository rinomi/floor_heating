"""集成运行时：调度、读取输入、纯热模型控制周期、闸门执行、恢复、告警与记录（v0.3）。

算法在 core/ 中，本模块只负责与 HA 交互。唯一的锅炉写入口是 `_async_execute`，
且只调用白名单内的 climate 服务（D-10、D-22）。已彻底移除旧气候补偿曲线与双轨回退。
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections import deque
from collections.abc import Callable
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Any

from homeassistant.components import logbook, persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, Context, Event, EventStateChangedData, HomeAssistant, State, callback
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_time_change,
    async_track_time_interval,
)
from homeassistant.helpers.start import async_at_started
from homeassistant.util import dt as dt_util

from . import history
from .const import (
    BURNER_BURNING_STATES,
    BURNER_FAULT_STATES,
    CONF_AWAY_END,
    CONF_AWAY_START,
    CONF_BURNER,
    CONF_CLIMATE,
    CONF_NOTIFY,
    CONF_OUTDOOR,
    CONF_OUTDOOR_STOP,
    CONF_PARAMS,
    CONF_PARAMS_MIGRATION,
    CONF_ROOM_SENSORS,
    CONF_SETPOINT_NORMAL,
    CONF_SLEEP_END,
    CONF_SLEEP_START,
    CONF_WEATHER,
    CONF_WINDOW,
    CONF_WORKDAY,
    DAILY_ANALYSIS_TIME,
    DAY_SWITCHES,
    DOMAIN,
    EVENT_ADVICE,
    EVENT_ALERT,
    EVENT_EXECUTION,
    EVENT_PARAMS,
    EVENT_RECOVERY,
    EVENT_SKIP,
    EVENT_SWITCH,
    NAME,
    PRESET_LABELS,
    RINNAI_PRESETS,
    SCHEDULE_DEFAULTS,
    SIGNAL_UPDATE,
    STATUS_MANUAL,
    STATUS_PAUSED_FAULT,
    STATUS_RECOVERING,
    STATUS_RUNNING,
    STATUS_SEASON_OFF,
    STATUS_WAITING_CONFIG,
    STOP_MODE_DEFAULTS,
    SWITCH_AWAY_TODAY,
    SWITCH_HOME_TODAY,
    SWITCH_LABELS,
    SWITCH_LEGACY,
    SWITCH_MANUAL,
    SWITCH_MODEL_UPDATE,
    SWITCH_SEASON,
    WORKDAY_INTEGRATIONS,
)
from .core import thermal
from .core.control import (
    CYCLE_MINUTES,
    ControlState,
    CycleInputs,
    CycleResult,
    DemandStopReason,
    detect_window,
    fallback_advice,
    run_cycle,
)
from .core.gate import (
    ActionKind,
    BoilerSnapshot,
    FeedbackStatus,
    GateContext,
    GateState,
    HVAC_HEAT,
    HVAC_OFF,
    PRESET_NAMES,
    Preset,
    WriteAction,
    check_feedback,
    evaluate,
    flow_in_limits,
    record_outcome,
    record_write,
    write_permit,
)
from .core.models import EXEC_STATUS_LABELS, Advice, ExecStatus, ExecutionResult
from .core.monitor import LimitMonitor
from .core.params import (
    ADVICE_TIMEOUT_MIN,
    FEEDBACK_TIMEOUT_MIN,
    INPUT_STALE_MIN,
    PREHEAT_LOOKAHEAD_H,
    WEATHER_MAX_C,
    WEATHER_MIN_C,
    coerce_params,
    fallback_available,
    param_label,
    validate_params,
)
from .core.recovery import restore_control_state, season_id
from .core.room import (
    MASKED_NOTIFY,
    ROLE_CONTROL,
    RoomEvaluation,
    RoomSensorConfig,
    RoomSensorTracker,
    SensorReading,
    SensorStatus,
)
from .core.schedule import ScheduleConfig, morning_window_notice, parse_time
from .core.series import coverage, gaps, grid, resample, to_bool, to_float
from .storage import FloorHeatingStore, ThermalHistoryStore

_LOGGER = logging.getLogger(__name__)

ALLOWED_SERVICES = ("set_hvac_mode", "set_temperature", "set_preset_mode")
STARTUP_GRACE = timedelta(minutes=15)
FORECAST_CACHE = timedelta(minutes=30)
WORKDAY_CACHE = timedelta(hours=6)
BURN_LOG_KEEP = timedelta(hours=3)
PLAN_PREDICTION_INTERVAL = timedelta(minutes=30)
MODE_LABELS = {"comfort": "舒适", "morning": "晨间", "sleep": "睡眠", "away": "离家"}


def mode_label_cn(label: str | None) -> str:
    if not label:
        return "未知"
    if label.startswith("preheat->"):
        return "预热→" + MODE_LABELS.get(label.split("->", 1)[1], label)
    return MODE_LABELS.get(label, label)


class FloorHeatingRuntime:
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.store = FloorHeatingStore(hass, entry.entry_id)
        self.history_store = ThermalHistoryStore(hass, entry.entry_id)
        self.control = ControlState()
        self.gate = GateState()
        self.tracker = RoomSensorTracker(self.room_configs)
        self._known_room_sig: str = self.room_sensor_signature()
        self.limit_monitor = LimitMonitor()

        self.recovered = False
        self.recovering = False
        self.status = STATUS_RECOVERING
        self.heartbeat: datetime | None = None
        self.param_version = "v0"
        self.view: dict[str, Any] = {}
        self.last_execution: ExecutionResult | None = None
        self.last_advice: Advice | None = None
        self.report: dict[str, Any] = {"status": "idle"}
        self.report_range: tuple[datetime | None, datetime | None] = (None, None)

        self._known_params = self.params
        self._cycle_lock = asyncio.Lock()
        self._job_lock = asyncio.Lock()
        self._unloading = False
        self._unsubs: list[CALLBACK_TYPE] = []
        self._entity_unsubs: list[CALLBACK_TYPE] = []
        self._pending_timer: CALLBACK_TYPE | None = None
        self._alerts: dict[str, tuple[str, str]] = {}
        self._last_skip: str | None = None
        self._last_morning_notice: str | None = None
        self._recovered_at: datetime | None = None
        self._last_valid_advice_at: datetime | None = None
        self._forecast: tuple[datetime, list[dict[str, Any]] | None] | None = None
        self._workday_cache: dict[date, tuple[datetime, bool | None]] = {}
        self._burn_log: deque[tuple[datetime, bool | None]] = deque()
        self._last_plan_logged_at: datetime | None = None
        self._model_bootstrap_tried = False
        self._migration_ready = True
        self.context = Context()

    # ---------------------------------------------------------------- 配置

    @property
    def cfg(self) -> dict[str, Any]:
        return {**self.entry.data, **self.entry.options}

    @property
    def params(self) -> dict[str, float]:
        return coerce_params(self.cfg.get(CONF_PARAMS))

    def stop_option(self, key: str) -> Any:
        return self.cfg.get(key, STOP_MODE_DEFAULTS[key])

    @property
    def schedule(self) -> ScheduleConfig:
        cfg = {**SCHEDULE_DEFAULTS, **{k: v for k, v in self.cfg.items() if k in SCHEDULE_DEFAULTS}}
        return ScheduleConfig(
            parse_time(cfg[CONF_SLEEP_START]),
            parse_time(cfg[CONF_SLEEP_END]),
            parse_time(cfg[CONF_AWAY_START]),
            parse_time(cfg[CONF_AWAY_END]),
        )

    @property
    def room_configs(self) -> list[RoomSensorConfig]:
        return [RoomSensorConfig.from_dict(d) for d in self.cfg.get(CONF_ROOM_SENSORS, [])]

    def room_sensor_signature(self) -> str:
        """参与控制的室温传感器与权重指纹；变更时自动按新口径重建 60 天特征库。"""
        ctrl = [
            [c.entity_id, round(float(c.weight), 4)]
            for c in self.room_configs
            if c.role == ROLE_CONTROL and c.weight > 0
        ]
        ctrl.sort(key=lambda item: item[0])
        return json.dumps(ctrl, separators=(",", ":"))

    def entity(self, key: str) -> str | None:
        return self.cfg.get(key) or None

    def _state(self, key: str) -> State | None:
        entity_id = self.entity(key)
        return self.hass.states.get(entity_id) if entity_id else None

    def _bool(self, key: str) -> bool | None:
        st = self._state(key)
        return to_bool(st.state) if st else None

    # ---------------------------------------------------------------- 生命周期

    async def async_start(self) -> None:
        await self.store.async_load()
        await self._record_migration()
        if not self._migration_ready:
            raise ConfigEntryNotReady("参数升级记录未保存，自动下发已暂停")
        self._seed_switches(final=False)
        self.report = self.store.data.get("report") or {"status": "idle"}
        rr = self.store.data.get("report_range") or {}
        self.report_range = (
            dt_util.parse_datetime(rr["start"]) if rr.get("start") else None,
            dt_util.parse_datetime(rr["end"]) if rr.get("end") else None,
        )
        self._subscribe_entities()
        self._unsubs.append(async_track_time_interval(
            self.hass, self._cycle_timer, timedelta(minutes=CYCLE_MINUTES),
            name=f"{DOMAIN} cycle",
        ))
        hour, minute = DAILY_ANALYSIS_TIME
        self._unsubs.append(async_track_time_change(
            self.hass, self._analysis_timer, hour=hour, minute=minute, second=0,
        ))
        self._unsubs.append(async_track_time_change(
            self.hass, self._midnight, hour=0, minute=0, second=1,
        ))
        self._unsubs.append(async_at_started(self.hass, self._started))
        self._sync_morning_window_notice()
        self._refresh_view()

    async def async_stop(self) -> None:
        """卸载：停止所有定时器与订阅，禁止残留回调继续下发（FR-16）。"""
        self._unloading = True
        for unsub in [*self._unsubs, *self._entity_unsubs]:
            unsub()
        self._unsubs.clear()
        self._entity_unsubs.clear()
        if self._pending_timer:
            self._pending_timer()
            self._pending_timer = None
        if self.recovered:
            self._fill_snapshot(dt_util.now())
            await self.store.async_save()

    @callback
    def _started(self, _hass: HomeAssistant) -> None:
        if self._seed_switches(final=True):
            self._spawn(self.store.async_save(stamp=False), "save")
        self._spawn(self.async_recover("集成启动 / 重载"), "recover")

    def _spawn(self, coro: Any, name: str) -> None:
        if self._unloading:
            coro.close()
            return
        self.entry.async_create_background_task(self.hass, coro, f"{DOMAIN}_{name}")

    @callback
    def _cycle_timer(self, _now: datetime) -> None:
        self._spawn(self.async_run_cycle(), "cycle")

    @callback
    def _analysis_timer(self, _now: datetime) -> None:
        if not self.switch_on(SWITCH_SEASON):
            return
        from . import jobs

        # 每天 06:30 固定汇总指标、归档 60 天特征库并评分；是否更新模型参数由 SWITCH_MODEL_UPDATE 控制
        self._spawn(jobs.async_daily_analysis(self, scheduled=True), "analysis")

    def _subscribe_entities(self) -> None:
        for unsub in self._entity_unsubs:
            unsub()
        self._entity_unsubs.clear()
        rooms = [c.entity_id for c in self.room_configs]
        if rooms:
            self._entity_unsubs.append(
                async_track_state_change_event(self.hass, rooms, self._room_changed)
            )
        boiler = [e for e in (self.entity(CONF_CLIMATE), self.entity(CONF_SETPOINT_NORMAL)) if e]
        self._entity_unsubs.append(
            async_track_state_change_event(self.hass, boiler, self._boiler_changed)
        )
        if burner := self.entity(CONF_BURNER):
            self._entity_unsubs.append(
                async_track_state_change_event(self.hass, [burner], self._burner_changed)
            )
            st = self.hass.states.get(burner)
            if st is not None:
                self._record_burner_sample(dt_util.now(), self._is_burning_state(st.state))

    @staticmethod
    def _is_burning_state(state: str | None) -> bool | None:
        if state is None or state in ("unavailable", "unknown"):
            return None
        return state in BURNER_BURNING_STATES

    def _record_burner_sample(self, at: datetime, burning: bool | None) -> None:
        if self._burn_log and self._burn_log[-1][1] == burning and at >= self._burn_log[-1][0]:
            return
        self._burn_log.append((at, burning))
        cutoff = at - BURN_LOG_KEEP
        while len(self._burn_log) >= 2 and self._burn_log[1][0] < cutoff:
            self._burn_log.popleft()

    def _burn_fraction_between(self, start: datetime, end: datetime) -> float | None:
        """计算 [start, end) 区间内精准采暖燃烧时长占比，消除 10 分钟瞬时采样混叠。"""
        return thermal.burn_fraction_interval(list(self._burn_log), start, end)

    @callback
    def _room_changed(self, event: Event[EventStateChangedData]) -> None:
        new = event.data["new_state"]
        if new is None:
            return
        self.tracker.add_sample(event.data["entity_id"], dt_util.now(), to_float(new.state))

    @callback
    def _boiler_changed(self, event: Event[EventStateChangedData]) -> None:
        now = dt_util.now()
        if (
            self.recovered
            and not self._unloading
            and event.data["entity_id"] == self.entity(CONF_CLIMATE)
        ):
            new = event.data["new_state"]
            hvac, preset = self._parse_climate(new)
            stopped = self._boiler_stopped(hvac, preset)
            if stopped is not None and new is not None:
                self._sync_boiler_observed(stopped, new.last_changed, now)
        if self.gate.pending and not self._unloading:
            self._check_pending(now)

    @callback
    def _burner_changed(self, event: Event[EventStateChangedData]) -> None:
        """记录精确燃烧起止时间；燃烧保护推迟停供期间，本段燃烧结束即重新评估。"""
        new = event.data["new_state"]
        now = dt_util.now()
        self._record_burner_sample(now, self._is_burning_state(new.state if new else None))
        if (
            self.gate.burn_defer_since is not None
            and not self.gate.pending
            and new is not None
            and new.state not in BURNER_BURNING_STATES
        ):
            self._spawn(self.async_run_cycle(), "cycle")

    @callback
    def _midnight(self, _now: datetime) -> None:
        switches = self.store.data.get("switches") or {}
        expired = [k for k in DAY_SWITCHES if switches.get(k) and not self.switch_on(k)]
        for key in expired:
            switches[key] = None
            self._record(dt_util.now(), EVENT_SWITCH, f"{SWITCH_LABELS[key]}已在零点自动关闭",
                         {"switch": key, "on": False}, logbook_entry=False)
        if expired:
            self._spawn(self.store.async_save(stamp=False), "save")
        self._dispatch()

    # ---------------------------------------------------------------- 内置开关

    def _seed_switches(self, *, final: bool) -> bool:
        if isinstance(self.store.data.get("switches"), dict):
            # 清理已废弃的 model_control 键
            if "model_control" in self.store.data["switches"]:
                self.store.data["switches"].pop("model_control", None)
                return True
            return False
        today = dt_util.now().date().isoformat()
        seeded: dict[str, Any] = {}
        for key, legacy in SWITCH_LEGACY.items():
            entity_id = self.cfg.get(legacy)
            st = self.hass.states.get(entity_id) if entity_id else None
            on = to_bool(st.state) if st else None
            if entity_id and on is None and not final:
                return False
            if key == SWITCH_HOME_TODAY:
                seeded[key] = today if on else None
            else:
                seeded[key] = on is True
        self.store.data["switches"] = seeded
        return True

    def switch_on(self, key: str) -> bool:
        value = (self.store.data.get("switches") or {}).get(key)
        if key in DAY_SWITCHES:
            return value == dt_util.now().date().isoformat()
        if key == SWITCH_MODEL_UPDATE:
            return value is not False
        return value is True

    async def async_set_switch(self, key: str, on: bool) -> None:
        if key == SWITCH_HOME_TODAY and on:
            workday_entity = self.entity(CONF_WORKDAY)
            st = self.hass.states.get(workday_entity) if workday_entity else None
            is_workday = to_bool(st.state) if st else None
            if is_workday is False:
                self._dispatch()
                raise HomeAssistantError(
                    "今天是节假日（非工作日），「工作日休假」仅在工作日生效，本次操作无效。"
                )
        was = self.switch_on(key)
        switches = self.store.data.get("switches")
        if not isinstance(switches, dict):
            self._seed_switches(final=True)
            switches = self.store.data["switches"]
        now = dt_util.now()
        other = DAY_SWITCHES.get(key)
        other_was = bool(other) and self.switch_on(other)
        if key in DAY_SWITCHES:
            switches[key] = now.date().isoformat() if on else None
            if on and other:
                switches[other] = None
        else:
            switches[key] = on
        if (key == SWITCH_MANUAL and on) or (key == SWITCH_SEASON and not on):
            self._invalidate_observations()
        if error := await self.store.async_save(stamp=False):
            self._alert("store_error", error, "store")
        if on and other_was:
            self._record(now, EVENT_SWITCH, f"{SWITCH_LABELS[other]}关闭（与{SWITCH_LABELS[key]}互斥）",
                         {"switch": other, "on": False}, logbook_entry=False)
        if was != on:
            self._record(now, EVENT_SWITCH, f"{SWITCH_LABELS[key]}{'开启' if on else '关闭'}",
                         {"switch": key, "on": on}, logbook_entry=False)
            if key == SWITCH_SEASON and on:
                if self.recovered:
                    self._spawn(self.async_recover("采暖季重新开启"), "recover")
            else:
                if key == SWITCH_SEASON:
                    self.limit_monitor.reset()
                self._spawn(self.async_run_cycle(), "cycle")
        self._dispatch()

    async def async_options_updated(self) -> None:
        """选项修改即时生效（不重载）；参数变化生成新版本（NFR-05）。"""
        now = dt_util.now()
        new = self.params
        if new != self._known_params:
            await self._record_param_change(now, self._known_params, new, "user", "用户在界面修改参数")
        self._known_params = new
        self.tracker.update_configs(self.room_configs)
        self._subscribe_entities()
        new_sig = self.room_sensor_signature()
        sig_changed = new_sig != self._known_room_sig
        self._known_room_sig = new_sig
        await self._save(now)
        self._sync_morning_window_notice()
        self._refresh_view()
        if sig_changed:
            from .jobs import async_rebuild_thermal_model

            self._spawn(async_rebuild_thermal_model(self), "rebuild_model")

    # ---------------------------------------------------------------- 参数版本

    def _sync_morning_window_notice(self) -> None:
        msg = morning_window_notice(self.schedule)
        if msg:
            if msg != self._last_morning_notice:
                self._notify_once("morning_window_invalid", "晨间时段未生效", msg)
                self._last_morning_notice = msg
        else:
            if self._last_morning_notice is not None:
                persistent_notification.async_dismiss(
                    self.hass, self._notification_id("morning_window_invalid")
                )
            self._last_morning_notice = None

    async def _record_migration(self) -> None:
        migration = self.entry.options.get(CONF_PARAMS_MIGRATION)
        if not migration or self.store.data.get(CONF_PARAMS_MIGRATION):
            return
        if self.store.load_error:
            self._migration_ready = False
            self._alert("migration_error", "无法读取原有参数记录，升级记录未保存；自动下发已暂停，请修复存储后重载。", "config")
            return
        now = dt_util.now()
        old, new = migration["old"], migration["new"]
        changes = {k: [old.get(k), value] for k, value in new.items() if old.get(k) != value}
        if changes and not self.store.latest_params():
            self.store.add_param_version(now, old, "initial", {}, "升级前参数")
        self.param_version = self.store.add_param_version(
            now, new, "migration", changes, "v3 纯热模型架构升级与参数精简"
        )
        self._record(now, EVENT_PARAMS, f"参数版本 {self.param_version}：完成 v3 纯热模型升级",
                     {"version": self.param_version, "source": "migration", "changes": changes})
        self.store.data[CONF_PARAMS_MIGRATION] = True
        # 清理旧版残留键（不再使用）
        for stale_key in ("takeover", "cooling_k", "target_changes", "params_migration_v2"):
            self.store.data.pop(stale_key, None)
        if error := await self.store.async_save(stamp=False):
            self._migration_ready = False
            self._alert("migration_error", f"升级记录保存失败，自动下发已暂停；请修复存储后重载：{error}", "config")
            return
        persistent_notification.async_dismiss(self.hass, f"{DOMAIN}_{self.entry.entry_id}_migration_error")
        details = "；".join(f"{param_label(k)} {v[0]} → {v[1]}" for k, v in changes.items()) or "有效参数保持不变"
        self._notify_once("params_migrated", "已升级至纯热模型架构（v0.3）",
                          f"已记录参数版本 {self.param_version}（{details}），已移除旧气候补偿曲线与冗余参数。")

    async def _record_param_change(
        self, now: datetime, old: dict[str, float], new: dict[str, float], source: str, reason: str
    ) -> None:
        changes = {k: [old.get(k), v] for k, v in new.items() if old.get(k) != v}
        if not changes:
            return
        self.param_version = self.store.add_param_version(now, new, source, changes, reason)
        text = "；".join(f"{param_label(k)} {v[0]} → {v[1]}" for k, v in changes.items())
        self._record(now, EVENT_PARAMS, f"参数版本 {self.param_version}（{source}）：{text}",
                     {"version": self.param_version, "source": source, "changes": changes, "reason": reason})
        if not fallback_available(new):
            self._alert("fallback_unavailable", "当前出水上下限不包含 45°C，FR-09 失联保底不可用。", "config")
        else:
            self._resolve("fallback_unavailable")

    # ---------------------------------------------------------------- 记录与通知

    def _record(self, now: datetime, event: str, message: str, data: dict[str, Any] | None = None,
                *, logbook_entry: bool = True) -> None:
        payload = {"entry_id": self.entry.entry_id, "message": message, **(data or {})}
        self.hass.bus.async_fire(event, payload, context=self.context)
        if logbook_entry:
            logbook.async_log_entry(self.hass, NAME, message, DOMAIN, context=self.context)
        self.store.audit(now, event.removeprefix(f"{DOMAIN}_"), {"message": message, **(data or {})})

    def _notification_id(self, key: str) -> str:
        return f"{DOMAIN}_{self.entry.entry_id}_{key}"

    def _send_notify(self, title: str, message: str) -> None:
        service = self.cfg.get(CONF_NOTIFY)
        if not service:
            return
        name = service.removeprefix("notify.")
        if not self.hass.services.has_service("notify", name):
            _LOGGER.warning("通知服务 notify.%s 不存在", name)
            return
        self.hass.async_create_task(
            self.hass.services.async_call("notify", name, {"title": title, "message": message}),
            eager_start=False,
        )

    def _alert(self, key: str, message: str, category: str = "cycle") -> None:
        if self._alerts.get(key, (None, None))[1] == message:
            return
        first = key not in self._alerts
        self._alerts[key] = (category, message)
        if not first:
            return
        now = dt_util.now()
        persistent_notification.async_create(
            self.hass, message, title=f"{NAME}：告警", notification_id=self._notification_id(key)
        )
        self._send_notify(f"{NAME}：告警", message)
        self._record(now, EVENT_ALERT, f"告警：{message}", {"key": key, "active": True})

    def _resolve(self, key: str) -> None:
        if key not in self._alerts:
            return
        _, message = self._alerts.pop(key)
        persistent_notification.async_dismiss(self.hass, self._notification_id(key))
        text = f"已恢复：{message}"
        self._send_notify(f"{NAME}：已恢复", text)
        self._record(dt_util.now(), EVENT_ALERT, text, {"key": key, "active": False})

    def _sync_alerts(self, category: str, raised: set[str]) -> None:
        for key, (cat, _) in list(self._alerts.items()):
            if cat == category and key not in raised:
                self._resolve(key)

    def _notify_once(self, key: str, title: str, message: str, *, notify_message: str | None = None) -> None:
        persistent_notification.async_create(
            self.hass, message, title=f"{NAME}：{title}", notification_id=self._notification_id(key)
        )
        self._send_notify(f"{NAME}：{title}", message if notify_message is None else notify_message)

    def _skip(self, now: datetime, reason: str) -> None:
        changed = reason != self._last_skip
        self._last_skip = reason
        self._record(now, EVENT_SKIP, f"跳过：{reason}", {"reason": reason}, logbook_entry=changed)
        self.view["last_reason"] = reason

    # ---------------------------------------------------------------- 恢复（FR-12）

    async def async_recover(self, trigger: str) -> None:
        if self.recovering or self._unloading:
            return
        self.recovering = True
        self.recovered = False
        self.status = STATUS_RECOVERING
        self._dispatch()
        now = dt_util.now()
        lines = [f"触发：{trigger}"]
        try:
            data = self.store.data
            snapshot = {
                "version": data.get("version"),
                "saved_at": data.get("saved_at"),
                "season_id": data.get("season_id"),
                "control": data.get("control"),
            }
            outcome = restore_control_state(snapshot if data.get("saved_at") else None, now, season_id(now))
            self.control = outcome.state
            self.gate = GateState.from_dict(data.get("gate"))
            lines.append(f"控制状态：{outcome.rule}")
            if self.store.load_error:
                lines.append(self.store.load_error)
                self._alert("store_error", self.store.load_error, "store")
            if outcome.downtime is not None and data.get("saved_at"):
                lines += await self._coverage_since(dt_util.parse_datetime(data["saved_at"]), now)
            await self._rebuild_rooms(now)
            self._sync_params(now, lines)
            self._missed_analysis(now, lines)
            self.limit_monitor.reset()
        except Exception as err:  # noqa: BLE001
            _LOGGER.exception("恢复失败")
            self.recovering = False
            self.status = STATUS_PAUSED_FAULT
            self._alert("recovery_failed", f"停机恢复失败，不执行自动控制：{err}", "store")
            self._dispatch()
            return
        self._resolve("recovery_failed")
        summary = "恢复完成。" + "；".join(lines)
        self._record(now, EVENT_RECOVERY, summary, {"trigger": trigger, "details": lines})
        self.recovered = True
        self.recovering = False
        self._recovered_at = now
        self._last_valid_advice_at = None
        await self._save(now)

        # 若 60 天历史库记录的传感器指纹与当前配置不同，后台按新口径重建特征库与模型；
        # 否则若已有有效 rc2_v1 模型，用最近历史回放观测器；无模型时自动建立首个模型
        _, stored_sig = await self.history_store.async_load()
        if stored_sig is not None and stored_sig != self.room_sensor_signature():
            from .jobs import async_rebuild_thermal_model

            self._spawn(async_rebuild_thermal_model(self), "rebuild_model")
        elif self._valid_model() is not None:
            await self._replay_observer(now)
        elif not self._model_bootstrap_tried:
            from .jobs import async_ensure_thermal_model

            self._model_bootstrap_tried = True
            self._spawn(async_ensure_thermal_model(self), "bootstrap_model")

        await self.async_run_cycle()

    async def _replay_observer(self, now: datetime) -> None:
        """停机恢复后，用最近 24 小时 Recorder 历史回放观测器，精准重建 (Tf, Tr, d)。"""
        model = self._valid_model()
        if not model:
            return
        try:
            start = (now - timedelta(hours=24)).replace(minute=(now.minute // 5) * 5, second=0, microsecond=0)
            end = now.replace(minute=(now.minute // 5) * 5, second=0, microsecond=0)
            climate = self.entity(CONF_CLIMATE)
            normal = self.entity(CONF_SETPOINT_NORMAL)
            burner = self.entity(CONF_BURNER)
            weather = self.entity(CONF_WEATHER)
            ids = [c.entity_id for c in self.room_configs if c.role == ROLE_CONTROL]
            ids += [e for e in (self.entity(CONF_OUTDOOR), normal, burner) if e]
            states = await history.async_states(self.hass, ids, start, end)
            if with_attrs := [e for e in (climate, weather) if e]:
                states.update(await history.async_states(self.hass, with_attrs, start, end, attributes=True))
            rooms = {
                c.entity_id: (c.weight, history.to_series(states.get(c.entity_id, [])))
                for c in self.room_configs if c.role == ROLE_CONTROL and c.weight > 0
            }
            preset_series = [
                (t, RINNAI_PRESETS.get(v, v))
                for t, v in (history.to_series(states.get(climate, []), "preset_mode") if climate else [])
            ]
            data = thermal.build_data(
                start, end, rooms,
                history.to_series(states.get(self.entity(CONF_OUTDOOR), [])),
                history.to_series(states.get(climate, [])) if climate else [],
                preset_series,
                history.to_series(states.get(normal, [])) if normal else [],
                cloud=(history.cloud_series(states.get(weather, [])) if weather else None),
                burner=(history.to_series(states.get(burner, [])) if burner else None),
                burning_states=BURNER_BURNING_STATES,
            )
            if data is None or thermal.initial_room(data) is None:
                return
            p = tuple(float(model["params"][k]) for k in thermal.NAMES)
            tr0 = thermal.initial_room(data)
            assert tr0 is not None
            x, d_est = await self.hass.async_add_executor_job(
                thermal.observe, p, (tr0 + 4.0, tr0), thermal.with_duty(data, model.get("duty"))
            )
            self.store.data.setdefault("thermal", {})["state"] = {
                "at": end.isoformat(),
                "x": [round(x[0], 4), round(x[1], 4)],
                "d": round(d_est, 5),
            }
        except Exception:  # noqa: BLE001
            _LOGGER.debug("停机恢复回放热模型观测器失败，将从当前室温重新初始化", exc_info=True)

    async def _coverage_since(self, saved_at: datetime | None, now: datetime) -> list[str]:
        if saved_at is None:
            return []
        lines = [f"停机时长约 {(now - saved_at).total_seconds() / 3600:.1f} 小时"]
        raw_start = history.raw_history_start(self.hass, now)
        start = max(saved_at, raw_start)
        if saved_at < raw_start:
            lines.append("部分停机时段已超出原始历史保留期，无法补回，分析中排除")
        if now - start < timedelta(minutes=10):
            return lines
        keys = (CONF_OUTDOOR, CONF_CLIMATE, CONF_SETPOINT_NORMAL)
        ids = [c.entity_id for c in self.room_configs if c.role == ROLE_CONTROL]
        ids += [e for e in (self.entity(k) for k in keys) if e]
        try:
            states = await history.async_states(self.hass, ids, start, now)
        except Exception as err:  # noqa: BLE001
            lines.append(f"读取停机期间历史失败：{err}")
            return lines
        points = grid(start, now)
        for entity_id in ids:
            values = resample(history.to_series(states.get(entity_id, [])), points)
            missing = gaps(points, values)
            text = f"{entity_id} 覆盖率 {coverage(values):.0%}"
            if missing:
                text += f"，缺口 {len(missing)} 段（如 {missing[0][0]:%m-%d %H:%M}–{missing[0][1]:%m-%d %H:%M}）"
            lines.append(text)
        return lines

    async def _rebuild_rooms(self, now: datetime) -> None:
        self.tracker = RoomSensorTracker(self.room_configs)
        ids = [c.entity_id for c in self.room_configs]
        try:
            states = await history.async_states(self.hass, ids, now - timedelta(minutes=30), now)
        except Exception:  # noqa: BLE001
            _LOGGER.warning("读取最近 30 分钟室温历史失败，等待新鲜数据")
            states = {}
        for entity_id, items in states.items():
            for st in items:
                self.tracker.add_sample(entity_id, st.last_changed, to_float(st.state))

    def _sync_params(self, now: datetime, lines: list[str]) -> None:
        current = self.params
        latest = self.store.latest_params()
        if latest is None:
            self.param_version = self.store.add_param_version(now, current, "initial", {}, "初始参数")
        else:
            self.param_version = latest["version"]
            if coerce_params(latest.get("params")) != current:
                old = coerce_params(latest.get("params"))
                changes = {k: [old.get(k), v] for k, v in current.items() if old.get(k) != v}
                self.param_version = self.store.add_param_version(
                    now, current, "config_sync", changes, "启动时当前配置与最近版本记录不一致，以当前配置为准"
                )
                lines.append(f"参数与最近版本不一致，以当前配置为准，记为 {self.param_version}")
        lines.append(f"参数版本 {self.param_version}")
        self._known_params = current
        if not fallback_available(current):
            self._alert("fallback_unavailable", "当前出水上下限不包含 45°C，FR-09 失联保底不可用。", "config")

    def _missed_analysis(self, now: datetime, lines: list[str]) -> None:
        last = self.store.data.get("last_analysis_day")
        hour, minute = DAILY_ANALYSIS_TIME
        due = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if now >= due and last != now.date().isoformat() and self.store.data.get("saved_at"):
            saved = dt_util.parse_datetime(self.store.data["saved_at"])
            if saved and saved < due:
                msg = "停机期间错过了今天 06:30 的每日分析与模型更新；可在界面按「运行每日分析」手动补跑。"
                lines.append(msg)
                self._notify_once("missed_analysis", "错过每日分析", msg)

    # ---------------------------------------------------------------- 输入与热模型授权

    def _valid_model(self) -> dict[str, Any] | None:
        th = self.store.data.get("thermal") or {}
        model = th.get("model")
        if not isinstance(model, dict) or model.get("protocol") != thermal.PROTOCOL:
            return None
        raw_p = model.get("params")
        if not isinstance(raw_p, dict):
            return None
        try:
            p = tuple(float(raw_p[k]) for k in thermal.NAMES)
        except (KeyError, TypeError, ValueError):
            return None
        return model if thermal.params_valid(p) else None

    def authorization(self, _now: datetime) -> tuple[bool, str]:
        """无 FR-17 手动校准：有可用 2 状态 RC 热模型即可授权控制。"""
        if self._valid_model() is not None:
            return True, "热模型已就绪"
        return False, "等待热模型首次拟合就绪（需至少 3 天历史数据）"

    @staticmethod
    def _parse_climate(st: State | None) -> tuple[str | None, Preset | None]:
        if st is None or st.state in ("unavailable", "unknown"):
            return None, None
        hvac = st.state if st.state in (HVAC_HEAT, HVAC_OFF) else None
        preset_raw = st.attributes.get("preset_mode")
        preset_key = RINNAI_PRESETS.get(preset_raw, preset_raw)
        try:
            preset = Preset(preset_key) if preset_key else None
        except ValueError:
            preset = None
        return hvac, preset

    @staticmethod
    def _boiler_stopped(hvac: str | None, preset: Preset | None) -> bool | None:
        if hvac == HVAC_OFF:
            return True
        if hvac == HVAC_HEAT and preset is Preset.OUTDOOR:
            return True
        if hvac == HVAC_HEAT and preset is not None:
            return False
        return None

    def _sync_boiler_observed(
        self, stopped: bool | None, fallback_changed: datetime | None, now: datetime
    ) -> datetime | None:
        if stopped is None:
            return fallback_changed
        if self.gate.observed_stopped is None:
            self.gate.observed_stopped = stopped
            if (
                stopped is True
                and self.gate.last_off_at is not None
                and (self.gate.last_on_at is None or self.gate.last_off_at >= self.gate.last_on_at)
            ):
                self.gate.observed_changed_at = self.gate.last_off_at
            elif (
                stopped is False
                and self.gate.last_on_at is not None
                and (self.gate.last_off_at is None or self.gate.last_on_at >= self.gate.last_off_at)
            ):
                self.gate.observed_changed_at = self.gate.last_on_at
            else:
                self.gate.observed_changed_at = fallback_changed
            return self.gate.observed_changed_at
        if self.gate.observed_stopped != stopped:
            self.gate.observed_stopped = stopped
            self.gate.observed_changed_at = now
            return self.gate.observed_changed_at
        if self.gate.observed_changed_at is None:
            self.gate.observed_changed_at = fallback_changed
        return self.gate.observed_changed_at

    def boiler_snapshot(self) -> BoilerSnapshot:
        st = self._state(CONF_CLIMATE)
        if st is None or st.state in ("unavailable", "unknown"):
            return BoilerSnapshot(False, None, None, None, None, None, False, None)
        hvac, preset = self._parse_climate(st)
        mode_changed_at = self._sync_boiler_observed(
            self._boiler_stopped(hvac, preset), st.last_changed, dt_util.now()
        )
        normal = self._state(CONF_SETPOINT_NORMAL)
        normal_val = to_float(normal.state) if normal else None
        readback_val = normal_val if preset is Preset.NORMAL else None
        readback_at = normal.last_reported if (normal and preset is Preset.NORMAL) else None
        burner = self._state(CONF_BURNER)
        fault = burner is not None and burner.state in BURNER_FAULT_STATES
        burning = self._is_burning_state(burner.state) if burner is not None else None
        return BoilerSnapshot(
            available=True,
            hvac_mode=hvac,
            preset=preset,
            setpoint_readback=readback_val,
            setpoint_reported_at=readback_at,
            normal_setpoint_readback=normal_val,
            fault=fault,
            mode_changed_at=mode_changed_at,
            burner_burning=burning,
            burner_since=burner.last_changed if burning else None,
        )

    def _sample_rooms(self, now: datetime) -> dict[str, SensorReading]:
        readings: dict[str, SensorReading] = {}
        for cfg in self.room_configs:
            st = self.hass.states.get(cfg.entity_id)
            value = to_float(st.state) if st else None
            readings[cfg.entity_id] = SensorReading(
                value, st.last_changed if st else None, st.last_reported if st else None
            )
            self.tracker.add_sample(cfg.entity_id, now, value)
        return readings

    def _evaluate_rooms(self, now: datetime, readings: dict[str, SensorReading]) -> RoomEvaluation:
        result = self.tracker.evaluate(now, readings, self.params)
        for ev in result.events:
            self._record(now, EVENT_SKIP if ev.kind == "masked" else EVENT_RECOVERY, ev.message,
                         {"sensor": ev.entity_id, "kind": ev.kind, "status": str(ev.status)})
            key = f"sensor_{ev.entity_id}"
            if ev.kind == "masked" and ev.status in MASKED_NOTIFY:
                self._alert(key, ev.message + "，请检查传感器或电池（稳定室温也可能导致读数不变）", "sensor")
            elif ev.kind == "restored" and any(
                d.entity_id == ev.entity_id and d.status in (SensorStatus.OK, SensorStatus.MONITOR)
                for d in result.details
            ):
                self._resolve(key)
        return result

    def _outdoor(self, now: datetime) -> tuple[float | None, str | None]:
        st = self._state(CONF_OUTDOOR)
        if st is None:
            return None, "室外温度实体不存在"
        value = to_float(st.state)
        if value is None:
            return None, f"室外温度为 {st.state}"
        if not WEATHER_MIN_C <= value <= WEATHER_MAX_C:
            return value, f"室外温度 {value}°C 超出合理范围（{WEATHER_MIN_C}～{WEATHER_MAX_C}°C）"
        if now - st.last_reported > timedelta(minutes=INPUT_STALE_MIN):
            return value, f"室外温度已超过 {INPUT_STALE_MIN} 分钟未上报（最后上报 {st.last_reported:%H:%M}）"
        return value, None

    async def _forecast_hourly(self, now: datetime) -> list[dict[str, Any]]:
        """获取未来 12~24 小时逐小时天气预报（30 分钟缓存）；失败返回空列表，模型自动退化为当前值不变。"""
        weather = self.entity(CONF_WEATHER)
        if not weather:
            return []
        if self._forecast is None or now - self._forecast[0] > FORECAST_CACHE:
            items: list[dict[str, Any]] | None = None
            try:
                resp = await self.hass.services.async_call(
                    "weather", "get_forecasts", {"type": "hourly"},
                    blocking=True, target={"entity_id": weather}, return_response=True,
                )
                items = (resp or {}).get(weather, {}).get("forecast")
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("获取逐小时天气预报失败：%s", err)
            self._forecast = (now, items)
        return list(self._forecast[1] or ())

    async def _workday_fn(self, now: datetime) -> Callable[[date], bool | None]:
        entity_id = self.entity(CONF_WORKDAY)
        result: dict[date, bool | None] = {}
        if entity_id:
            reg_entry = er.async_get(self.hass).async_get(entity_id)
            service_domain = reg_entry.platform if reg_entry and reg_entry.platform in WORKDAY_INTEGRATIONS else "workday"
            today = now.date()
            st = self.hass.states.get(entity_id)
            result[today] = to_bool(st.state) if st else None
            horizon = (now + timedelta(hours=PREHEAT_LOOKAHEAD_H)).date()
            day = today + timedelta(days=1)
            while day <= horizon:
                cached = self._workday_cache.get(day)
                if cached is None or now - cached[0] > WORKDAY_CACHE:
                    value: bool | None = None
                    try:
                        resp = await self.hass.services.async_call(
                            service_domain, "check_date", {"check_date": day},
                            blocking=True, target={"entity_id": entity_id}, return_response=True,
                        )
                        value = (resp or {}).get(entity_id, {}).get("workday")
                    except Exception as err:  # noqa: BLE001
                        _LOGGER.debug("workday.check_date 失败：%s", err)
                    cached = (now, value if isinstance(value, bool) else None)
                    if cached[1] is not None:
                        self._workday_cache[day] = cached
                result[day] = cached[1]
                day += timedelta(days=1)
        return lambda d: result.get(d)

    # ---------------------------------------------------------------- 控制周期（FR-07）

    async def async_run_cycle(self) -> None:
        if self._unloading:
            return
        if self._cycle_lock.locked():
            self._skip(dt_util.now(), "上一轮未结束，跳过本轮（防重入）")
            return
        async with self._cycle_lock:
            try:
                await self._cycle()
            except Exception as err:  # noqa: BLE001
                _LOGGER.exception("控制周期异常")
                self.status = STATUS_PAUSED_FAULT
                self._alert("cycle_error", f"控制周期异常：{err}", "internal")
                self._refresh_view()
                return
            self._resolve("cycle_error")

    def _build_policy(
        self,
        now: datetime,
        room: float,
        t_out: float,
        boiler: BoilerSnapshot,
        hourly: list[dict[str, Any]],
        *,
        frozen_obs: bool,
    ) -> tuple[thermal.ThermalPolicy, dict[str, Any]] | None:
        """推进 5 分钟精度观测器（使用真实累计燃烧占比）并构建 ThermalPolicy。"""
        model = self._valid_model()
        if not model:
            return None
        th = self.store.data.setdefault("thermal", {})
        p = tuple(float(model["params"][k]) for k in thermal.NAMES)
        duty = model.get("duty")
        weather = self._state(CONF_WEATHER)
        cloud = to_float(weather.attributes.get("cloud_coverage")) if weather else None
        if cloud is None and weather is not None:
            cloud = thermal.CONDITION_CLOUD_MAP.get(weather.state.lower())

        state = th.get("state") or {}
        at = dt_util.parse_datetime(state["at"]) if state.get("at") else None
        raw_x = state.get("x")
        if (
            at is None
            or not timedelta(0) <= now - at <= timedelta(hours=2)
            or not isinstance(raw_x, list)
            or len(raw_x) != 2
        ):
            x: tuple[float, float] = (room, room)
            d_est = 0.0
            at = now
        else:
            x = (float(raw_x[0]), float(raw_x[1]))
            d_est = float(state.get("d", 0.0))
            steps = int((now - at) / thermal.GRID_STEP)
            if steps > 0:
                for step_i in range(steps):
                    s0 = at + thermal.GRID_STEP * step_i
                    s1 = s0 + thermal.GRID_STEP
                    bf = self._burn_fraction_between(s0, s1)
                    if bf is None and boiler.burner_burning is not None:
                        bf = float(boiler.burner_burning)
                    heat = thermal.heat_now(
                        boiler.hvac_mode if not boiler.stopped else None,
                        str(boiler.preset) if boiler.preset else None,
                        boiler.setpoint_readback or boiler.normal_setpoint_readback,
                        duty, bf,
                    )
                    # 最后一步应用最新实测室温纠偏
                    if step_i == steps - 1:
                        x, d_est = thermal.correct_observer(x, d_est, room, frozen=frozen_obs)
                    sol = thermal.sunlit(s0, cloud)
                    x = thermal.step(p, x, heat[0], heat[1], t_out, sol, d_est)
                at += thermal.GRID_STEP * steps
            # 短于 5 分钟的同周期重评（如燃烧事件触发）不重复校正观测器，避免同一室温反复拉偏 d_est

        x = (
            min(max(x[0], thermal.STATE_MIN), thermal.STATE_MAX),
            min(max(x[1], thermal.STATE_MIN), thermal.STATE_MAX),
        )
        d_est = min(max(d_est, -thermal.D_LIMIT), thermal.D_LIMIT)
        th["state"] = {
            "at": at.isoformat(),
            "x": [round(x[0], 4), round(x[1], 4)],
            "d": round(d_est, 5),
        }

        t_seq, s_seq = thermal.build_forecast_sequences(
            now, t_out, cloud, hourly, thermal.PLAN_HORIZON_STEPS,
            t_min=WEATHER_MIN_C, t_max=WEATHER_MAX_C,
        )
        policy = thermal.ThermalPolicy(
            params=p,
            state=x,
            d_est=d_est,
            duty=thermal.expected_duty(duty, "normal"),
            t_out_seq=tuple(t_seq),
            sol_seq=tuple(s_seq),
            now=now,
        )
        obs_view = {"floor": round(x[0], 2), "room": round(x[1], 2), "d_est": round(d_est, 4)}
        return policy, obs_view

    async def _cycle(self) -> None:
        now = dt_util.now()
        self.view["thermal"] = None
        params = self.params
        raised: set[str] = set()
        readings = self._sample_rooms(now)
        if burner := self._state(CONF_BURNER):
            self._record_burner_sample(now, self._is_burning_state(burner.state))

        if not self.recovered:
            self.status = STATUS_RECOVERING
            self._skip(now, "停机恢复未完成")
            return self._finish(now, raised)

        errors = validate_params(params)
        if errors:
            self._alert("invalid_params", "参数无效，自动下发已暂停：" + "；".join(errors), "config")
        else:
            self._resolve("invalid_params")
        if errors or not self._migration_ready:
            self._invalidate_observations()
            self.status = STATUS_PAUSED_FAULT
            self._skip(now, "参数无效或升级记录未保存")
            return self._finish(now, raised)

        if not self.switch_on(SWITCH_SEASON):
            self._invalidate_observations()
            self.status = STATUS_SEASON_OFF
            self._skip(now, "采暖季总控关闭")
            return self._finish(now, raised)

        if self.gate.pending:
            self._check_pending(now)

        authorized, auth_note = self.authorization(now)
        manual_paused = self.switch_on(SWITCH_MANUAL)

        boiler = self.boiler_snapshot()
        heating = None if boiler.hvac_mode not in ("heat", "off") else not boiler.stopped
        confirmed_setpoint = None
        if (
            boiler.available
            and not boiler.fault
            and boiler.preset is Preset.NORMAL
            and boiler.setpoint_reported_at is not None
            and timedelta(0) <= now - boiler.setpoint_reported_at <= timedelta(minutes=INPUT_STALE_MIN)
            and not self.gate.pending
            and not self._last_failed()
            and flow_in_limits(boiler.setpoint_readback, params)
        ):
            confirmed_setpoint = boiler.setpoint_readback

        room_eval = self._evaluate_rooms(now, readings)
        t_out, out_reason = self._outdoor(now)
        hourly = await self._forecast_hourly(now)
        fc_temps = [to_float(item.get("temperature")) for item in hourly[:12]]
        fc_temps_valid = [t for t in fc_temps if t is not None and WEATHER_MIN_C <= t <= WEATHER_MAX_C]
        fc_range = [round(min(fc_temps_valid), 1), round(max(fc_temps_valid), 1)] if fc_temps_valid else None

        warming = room_eval.room_temp is None and any(
            d.status is SensorStatus.WARMING_UP for d in room_eval.details if d.role == ROLE_CONTROL
        )
        reason = None
        if room_eval.room_temp is None:
            reason = "等待足够的新鲜室温数据" if warming else "全部参与控制的室温传感器无效"
        elif out_reason:
            reason = out_reason
        if room_eval.confidence == "low":
            self._raise(raised, "room_low_confidence", "只剩一个有效室温传感器，可信度较低", notify=False)

        advice: Advice | None = None
        cycle: CycleResult | None = None

        if reason is None and authorized:
            workday_fn = await self._workday_fn(now)
            window_sensor_open = self._bool(CONF_WINDOW) if self.entity(CONF_WINDOW) else None
            # 先按与 run_cycle 一致的 detect_window 规则计算本轮开窗冻结，避免首周期漏冻结或与门窗传感器口径脱节
            model_meta = self._valid_model()
            b2_est = float(model_meta["params"]["b2"]) if model_meta else thermal.DEFAULT_PARAMS[3]
            pre_freeze_until, _ = detect_window(
                now,
                window_sensor_open,
                None if room_eval.mask_changed else room_eval.drop_10min,
                room_eval.room_temp,
                t_out,
                b2_est,
                params,
                self.control.freeze_until,
                None if room_eval.mask_changed else room_eval.rise_10min,
                None if room_eval.mask_changed else room_eval.drop_sensor,
                None if room_eval.mask_changed else room_eval.rise_sensor,
            )
            currently_frozen = bool(
                (pre_freeze_until is not None and pre_freeze_until > now)
                or room_eval.mask_changed
            )
            built = self._build_policy(
                now, room_eval.room_temp, t_out, boiler, hourly, frozen_obs=currently_frozen
            )
            if built is not None:
                policy, obs_view = built
                can_write, _, _ = write_permit(self.gate, params, now)
                inputs = CycleInputs(
                    now=now,
                    room=room_eval.room_temp,
                    room_mask_changed=room_eval.mask_changed,
                    drop_10min=room_eval.drop_10min,
                    t_out=t_out,
                    window_sensor_open=window_sensor_open,
                    workday_fn=workday_fn,
                    home_today=self.switch_on(SWITCH_HOME_TODAY),
                    away_today=self.switch_on(SWITCH_AWAY_TODAY),
                    rise_10min=room_eval.rise_10min,
                    drop_sensor=room_eval.drop_sensor,
                    rise_sensor=room_eval.rise_sensor,
                    confirmed_min_flow=heating is True and confirmed_setpoint == params["flow_min"],
                    boiler_heating=heating,
                    boiler_flow=int(round(boiler.setpoint_readback)) if boiler.setpoint_readback is not None else None,
                    stop_feedback_pending=bool(
                        self.gate.pending and self.gate.pending.get("kind") == ActionKind.HVAC_OFF
                    ),
                    can_write_now=can_write,
                )
                cycle = run_cycle(inputs, self.control, params, self.schedule, self.param_version, policy)
                self.view["thermal"] = {
                    "plan": cycle.details,
                    "decision": cycle.decision_summary(),
                    "next_control": cycle.next_control.as_dict(),
                    "state": obs_view,
                }
                # 记录每 30 分钟的决策计划预测（仅在未被保护层覆写启停时写入，避免污染模型在线评估）
                if (
                    cycle.advice.heat_demand == cycle.plan.heat_demand
                    and (
                        self._last_plan_logged_at is None
                        or now - self._last_plan_logged_at >= PLAN_PREDICTION_INTERVAL
                    )
                ):
                    self._last_plan_logged_at = now
                    self.store.add_plan_prediction({
                        "day": now.date().isoformat(),
                        "at": now.isoformat(timespec="minutes"),
                        "room": round(room_eval.room_temp, 3),
                        "pred_2h": round(cycle.plan.pred_2h, 3),
                        "pred_4h": round(cycle.plan.pred_4h, 3),
                        "pred_6h": round(cycle.plan.pred_6h, 3),
                        "mode": cycle.target.mode_label,
                        "target": cycle.target.target,
                        "heat_demand": cycle.advice.heat_demand,
                        "flow": cycle.advice.flow_setpoint_c,
                    })

        if manual_paused:
            self.limit_monitor.reset()
            if cycle is not None:
                # 裁决 2B：暂停观察期绝不进闸门写锅炉，但同步建议、供暖需求和 30 分钟开窗冻结状态便于面板观察
                self.control = replace(cycle.state, confirmed_min_since=None, comfort_over_since=None)
                self.last_advice = cycle.advice
                if cycle.window_reason:
                    self._record(now, EVENT_SKIP, f"观察期冻结偏差观测至 {cycle.state.freeze_until:%H:%M}：{cycle.window_reason}",
                                 {"reason": cycle.window_reason})
            else:
                self._invalidate_observations()
            self.status = STATUS_MANUAL
            self._skip(now, "暂停自动控制已开启，不介入")
            self.view.update(
                room=room_eval, cycle=cycle, t_out=t_out, inputs_reason=reason,
                auth_note=auth_note, forecast_12h_range=fc_range, boiler=boiler,
            )
            return self._finish(now, raised)

        if reason is None:
            if not authorized or cycle is None:
                self._skip(now, f"等待热模型就绪：{auth_note}")
            else:
                if cycle.window_reason:
                    self._record(now, EVENT_SKIP, f"冻结偏差观测至 {cycle.state.freeze_until:%H:%M}：{cycle.window_reason}",
                                 {"reason": cycle.window_reason})
                if cycle.safety_override:
                    self._alert("safety_override", cycle.safety_override, "limit")
                else:
                    self._resolve("safety_override")
                self.control = cycle.state
                advice = cycle.advice
                self._last_valid_advice_at = now
                self._record(now, EVENT_ADVICE, self._advice_text(advice), {"advice": advice.as_dict()},
                             logbook_entry=False)
                changes = self.limit_monitor.update(
                    now, cycle.target.target, room_eval.room_temp,
                    confirmed_setpoint, heating,
                    params, cycle.state.arrival_at,
                    heat_demand=bool(
                        advice.heat_demand
                        or cycle.state.demand_stop_reason is DemandStopReason.COMFORT_OVERHEAT
                    ),
                )
                for ch in changes:
                    if ch.active:
                        self._alert(ch.key, ch.message, "limit")
                    else:
                        self._resolve(ch.key)
        else:
            self._invalidate_observations()
            self._skip(now, f"必要输入无效：{reason}")
            grace = self._recovered_at and now - self._recovered_at < STARTUP_GRACE
            if not warming and not grace:
                self._raise(raised, "inputs_invalid", f"常规调节暂停：{reason}")
            advice = self._fallback(now, authorized, warming, reason, boiler, raised)

        if advice is not None:
            await self._gate(now, advice, boiler, authorized, auth_note, reason, raised)

        if self.gate.writes_paused:
            self._raise(raised, "writes_paused",
                        "连续写入失败已达上限，已暂停自动写入；处理后请按「解除写入故障暂停」")

        if not authorized:
            self.status = STATUS_WAITING_CONFIG
        elif raised - {"room_low_confidence"} or boiler.fault or not boiler.available or self._last_failed():
            self.status = STATUS_PAUSED_FAULT
        else:
            self.status = STATUS_RUNNING
        self.view.update(
            room=room_eval, cycle=cycle, t_out=t_out, inputs_reason=reason, auth_note=auth_note,
            forecast_12h_range=fc_range, boiler=boiler,
        )
        return self._finish(now, raised)

    def _invalidate_observations(self) -> None:
        self.control.confirmed_min_since = None
        self.control.comfort_over_since = None
        self.limit_monitor.invalidate()

    def _raise(self, raised: set[str], key: str, message: str, *, notify: bool = True) -> None:
        raised.add(key)
        if notify:
            self._alert(key, message, "cycle")

    def _finish(self, now: datetime, raised: set[str]) -> None:
        self._sync_alerts("cycle", raised)
        self.heartbeat = now
        self._fill_snapshot(now)
        self._spawn(self._save(now), "save")
        self._refresh_view()

    def _last_failed(self) -> bool:
        return (
            self.gate.consecutive_failures > 0
            or "exec_failed" in self._alerts
            or "exec_timeout" in self._alerts
        )

    def _fallback(self, now: datetime, authorized: bool, warming: bool, reason: str,
                  boiler: BoilerSnapshot, raised: set[str]) -> Advice | None:
        """FR-09：全部室温或室外温度失联超过 20 分钟时，经闸门评估 45°C 安全保底。"""
        if not authorized or warming:
            return None
        timeout = timedelta(minutes=ADVICE_TIMEOUT_MIN)
        since = self._last_valid_advice_at or self._recovered_at
        if since is None or now - since < timeout:
            return None
        if not fallback_available(self.params):
            self._raise(raised, "fallback_unavailable", "需要失联保底，但 45°C 不在当前出水上下限内，保底不可用")
            return None
        return fallback_advice(now, self.param_version, reason, boiler.describe())

    @staticmethod
    def _advice_text(advice: Advice) -> str:
        r = advice.reason
        if advice.kind == "fallback":
            return f"失联保底建议：供暖开启，出水 {advice.flow_setpoint_c}°C（原因：{r.get('fallback_reason')}）"
        return (
            f"{mode_label_cn(r.get('mode'))}模式，目标 {r.get('target')}°C，室外 {r.get('t_out')}°C，"
            f"室温 {r.get('room')}°C，偏差补偿 {r.get('d_est', 0):+.3f}°C/h，"
            f"{'开窗冻结，' if r.get('window') else ''}"
            f"建议{'供暖' if advice.heat_demand else '停止供暖'}，出水 {advice.flow_setpoint_c}°C"
        )

    # ---------------------------------------------------------------- 闸门（FR-08）

    async def _gate(self, now: datetime, advice: Advice, boiler: BoilerSnapshot, authorized: bool,
                    auth_note: str, inputs_reason: str | None, raised: set[str]) -> None:
        self.last_advice = advice
        ctx = GateContext(
            season_on=self.switch_on(SWITCH_SEASON),
            manual_on=self.switch_on(SWITCH_MANUAL),
            authorized=authorized,
            authorization_note=auth_note,
            inputs_ok=inputs_reason is None,
            inputs_reason=inputs_reason,
            outdoor_stop=bool(self.stop_option(CONF_OUTDOOR_STOP)),
        )
        decision = evaluate(advice, ctx, boiler, self.params, self.gate, now)
        self.view["last_reason"] = decision.reason
        if decision.alert and decision.alert_key:
            self._raise(raised, decision.alert_key, decision.alert)
        if decision.action is not None:
            await self._async_execute(advice, decision.action, boiler, now)
            return
        observed = decision.observed_action
        result = ExecutionResult(
            advice_id=advice.advice_id,
            status=ExecStatus.NOT_EXECUTED,
            at=now,
            action=observed.describe() if observed else None,
            old_flow=boiler.setpoint_readback,
            new_flow=observed.value if observed and observed.value is not None else None,
            old_mode=boiler.hvac_mode,
            error=decision.reason,
        )
        if self.last_execution is None or self.last_execution.status is not ExecStatus.AWAITING_FEEDBACK:
            self.last_execution = result
        self._record(now, EVENT_EXECUTION,
                     f"未下发：{decision.reason}" + (f"（本应执行：{observed.describe()}）" if observed else ""),
                     {"result": result.as_dict(), "advice_id": advice.advice_id}, logbook_entry=False)

    async def _async_execute(self, advice: Advice, action: WriteAction, before: BoilerSnapshot,
                             now: datetime) -> None:
        """唯一写入口：只调用白名单内 climate 服务，且仅针对配置的采暖 climate。"""
        climate = self.entity(CONF_CLIMATE)
        fresh = self.boiler_snapshot()
        recheck = None
        if self._unloading:
            recheck = "集成正在卸载"
        elif self.switch_on(SWITCH_MANUAL) or not self.switch_on(SWITCH_SEASON):
            recheck = "下发前复核：总控或暂停开关已变化"
        elif not fresh.available or fresh.fault or fresh.hvac_mode != before.hvac_mode or fresh.preset != before.preset:
            recheck = "下发前复核：锅炉状态已变化"
        if recheck or not climate:
            self.last_execution = ExecutionResult(advice.advice_id, ExecStatus.NOT_EXECUTED, now,
                                                  action=action.describe(), error=recheck or "未配置 climate")
            self._record(now, EVENT_EXECUTION, f"未下发：{recheck}",
                         {"result": self.last_execution.as_dict()})
            return

        if action.kind is ActionKind.SET_FLOW:
            service, data = "set_temperature", {"entity_id": climate, "temperature": int(action.value)}
        elif action.preset is not None:
            service, data = "set_preset_mode", {"entity_id": climate, "preset_mode": PRESET_LABELS[str(action.preset)]}
        else:
            mode = "heat" if action.kind is ActionKind.HVAC_ON else "off"
            service, data = "set_hvac_mode", {"entity_id": climate, "hvac_mode": mode}
        assert service in ALLOWED_SERVICES and data["entity_id"] == climate

        record_write(self.gate, now)
        self.context = Context()
        try:
            await self.hass.services.async_call("climate", service, data, blocking=True, context=self.context)
        except Exception as err:  # noqa: BLE001
            paused = record_outcome(self.gate, action, False, now)
            self.last_execution = ExecutionResult(
                advice.advice_id, ExecStatus.CALL_FAILED, now, action=action.describe(),
                old_flow=before.setpoint_readback, new_flow=action.value, old_mode=before.hvac_mode,
                error=str(err) or type(err).__name__,
            )
            self._record_control_history(
                now, action, ExecStatus.CALL_FAILED,
                old_flow=before.setpoint_readback, new_flow=action.value,
                old_preset=str(before.preset) if before.preset else None,
                new_preset=str(action.preset) if action.preset else None,
                reason=advice.reason,
                error=str(err) or type(err).__name__,
            )
            msg = f"{action.describe()} 调用失败：{err}；不自动重试，至少等待 P-15 后按最新状态再评估"
            self._alert("exec_failed", msg, "exec")
            self._record(now, EVENT_EXECUTION, msg, {"result": self.last_execution.as_dict()})
            if paused:
                self._alert("writes_paused", "连续写入失败已达上限，已暂停自动写入；处理后请按「解除写入故障暂停」", "cycle")
            await self._save(now)
            return

        self.gate.pending = {
            "advice_id": advice.advice_id,
            "kind": str(action.kind),
            "value": action.value,
            "preset": str(action.preset) if action.preset else None,
            "old_preset": str(before.preset) if before.preset else None,
            "started_at": now.isoformat(),
            "old_flow": before.setpoint_readback,
            "old_mode": before.hvac_mode,
            "reason": advice.reason,
            "advice_kind": str(advice.kind),
        }
        self.last_execution = ExecutionResult(
            advice.advice_id, ExecStatus.AWAITING_FEEDBACK, now, action=action.describe(),
            old_flow=before.setpoint_readback, new_flow=action.value, old_mode=before.hvac_mode,
        )
        self._record(now, EVENT_EXECUTION, f"已下发 {action.describe()}，等待设备回读确认",
                     {"result": self.last_execution.as_dict()}, logbook_entry=False)
        timeout = timedelta(minutes=FEEDBACK_TIMEOUT_MIN)
        if self._pending_timer:
            self._pending_timer()
        self._pending_timer = async_call_later(self.hass, timeout + timedelta(seconds=1), self._pending_timeout)
        self._check_pending(dt_util.now())
        await self._save(now)

    @callback
    def _pending_timeout(self, _now: datetime) -> None:
        self._pending_timer = None
        if not self._unloading:
            self._check_pending(dt_util.now())

    def _check_pending(self, now: datetime) -> None:
        pending = self.gate.pending
        if not pending:
            return
        action = WriteAction(ActionKind(pending["kind"]), pending.get("value"),
                             Preset(pending["preset"]) if pending.get("preset") else None)
        started = dt_util.parse_datetime(pending["started_at"])
        boiler = self.boiler_snapshot()
        status = check_feedback(action, started, boiler, now, timedelta(minutes=FEEDBACK_TIMEOUT_MIN))
        if status is FeedbackStatus.WAITING:
            return
        ok = status is FeedbackStatus.CONFIRMED
        paused = record_outcome(self.gate, action, ok, now)
        if self._pending_timer:
            self._pending_timer()
            self._pending_timer = None
        source = self.entity(CONF_SETPOINT_NORMAL) if action.kind is ActionKind.SET_FLOW else self.entity(CONF_CLIMATE)
        self.last_execution = ExecutionResult(
            pending["advice_id"],
            ExecStatus.CONFIRMED if ok else ExecStatus.FEEDBACK_TIMEOUT,
            now,
            action=action.describe(),
            old_flow=pending.get("old_flow"),
            new_flow=boiler.setpoint_readback if ok else pending.get("value"),
            old_mode=pending.get("old_mode"),
            new_mode=boiler.hvac_mode,
            feedback_source=source if ok else None,
            error=None if ok else "设备回读超时，未确认执行（不当作成功）",
        )
        r = pending.get("reason") or {}
        if ok:
            for key in ("exec_failed", "exec_timeout"):
                if key in self._alerts:
                    self._resolve(key)
                else:
                    persistent_notification.async_dismiss(self.hass, self._notification_id(key))
            if action.kind is ActionKind.SET_FLOW:
                change = f"出水 {self._num(pending.get('old_flow'))}→{action.value}°C"
            elif action.preset is not None:
                old = pending.get("old_preset") or pending.get("old_mode")
                change = f"预设 {old}→{boiler.preset}（{action.describe()}）"
            else:
                change = f"采暖 {pending.get('old_mode')}→{boiler.hvac_mode}"
            prefix = "失联保底，" if pending.get("advice_kind") == "fallback" else ""
            text = (f"{prefix}{mode_label_cn(r.get('mode'))}模式，室外 {self._num(r.get('t_out'))}°C，"
                    f"室温 {self._num(r.get('room'))}°C，目标 {self._num(r.get('target'))}°C，"
                    f"{change}（参数 {self.param_version}，已回读确认）")
            self._record_control_history(
                now, action, ExecStatus.CONFIRMED,
                old_flow=pending.get("old_flow"),
                new_flow=boiler.setpoint_readback,
                old_preset=pending.get("old_preset"),
                new_preset=str(boiler.preset) if boiler.preset else None,
                reason=r,
            )
            self._record(now, EVENT_EXECUTION, text, {"result": self.last_execution.as_dict()})
        else:
            msg = f"{action.describe()} 回读超时，未确认执行；不自动重试，至少等待 P-15 后再评估"
            self._record_control_history(
                now, action, ExecStatus.FEEDBACK_TIMEOUT,
                old_flow=pending.get("old_flow"),
                new_flow=pending.get("value"),
                old_preset=pending.get("old_preset"),
                new_preset=pending.get("preset"),
                reason=r,
                error="设备回读超时，未确认执行",
            )
            self._alert("exec_timeout", msg, "exec")
            if self.status == STATUS_RUNNING:
                self.status = STATUS_PAUSED_FAULT
            self._record(now, EVENT_EXECUTION, msg, {"result": self.last_execution.as_dict()})
        if paused:
            self._alert("writes_paused", "连续写入失败已达上限，已暂停自动写入；处理后请按「解除写入故障暂停」", "cycle")
        self._spawn(self._save(now), "save")
        self._refresh_view()

    @staticmethod
    def _num(value: Any) -> str:
        return "未知" if value is None else f"{value:g}" if isinstance(value, int | float) else str(value)

    async def async_resume_writes(self) -> None:
        now = dt_util.now()
        self.gate.writes_paused = False
        self.gate.consecutive_failures = 0
        self._resolve("writes_paused")
        self._record(now, EVENT_EXECUTION, "用户解除写入故障暂停（仍受 P-15 / P-16 限制）", {})
        await self._save(now)
        self._refresh_view()

    # ---------------------------------------------------------------- 持久化与界面

    def _fill_snapshot(self, now: datetime) -> None:
        data = self.store.data
        data["saved_at"] = now.isoformat()
        data["season_id"] = season_id(now)
        data["control"] = self.control.as_dict()
        data["gate"] = self.gate.as_dict()
        data["report"] = self.report
        start, end = self.report_range
        data["report_range"] = {"start": start.isoformat() if start else None,
                                "end": end.isoformat() if end else None}

    async def _save(self, now: datetime) -> None:
        self._fill_snapshot(now)
        error = await self.store.async_save()
        if error:
            self._alert("store_error", error, "store")
        elif "store_error" in self._alerts and not self.store.load_error:
            self._resolve("store_error")

    def _dispatch(self) -> None:
        async_dispatcher_send(self.hass, SIGNAL_UPDATE.format(self.entry.entry_id))

    def _refresh_view(self) -> None:
        now = dt_util.now()
        self.gate.prune(now)
        authorized, note = self.authorization(now)
        self.view.update(
            status=self.status,
            heartbeat=self.heartbeat,
            param_version=self.param_version,
            params=self.params,
            writes_24h=len(self.gate.write_log),
            writes_paused=self.gate.writes_paused,
            authorized=authorized,
            auth_note=note,
            alerts={k: v[1] for k, v in self._alerts.items()},
            last_execution=self.last_execution,
            last_advice=self.last_advice,
            control=self.control,
            report=self.report,
            report_range=self.report_range,
            last_analysis=self.store.data.get("last_analysis"),
        )
        self._dispatch()

    def _record_control_history(
        self,
        now: datetime,
        action: WriteAction,
        status: ExecStatus,
        *,
        old_flow: float | None,
        new_flow: float | int | None,
        old_preset: str | None,
        new_preset: str | None,
        reason: dict[str, Any],
        error: str | None = None,
    ) -> None:
        if action.kind is ActionKind.SET_FLOW:
            summary = f"出水 {self._num(old_flow)}→{action.value}°C"
        elif action.preset is not None:
            name = PRESET_NAMES[action.preset]
            if action.kind is ActionKind.HVAC_OFF:
                summary = f"切{name}停供"
            elif action.kind is ActionKind.HVAC_ON:
                summary = f"恢复{name}模式"
            else:
                summary = f"预设切为{name}模式"
        elif action.kind is ActionKind.HVAC_ON:
            summary = "开启采暖"
        else:
            summary = "关闭采暖"
        status_label = {
            ExecStatus.CONFIRMED: "已确认",
            ExecStatus.CALL_FAILED: "调用失败",
            ExecStatus.FEEDBACK_TIMEOUT: "回读超时",
        }.get(status, EXEC_STATUS_LABELS[status])
        self.store.add_control_history({
            "at": now.isoformat(),
            "action": str(action.kind),
            "summary": summary,
            "status": str(status),
            "status_label": status_label,
            "old_flow": old_flow,
            "new_flow": new_flow,
            "old_preset": old_preset,
            "new_preset": new_preset,
            "mode": reason.get("mode"),
            "room": reason.get("room"),
            "target": reason.get("target"),
            "t_out": reason.get("t_out"),
            "error": error,
        })

    def next_control_summary(self) -> tuple[str, dict[str, Any]]:
        if self.status == STATUS_SEASON_OFF:
            return "采暖季已关闭", {
                "next_action_at": None,
                "next_action": None,
                "next_flow": None,
                "reason": "采暖季总控已关闭",
            }
        thermal_view = self.view.get("thermal") or {}
        nc = thermal_view.get("next_control")
        if not nc:
            return "等待热模型规划", {
                "next_action_at": None,
                "next_action": None,
                "next_flow": None,
                "reason": None,
            }
        decision = thermal_view.get("decision") or {}
        prefix = "暂停中 · " if self.status == STATUS_MANUAL else ""
        next_at_raw = nc.get("next_action_at")
        next_action = nc.get("next_action")
        next_flow = nc.get("next_flow")
        reason = nc.get("reason")
        if not next_at_raw or not next_action:
            heat_demand = decision.get("heat_demand")
            if heat_demand is True:
                flow = decision.get("flow")
                text = (
                    f"{prefix}暂继续供暖 {flow}°C（随室温动态调整）"
                    if flow is not None
                    else f"{prefix}暂继续供暖（随室温动态调整）"
                )
                idle_reason = reason or "按当前预测暂无需启停或调温，系统每 10 分钟随室温与预报重新评估"
            elif heat_demand is False:
                text = f"{prefix}暂保持停供（随室温动态调整）"
                idle_reason = reason or "按当前预测暂无需恢复供暖，系统每 10 分钟随室温与预报重新评估"
            else:
                text = f"{prefix}暂无需调整（每 10 分钟动态评估）"
                idle_reason = reason or "按当前预测暂无需启停或调温，系统每 10 分钟随室温与预报重新评估"
            return text[:250], {
                "next_action_at": None,
                "next_action": None,
                "next_flow": None,
                "reason": idle_reason,
            }
        next_at = dt_util.parse_datetime(next_at_raw)
        now_local = dt_util.as_local(dt_util.now())
        if next_at is not None:
            target_local = dt_util.as_local(next_at)
            if (target_local - now_local).total_seconds() <= 60:
                when = "即将"
            elif target_local.date() == now_local.date():
                when = f"今日 {target_local.strftime('%H:%M')}"
            elif target_local.date() == (now_local + timedelta(days=1)).date():
                when = f"明日 {target_local.strftime('%H:%M')}"
            else:
                when = target_local.strftime("%m-%d %H:%M")
        else:
            when = str(next_at_raw)
        if next_action == "start_heat":
            act_text = f"恢复供暖 {next_flow}°C" if next_flow is not None else "恢复供暖"
        elif next_action == "stop_heat":
            act_text = "停止供暖"
        elif next_action == "set_flow":
            act_text = f"调温至 {next_flow}°C" if next_flow is not None else "调整出水温度"
        else:
            act_text = str(next_action)
        return f"{prefix}{when} {act_text}"[:250], {
            "next_action_at": next_at_raw,
            "next_action": next_action,
            "next_flow": next_flow,
            "reason": reason,
        }

    def recent_control_summary(self) -> tuple[str, dict[str, Any]]:
        hist = self.store.data.get("control_history") or []
        if not hist:
            return "暂无调控记录", {"count": 0, "last": None, "history": []}
        latest = hist[-1]
        at_raw = latest.get("at")
        at_dt = dt_util.parse_datetime(at_raw) if at_raw else None
        if at_dt is not None:
            at_local = dt_util.as_local(at_dt)
            now_local = dt_util.as_local(dt_util.now())
            t_str = (
                at_local.strftime("%H:%M")
                if at_local.date() == now_local.date()
                else at_local.strftime("%m-%d %H:%M")
            )
        else:
            t_str = ""
        text = f"{t_str} {latest.get('summary', '')}（{latest.get('status_label', '')}）".strip()
        return text[:250], {
            "count": len(hist),
            "last": latest,
            "history": list(reversed(hist)),
        }

    def exec_label(self) -> str | None:
        r = self.last_execution
        if r is None:
            return None
        if r.status is not ExecStatus.NOT_EXECUTED:
            return EXEC_STATUS_LABELS[r.status]
        reason = (r.error or "").strip()
        if not reason or any(k in reason for k in ("未达死区", "与建议一致", "无需动作")):
            return "无需调整"
        if any(k in reason for k in ("暂停自动控制", "采暖季总控", "观察模式")):
            return "未介入（已暂停）"
        if any(k in reason for k in ("P-15", "P-16", "最短开启", "最短停止", "燃烧保护", "推迟停供", "等待反馈")):
            return f"冷却暂缓：{reason}"[:250]
        return f"异常拦截：{reason}"[:250]

    async def async_set_report_range(self, start: datetime | None, end: datetime | None) -> None:
        self.report_range = (start, end)
        await self._save(dt_util.now())
        self._refresh_view()
