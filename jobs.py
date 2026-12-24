"""耗时任务：初始校准（FR-17）、每日分析（FR-13）、报告生成（FR-18）。

历史查询走 Recorder executor，计算与文件读写走 executor；同一时间只运行一个任务。
"""

from __future__ import annotations

from bisect import bisect_left
from html import escape
import logging
import os
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from homeassistant.components.http.auth import async_sign_path
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.sun import get_astral_event_date
from homeassistant.util import dt as dt_util

from . import history
from .const import (
    ANALYSIS_DAYS,
    BURNER_BURNING_STATES,
    CONF_BURNER,
    CONF_CLIMATE,
    CONF_GAS,
    CONF_ECO_STAGE,
    CONF_BASE_PRESET,
    CONF_ILLUMINANCE,
    CONF_OUTDOOR_STOP,
    CONF_OUTDOOR,
    CONF_RETURN_PIPE,
    CONF_SETPOINT_ECO,
    CONF_SETPOINT_NORMAL,
    CONF_WEATHER,
    CONF_WINDOW,
    RINNAI_PRESETS,
    DOMAIN,
    ENTITY_KEYS,
    ENTITY_LABELS,
    EVENT_DAILY,
    EVENT_PARAMS,
    REPORT_DIR,
    REPORT_KEEP,
    REPORT_LINK_HOURS,
    REPORT_MAX_DAYS,
    REPORT_URL,
    SCHEDULE_DEFAULTS,
    SOURCE_ANALYSIS,
    SWITCH_ANALYSIS,
    SWITCH_MANUAL,
    SWITCH_MODEL,
    SWITCH_SEASON,
)
from .core.analysis import AnalysisInputs, TuningDecision, decide_tuning, summarize
from .core.calibration import CalibrationInputs, calibrate
from .core.gate import HVAC_HEAT, WRITABLE_PRESETS
from .core.params import param_label
from .core.recovery import season_id
from .core.report import ReportData, ReportSeries, render, sample_temperature_history
from .core.room import ROLE_CONTROL
from .core.series import Series
from .core import thermal

if TYPE_CHECKING:
    from .runtime import FloorHeatingRuntime

_LOGGER = logging.getLogger(__name__)

# 本集成实体的 unique_id 后缀，用于从 Recorder 读取自身决策历史
OWN_KEYS = {
    "target": "sensor",
    "scheduled_target": "sensor",
    "mode": "sensor",
    "integral": "sensor",
    "advised_flow": "sensor",
    "heat_demand": "binary_sensor",
    "window_frozen": "binary_sensor",
    "season": "switch",
    "manual": "switch",
    "home_today": "switch",
    "away_today": "switch",
}


def own_entity_ids(runtime: FloorHeatingRuntime) -> dict[str, str | None]:
    reg = er.async_get(runtime.hass)
    return {
        key: reg.async_get_entity_id(platform, DOMAIN, f"{runtime.entry.entry_id}_{key}")
        for key, platform in OWN_KEYS.items()
    }


def _room_series(runtime: FloorHeatingRuntime, states: dict, control_only: bool = True) -> dict[str, tuple[float, Series]]:
    return {
        c.entity_id: (c.weight, history.to_series(states.get(c.entity_id, [])))
        for c in runtime.room_configs
        if not control_only or (c.role == ROLE_CONTROL and c.weight > 0)
    }


def _series(states: dict, entity_id: str | None, attribute: str | None = None) -> Series:
    return history.to_series(states.get(entity_id, []), attribute) if entity_id else []


def _preset_series(states: dict, climate: str | None) -> Series:
    return [(t, RINNAI_PRESETS.get(value, value)) for t, value in _series(states, climate, "preset_mode")]


# ---------------------------------------------------------------- FR-17 初始校准

async def async_calibrate(runtime: FloorHeatingRuntime) -> None:
    if runtime._calibration_running:
        runtime._notify_once("takeover", "初始校准未启动", "已有校准任务正在运行")
        return
    runtime._calibration_running = True
    runtime._refresh_view()
    try:
        async with runtime._job_lock:
            await _calibrate(runtime)
    finally:
        runtime._calibration_running = False
        runtime._refresh_view()


async def _calibrate(runtime: FloorHeatingRuntime) -> None:
    now = dt_util.now()
    start, end = runtime.calibration_period()
    period = f"{start.isoformat()}~{end.isoformat()}" if start and end else None
    reasons: list[str] = []
    evidence: dict[str, Any] = {}
    suggested: dict[str, float] = {}
    try:
        if start is None or end is None:
            reasons.append("尚未选择手动采暖基线时段")
        else:
            if end > now:
                reasons.append("基线时段结束时间晚于当前时间")
            boiler = runtime.boiler_snapshot()
            if boiler.hvac_mode != HVAC_HEAT or boiler.preset not in WRITABLE_PRESETS:
                reasons.append("锅炉当前未确认处于普通或节能采暖模式，不擅自开炉")
            climate = runtime.entity(CONF_CLIMATE)
            normal = runtime.entity(CONF_SETPOINT_NORMAL)
            eco = runtime.entity(CONF_SETPOINT_ECO)
            ids = [c.entity_id for c in runtime.room_configs]
            ids += [e for e in (runtime.entity(CONF_OUTDOOR), runtime.entity(CONF_GAS),
                                normal, eco) if e]
            history_end = min(end, now)
            states = await history.async_states(runtime.hass, ids, start, history_end)
            if climate:
                states.update(await history.async_states(runtime.hass, [climate], start, history_end, attributes=True))
            inputs = CalibrationInputs(
                start=start,
                end=history_end,
                room_sensors=_room_series(runtime, states),
                outdoor=_series(states, runtime.entity(CONF_OUTDOOR)),
                gas=_series(states, runtime.entity(CONF_GAS)),
                hvac=_series(states, climate),
                preset=_preset_series(states, climate),
                normal_setpoint=_series(states, normal),
                eco_setpoint=_series(states, eco),
                raw_history_start=history.raw_history_start(runtime.hass, now),
            )
            result = await runtime.hass.async_add_executor_job(calibrate, inputs, runtime.params)
            reasons += result.reasons
            evidence = result.evidence
            suggested = result.params
    except Exception as err:  # noqa: BLE001
        _LOGGER.exception("初始校准失败")
        reasons.append(f"读取或计算失败：{err}")
    takeover = {
        "season_id": season_id(now),
        "period": period,
        "at": now.isoformat(),
        "evidence": evidence,
    }
    if reasons:
        takeover.update(status="failed", reasons=reasons)
        runtime.store.data["takeover"] = takeover
        msg = "未接管，继续手动供暖或补充数据。原因：\n- " + "\n- ".join(reasons)
        runtime._notify_once("takeover", "初始校准未通过", msg)
        runtime._record(now, EVENT_PARAMS, "初始校准未通过：" + "；".join(reasons), {"takeover": takeover})
    else:
        new = {**runtime.params, **suggested}
        errors = await runtime.async_apply_params(new, "calibration", f"初始校准，基线 {period}")
        if errors:
            takeover.update(status="failed", reasons=errors)
            runtime.store.data["takeover"] = takeover
            runtime._notify_once("takeover", "初始校准未通过", "参数校验失败：" + "；".join(errors))
        else:
            runtime.control.integral = 0.0
            takeover.update(status="active", reasons=[], params=suggested)
            runtime.store.data["takeover"] = takeover
            lines = [f"接管时间：{now:%Y-%m-%d %H:%M}", f"基线时段：{period}", f"参数版本：{runtime.param_version}"]
            lines += [f"{param_label(k)} = {v}" for k, v in suggested.items()]
            lines.append("P-05 斜率沿用当前值，未据几天数据拟合；积分从 0 开始。")
            if note := evidence.get("curve_base_note"):
                lines.append(note)
            if cov := evidence.get("coverage"):
                lines.append("覆盖率：" + "，".join(f"{k} {v:.0%}" for k, v in cov.items()))
            runtime._notify_once("takeover", "已自动接管", "\n".join(lines))
            runtime._record(now, EVENT_PARAMS, "初始校准通过，已接管：" + "；".join(lines), {"takeover": takeover})
    await runtime._save(now)
    runtime._refresh_view()


# ---------------------------------------------------------------- FR-13 每日分析

async def async_daily_analysis(runtime: FloorHeatingRuntime, scheduled: bool = False) -> dict[str, Any]:
    if runtime._job_lock.locked():
        return {"error": "已有分析或报告任务在运行"}
    async with runtime._job_lock:
        now = dt_util.now()
        try:
            result = await _daily_analysis(runtime, now)
        except Exception as err:  # noqa: BLE001
            _LOGGER.exception("每日分析失败")
            msg = f"每日分析失败，未产生调参：{err}"
            runtime._notify_once("analysis", "每日分析失败", msg)
            runtime._record(now, EVENT_DAILY, msg, {"error": str(err)})
            result = {"at": now.isoformat(), "error": str(err)}
        runtime.store.data["last_analysis"] = result
        try:
            await _thermal_shadow(runtime, now)
        except Exception as err:  # noqa: BLE001 - 影子预测失败不影响分析与调参
            _LOGGER.exception("热模型影子预测失败")
            runtime._record(now, EVENT_DAILY, f"热模型影子预测失败：{err}", {"thermal_error": str(err)})
            runtime.store.data.setdefault("thermal", {})["last_test"] = {"skipped": str(err)}
        runtime.disable_invalid_model(now)
        if scheduled:
            runtime.store.data["last_analysis_day"] = now.date().isoformat()
        await runtime._save(now)
        runtime._refresh_view()
        return result


def _excluded(runtime: FloorHeatingRuntime, start: datetime, end: datetime) -> list[tuple[datetime, datetime, str]]:
    out: list[tuple[datetime, datetime, str]] = []
    for ts in runtime.store.data.get("target_changes", []):
        at = dt_util.parse_datetime(ts)
        if at and at < end and at + timedelta(days=1) > start:
            out.append((at, at + timedelta(days=1), "目标变更过渡期"))
    return out


def _daylight(runtime: FloorHeatingRuntime, start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
    out = []
    day = start.date()
    while day <= end.date():
        rise = get_astral_event_date(runtime.hass, "sunrise", day)
        sset = get_astral_event_date(runtime.hass, "sunset", day)
        if rise and sset:
            out.append((rise, sset))
        day += timedelta(days=1)
    return out


async def _daily_analysis(runtime: FloorHeatingRuntime, now: datetime) -> dict[str, Any]:
    params = runtime.params
    end = dt_util.start_of_local_day(now)
    start = end - timedelta(days=ANALYSIS_DAYS)
    history_start = start - timedelta(days=1)
    own = own_entity_ids(runtime)
    ids = [c.entity_id for c in runtime.room_configs]
    climate = runtime.entity(CONF_CLIMATE)
    ids += [e for e in (runtime.entity(CONF_OUTDOOR), runtime.entity(CONF_GAS),
                        runtime.entity(CONF_BURNER), runtime.entity(CONF_ILLUMINANCE)) if e]
    ids += [e for e in own.values() if e]
    states = await history.async_states(runtime.hass, ids, history_start, end)
    if climate:
        states.update(await history.async_states(runtime.hass, [climate], history_start, end, attributes=True))
    inputs = AnalysisInputs(
        start=history_start,
        end=end,
        tz=dt_util.get_default_time_zone(),
        room_sensors=_room_series(runtime, states),
        outdoor=_series(states, runtime.entity(CONF_OUTDOOR)),
        gas=_series(states, runtime.entity(CONF_GAS)),
        scheduled_target=_series(states, own["scheduled_target"]),
        target=_series(states, own["target"]),
        mode=_series(states, own["mode"]),
        demand=_series(states, own["heat_demand"]),
        integral=_series(states, own["integral"]),
        freeze=_series(states, own["window_frozen"]),
        hvac=_series(states, climate),
        preset=_preset_series(states, climate) or None,
        burner=_series(states, runtime.entity(CONF_BURNER)) or None,
        illuminance=_series(states, runtime.entity(CONF_ILLUMINANCE)) or None,
        daylight=_daylight(runtime, history_start, end),
        excluded=_excluded(runtime, history_start, end),
    )
    summaries = await runtime.hass.async_add_executor_job(summarize, inputs, params)
    summaries = [s for s in summaries if s.day >= start.date().isoformat()]
    for s in summaries:
        d = s.as_dict()
        runtime.store.data.setdefault("daily", []).append(d)
        cov = "，".join(f"{k} {v:.0%}" for k, v in s.coverage.items())
        gpd = f"{s.gas_per_degree_day:.3f}" if s.gas_per_degree_day is not None else "不适用"
        floor = s.arrival_below_tolerance_minutes if s.arrival_below_tolerance_minutes is not None else "未知"
        full = s.full_target_late_minutes if s.full_target_late_minutes is not None else "未知"
        runtime._record(now, EVENT_DAILY,
                        f"{s.day} 汇总：燃气表差 {s.gas_m3} m³（含生活用气），度日 {s.degree_days}，"
                        f"m³/度日 {gpd}，最大过冲 {s.max_overshoot}°C，"
                        f"到点低于容差 {floor} 分钟，宽限后未达完整目标 {full} 分钟；"
                        f"历史按分析时 P-11={params['comfort_tolerance']}°C / P-12={params['arrival_grace']} 分钟重算，"
                        f"覆盖率 {cov}",
                        {"summary": d})
    daily = {d["day"]: d for d in runtime.store.data.get("daily", [])}
    runtime.store.data["daily"] = [daily[k] for k in sorted(daily)][-60:]

    ks = [k for s in summaries for k in s.cooling_k]
    if ks:
        ks.sort()
        runtime.store.data["cooling_k"] = ks[len(ks) // 2]

    cycle = runtime.view.get("cycle")
    decision = decide_tuning(summaries, params, cycle.t_out_eff if cycle else None, runtime.tuning_baseline())
    authorized, note = runtime.authorization(now)
    if not authorized:
        note = f"当前未接管（{note}）"
    elif not runtime.switch_on(SWITCH_SEASON) or runtime.switch_on(SWITCH_MANUAL):
        authorized, note = False, "采暖季总控关闭或已暂停自动控制"
    elif runtime.switch_on(SWITCH_MODEL):
        authorized, note = False, "热模型调控期间保留原策略参数"
    if not runtime.switch_on(SWITCH_ANALYSIS):
        authorized, note = False, "每日分析与自动调参开关已关闭"
    applied = False
    message: str
    if decision.key is None:
        message = f"每日分析未调参：{decision.skipped_reason}"
        if decision.evidence:
            message += "；依据：" + "；".join(decision.evidence)
        if decision.skipped_reason and ("覆盖率" in decision.skipped_reason or "累计上限" in decision.skipped_reason):
            runtime._notify_once("analysis", "每日分析跳过调参", message)
    else:
        change = f"{param_label(decision.key)} {decision.old} → {decision.new}"
        basis = f"依据：{decision.rule}；" + "；".join(decision.evidence)
        if not authorized:
            message = f"每日分析建议 {change}，但{note}，只记录不修改。{basis}"
        else:
            errors = await runtime.async_apply_params({**params, decision.key: decision.new}, SOURCE_ANALYSIS, basis)
            applied = not errors
            if applied:
                _absorb_integral(runtime, decision)
                message = f"每日分析已自动调整 {change}。{basis}。如不认可，可在选项中改回，改回的值将作为新的基准。"
                runtime._notify_once("analysis", "每日分析已自动调参", message)
            else:
                message = f"每日分析建议 {change}，但参数校验未通过（{'；'.join(errors)}），未修改。"
                runtime._notify_once("analysis", "每日分析调参未执行", message)
    runtime._record(now, EVENT_DAILY, message, {"decision": decision.as_dict(), "applied": applied})
    return {
        "at": now.isoformat(),
        "range": [start.isoformat(), end.isoformat()],
        "days": [s.as_dict() for s in summaries],
        "decision": decision.as_dict(),
        "applied": applied,
        "message": message,
    }


def _absorb_integral(runtime: FloorHeatingRuntime, decision: TuningDecision) -> None:
    """吸收积分时曲线升高多少，积分就扣减多少，避免出水跳变。"""
    change = decision.curve_delta_at.get("curve_change")
    if not decision.absorb or change is None:
        return
    limit = runtime.params["integral_limit"]
    runtime.control.integral = max(-limit, min(limit, runtime.control.integral - change))


# ---------------------------------------------------------------- FR-20 热模型影子预测

THERMAL_DAYS = 14
THERMAL_PROTOCOL = "origin_v3"
THERMAL_BACKFILL_DAYS = 7
THERMAL_KEEP = 60


def _thermal_days(data: thermal.ThermalData, days: list[tuple[str, int, int]],
                  previous: tuple[float, ...] | None) -> list[dict[str, Any]]:
    """按日期顺序逐日盲测，参数逐日接力；碰到边界的全量拟合不接力也不发布。"""
    out: list[dict[str, Any]] = []
    for day, ts, te in days:
        train = thermal.fit(data, ts, previous, prior=previous)
        test = thermal.blind_test(train, data, ts, te) if train else None
        full = thermal.fit(data, te, train.params if train else previous, prior=previous or (train.params if train else None))
        if train is None or test is None or full is None:
            out.append({"day": day, "skipped": "有效室温数据不足，无法拟合"})
            continue
        hits = thermal.bound_hits(full.params) if previous is not None else []
        if not hits:
            previous = full.params
        out.append({"day": day, "train": train, "test": test, "full": None if hits else full, "hits": hits})
    return out


async def _thermal_shadow(runtime: FloorHeatingRuntime, now: datetime) -> None:
    """用最近 14 天历史拟合，逐日盲测；新口径首次运行时回补最近 7 天中训练数据足够的日期（FR-20）。"""
    end = dt_util.start_of_local_day(now)
    test_from = end - timedelta(days=1)
    raw_start = history.raw_history_start(runtime.hass, now) + timedelta(hours=1)
    start = max(end - timedelta(days=THERMAL_DAYS), end - ((end - raw_start) // thermal.GRID_STEP) * thermal.GRID_STEP)
    until = end + ((now - end) // thermal.GRID_STEP) * thermal.GRID_STEP
    th: dict[str, Any] = runtime.store.data.setdefault("thermal", {})
    if th.get("protocol") != THERMAL_PROTOCOL:
        th["protocol"] = THERMAL_PROTOCOL
        th.pop("ready_notified", None)
        th["readiness"] = thermal.readiness([])
    day = test_from.date().isoformat()
    if until - end < timedelta(hours=max(thermal.HORIZONS_H)):
        # 尚无可评分日期不算分析失败，保留最近一次有效盲测，避免误关热模型调控
        if (th.get("last_test") or {}).get("protocol") != THERMAL_PROTOCOL:
            th["last_test"] = {"day": day, "skipped": "等待跨日预测的实测数据，06:00 后再评估"}
        return
    if test_from - start < thermal.MIN_TRAIN_POINTS * thermal.GRID_STEP:
        th["last_test"] = {"day": day, "skipped": "训练历史不足 3 天"}
        return
    done = {r.get("day") for r in th.get("tests", []) if r.get("protocol") == THERMAL_PROTOCOL}
    if day in done:
        return
    back = 1 if done else THERMAL_BACKFILL_DAYS
    candidates = [test_from - timedelta(days=k) for k in range(back - 1, -1, -1)]
    candidates = [d for d in candidates if d.date().isoformat() not in done]
    climate = runtime.entity(CONF_CLIMATE)
    normal, eco = runtime.entity(CONF_SETPOINT_NORMAL), runtime.entity(CONF_SETPOINT_ECO)
    burner = runtime.entity(CONF_BURNER)
    ids = [c.entity_id for c in runtime.room_configs]
    ids += [e for e in (runtime.entity(CONF_OUTDOOR), normal, eco, burner) if e]
    states = await history.async_states(runtime.hass, ids, start, until)
    weather = runtime.entity(CONF_WEATHER)
    if with_attributes := [e for e in (climate, weather) if e]:
        states.update(await history.async_states(runtime.hass, with_attributes, start, until, attributes=True))
    data = thermal.build_data(
        start, until, _room_series(runtime, states),
        _series(states, runtime.entity(CONF_OUTDOOR)),
        _series(states, climate), _preset_series(states, climate),
        _series(states, normal), _series(states, eco),
        _series(states, weather, "cloud_coverage") or None,
        burner=_series(states, burner) or None,
        burning_states=BURNER_BURNING_STATES,
    )
    if data is None:
        th["last_test"] = {"day": day, "skipped": "室外温度历史缺失"}
        return
    plans: list[tuple[str, int, int]] = []
    skipped: dict[str, str] = {}
    for d in candidates:
        key = d.date().isoformat()
        ts, te = bisect_left(data.times, d), bisect_left(data.times, d + timedelta(days=1))
        covered = sum(v is not None for v in data.room[ts:te]) / max(te - ts, 1)
        if sum(v is not None for v in data.room[:ts]) < thermal.MIN_TRAIN_POINTS:
            skipped[key] = "有效训练室温数据不足 3 天"
        elif covered < 0.8:
            skipped[key] = f"盲测日室温覆盖率 {covered:.0%} < 80%"
        else:
            plans.append((key, ts, te))
    if day in skipped:
        th["last_test"] = {"day": day, "skipped": skipped[day]}
    if not plans:
        return
    previous = None
    model = th.get("model")
    if (model and model.get("protocol") == THERMAL_PROTOCOL
            and (fitted_until := dt_util.parse_datetime(model["range"][1]))
            and fitted_until <= data.times[plans[0][1]]):
        previous = tuple(float(model["params"][k]) for k in thermal.NAMES)
    results = await runtime.hass.async_add_executor_job(_thermal_days, data, plans, previous)
    message = ""
    for res in results:
        rday = res["day"]
        if "skipped" in res:
            if rday == day:
                th["last_test"] = {"day": rday, "skipped": res["skipped"]}
            continue
        train, test, full = res["train"], res["test"], res["full"]
        record = {"day": rday, "protocol": THERMAL_PROTOCOL, "train": train.as_dict(), **test.as_dict()}
        if rday != day:
            record["backfill"] = True
        if res["hits"]:
            record["not_published"] = "全量拟合参数 " + "、".join(res["hits"]) + " 碰到边界，保留上一版模型"
        tests = [r for r in th.get("tests", []) if r.get("day") != rday] + [record]
        th["tests"] = tests[-THERMAL_KEEP:]
        th["last_test"] = record
        if rday == day and full is not None:
            state = await runtime.hass.async_add_executor_job(
                thermal.observe, full.params, full.x0, thermal.with_duty(data, full.duty))
            th["model"] = {**full.as_dict(), "protocol": THERMAL_PROTOCOL, "fitted_at": now.isoformat(),
                           "range": [data.times[0].isoformat(), end.isoformat()]}
            th["state"] = {"at": until.isoformat(), "x": [round(v, 4) for v in state]}
        ready = thermal.readiness([r for r in th["tests"] if r.get("protocol") == THERMAL_PROTOCOL])
        th["readiness"] = ready
        h4 = test.horizons[thermal.EVENT_HORIZON_H]
        message = (f"热模型影子预测 {rday}{'（回补）' if rday != day else ''} 盲测：4 小时预测 RMSE 模型 "
                   f"{h4['model_rmse']}°C / 「室温不变」{h4['persistence_rmse']}°C（{h4['n']} 个起点），"
                   f"停供后回温事件 {len(test.events)} 次；"
                   + ("已达标" if ready["ready"] else "未达标：" + "；".join(ready["reasons"]))
                   + (f"；{record['not_published']}" if res["hits"] else ""))
        runtime._record(now, EVENT_DAILY, message, {"thermal": record, "readiness": ready})
    ready = th["readiness"]
    if ready["ready"] and not th.get("ready_notified") and (th.get("last_test") or {}).get("day") == day:
        th["ready_notified"] = now.isoformat()
        runtime._notify_once(
            "thermal", "热模型影子预测已达标",
            message + "。不会自动切换；如需使用，请在集成中手动开启「热模型调控」。",
        )


# ---------------------------------------------------------------- FR-18 报告

REPORT_SERIES: tuple[tuple[str, str, str, str | None], ...] = (
    (CONF_OUTDOOR, "°C", "实测（原始状态变化）", None),
    (CONF_CLIMATE, "", "锅炉采暖模式（原始状态变化）", None),
    (CONF_SETPOINT_NORMAL, "°C", "设定值回读（普通模式）", None),
    (CONF_SETPOINT_ECO, "°C", "设定值回读（节能模式）", None),
    (CONF_BURNER, "", "锅炉燃烧状态（「燃烧中」计为采暖燃烧）", None),
    (CONF_RETURN_PIPE, "°C", "回水管壁温度（不代表水温）", None),
    (CONF_ILLUMINANCE, "lx", "照度（1000 lx 封顶，仅明暗标记）", None),
    (CONF_GAS, "m³", "累计值（含生活用气）", None),
    (CONF_WINDOW, "", "门窗状态", None),
)


async def async_generate_report(runtime: FloorHeatingRuntime, refresh_token_id: str | None = None) -> dict[str, Any]:
    now = dt_util.now()
    start, end = runtime.report_range
    error = None
    if start is None or end is None:
        error = "请先选择报告开始与结束时间"
    elif end <= start:
        error = "报告结束时间必须晚于开始时间"
    elif start >= now:
        error = "报告开始时间必须早于当前时间"
    elif end - start > timedelta(days=REPORT_MAX_DAYS):
        error = f"报告时间范围不能超过 {REPORT_MAX_DAYS} 天"
    elif runtime._job_lock.locked():
        error = "已有分析或报告任务在运行，请稍后再试"
    if error:
        runtime.report = {"status": "failed", "error": error, "at": now.isoformat()}
        runtime._refresh_view()
        return runtime.report

    async with runtime._job_lock:
        runtime.report = {"status": "generating", "at": now.isoformat()}
        runtime._refresh_view()
        try:
            end = min(end, now)
            report_id = uuid.uuid4().hex
            text = await _build_report(runtime, now, start, end)
            folder = Path(runtime.hass.config.path(REPORT_DIR))
            path = folder / f"{report_id}.md"
            size = await runtime.hass.async_add_executor_job(_write_report, folder, path, text)
            url = async_sign_path(
                runtime.hass, REPORT_URL.format(report_id=report_id),
                timedelta(hours=REPORT_LINK_HOURS),
                refresh_token_id=refresh_token_id, use_content_user=refresh_token_id is None,
            )
            runtime.report = {
                "status": "done", "id": report_id, "at": now.isoformat(), "size": size,
                "range": [start.isoformat(), end.isoformat()], "url": url,
                "url_expires": (now + timedelta(hours=REPORT_LINK_HOURS)).isoformat(),
            }
            prefix = f"报告范围 {start:%Y-%m-%d %H:%M} ~ {end:%Y-%m-%d %H:%M}，大小 {size // 1024 + 1} KB。\n\n"
            suffix = f"（链接 {REPORT_LINK_HOURS} 小时内有效）\n\n报告可能包含家庭作息和设备使用信息，分享前请审阅。"
            runtime._notify_once(
                "report", "报告已生成",
                f'{prefix}<a href="{escape(url, quote=True)}" target="_blank">下载报告</a>{suffix}',
                notify_message=f"{prefix}[下载报告]({url}){suffix}",
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.exception("生成报告失败")
            runtime.report = {"status": "failed", "error": f"生成报告失败：{err}", "at": now.isoformat()}
        await runtime._save(now)
        runtime._refresh_view()
        return runtime.report


def _write_report(folder: Path, path: Path, text: str) -> int:
    folder.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)
    reports = sorted(folder.glob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True)
    for old in reports[REPORT_KEEP:]:
        old.unlink(missing_ok=True)
    return path.stat().st_size


def _fmt(at: datetime) -> str:
    return dt_util.as_local(at).isoformat(timespec="seconds")


async def _build_report(runtime: FloorHeatingRuntime, now: datetime, start: datetime, end: datetime) -> str:
    notes: list[str] = []
    raw_start = history.raw_history_start(runtime.hass, now)
    if start < raw_start:
        notes.append(f"{_fmt(start)} ~ {_fmt(raw_start)} 早于原始状态历史保留期，该段只列出可获得的小时长期统计（聚合值）。")

    own = own_entity_ids(runtime)
    specs: list[tuple[str, str | None, str, str, bool]] = []
    for c in runtime.room_configs:
        role = "参与控制" if c.role == ROLE_CONTROL else "仅监测"
        specs.append((f"室温：{c.name}（{role}，权重 {c.weight}）", c.entity_id, "°C",
                      "实测（原始状态变化）", True))
    for key, unit, kind, _ in REPORT_SERIES:
        specs.append((ENTITY_LABELS[key], runtime.entity(key), unit, kind, key in (CONF_OUTDOOR, CONF_RETURN_PIPE)))
    own_labels = {
        "target": ("控制目标室温", "°C", "设定值（本集成计算）"),
        "scheduled_target": ("计划目标室温（不含预热）", "°C", "设定值（本集成计算）"),
        "mode": ("控制模式", "", "本集成状态"),
        "advised_flow": ("建议出水温度", "°C", "建议值（不等于已下发）"),
        "integral": ("积分值", "°C", "本集成状态"),
        "heat_demand": ("供暖需求", "", "本集成状态"),
        "window_frozen": ("开窗冻结", "", "本集成状态"),
        "season": ("采暖季总控", "", "本集成开关"),
        "manual": ("暂停自动控制", "", "本集成开关"),
        "home_today": ("今天在家", "", "本集成开关（零点自动关闭）"),
        "away_today": ("今天离家", "", "本集成开关（零点自动关闭，与今天在家互斥）"),
    }
    for key, (name, unit, kind) in own_labels.items():
        specs.append((name, own.get(key), unit, kind, False))

    ids = [s[1] for s in specs if s[1]]
    climate = runtime.entity(CONF_CLIMATE)
    states: dict[str, list] = {}
    try:
        states = await history.async_states(runtime.hass, ids, max(start, raw_start), end)
        if climate:
            with_attrs = await history.async_states(runtime.hass, [climate], max(start, raw_start), end, attributes=True)
            states[f"{climate}#attrs"] = with_attrs.get(climate, [])
    except Exception as err:  # noqa: BLE001
        notes.append(f"读取原始状态历史失败：{err}")

    stats: dict[str, list[dict[str, Any]]] = {}
    if start < raw_start:
        try:
            stats = await history.async_hourly_statistics(runtime.hass, ids, start, min(raw_start, end))
        except Exception as err:  # noqa: BLE001
            notes.append(f"读取长期统计失败：{err}")

    series: list[ReportSeries] = []
    for name, entity_id, unit, kind, sample_temperature in specs:
        if not entity_id:
            series.append(ReportSeries(name, None, unit, kind, note="未配置或实体未注册"))
            continue
        if entity_id in stats:
            rows = [
                (_fmt(dt_util.utc_from_timestamp(r["start"]) if isinstance(r["start"], int | float) else r["start"]),
                 r.get("mean"), r.get("min"), r.get("max"), r.get("state"))
                for r in stats[entity_id]
            ]
            series.append(ReportSeries(f"{name}（小时统计）", entity_id, unit, "长期统计聚合值（非原始状态）",
                                       rows, ("小时开始", "均值", "最小", "最大", "累计状态")))
        items = states.get(entity_id, [])
        samples = history.to_series(items)
        if sample_temperature:
            samples = sample_temperature_history(samples)
        rows = [(_fmt(at), value) for at, value in samples]
        note = None if items else "所选时段无可获得的状态记录（可能被 Recorder 排除、超出保留期或未运行）"
        if items and sample_temperature:
            note = "实测温度按原始状态变化抽样，相邻有效样本至少间隔 10 分钟；缺失及恢复状态单独保留，非均值。"
        series.append(ReportSeries(name, entity_id, unit, kind, rows, note=note))
    if climate and states.get(f"{climate}#attrs"):
        rows = [(_fmt(st.last_updated), st.state, st.attributes.get("preset_mode"), st.attributes.get("temperature"))
                for st in states[f"{climate}#attrs"]]
        series.append(ReportSeries(
            "锅炉 climate 属性", climate, "°C", "climate 状态与目标属性",
            rows, ("时间", "模式", "预设", "目标值"),
            note="林内 v1.0.9 目标值可能乐观更新，不能当作设备回读；以设定回读传感器为准。",
        ))

    events = [
        {"at": e["at"], "type": e["type"], "message": e.get("message", "")}
        for e in runtime.store.audit_between(start, end)
    ]
    if runtime.store.data["audit"]:
        first = datetime.fromisoformat(runtime.store.data["audit"][0]["at"])
        if first > start:
            notes.append(f"集成审计记录只保留约 10 天，{_fmt(first)} 之前的控制事件不可获得（可在 HA logbook 中查看仍保留的部分）。")
    daily = [d for d in runtime.store.data.get("daily", []) if start.date().isoformat() <= d["day"] <= end.date().isoformat()]

    cfg = runtime.cfg
    authorized, auth_note = runtime.authorization(now)
    data = ReportData(
        generated_at=now,
        start=start,
        end=end,
        timezone=str(dt_util.get_default_time_zone()),
        params=runtime.params,
        param_version=runtime.param_version,
        param_history=runtime.store.param_versions,
        schedule={k: cfg.get(k, v) for k, v in SCHEDULE_DEFAULTS.items()},
        sensors=[c.as_dict() for c in runtime.room_configs],
        entities={ENTITY_LABELS[k]: runtime.entity(k) for k in ENTITY_KEYS},
        safety={
            "出水安全范围、水力条件、下发与回读能力（Q-01 / Q-02 / Q-21，2026-12-03 用户核实）": True,
        },
        status={
            "运行状态": runtime.status,
            "自动控制授权": "是" if authorized else f"否（{auth_note}）",
            "滚动 24 小时写操作次数": len(runtime.gate.write_log),
            "写入暂停": "是" if runtime.gate.writes_paused else "否",
            "停供方式": "切户外模式" if runtime.stop_option(CONF_OUTDOOR_STOP) else "关闭采暖",
            "舒适过热节能阶段": "启用" if runtime.stop_option(CONF_ECO_STAGE) else "关闭",
            "基础预设": "节能" if runtime.stop_option(CONF_BASE_PRESET) == "energy_saving" else "普通",
            "当前积分": round(runtime.control.integral, 3),
            "掉温系数 k": runtime.store.data.get("cooling_k") or f"未估计（使用 X-18 回退值 {runtime.params['cooling_k_default']}）",
        },
        series=series,
        events=events,
        daily=daily,
        notes=notes,
    )
    return await runtime.hass.async_add_executor_job(render, data)


def report_path(hass, report_id: str) -> Path:
    return Path(hass.config.path(REPORT_DIR)) / f"{report_id}.md"
