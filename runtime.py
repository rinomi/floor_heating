"""集成运行时：调度、读取输入、控制周期、闸门执行、恢复、告警与记录。

算法在 core/ 中，本模块只负责与 HA 交互。唯一的锅炉写入口是 `_async_execute`，
且只调用白名单内的 climate 服务（D-10、D-22）。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import date, datetime, timedelta
from typing import Any

from homeassistant.components import logbook, persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, Context, Event, EventStateChangedData, HomeAssistant, State, callback
from homeassistant.exceptions import ConfigEntryNotReady, ServiceValidationError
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
    CONF_BASE_PRESET,
    CONF_BURNER,
    CONF_CALIBRATION_END,
    CONF_CALIBRATION_START,
    CONF_CLIMATE,
    CONF_ECO_STAGE,
    CONF_ILLUMINANCE,
    CONF_NOTIFY,
    CONF_OUTDOOR,
    CONF_OUTDOOR_STOP,
    CONF_PARAMS,
    CONF_PARAMS_MIGRATION,
    CONF_ROOM_SENSORS,
    CONF_SETPOINT_ECO,
    CONF_SETPOINT_NORMAL,
    CONF_SLEEP_END,
    CONF_SLEEP_START,
    CONF_WEATHER,
    CONF_WINDOW,
    CONF_WORKDAY,
    DAILY_ANALYSIS_TIME,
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
    DAY_SWITCHES,
    SOURCE_ANALYSIS,
    SWITCH_ANALYSIS,
    SWITCH_AWAY_TODAY,
    SWITCH_HOME_TODAY,
    SWITCH_LABELS,
    SWITCH_LEGACY,
    SWITCH_MANUAL,
    SWITCH_MODEL,
    SWITCH_SEASON,
    STOP_MODE_DEFAULTS,
    WORKDAY_INTEGRATIONS,
)
from .core.control import CYCLE_MINUTES, ControlState, CycleInputs, CycleResult, fallback_advice, run_cycle
from .core.gate import (
    ActionKind,
    BoilerSnapshot,
    FeedbackStatus,
    GateContext,
    GateState,
    Preset,
    WRITABLE_PRESETS,
    WriteAction,
    check_feedback,
    evaluate,
    flow_in_limits,
    record_outcome,
    record_write,
)
from .core.models import EXEC_STATUS_LABELS, Advice, ExecStatus, ExecutionResult
from .core.monitor import LimitMonitor
from .core.params import coerce_params, fallback_available, param_label, validate_params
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
from .core import thermal
from .core.schedule import ScheduleConfig, parse_time
from .core.series import coverage, gaps, grid, resample, to_bool, to_float
from .storage import FloorHeatingStore

_LOGGER = logging.getLogger(__name__)

ALLOWED_SERVICES = ("set_hvac_mode", "set_temperature", "set_preset_mode")
STARTUP_GRACE = timedelta(minutes=15)
FORECAST_CACHE = timedelta(minutes=30)
WORKDAY_CACHE = timedelta(hours=6)
MODE_LABELS = {"comfort": "舒适", "sleep": "睡眠", "away": "离家"}
TARGET_KEYS = ("comfort_temp", "sleep_temp", "away_temp")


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
        self.control = ControlState()
        self.gate = GateState()
        self.tracker = RoomSensorTracker(self.room_configs)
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
        self._recovered_at: datetime | None = None
        self._last_valid_advice_at: datetime | None = None
        self._forecast: tuple[datetime, list[dict[str, Any]] | None] | None = None
        self._workday_cache: dict[date, tuple[datetime, bool | None]] = {}
        self._bright_since: datetime | None = None
        self._calibration_running = False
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
        """D-27 停供方式选项；旧配置缺省时按默认开启。"""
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

    def entity(self, key: str) -> str | None:
        return self.cfg.get(key) or None

    def calibration_period(self) -> tuple[datetime | None, datetime | None]:
        cfg = self.cfg

        def ts(key: str) -> datetime | None:
            value = cfg.get(key)
            return dt_util.parse_datetime(value) if value else None

        return ts(CONF_CALIBRATION_START), ts(CONF_CALIBRATION_END)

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
        from . import jobs

        if not self.switch_on(SWITCH_ANALYSIS):
            return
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
        boiler = [e for e in (self.entity(CONF_CLIMATE), self.entity(CONF_SETPOINT_NORMAL),
                              self.entity(CONF_SETPOINT_ECO)) if e]
        self._entity_unsubs.append(
            async_track_state_change_event(self.hass, boiler, self._boiler_changed)
        )
        if burner := self.entity(CONF_BURNER):
            self._entity_unsubs.append(
                async_track_state_change_event(self.hass, [burner], self._burner_changed)
            )
        if lux := self.entity(CONF_ILLUMINANCE):
            self._entity_unsubs.append(
                async_track_state_change_event(self.hass, [lux], self._illuminance_changed)
            )

    @callback
    def _room_changed(self, event: Event[EventStateChangedData]) -> None:
        new = event.data["new_state"]
        if new is None:
            return
        self.tracker.add_sample(event.data["entity_id"], dt_util.now(), to_float(new.state))

    @callback
    def _boiler_changed(self, _event: Event[EventStateChangedData]) -> None:
        if self.gate.pending and not self._unloading:
            self._check_pending(dt_util.now())

    @callback
    def _burner_changed(self, event: Event[EventStateChangedData]) -> None:
        """燃烧保护推迟停供期间，本段燃烧结束即重新评估，不等下一个周期。"""
        new = event.data["new_state"]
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
        """首次启用内置开关时继承旧版外部 helper 的状态；读不到则保持关闭。返回是否写入。

        启动早期 helper 可能尚未加载，非 final 时遇到读不到的旧实体先不写入，等 HA 启动完成再试。
        """
        if isinstance(self.store.data.get("switches"), dict):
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
            # 只对当天有效，零点自动失效
            return value == dt_util.now().date().isoformat()
        if key == SWITCH_ANALYSIS:
            # 默认打开
            return value is not False
        return value is True

    def model_blocker(self, now: datetime) -> str | None:
        from .jobs import THERMAL_PROTOCOL

        if not self.switch_on(SWITCH_ANALYSIS):
            return "请先开启每日分析与自动调参"
        th = self.store.data.get("thermal") or {}
        last = th.get("last_test") or {}
        if (th.get("protocol") != THERMAL_PROTOCOL or last.get("protocol") != THERMAL_PROTOCOL
                or (th.get("readiness") or {}).get("ready") is not True):
            return "热模型盲测尚未达标或最近一次分析未成功"
        stamp = (th.get("model") or {}).get("fitted_at")
        fitted = dt_util.parse_datetime(stamp) if isinstance(stamp, str) else None
        if (not fitted or fitted.tzinfo is None or not timedelta(0) <= now - fitted <= timedelta(hours=26)
                or last.get("day") != (fitted.date() - timedelta(days=1)).isoformat()):
            return "热模型已过期或评分日期不匹配"
        return None

    def disable_invalid_model(self, now: datetime, reason: str | None = None) -> None:
        if not self.switch_on(SWITCH_MODEL):
            return
        reason = reason or self.model_blocker(now)
        if reason:
            self.store.data["switches"][SWITCH_MODEL] = False
            msg = f"{reason}；已关闭热模型调控，恢复原策略。重新启用需手动确认。"
            self._record(now, EVENT_SWITCH, msg, {"switch": SWITCH_MODEL, "on": False})
            self._notify_once("model_disabled", "热模型调控已关闭", msg)

    async def async_set_switch(self, key: str, on: bool) -> None:
        if key == SWITCH_MODEL and on and (reason := self.model_blocker(dt_util.now())):
            raise ServiceValidationError(reason)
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
        if key == SWITCH_ANALYSIS and not on:
            self.disable_invalid_model(now)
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
                # FR-12：采暖季重新开启时执行恢复
                if self.recovered:
                    self._spawn(self.async_recover("采暖季重新开启"), "recover")
            else:
                if key == SWITCH_SEASON:
                    self.limit_monitor.reset()
                self._spawn(self.async_run_cycle(), "cycle")
        self._dispatch()

    @callback
    def _illuminance_changed(self, event: Event[EventStateChangedData]) -> None:
        self._update_bright(dt_util.now())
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
        await self._save(now)
        self._refresh_view()

    # ---------------------------------------------------------------- 参数版本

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
        self.param_version = self.store.add_param_version(now, new, "migration", changes, "v2 配置一次性升级")
        self._record(now, EVENT_PARAMS, f"参数版本 {self.param_version}：完成 v2 配置升级",
                     {"version": self.param_version, "source": "migration", "changes": changes})
        self.store.data[CONF_PARAMS_MIGRATION] = True
        if error := await self.store.async_save(stamp=False):
            self._migration_ready = False
            self._alert("migration_error", f"升级记录保存失败，自动下发已暂停；请修复存储后重载：{error}", "config")
            return
        persistent_notification.async_dismiss(self.hass, f"{DOMAIN}_{self.entry.entry_id}_migration_error")
        details = "；".join(f"{param_label(k)} {v[0]} → {v[1]}" for k, v in changes.items()) or "参数值无变化"
        self._notify_once("params_migrated", "参数已升级", f"已记录参数版本 {self.param_version}：{details}。")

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
        if any(k in changes for k in TARGET_KEYS):
            self.store.data.setdefault("target_changes", []).append(now.isoformat())
            del self.store.data["target_changes"][:-50]
            msg = "目标室温已修改：出水温度会通过目标平移立即响应，但积分预计需数小时到一天重新修正，期间可能偏冷或过冲。该日期将在每日分析中标记为过渡期，不计入调参依据。"
            base = self._params_at_curve_fit()
            if base:
                drift = max(abs(new[k] - base.get(k, new[k])) for k in TARGET_KEYS)
                if drift > new["target_change_notice"]:
                    msg += f"\n\n与当前曲线参数形成时相比，目标累计变化 {drift:.1f}°C 已超过 P-14，建议重新评估曲线参数。"
            self._notify_once("target_change", "目标室温已修改", msg)
        if not fallback_available(new):
            self._alert("fallback_unavailable", "当前出水上下限不包含 45°C，FR-09 异常回退不可用。", "config")
        else:
            self._resolve("fallback_unavailable")

    def _params_at_curve_fit(self) -> dict[str, float] | None:
        for v in reversed(self.store.param_versions):
            if v.get("source") in ("calibration", SOURCE_ANALYSIS, "initial", "migration"):
                return v.get("params")
        return None

    def tuning_baseline(self) -> dict[str, float]:
        """最近一次非每日分析产生的参数（用户手动设定或初始校准），作为自动调参累计上限的基准。"""
        for version in reversed(self.store.param_versions):
            if version.get("source") != SOURCE_ANALYSIS:
                return dict(version["params"])
        return dict(self.params)

    async def async_apply_params(self, new: dict[str, float], source: str, reason: str) -> list[str]:
        """由初始校准或每日分析修改参数；返回校验错误。"""
        new = coerce_params(new)
        errors = validate_params(new)
        if errors:
            return errors
        now = dt_util.now()
        old = self.params
        self._known_params = new
        await self._record_param_change(now, old, new, source, reason)
        self.hass.config_entries.async_update_entry(
            self.entry, options={**self.entry.options, CONF_PARAMS: new}
        )
        await self._save(now)
        return []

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
        """持续告警去重；恢复时通知一次（_resolve）。"""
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
        """跳过原因写事件；logbook 只在原因变化时写一行，避免刷屏。"""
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
            # 写入记录、开停时间跨重启保留，保证 D-22 限频不被重启绕过
            self.gate = GateState.from_dict(data.get("gate"))
            lines.append(f"控制状态：{outcome.rule}，积分 {self.control.integral:.2f}°C")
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
        await self.async_run_cycle()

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
        except Exception:  # noqa: BLE001 - 历史不足时等待新鲜输入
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
            self._alert("fallback_unavailable", "当前出水上下限不包含 45°C，FR-09 异常回退不可用。", "config")

    def _missed_analysis(self, now: datetime, lines: list[str]) -> None:
        if not self.switch_on(SWITCH_ANALYSIS):
            return
        last = self.store.data.get("last_analysis_day")
        hour, minute = DAILY_ANALYSIS_TIME
        due = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if now >= due and last != now.date().isoformat() and self.store.data.get("saved_at"):
            saved = dt_util.parse_datetime(self.store.data["saved_at"])
            if saved and saved < due:
                msg = "停机期间错过了今天 06:30 的每日分析，本次不补做调参；可在界面手动运行分析。"
                lines.append(msg)
                self._notify_once("missed_analysis", "错过每日分析", msg)

    # ---------------------------------------------------------------- 输入

    def boiler_snapshot(self) -> BoilerSnapshot:
        st = self._state(CONF_CLIMATE)
        if st is None or st.state in ("unavailable", "unknown"):
            return BoilerSnapshot(False, None, None, None, None, None, False, None)
        hvac = st.state if st.state in ("heat", "off") else None
        preset_raw = st.attributes.get("preset_mode")
        preset_key = RINNAI_PRESETS.get(preset_raw, preset_raw)
        try:
            preset = Preset(preset_key) if preset_key else None
        except ValueError:
            preset = None
        normal = self._state(CONF_SETPOINT_NORMAL)
        eco = self._state(CONF_SETPOINT_ECO)
        readback = {Preset.NORMAL: normal, Preset.ENERGY_SAVING: eco}.get(preset) if preset else None
        burner = self._state(CONF_BURNER)
        fault = burner is not None and burner.state in BURNER_FAULT_STATES
        burning = None
        if burner is not None and burner.state not in ("unavailable", "unknown"):
            burning = burner.state in BURNER_BURNING_STATES
        return BoilerSnapshot(
            available=True,
            hvac_mode=hvac,
            preset=preset,
            setpoint_readback=to_float(readback.state) if readback else None,
            setpoint_reported_at=readback.last_reported if readback else None,
            normal_setpoint_readback=to_float(normal.state) if normal else None,
            fault=fault,
            mode_changed_at=st.last_changed,
            eco_setpoint_readback=to_float(eco.state) if eco else None,
            burner_burning=burning,
            burner_since=burner.last_changed if burning else None,
        )

    def _readback_entity(self, preset: Preset | None) -> str | None:
        if preset is Preset.ENERGY_SAVING:
            return self.entity(CONF_SETPOINT_ECO)
        return self.entity(CONF_SETPOINT_NORMAL)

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
        if not self.params["weather_min_c"] <= value <= self.params["weather_max_c"]:
            return value, f"室外温度 {value}°C 超出合理范围（X-28～X-29）"
        if now - st.last_reported > timedelta(minutes=self.params["input_stale_min"]):
            return value, f"室外温度已超过 X-06 未上报（最后上报 {st.last_reported:%H:%M}）"
        return value, None

    async def _forecast_2h(self, now: datetime) -> list[float]:
        """未来 2 小时内的逐小时预报温度；获取失败或越界的点忽略（只记日志）。"""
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
            except Exception as err:  # noqa: BLE001 - 预报缺失时用当前值
                _LOGGER.debug("获取逐小时预报失败：%s", err)
            self._forecast = (now, items)
        temps = []
        for item in self._forecast[1] or []:
            at = dt_util.parse_datetime(str(item.get("datetime", "")))
            t = to_float(item.get("temperature"))
            if (at and t is not None and now < at <= now + timedelta(hours=2)
                    and self.params["weather_min_c"] <= t <= self.params["weather_max_c"]):
                temps.append(t)
        return temps

    async def _workday_fn(self, now: datetime) -> Callable[[date], bool | None]:
        """今天用工作日实体状态；其他日期调用其所属集成（cn_workday / workday）的 check_date；未知时不进入离家模式。"""
        entity_id = self.entity(CONF_WORKDAY)
        result: dict[date, bool | None] = {}
        if entity_id:
            reg_entry = er.async_get(self.hass).async_get(entity_id)
            service_domain = reg_entry.platform if reg_entry and reg_entry.platform in WORKDAY_INTEGRATIONS else "workday"
            today = now.date()
            st = self.hass.states.get(entity_id)
            result[today] = to_bool(st.state) if st else None
            horizon_h = 12 if (self.store.data.get("thermal") or {}).get("model") else self.params["preheat_lookahead_h"]
            horizon = (now + timedelta(hours=horizon_h)).date()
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
                    # 查询失败不缓存，下个周期重试
                    if cached[1] is not None:
                        self._workday_cache[day] = cached
                result[day] = cached[1]
                day += timedelta(days=1)
        return lambda d: result.get(d)

    def _update_bright(self, now: datetime) -> bool:
        """FR-19：白天照度持续达到阈值视为「可能有日照」，仅作标记。"""
        params = self.params
        st = self._state(CONF_ILLUMINANCE)
        sun = self.hass.states.get("sun.sun")
        day = sun.state == "above_horizon" if sun else 7 <= now.hour < 17
        lux = to_float(st.state) if st else None
        if lux is not None and day and lux >= params["bright_lux"]:
            self._bright_since = self._bright_since or now
        else:
            self._bright_since = None
        bright = self._bright_since is not None and now - self._bright_since >= timedelta(
            minutes=params["bright_min_minutes"])
        self.view["sunlight"] = bright if lux is not None else None
        return bright

    # ---------------------------------------------------------------- 授权（FR-17）

    def authorization(self, now: datetime) -> tuple[bool, str]:
        takeover = self.store.data.get("takeover") or {}
        if takeover.get("season_id") != season_id(now) or takeover.get("status") != "active":
            if self._calibration_running:
                return False, "正在校验手动基线时段"
            if takeover.get("season_id") == season_id(now) and takeover.get("status") == "failed":
                return False, "初始校准未通过：" + "；".join(takeover.get("reasons", []))
            if None in self.calibration_period():
                return False, "等待选择手动采暖基线时段（FR-17）"
            return False, "等待初始校准"
        return True, "已接管"

    def _maybe_calibrate(self, now: datetime) -> None:
        takeover = self.store.data.get("takeover") or {}
        start, end = self.calibration_period()
        if start is None or end is None or self._calibration_running:
            return
        period = f"{start.isoformat()}~{end.isoformat()}"
        if takeover.get("season_id") == season_id(now) and (
            takeover.get("status") == "active" or takeover.get("period") == period
        ):
            return
        from .jobs import async_calibrate

        self._spawn(async_calibrate(self), "calibration")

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
            except Exception as err:  # noqa: BLE001 - 不让异常静默吞掉控制故障
                _LOGGER.exception("控制周期异常")
                self.status = STATUS_PAUSED_FAULT
                self._alert("cycle_error", f"控制周期异常：{err}", "internal")
                self._refresh_view()
                return
            self._resolve("cycle_error")

    async def _cycle(self) -> None:
        now = dt_util.now()
        self.view["thermal"] = None
        self.disable_invalid_model(now)
        params = self.params
        raised: set[str] = set()
        readings = self._sample_rooms(now)
        self._update_bright(now)

        if not self.recovered:
            self.status = STATUS_RECOVERING
            self._skip(now, "停机恢复未完成")
            return self._finish(now, raised)

        errors = validate_params(params)
        if errors:
            self._alert("invalid_params", "参数无效，自动下发已暂停： " + "；".join(errors), "config")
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

        if self.switch_on(SWITCH_MANUAL):
            self._invalidate_observations()
            self.status = STATUS_MANUAL
            self._skip(now, "暂停自动控制已开启，不介入")
            return self._finish(now, raised)

        if self.gate.pending:
            self._check_pending(now)

        authorized, auth_note = self.authorization(now)
        if not authorized:
            self._maybe_calibrate(now)

        boiler = self.boiler_snapshot()
        heating = None if boiler.hvac_mode not in ("heat", "off") else not boiler.stopped
        base_preset = self.stop_option(CONF_BASE_PRESET)
        eco_enabled = bool(self.stop_option(CONF_ECO_STAGE)) and flow_in_limits(boiler.eco_setpoint_readback, params)
        confirmed_setpoint = None
        if (
            boiler.available
            and not boiler.fault
            and boiler.preset in WRITABLE_PRESETS
            and boiler.setpoint_reported_at is not None
            and timedelta(0) <= now - boiler.setpoint_reported_at <= timedelta(minutes=params["input_stale_min"])
            and not self.gate.pending
            and not self._last_failed()
            and flow_in_limits(boiler.setpoint_readback, params)
        ):
            confirmed_setpoint = boiler.setpoint_readback
        room_eval = self._evaluate_rooms(now, readings)
        t_out, out_reason = self._outdoor(now)
        forecast = await self._forecast_2h(now)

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
        cycle = None
        if reason is None:
            workday_fn = await self._workday_fn(now)
            inputs = CycleInputs(
                now=now,
                room=room_eval.room_temp,
                room_mask_changed=room_eval.mask_changed,
                drop_10min=room_eval.drop_10min,
                t_out=t_out,
                forecast_2h=tuple(forecast),
                window_sensor_open=self._bool(CONF_WINDOW) if self.entity(CONF_WINDOW) else None,
                workday_fn=workday_fn,
                home_today=self.switch_on(SWITCH_HOME_TODAY),
                away_today=self.switch_on(SWITCH_AWAY_TODAY),
                cooling_k=float(self.store.data.get("cooling_k") or params["cooling_k_default"]),
                last_execution_failed=self._last_failed(),
                rise_10min=room_eval.rise_10min,
                drop_sensor=room_eval.drop_sensor,
                rise_sensor=room_eval.rise_sensor,
                confirmed_min_flow=heating is True and confirmed_setpoint == params["flow_min"],
                boiler_heating=heating,
                stop_feedback_pending=bool(
                    self.gate.pending and self.gate.pending.get("kind") == ActionKind.HVAC_OFF
                ),
                eco_stage_enabled=eco_enabled,
                base_preset=base_preset,
                boiler_preset=str(boiler.preset) if boiler.preset else None,
            )
            cycle = run_cycle(inputs, self.control, params, self.schedule, self.param_version)
            candidate = self._shadow_update(inputs, cycle, boiler)
            if candidate and self.switch_on(SWITCH_MODEL) and authorized and not self.model_blocker(now) and not (
                cycle.advice.reason["window"] or inputs.room_mask_changed
                or not boiler.available or boiler.fault
                or (not boiler.stopped and not flow_in_limits(boiler.setpoint_readback, params))
                or (room_eval.confidence == "low" and sum(c.role == ROLE_CONTROL for c in self.room_configs) > 1)
            ):
                cycle = candidate
                self.view["thermal"]["selected"] = True
            if cycle.window_reason:
                self._record(now, EVENT_SKIP, f"冻结积分至 {cycle.state.freeze_until:%H:%M}：{cycle.window_reason}",
                             {"reason": cycle.window_reason})
            self.control = cycle.state
            advice = cycle.advice
            self._last_valid_advice_at = now
            self._record(now, EVENT_ADVICE, self._advice_text(advice), {"advice": advice.as_dict()},
                         logbook_entry=False)
            changes = self.limit_monitor.update(
                now, cycle.target.target, room_eval.room_temp,
                confirmed_setpoint, heating,
                params, cycle.state.arrival_at,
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
                        "连续写入失败已达 X-12，已暂停自动写入；处理后请按「解除写入故障暂停」")

        if not authorized:
            self.status = STATUS_WAITING_CONFIG
        elif raised - {"room_low_confidence"} or boiler.fault or not boiler.available or self._last_failed():
            self.status = STATUS_PAUSED_FAULT
        else:
            self.status = STATUS_RUNNING
        self.view.update(
            room=room_eval, cycle=cycle, t_out=t_out, inputs_reason=reason, auth_note=auth_note,
            forecast_2h=forecast, boiler=boiler,
        )
        return self._finish(now, raised)

    def _shadow_update(
        self, inputs: CycleInputs, baseline: CycleResult, boiler: BoilerSnapshot,
    ) -> CycleResult | None:
        """只计算一次候选方案，是否送入原闸门由控制周期决定。"""
        now, room, t_out = inputs.now, inputs.room, baseline.t_out_eff
        try:
            th = self.store.data.get("thermal") or {}
            model = th.get("model")
            if not model:
                self.view["thermal"] = None
                return None
            p = tuple(float(model["params"][k]) for k in thermal.NAMES)
            duty = model.get("duty")
            heat = thermal.heat_now(boiler.hvac_mode if not boiler.stopped else None,
                                    str(boiler.preset) if boiler.preset else None, boiler.setpoint_readback,
                                    duty, boiler.burner_burning)
            weather = self._state(CONF_WEATHER)
            cloud = to_float(weather.attributes.get("cloud_coverage")) if weather else None
            state = th.get("state") or {}
            at = dt_util.parse_datetime(state["at"]) if state.get("at") else None
            if at is None or not timedelta(0) <= now - at <= timedelta(hours=2) or len(state.get("x") or []) != 3:
                x, at = (room, room, room), now
            else:
                x = tuple(state["x"])
                steps = int((now - at) / thermal.GRID_STEP)
                if steps:
                    x = thermal.advance(p, x, at, thermal.GRID_STEP * steps, room, heat, t_out, cloud)
                    at += thermal.GRID_STEP * steps
            policy = thermal.ThermalPolicy(p, x, t_out, thermal.expected_duty(duty, inputs.base_preset), now, cloud)
            candidate = run_cycle(inputs, self.control, self.params, self.schedule, self.param_version, policy)
            th["state"] = {"at": at.isoformat(), "x": [round(v, 4) for v in x]}
            self.view["thermal"] = {
                "plan": candidate.details,
                "selected": False,
                "decision": candidate.decision_summary(),
                "baseline": baseline.decision_summary(),
                "state": {"floor": round(x[0], 2), "room": round(x[1], 2), "mass": round(x[2], 2)},
                "model": model,
                "readiness": th.get("readiness"),
                "last_test": th.get("last_test"),
            }
            return candidate
        except (ArithmeticError, KeyError, TypeError, ValueError, IndexError, RuntimeError, AttributeError) as err:
            _LOGGER.exception("热模型影子预测更新失败")
            self.view["thermal"] = None
            self.disable_invalid_model(now, f"热模型计算失败：{err}")
            return None

    def _invalidate_observations(self) -> None:
        self.control.confirmed_min_since = None
        self.control.comfort_over_since = None
        self.control.eco_confirmed_since = None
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
        """FR-09：常规建议缺失超过 X-10 时，经闸门评估受限回退（45°C）。"""
        if not authorized or warming:
            return None
        timeout = timedelta(minutes=self.params["advice_timeout_min"])
        since = self._last_valid_advice_at or self._recovered_at
        if since is None or now - since < timeout:
            return None
        if not fallback_available(self.params):
            self._raise(raised, "fallback_unavailable", "需要异常回退，但 45°C 不在当前出水上下限内，回退不可用")
            return None
        return fallback_advice(now, self.param_version, reason, boiler.describe())

    @staticmethod
    def _advice_text(advice: Advice) -> str:
        r = advice.reason
        if advice.kind == "fallback":
            return f"异常回退建议：供暖开启，出水 {advice.flow_setpoint_c}°C（原因：{r.get('fallback_reason')}）"
        return (
            f"{mode_label_cn(r.get('mode'))}模式，目标 {r.get('target')}°C，室外 {r.get('t_out')}°C"
            f"（有效 {r.get('t_out_eff')}°C），室温 {r.get('room')}°C，积分 {r.get('integral')}，"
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
            recheck = "下发前复核：总控或手动模式已变化"
        elif advice.reason.get("strategy") == "thermal" and (
            not self.switch_on(SWITCH_MODEL) or self.model_blocker(dt_util.now())
        ):
            recheck = "下发前复核：热模型授权失效"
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

        params = self.params
        record_write(self.gate, now)
        self.context = Context()
        try:
            await self.hass.services.async_call("climate", service, data, blocking=True, context=self.context)
        except Exception as err:  # noqa: BLE001
            paused = record_outcome(self.gate, action, False, now, params)
            self.last_execution = ExecutionResult(
                advice.advice_id, ExecStatus.CALL_FAILED, now, action=action.describe(),
                old_flow=before.setpoint_readback, new_flow=action.value, old_mode=before.hvac_mode,
                error=str(err) or type(err).__name__,
            )
            msg = f"{action.describe()} 调用失败：{err}；不自动重试，至少等待 P-15 后按最新状态再评估"
            self._alert("exec_failed", msg, "exec")
            self._record(now, EVENT_EXECUTION, msg, {"result": self.last_execution.as_dict()})
            if paused:
                self._alert("writes_paused", "连续写入失败已达 X-12，已暂停自动写入；处理后请按「解除写入故障暂停」", "cycle")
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
        timeout = timedelta(minutes=params["feedback_timeout_min"])
        if self._pending_timer:
            self._pending_timer()
        self._pending_timer = async_call_later(self.hass, timeout + timedelta(seconds=1), self._pending_timeout)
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
        status = check_feedback(action, started, boiler, now,
                                timedelta(minutes=self.params["feedback_timeout_min"]))
        if status is FeedbackStatus.WAITING:
            return
        ok = status is FeedbackStatus.CONFIRMED
        paused = record_outcome(self.gate, action, ok, now, self.params)
        if self._pending_timer:
            self._pending_timer()
            self._pending_timer = None
        source = (self._readback_entity(boiler.preset) if action.kind is ActionKind.SET_FLOW
                  else self.entity(CONF_CLIMATE))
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
            prefix = "异常回退，" if pending.get("advice_kind") == "fallback" else ""
            text = (f"{prefix}{mode_label_cn(r.get('mode'))}模式，室外 {self._num(r.get('t_out'))}°C，"
                    f"室温 {self._num(r.get('room'))}°C，目标 {self._num(r.get('target'))}°C，"
                    f"积分 {r.get('integral', '—')}，{change}（参数 {self.param_version}，已回读确认）")
            self._record(now, EVENT_EXECUTION, text, {"result": self.last_execution.as_dict()})
        else:
            msg = f"{action.describe()} 回读超时，未确认执行；不自动重试，至少等待 P-15 后再评估"
            self._alert("exec_timeout", msg, "exec")
            if self.status == STATUS_RUNNING:
                self.status = STATUS_PAUSED_FAULT
            self._record(now, EVENT_EXECUTION, msg, {"result": self.last_execution.as_dict()})
        if paused:
            self._alert("writes_paused", "连续写入失败已达 X-12，已暂停自动写入；处理后请按「解除写入故障暂停」", "cycle")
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
            takeover=self.store.data.get("takeover") or {},
            last_analysis=self.store.data.get("last_analysis"),
        )
        self._dispatch()

    def exec_label(self) -> str | None:
        r = self.last_execution
        return EXEC_STATUS_LABELS[r.status] if r else None

    async def async_set_report_range(self, start: datetime | None, end: datetime | None) -> None:
        self.report_range = (start, end)
        await self._save(dt_util.now())
        self._refresh_view()
