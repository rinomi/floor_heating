"""耗时任务：每日运行汇总、60 天独立特征库归档、纯热模型拟合与验证、报告生成（v0.3）。

历史查询走 Recorder executor，计算与文件读写走 executor；同一时间只运行一个任务。
已移除 FR-17 手动初始校准、FR-13 旧曲线自动调参及 FR-19 照度逻辑。
"""

from __future__ import annotations

from html import escape
import logging
import os
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from homeassistant.components.http.auth import async_sign_path
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from . import history
from .const import (
    ANALYSIS_DAYS,
    BURNER_BURNING_STATES,
    CONF_BURNER,
    CONF_CLIMATE,
    CONF_GAS,
    CONF_OUTDOOR,
    CONF_OUTDOOR_STOP,
    CONF_RETURN_PIPE,
    CONF_SETPOINT_NORMAL,
    CONF_WEATHER,
    CONF_WINDOW,
    DOMAIN,
    ENTITY_KEYS,
    ENTITY_LABELS,
    EVENT_DAILY,
    REPORT_DIR,
    REPORT_KEEP,
    REPORT_LINK_HOURS,
    REPORT_MAX_DAYS,
    REPORT_URL,
    RINNAI_PRESETS,
    SCHEDULE_DEFAULTS,
    SWITCH_MODEL_UPDATE,
    SWITCH_SEASON,
)
from .core import thermal
from .core.analysis import AnalysisInputs, summarize
from .core.report import ReportData, ReportSeries, render, sample_temperature_history
from .core.room import ROLE_CONTROL
from .core.series import Series

if TYPE_CHECKING:
    from .runtime import FloorHeatingRuntime

_LOGGER = logging.getLogger(__name__)

THERMAL_KEEP = 60

OWN_KEYS = {
    "target": "sensor",
    "scheduled_target": "sensor",
    "mode": "sensor",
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


# ---------------------------------------------------------------- 首次启动自动建立模型

async def async_ensure_thermal_model(runtime: FloorHeatingRuntime) -> None:
    """启动恢复时若尚无有效 rc2_v1 模型，后台尝试利用 Recorder / 历史库建立首个模型。"""
    if runtime._valid_model() is not None or runtime._job_lock.locked():
        return
    async with runtime._job_lock:
        if runtime._valid_model() is not None:
            return
        now = dt_util.now()
        try:
            await _thermal_update(runtime, now, allow_update=True, score_yesterday=False)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("启动自动建立热模型失败：%s", err)
        await runtime._save(now)
        runtime._refresh_view()


async def async_rebuild_thermal_model(runtime: FloorHeatingRuntime) -> None:
    """控制室温传感器或权重变更后，按新口径重建 60 天特征库并重新拟合模型与观测器。"""
    async with runtime._job_lock:
        now = dt_util.now()
        try:
            msg = await _thermal_update(
                runtime, now, allow_update=True, score_yesterday=False, force_rebuild=True
            )
            runtime._record(now, EVENT_DAILY, f"控制传感器配置变更，已按新口径重建特征库：{msg}",
                            {"rebuild": True, "signature": runtime.room_sensor_signature()})
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("控制传感器变更后重建热模型失败：%s", err)
            runtime._record(now, EVENT_DAILY, f"控制传感器变更后重建热模型失败：{err}", {"error": str(err)})
        await runtime._save(now)
        runtime._refresh_view()
    await runtime.async_run_cycle()


# ---------------------------------------------------------------- 每日汇总与热模型更新（06:30）

async def async_daily_analysis(runtime: FloorHeatingRuntime, scheduled: bool = False) -> dict[str, Any]:
    if runtime._job_lock.locked():
        return {"error": "已有分析或报告任务在运行"}
    if scheduled and not runtime.switch_on(SWITCH_SEASON):
        now = dt_util.now()
        msg = "采暖季总控已关闭，跳过每日归档与模型更新"
        runtime.store.data.setdefault("thermal", {})["last_update"] = msg
        return {"at": now.isoformat(), "message": msg, "thermal": msg}
    async with runtime._job_lock:
        now = dt_util.now()
        try:
            result = await _daily_summary(runtime, now)
        except Exception as err:  # noqa: BLE001
            _LOGGER.exception("每日汇总失败")
            msg = f"每日汇总失败：{err}"
            runtime._notify_once("analysis", "每日分析失败", msg)
            runtime._record(now, EVENT_DAILY, msg, {"error": str(err)})
            result = {"at": now.isoformat(), "error": str(err)}

        try:
            allow_update = runtime.switch_on(SWITCH_MODEL_UPDATE) or runtime._valid_model() is None
            thermal_note = await _thermal_update(runtime, now, allow_update=allow_update, score_yesterday=True)
            if thermal_note:
                prev_msg = result.get("message") or ""
                result["message"] = f"{prev_msg}；{thermal_note}" if prev_msg else thermal_note
                result["thermal"] = thermal_note
        except Exception as err:  # noqa: BLE001
            _LOGGER.exception("热模型每日更新失败")
            msg = f"热模型每日更新失败（继续沿用上一版有效模型）：{err}"
            runtime._record(now, EVENT_DAILY, msg, {"thermal_error": str(err)})
            runtime.store.data.setdefault("thermal", {})["last_update"] = msg
            result["thermal_error"] = str(err)

        runtime.store.data["last_analysis"] = result
        if scheduled:
            runtime.store.data["last_analysis_day"] = now.date().isoformat()
        await runtime._save(now)
        runtime._refresh_view()
        return result


async def _daily_summary(runtime: FloorHeatingRuntime, now: datetime) -> dict[str, Any]:
    params = runtime.params
    end = dt_util.start_of_local_day(now)
    start = end - timedelta(days=ANALYSIS_DAYS)
    history_start = start - timedelta(days=1)
    own = own_entity_ids(runtime)
    ids = [c.entity_id for c in runtime.room_configs]
    climate = runtime.entity(CONF_CLIMATE)
    ids += [e for e in (runtime.entity(CONF_OUTDOOR), runtime.entity(CONF_GAS), runtime.entity(CONF_BURNER)) if e]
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
        freeze=_series(states, own["window_frozen"]),
        hvac=_series(states, climate),
        preset=_preset_series(states, climate) or None,
        burner=_series(states, runtime.entity(CONF_BURNER)) or None,
    )
    summaries = await runtime.hass.async_add_executor_job(summarize, inputs, params)
    summaries = [s for s in summaries if s.day >= start.date().isoformat()]
    for s in summaries:
        d = s.as_dict()
        runtime.store.data.setdefault("daily", []).append(d)
        cov = "，".join(f"{k} {v:.0%}" for k, v in s.coverage.items())
        gpd = f"{s.gas_per_degree_day:.3f}" if s.gas_per_degree_day is not None else "不适用"
        p95 = f"{s.comfort_p95_error:.2f}°C" if s.comfort_p95_error is not None else "未知"
        floor = s.arrival_below_tolerance_minutes if s.arrival_below_tolerance_minutes is not None else "未知"
        full = s.full_target_late_minutes if s.full_target_late_minutes is not None else "未知"
        runtime._record(
            now, EVENT_DAILY,
            f"{s.day} 汇总：舒适 P95 偏差 {p95}，最大过冲 {s.max_overshoot}°C，"
            f"到点低于容差 {floor} 分钟，宽限后未达完整目标 {full} 分钟；"
            f"燃气表差 {s.gas_m3} m³（含生活用气），度日 {s.degree_days}，m³/度日 {gpd}；覆盖率 {cov}",
            {"summary": d},
        )
    daily = {d["day"]: d for d in runtime.store.data.get("daily", [])}
    runtime.store.data["daily"] = [daily[k] for k in sorted(daily)][-THERMAL_KEEP:]
    msg = f"完成近 {len(summaries)} 日运行汇总" if summaries else "无完整日可汇总"
    return {
        "at": now.isoformat(),
        "range": [start.isoformat(), end.isoformat()],
        "days": [s.as_dict() for s in summaries],
        "message": msg,
    }


def _fit_and_validate(
    full_data: thermal.ThermalData,
    prev_params: tuple[float, ...] | None,
    prev_duty: dict[str, Any] | None,
) -> tuple[thermal.FitResult | None, thermal.ValidationOutcome]:
    valid_n = sum(1 for v in full_data.room if v is not None)
    if prev_params is not None and valid_n < thermal.MIN_UPDATE_POINTS:
        return None, thermal.ValidationOutcome(
            False,
            f"已有稳定模型，需累计至少 14 天有效数据再更新（当前 {valid_n / 288:.1f} 天）",
        )
    if not thermal.has_sufficient_heating(full_data):
        return None, thermal.ValidationOutcome(
            False,
            "训练样本有效供暖时长占比不足 5%，跳过更新以防参数失真",
        )
    fit_res = thermal.fit(
        full_data,
        start=prev_params,
        prior=prev_params,
        max_step_ratio=thermal.MAX_DAILY_STEP_RATIO if prev_params is not None else None,
    )
    if fit_res is None:
        return None, thermal.ValidationOutcome(False, "有效训练室温数据不足 3 天，无法拟合")
    outcome = thermal.validate_candidate(fit_res, prev_params, prev_duty, full_data)
    return fit_res, outcome


async def _thermal_update(
    runtime: FloorHeatingRuntime,
    now: datetime,
    *,
    allow_update: bool,
    score_yesterday: bool,
    force_rebuild: bool = False,
) -> str:
    """每日归档 60 天独立 5 分钟特征库、评分昨日计划预测、并在三道护栏保护下更新 2 状态 RC 模型。"""
    if not force_rebuild and not runtime.switch_on(SWITCH_SEASON):
        msg = "采暖季总控已关闭，跳过特征库归档与模型更新"
        runtime.store.data.setdefault("thermal", {})["last_update"] = msg
        return msg
    end = dt_util.start_of_local_day(now)
    until = end + ((now - end) // thermal.GRID_STEP) * thermal.GRID_STEP
    raw_start = history.raw_history_start(runtime.hass, now) + timedelta(hours=1)
    cur_sig = runtime.room_sensor_signature()
    existing_rows, stored_sig = await runtime.history_store.async_load()
    sig_mismatch = bool(existing_rows and stored_sig is not None and stored_sig != cur_sig)
    rebuilding = force_rebuild or sig_mismatch
    if rebuilding:
        existing_rows = []
        # 传感器口径切换后清空旧口径未评分计划，避免新旧口径错配打分
        runtime.store.data["plan_predictions"] = []
    # 首次无历史库或传感器口径重建时拉满 Recorder 保留期；日常增量仅拉最近 2 天补齐
    lookback = timedelta(days=14) if (rebuilding or not existing_rows) else timedelta(days=2)
    start = max(
        end - lookback,
        end - ((end - raw_start) // thermal.GRID_STEP) * thermal.GRID_STEP,
    )
    if start >= until:
        start = until - timedelta(days=1)

    climate = runtime.entity(CONF_CLIMATE)
    normal = runtime.entity(CONF_SETPOINT_NORMAL)
    burner = runtime.entity(CONF_BURNER)
    weather = runtime.entity(CONF_WEATHER)
    ids = [c.entity_id for c in runtime.room_configs]
    ids += [e for e in (runtime.entity(CONF_OUTDOOR), normal, burner) if e]
    states = await history.async_states(runtime.hass, ids, start, until)
    if with_attrs := [e for e in (climate, weather) if e]:
        states.update(await history.async_states(runtime.hass, with_attrs, start, until, attributes=True))

    recent_data = thermal.build_data(
        start, until,
        _room_series(runtime, states),
        _series(states, runtime.entity(CONF_OUTDOOR)),
        _series(states, climate),
        _preset_series(states, climate),
        _series(states, normal),
        cloud=(history.cloud_series(states.get(weather, [])) if weather else None) or None,
        burner=_series(states, burner) or None,
        burning_states=BURNER_BURNING_STATES,
    )

    th: dict[str, Any] = runtime.store.data.setdefault("thermal", {})
    if th.get("protocol") != thermal.PROTOCOL:
        th["protocol"] = thermal.PROTOCOL
        th["tests"] = []

    merged_rows = existing_rows
    if recent_data is not None:
        new_rows = thermal.pack_rows(recent_data)
        merged_rows = thermal.merge_history_rows(existing_rows, new_rows, now, thermal.HISTORY_KEEP_DAYS)
        if err := await runtime.history_store.async_save_rows(merged_rows, now, sensor_signature=cur_sig):
            runtime._alert("store_error", err, "store")
    elif rebuilding:
        if err := await runtime.history_store.async_save_rows([], now, sensor_signature=cur_sig):
            runtime._alert("store_error", err, "store")

    full_data = await runtime.hass.async_add_executor_job(
        thermal.unpack_rows, merged_rows,
    )
    if full_data is None:
        msg = "热模型特征历史为空，跳过更新"
        th["last_update"] = msg
        return msg

    # 1) 按新口径对昨日「决策计划 + 当刻预报」预测打分（需次日 06:00 后跨日实测齐全）
    yday = (end - timedelta(days=1)).date().isoformat()
    if score_yesterday and until - end >= timedelta(hours=max(thermal.HORIZONS_H)):
        preds = runtime.store.data.get("plan_predictions") or []
        scored = thermal.score_plan_predictions(preds, yday, full_data.times, full_data.room)
        if scored is not None:
            tests = [r for r in th.get("tests", []) if r.get("day") != yday] + [scored]
            th["tests"] = tests[-THERMAL_KEEP:]
            th["last_test"] = scored
            h4 = scored["horizons"]["4"]
            runtime._record(
                now, EVENT_DAILY,
                f"热模型 {yday} 在线计划评估：4h RMSE 模型 {h4['model_rmse']}°C / "
                f"「室温不变」{h4['persistence_rmse']}°C（{h4['n']} 个起点）",
                {"thermal_test": scored},
            )

    # 2) 若关闭了「每日自动更新模型」且已有有效模型（且非传感器口径重建），冻结参数不更新
    existing_model = None if rebuilding else runtime._valid_model()
    if not allow_update and existing_model is not None:
        msg = "已关闭「每日自动更新模型」，保留当前模型参数"
        th["last_update"] = msg
        return msg

    prev_params = (
        tuple(float(existing_model["params"][k]) for k in thermal.NAMES)
        if existing_model is not None
        else None
    )
    prev_duty = existing_model.get("duty") if existing_model is not None else None

    # 只用截至今日午夜前的历史训练（避免半天截断偏差），再用午夜至当前推进观测器
    train_end_idx = next((i for i, t in enumerate(full_data.times) if t >= end), len(full_data.times))
    train_slice = full_data.slice(train_end_idx) if train_end_idx >= thermal.MIN_TRAIN_POINTS else full_data

    fit_res, outcome = await runtime.hass.async_add_executor_job(
        _fit_and_validate, train_slice, prev_params, prev_duty
    )

    if fit_res is None or not outcome.accepted:
        msg = f"热模型未更新（保留上一版稳定模型）：{outcome.reason}"
        th["last_update"] = msg
        runtime._record(now, EVENT_DAILY, msg, {"thermal_rejected": outcome.reason})
        if existing_model is not None:
            runtime._notify_once("thermal_update", "热模型更新已跳过", msg)
        return msg

    # 护栏全部通过，发布新模型并推进观测器到当前时刻
    x_obs, d_obs = await runtime.hass.async_add_executor_job(
        thermal.observe, fit_res.params, fit_res.x0, thermal.with_duty(full_data, fit_res.duty)
    )
    th["model"] = {
        **fit_res.as_dict(),
        "protocol": thermal.PROTOCOL,
        "fitted_at": now.isoformat(),
        "history_days": round(len(merged_rows) / 288.0, 1),
        "range": [train_slice.times[0].isoformat(), train_slice.times[-1].isoformat()],
    }
    th["state"] = {
        "at": full_data.times[-1].isoformat(),
        "x": [round(x_obs[0], 4), round(x_obs[1], 4)],
        "d": round(d_obs, 5),
    }
    val_note = (
        f"（近 3 天验证 {outcome.val_rmse_new}°C vs 旧 {outcome.val_rmse_old}°C）"
        if outcome.val_rmse_new is not None and outcome.val_rmse_old is not None
        else ""
    )
    msg = (
        f"热模型已更新（{fit_res.points} 点，拟合 RMSE {fit_res.rmse:.3f}°C，"
        f"b2={fit_res.params[3]:.4f}，b3={fit_res.params[4]:.3f}）{val_note}"
    )
    th["last_update"] = msg
    runtime._record(now, EVENT_DAILY, msg, {"thermal_model": th["model"]})
    if existing_model is None:
        runtime._notify_once(
            "thermal_ready", "热模型已就绪",
            msg + "。保持「采暖季总控」开启并关闭「暂停自动控制」后即可由纯热模型自动调控。",
        )
    return msg


# ---------------------------------------------------------------- FR-18 报告

REPORT_SERIES: tuple[tuple[str, str, str, str | None], ...] = (
    (CONF_OUTDOOR, "°C", "实测（原始状态变化）", None),
    (CONF_CLIMATE, "", "锅炉采暖模式（原始状态变化）", None),
    (CONF_SETPOINT_NORMAL, "°C", "设定值回读（普通模式）", None),
    (CONF_BURNER, "", "锅炉燃烧状态（「燃烧中」计为采暖燃烧）", None),
    (CONF_RETURN_PIPE, "°C", "回水管壁温度（不代表水温）", None),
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
            note="林内 v1.0.9 目标值可能乐观更新，不能当作设备回读；以普通模式设定回读传感器为准。",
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
            "热模型授权": "是" if authorized else f"否（{auth_note}）",
            "每日自动更新模型": "开启" if runtime.switch_on(SWITCH_MODEL_UPDATE) else "关闭（参数已冻结）",
            "滚动 24 小时写操作次数": len(runtime.gate.write_log),
            "写入暂停": "是" if runtime.gate.writes_paused else "否",
            "停供方式": "切户外模式" if runtime.stop_option(CONF_OUTDOOR_STOP) else "关闭采暖",
            "供暖预设": "普通（固定）",
        },
        series=series,
        events=events,
        daily=daily,
        thermal=runtime.store.data.get("thermal") or {},
        notes=notes,
    )
    return await runtime.hass.async_add_executor_job(render, data)


def report_path(hass, report_id: str) -> Path:
    return Path(hass.config.path(REPORT_DIR)) / f"{report_id}.md"
