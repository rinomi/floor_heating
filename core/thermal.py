"""FR-20/21 新一代纯热模型引擎：2 状态灰箱 RC + 温和在线偏差补偿 + 12h 预报 + 统一滚动决策。

方法参照 Bacher & Madsen (2011) 的建筑热动态灰箱模型（doi:10.1016/j.enbuild.2011.02.005），
经本户实测对比精简为高可辨识度的 2 状态 RC 结构（地暖层 Tf、室温 Tr）配在线慢变偏差补偿 d：

    dTf = a1·h·(S − Tf) − a2·(Tf − Tr)
    dTr = b1·(Tf − Tr) − b2·(Tr − To) + b3·sol + d

- 5 个物理参数各自设有符合住宅地暖物理常识的独立边界，先验权重按有效样本量缩放；
- 每日更新设置三道护栏：物理范围校验、单日变幅封顶（1.5x）、近 3 天验证集不退步；
- 运行期使用 5 分钟精准累计燃烧占比更新观测器与偏差项 d（开窗或传感器变动时冻结 d）；
- 调控决策统一为 12 小时轻量滚动优化（Mini-MPC），直接接入 12 小时逐小时天气预报与林内写入/开停约束。
纯 Python 实现，不依赖 numpy。
"""

from __future__ import annotations

import math
import random
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any

from .models import Mode
from .series import GRID_STEP, grid, resample, to_float, to_text, weighted_room

DT = GRID_STEP.total_seconds() / 3600  # 5/60 h
PROTOCOL = "rc2_v1"

NAMES = ("a1", "a2", "b1", "b2", "b3")
# 独立物理边界（经本户实测验证，避免参数共线性与室外散热 b2 塌陷）
PARAM_BOUNDS: tuple[tuple[float, float], ...] = (
    (0.05, 2.0),    # a1: 地暖层加热速率
    (0.03, 1.5),    # a2: 地暖层向室内传热速率
    (0.01, 0.5),    # b1: 室温受地暖层影响系数
    (0.008, 0.12),  # b2: 室内向室外散热系数（15°C 温差下自然降温 0.12~1.8°C/h）
    (1e-4, 1.0),    # b3: 上午晴天日照得热速率 (°C/h)
)
DEFAULT_PARAMS: tuple[float, ...] = (0.40, 0.20, 0.05, 0.020, 0.10)
STATE_MIN, STATE_MAX = 5.0, 60.0

# 温和在线偏差观测器参数（经实测敏感性扫描与 6 天闭环仿真验证）
OBS_GAIN_ROOM = 0.30
OBS_GAIN_D = 0.015       # °C/h per °C error per 5-min step
D_LEAK = 0.01            # 温和防漂移泄漏（每 5 分钟乘 0.99）
D_LIMIT = 0.35           # °C/h 物理限幅
TAU_D_HOURS = 3.0        # 预测未来时偏差的指数衰减时间常数（小时）

# 拟合与更新三道护栏
PRIOR_SCALE = 1.5        # prior_w = PRIOR_SCALE * sqrt(n_obs / 288)
MAX_DAILY_STEP_RATIO = 1.5
VAL_DAYS = 3
VAL_MAX_REGRESSION_C = 0.03

HORIZONS_H = (2, 4, 6)
ORIGIN_STEP = 6          # 每 30 分钟一个评估起点
HEAT_PRESETS = ("normal", "energy_saving")
SUN_HOURS = range(7, 11)  # 朝东采光受晒本地时段
CLEAR_CLOUD_MAX = 30.0
BURNING_STATES = ("Burning", "燃烧中", "32")
DUTY_MODE_MIN_POINTS = 36
MIN_TRAIN_POINTS = timedelta(days=3) // GRID_STEP
MIN_UPDATE_POINTS = timedelta(days=14) // GRID_STEP
MIN_HEAT_FRACTION = 0.05
HISTORY_KEEP_DAYS = 60
PLAN_HORIZON_STEPS = 144  # 12 小时 (144 × 5min)
EARLY_STOP_MAX_STEPS = 9  # 睡前/离家前提前停供滑行上限：45 分钟 (9 × 5min)
EARLY_STOP_STEP_STRIDE = 3  # 提前停供候选步长：15 分钟 (3 × 5min)
WAIT_SLOT_MINUTES = 15  # 延迟启动候选对齐至固定时钟整刻钟 (:00/:15/:30/:45)
SWITCH_BASE_COST = 0.08  # 单次启停切换基础代价（视野内任意时刻均公平计入）
IMMEDIATE_SWITCH_HYSTERESIS = 0.005  # 立刻切换的极小防抖滞回
WRITE_LOCK_SWITCH_COST = 0.50  # 写限频锁定期内立刻切换的高惩罚

# 当逐小时预报缺少 cloud_coverage 时的天气状况映射（%）
CONDITION_CLOUD_MAP: dict[str, float] = {
    "sunny": 5.0,
    "clear-night": 5.0,
    "partlycloudy": 35.0,
    "windy": 40.0,
    "cloudy": 80.0,
    "windy-variant": 80.0,
    "fog": 85.0,
    "rainy": 95.0,
    "pouring": 100.0,
    "snowy": 95.0,
    "snowy-rainy": 95.0,
    "hail": 95.0,
    "lightning": 95.0,
    "lightning-rainy": 100.0,
}


@dataclass
class ThermalData:
    times: list[datetime]
    room: list[float | None]
    heat: list[float]
    setpoint: list[float]
    t_out: list[float]
    sol: list[float]
    demand: list[float] | None = None
    burner: bool = False
    imputed: list[bool] | None = None
    mode: list[str | None] | None = None
    cloud: list[float | None] | None = None

    def __post_init__(self) -> None:
        if self.demand is None:
            self.demand = list(self.heat)
        if self.mode is None:
            self.mode = [None] * len(self.heat)
        if self.cloud is None:
            self.cloud = [None] * len(self.heat)

    def slice(self, end: int) -> ThermalData:
        """返回前 end 个时间步的浅切片副本。"""
        return ThermalData(
            self.times[:end],
            self.room[:end],
            self.heat[:end],
            self.setpoint[:end],
            self.t_out[:end],
            self.sol[:end],
            self.demand[:end] if self.demand is not None else None,
            self.burner,
            self.imputed[:end] if self.imputed is not None else None,
            self.mode[:end] if self.mode is not None else None,
            self.cloud[:end] if self.cloud is not None else None,
        )


def has_sufficient_heating(
    data: ThermalData,
    min_fraction: float = MIN_HEAT_FRACTION,
) -> bool:
    """检查有效室温样本中的供暖时长占比是否达到门槛，避免用纯未供暖数据拟合加热参数。"""
    src = data.demand if data.demand is not None else data.heat
    n_valid = 0
    n_heat = 0
    for i, rm in enumerate(data.room):
        if rm is None:
            continue
        n_valid += 1
        if src[i] > 0:
            n_heat += 1
    return n_valid > 0 and (n_heat / n_valid) >= min_fraction


@dataclass
class FitResult:
    params: tuple[float, ...]
    x0: tuple[float, float]
    rmse: float
    points: int
    duty: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "params": {k: round(v, 5) for k, v in zip(NAMES, self.params)},
            "rmse": round(self.rmse, 3),
            "points": self.points,
        }
        if self.duty is not None:
            out["duty"] = self.duty
        return out


@dataclass
class ValidationOutcome:
    accepted: bool
    reason: str
    val_rmse_new: float | None = None
    val_rmse_old: float | None = None


# ---------------------------------------------------------------- 数据准备与 60 天紧凑归档

def _fill(values: Sequence[float | None], default: float | None = None) -> list[float | None]:
    out: list[float | None] = []
    last = default
    for v in values:
        if v is not None:
            last = v
        out.append(last)
    return out


def burn_fraction_interval(
    samples: Sequence[tuple[datetime, bool | None]],
    start: datetime,
    end: datetime,
) -> float | None:
    """计算 [start, end) 区间内布尔状态为 True 的时长占已知时长的比例；已知不足一半返回 None。"""
    if end <= start or not samples:
        return None
    # 二分定位 start 前最后一条记录，确保 60 天历史批量构建仍为 O((N+M) log M)
    lo, hi = 0, len(samples)
    while lo < hi:
        mid = (lo + hi) // 2
        if samples[mid][0] <= start:
            lo = mid + 1
        else:
            hi = mid
    j = lo
    current: bool | None = samples[j - 1][1] if j > 0 else None
    known = on = 0.0
    cursor = start
    while True:
        nxt = samples[j][0] if j < len(samples) and samples[j][0] < end else end
        span = (nxt - cursor).total_seconds()
        if span > 0 and current is not None:
            known += span
            if current:
                on += span
        if nxt >= end:
            break
        cursor, current = nxt, samples[j][1]
        j += 1
    total = (end - start).total_seconds()
    return on / known if known >= total / 2 else None


def _burn_fraction(series: Sequence, points: Sequence[datetime], states: Sequence[str]) -> list[float | None]:
    """每个 5 分钟格内采暖燃烧时间占已知时间的比例；已知时间不足半格为 None。"""
    samples = [
        (t, None if (txt := to_text(v)) is None else (txt in states))
        for t, v in series
    ]
    return [burn_fraction_interval(samples, t0, t0 + GRID_STEP) for t0 in points]


def _known_duty(data: ThermalData) -> list[float | None]:
    imputed = data.imputed or [False] * len(data.heat)
    return [None if m else v for v, m in zip(data.heat, imputed)]


def _duty_table(
    demand: Sequence[float],
    duty: Sequence[float | None],
    mode: Sequence[str | None],
    end: int,
) -> dict[str, Any] | None:
    modes: dict[str, list[float]] = {}
    values: list[float] = []
    for i in range(min(end, len(demand))):
        v = duty[i]
        if demand[i] and v is not None:
            values.append(v)
            if (m := mode[i]) is not None:
                modes.setdefault(m, []).append(v)
    if not values:
        return None
    return {
        "mean": round(sum(values) / len(values), 3),
        "modes": {k: round(sum(v) / len(v), 3) for k, v in sorted(modes.items()) if len(v) >= DUTY_MODE_MIN_POINTS},
    }


def duty_table(data: ThermalData, end: int | None = None) -> dict[str, Any] | None:
    if not data.burner:
        return None
    return _duty_table(data.demand, _known_duty(data), data.mode, len(data.heat) if end is None else end)  # type: ignore[arg-type]


def with_duty(data: ThermalData, table: dict[str, Any] | None) -> ThermalData:
    if not data.burner or not data.imputed or not any(data.imputed):
        return data
    heat = [
        expected_duty(table, mode) if m and on else h
        for h, m, on, mode in zip(data.heat, data.imputed, data.demand, data.mode)  # type: ignore[arg-type]
    ]
    return replace(data, heat=heat)


def expected_duty(table: dict[str, Any] | None, mode: str | None = "normal") -> float:
    if not table:
        return 1.0
    return float((table.get("modes") or {}).get(mode, table["mean"]))


def sunlit(at: datetime, cloud: float | None) -> float:
    """日照标志：本地 07:00~11:00 且云量 ≤ 30% 时为 1，云量缺失按 0。"""
    return 1.0 if cloud is not None and at.hour in SUN_HOURS and cloud <= CLEAR_CLOUD_MAX else 0.0


def sun_forecast(now: datetime | None, cloud: float | None, steps: int) -> list[float]:
    if now is None:
        return [0.0] * steps
    return [sunlit(now + GRID_STEP * k, cloud) for k in range(steps)]


def forecast_cloud_value(item: dict[str, Any]) -> float | None:
    """从逐小时天气预报条目提取云量百分比；缺少数值时按 condition 映射。"""
    for key in ("native_cloud_coverage", "cloud_coverage", "cloud"):
        val = to_float(item.get(key))
        if val is not None and 0.0 <= val <= 100.0:
            return val
    cond = to_text(item.get("condition"))
    if cond:
        return CONDITION_CLOUD_MAP.get(cond.lower())
    return None


def build_forecast_sequences(
    now: datetime,
    current_t_out: float,
    current_cloud: float | None,
    hourly_items: Sequence[dict[str, Any]] | None,
    steps: int = PLAN_HORIZON_STEPS,
    *,
    t_min: float = -30.0,
    t_max: float = 45.0,
) -> tuple[list[float], list[float]]:
    """把当前值与 12~24 小时逐小时预报线性插值为 5 分钟温度序列和日照标志序列。

    预报缺失或越界时原地退化为保持当前室外温度和云量不变。
    """
    temp_pts: list[tuple[float, float]] = [(0.0, current_t_out)]
    cloud_pts: list[tuple[float, float]] = []
    if current_cloud is not None:
        cloud_pts.append((0.0, current_cloud))

    for item in hourly_items or ():
        raw_dt = item.get("datetime")
        if not raw_dt:
            continue
        try:
            at = datetime.fromisoformat(str(raw_dt).replace("Z", "+00:00"))
        except ValueError:
            continue
        if at.tzinfo is None and now.tzinfo is not None:
            at = at.replace(tzinfo=now.tzinfo)
        elif at.tzinfo is not None and now.tzinfo is None:
            at = at.replace(tzinfo=None)
        delta_h = (at - now).total_seconds() / 3600.0
        if delta_h <= 0.0 or delta_h > (steps * DT + 2.0):
            continue
        temp = to_float(item.get("temperature"))
        if temp is not None and t_min <= temp <= t_max:
            temp_pts.append((delta_h, temp))
        cl = forecast_cloud_value(item)
        if cl is not None:
            cloud_pts.append((delta_h, cl))

    temp_pts.sort(key=lambda x: x[0])
    cloud_pts.sort(key=lambda x: x[0])

    def interp(pts: list[tuple[float, float]], h: float) -> float | None:
        if not pts:
            return None
        if h <= pts[0][0]:
            return pts[0][1]
        for j in range(1, len(pts)):
            if h <= pts[j][0]:
                h0, v0 = pts[j - 1]
                h1, v1 = pts[j]
                if h1 <= h0:
                    return v1
                return v0 + (v1 - v0) * (h - h0) / (h1 - h0)
        return pts[-1][1]

    t_seq: list[float] = []
    s_seq: list[float] = []
    for k in range(steps):
        h = k * DT
        t_val = interp(temp_pts, h)
        c_val = interp(cloud_pts, h)
        t_seq.append(current_t_out if t_val is None else t_val)
        s_seq.append(sunlit(now + GRID_STEP * k, c_val))
    return t_seq, s_seq


def _clean_sensor_spikes(
    values: Sequence[float | None],
    *,
    step_limit: float = 1.2,
    median_dev: float = 1.2,
    half_win: int = 24,
) -> list[float | None]:
    """剔除单传感器装电池/手握等瞬时非物理尖峰，避免污染热模型拟合。

    1) 相邻 5 分钟跳变超 step_limit 的点标记为异常；
    2) 相对前后 ±2h 滑动中位数偏离超 median_dev 的瞬态尖峰标记为异常。
    """
    n = len(values)
    out = list(values)
    bad = [False] * n
    prev_v: float | None = None
    for i, v in enumerate(out):
        if v is None:
            continue
        if prev_v is not None and abs(v - prev_v) > step_limit:
            bad[i] = True
            # 若下一步未回到旧水平，保持 prev_v 不被尖峰带偏
            continue
        prev_v = v

    for i, v in enumerate(out):
        if v is None or bad[i]:
            continue
        lo = max(0, i - half_win)
        hi = min(n, i + half_win + 1)
        neigh = [out[j] for j in range(lo, hi) if out[j] is not None and not bad[j]]
        if len(neigh) >= 6:
            neigh.sort()
            med = neigh[len(neigh) // 2]
            if abs(v - med) > median_dev:
                bad[i] = True

    return [None if b else v for v, b in zip(out, bad)]


def build_data(
    start: datetime,
    end: datetime,
    room_sensors: dict[str, tuple[float, Sequence]],
    outdoor: Sequence,
    hvac: Sequence,
    preset: Sequence,
    normal_setpoint: Sequence,
    cloud: Sequence | None = None,
    burner: Sequence | None = None,
    burning_states: Sequence[str] = BURNING_STATES,
) -> ThermalData | None:
    """把 HA 状态变化序列整理为 5 分钟网格；缺少室外温度时返回 None。"""
    points = grid(start, end)
    if not points:
        return None
    room = weighted_room(
        {
            eid: (w, _clean_sensor_spikes(resample(s, points)))
            for eid, (w, s) in room_sensors.items()
        },
        len(points),
    )
    t_out = _fill(resample(outdoor, points))
    first = next((i for i, v in enumerate(t_out) if v is not None), None)
    if first is None:
        return None
    hv = resample(hvac, points, to_text)
    pr = resample(preset, points, to_text)
    normal = _fill(resample(normal_setpoint, points))
    clouds = resample(cloud or [], points)
    duty = _burn_fraction(burner, points, burning_states) if burner else None
    use_burner = duty is not None and any(v is not None for v in duty[first:])
    demand, setpoint, mode = [], [], []
    last = 0.0
    on_prev, s_prev, m_prev = False, None, None
    for i in range(len(points)):
        if hv[i] is None:
            on, s, m = on_prev, s_prev, m_prev
        else:
            on = hv[i] == "heat" and pr[i] in HEAT_PRESETS
            s = normal[i] if on else None
            if s is None:
                on = False
            m = pr[i] if on else None
        if on:
            last = float(s)  # type: ignore[arg-type]
        on_prev, s_prev, m_prev = on, s, m
        demand.append(1.0 if on else 0.0)
        mode.append(m)
        setpoint.append(float(s) if on else (last if use_burner else 0.0))
    sol = [sunlit(t, c) for t, c in zip(points, clouds)]
    t_out_f = [v for v in t_out[first:] if v is not None]
    if use_burner:
        assert duty is not None
        d, dm = duty[first:], demand[first:]
        table = _duty_table(dm, d, mode[first:], len(d))
        heat = [
            v if v is not None else (expected_duty(table, m) if on else 0.0)
            for v, on, m in zip(d, dm, mode[first:])
        ]
        imputed = [v is None for v in d]
    else:
        heat = demand[first:]
        imputed = None
    return ThermalData(
        points[first:], room[first:], heat, setpoint[first:], t_out_f, sol[first:],
        demand[first:], use_burner, imputed, mode[first:], clouds[first:],
    )


def pack_rows(data: ThermalData) -> list[list[Any]]:
    """将 ThermalData 打包为紧凑行列表，供独立 60 天历史文件存储。

    每行: [iso_ts, room, t_out, demand, heat, setpoint, cloud, mode, imputed_int]
    """
    demand = data.demand or data.heat
    imputed = data.imputed or [False] * len(data.heat)
    modes = data.mode or [None] * len(data.heat)
    clouds = data.cloud or [None] * len(data.heat)
    rows: list[list[Any]] = []
    for i, t in enumerate(data.times):
        rows.append([
            t.isoformat(timespec="minutes"),
            round(data.room[i], 3) if data.room[i] is not None else None,
            round(data.t_out[i], 2),
            1 if demand[i] > 0 else 0,
            round(data.heat[i], 3),
            round(data.setpoint[i], 1),
            round(clouds[i], 1) if clouds[i] is not None else None,
            modes[i],
            1 if imputed[i] else 0,
        ])
    return rows


def merge_history_rows(
    existing: Sequence[Sequence[Any]],
    new_rows: Sequence[Sequence[Any]],
    now: datetime,
    keep_days: int = HISTORY_KEEP_DAYS,
) -> list[list[Any]]:
    """按解析后的时间戳去重合并并裁剪至最近 keep_days 天（全 5 分钟粒度）。"""
    cutoff = now - timedelta(days=keep_days)
    by_dt: dict[datetime, list[Any]] = {}
    for src in (existing, new_rows):
        for row in src:
            if not row or not isinstance(row[0], str):
                continue
            try:
                at = datetime.fromisoformat(row[0])
            except ValueError:
                continue
            if at.tzinfo is None and now.tzinfo is not None:
                at = at.replace(tzinfo=now.tzinfo)
            elif at.tzinfo is not None and now.tzinfo is None:
                at = at.replace(tzinfo=None)
            if at >= cutoff:
                by_dt[at] = list(row)
    return [by_dt[k] for k in sorted(by_dt)]


def unpack_rows(rows: Sequence[Sequence[Any]], *, use_burner: bool = True) -> ThermalData | None:
    """将紧凑历史行还原为连续 5 分钟 ThermalData（缺失时间戳保持为室温 None）。"""
    if not rows:
        return None
    parsed: list[tuple[datetime, Sequence[Any]]] = []
    for row in rows:
        try:
            parsed.append((datetime.fromisoformat(str(row[0])), row))
        except (ValueError, IndexError):
            continue
    if not parsed:
        return None
    parsed.sort(key=lambda x: x[0])
    by_t = {t: row for t, row in parsed}
    points = grid(parsed[0][0], parsed[-1][0] + GRID_STEP)
    room: list[float | None] = []
    t_out: list[float] = []
    demand: list[float] = []
    heat: list[float] = []
    setpoint: list[float] = []
    cloud: list[float | None] = []
    mode: list[str | None] = []
    imputed: list[bool] = []
    last_to = float(parsed[0][1][2])
    last_sp = float(parsed[0][1][5])
    has_burner_known = False
    for pt in points:
        row = by_t.get(pt)
        if row is None:
            room.append(None)
            t_out.append(last_to)
            demand.append(0.0)
            heat.append(0.0)
            setpoint.append(last_sp)
            cloud.append(None)
            mode.append(None)
            imputed.append(True)
        else:
            r = float(row[1]) if row[1] is not None else None
            to = float(row[2])
            dm = float(row[3])
            ht = float(row[4])
            sp = float(row[5])
            cl = float(row[6]) if len(row) > 6 and row[6] is not None else None
            md = str(row[7]) if len(row) > 7 and row[7] is not None else None
            imp = bool(row[8]) if len(row) > 8 else False
            if not imp and dm > 0:
                has_burner_known = True
            last_to, last_sp = to, sp
            room.append(r)
            t_out.append(to)
            demand.append(dm)
            heat.append(ht)
            setpoint.append(sp)
            cloud.append(cl)
            mode.append(md)
            imputed.append(imp)
    sol = [sunlit(t, c) for t, c in zip(points, cloud)]
    burner = use_burner and has_burner_known
    return ThermalData(
        points, room, heat if burner else list(demand), setpoint, t_out, sol,
        demand, burner, imputed if burner else None, mode, cloud,
    )


# ---------------------------------------------------------------- 2 状态 RC 物理模型与观测器

def step(
    p: Sequence[float],
    x: Sequence[float],
    h: float,
    s: float,
    to: float,
    sol: float,
    d: float = 0.0,
) -> tuple[float, float]:
    a1, a2, b1, b2, b3 = p
    tf, tr = x[0], x[1]
    dtf = a1 * h * (s - tf) - a2 * (tf - tr)
    dtr = b1 * (tf - tr) - b2 * (tr - to) + b3 * sol + d
    return tf + dtf * DT, tr + dtr * DT


def simulate(
    p: Sequence[float],
    x0: Sequence[float],
    data: ThermalData,
    i0: int = 0,
    i1: int | None = None,
) -> list[float]:
    """从 i0 开始自由仿真，返回每个点（更新前）的室温。"""
    a1, a2, b1, b2, b3 = p
    tf, tr = x0[0], x0[1]
    H, S, TO, SOL = data.heat, data.setpoint, data.t_out, data.sol
    out = []
    for i in range(i0, len(H) if i1 is None else i1):
        out.append(tr)
        dtf = a1 * H[i] * (S[i] - tf) - a2 * (tf - tr)
        dtr = b1 * (tf - tr) - b2 * (tr - TO[i]) + b3 * SOL[i]
        tf += dtf * DT
        tr += dtr * DT
    return out


def correct_observer(
    x: Sequence[float],
    d: float,
    room: float | None,
    *,
    frozen: bool = False,
) -> tuple[tuple[float, float], float]:
    """温和无静差观测器校正：frozen=True（开窗/传感器变动）时冻结偏差项 d。"""
    tf, tr = float(x[0]), float(x[1])
    if room is None:
        return (tf, tr), d
    e = room - tr
    tr_new = tr + OBS_GAIN_ROOM * e
    if frozen:
        return (tf, tr_new), d
    d_new = (1.0 - D_LEAK) * d + OBS_GAIN_D * e
    d_new = max(-D_LIMIT, min(D_LIMIT, d_new))
    return (tf, tr_new), d_new


def _room_jump(room: Sequence[float | None], i: int) -> bool:
    """历史回放用：10 分钟（2 格）室温跳变超 0.5°C 视为疑似开窗/关窗，临时冻结 d。"""
    return i >= 2 and room[i] is not None and room[i - 2] is not None and abs(room[i] - room[i - 2]) > 0.5


def observe(
    p: Sequence[float],
    x0: Sequence[float],
    data: ThermalData,
    i1: int | None = None,
) -> tuple[tuple[float, float], float]:
    """在历史数据上推进观测器，返回最终 ((Tf, Tr), d)。"""
    x: tuple[float, float] = (float(x0[0]), float(x0[1]))
    d = 0.0
    n = len(data.heat) if i1 is None else min(i1, len(data.heat))
    freeze_until = -1
    for i in range(n):
        if _room_jump(data.room, i):
            freeze_until = i + 6
        x, d = correct_observer(x, d, data.room[i], frozen=(i <= freeze_until))
        x = step(p, x, data.heat[i], data.setpoint[i], data.t_out[i], data.sol[i], d)
    return x, d


def initial_room(data: ThermalData) -> float | None:
    return next((v for v in data.room if v is not None), None)


# ---------------------------------------------------------------- 拟合（独立物理边界 + 缩放先验 + 单日变幅限制）

def _solve(a: list[list[float]], b: list[float]) -> list[float] | None:
    n = len(b)
    m = [row[:] + [b[i]] for i, row in enumerate(a)]
    for c in range(n):
        piv = max(range(c, n), key=lambda r: abs(m[r][c]))
        if abs(m[piv][c]) < 1e-15:
            return None
        m[c], m[piv] = m[piv], m[c]
        for r in range(c + 1, n):
            f = m[r][c] / m[c][c]
            if f:
                for k in range(c, n + 1):
                    m[r][k] -= f * m[c][k]
    x = [0.0] * n
    for r in range(n - 1, -1, -1):
        x[r] = (m[r][n] - sum(m[r][k] * x[k] for k in range(r + 1, n))) / m[r][r]
    return x


def fit(
    data: ThermalData,
    train_end: int | None = None,
    start: tuple[float, ...] | None = None,
    seed: int = 0,
    restarts: int = 2,
    max_iter: int = 35,
    prior: tuple[float, ...] | None = None,
    max_step_ratio: float | None = MAX_DAILY_STEP_RATIO,
) -> FitResult | None:
    """在 [0, train_end) 上拟合 2 状态 5 参数 RC 模型。

    - 每个参数受 PARAM_BOUNDS 独立物理边界约束；
    - 有上一版参数 prior 时，按 sqrt(有效点数 / 288) 缩放先验权重，并可选限制单次变幅不超过 max_step_ratio。
    """
    n = len(data.heat) if train_end is None else train_end
    tr0 = initial_room(data)
    idx = [i for i in range(n) if data.room[i] is not None]
    if tr0 is None or len(idx) < MIN_TRAIN_POINTS:
        return None
    ys = [data.room[i] for i in idx]
    table = duty_table(data, n)
    data = with_duty(data, table)

    np = len(NAMES)
    lo_log = [math.log(lo) for lo, _ in PARAM_BOUNDS]
    hi_log = [math.log(hi) for _, hi in PARAM_BOUNDS]

    if prior and len(prior) == np and max_step_ratio and max_step_ratio > 1.0:
        rlog = math.log(max_step_ratio)
        lo_log = [max(lo, math.log(max(pv, b[0])) - rlog) for lo, pv, b in zip(lo_log, prior, PARAM_BOUNDS)]
        hi_log = [min(hi, math.log(min(pv, b[1])) + rlog) for hi, pv, b in zip(hi_log, prior, PARAM_BOUNDS)]

    log_prior = (
        [math.log(min(max(v, b[0]), b[1])) for v, b in zip(prior, PARAM_BOUNDS)]
        if prior and len(prior) == np
        else None
    )
    prior_w = PRIOR_SCALE * math.sqrt(len(idx) / 288.0)

    def clip_q(q: list[float]) -> list[float]:
        return [min(max(q[k], lo_log[k]), hi_log[k]) for k in range(np)] + [
            min(max(q[np], STATE_MIN), STATE_MAX)
        ]

    def decode(q: Sequence[float]) -> tuple[tuple[float, ...], tuple[float, float]]:
        return tuple(math.exp(v) for v in q[:np]), (q[np], tr0)

    def residuals(q: list[float]) -> list[float]:
        p, x0 = decode(q)
        sim = simulate(p, x0, data, 0, n)
        r = [sim[i] - y for i, y in zip(idx, ys)]
        if log_prior:
            r += [prior_w * (a - b) for a, b in zip(q[:np], log_prior)]
        return r

    rng = random.Random(seed)
    starts = [list(start or prior or DEFAULT_PARAMS)]
    if start or prior:
        starts.append(list(DEFAULT_PARAMS))
    for _ in range(restarts):
        starts.append([math.exp(rng.uniform(lo, hi)) for lo, hi in zip(lo_log, hi_log)])

    best: tuple[float, list[float]] | None = None
    for p0 in starts:
        q = clip_q([math.log(max(v, b[0])) for v, b in zip(p0, PARAM_BOUNDS)] + [tr0 + 5.0])
        r = residuals(q)
        cost = sum(v * v for v in r)
        lam = 1e-2
        for _ in range(max_iter):
            jac = []
            for k in range(len(q)):
                h = 1e-4 if k < np else 1e-3
                qk = q[:]
                qk[k] += h
                rk = residuals(qk)
                jac.append([(a - b) / h for a, b in zip(rk, r)])
            jtj = [[sum(x * y for x, y in zip(jac[a], jac[b])) for b in range(len(q))] for a in range(len(q))]
            jtr = [sum(x * y for x, y in zip(jac[a], r)) for a in range(len(q))]
            improved = False
            while lam < 1e8:
                aug = [row[:] for row in jtj]
                for d_i in range(len(q)):
                    aug[d_i][d_i] += lam * (jtj[d_i][d_i] + 1e-9)
                delta = _solve(aug, [-v for v in jtr])
                if delta is None:
                    lam *= 10
                    continue
                q_new = clip_q([a + b for a, b in zip(q, delta)])
                r_new = residuals(q_new)
                c_new = sum(v * v for v in r_new)
                if c_new < cost:
                    rel = (cost - c_new) / max(cost, 1e-12)
                    q, r, cost = q_new, r_new, c_new
                    lam = max(lam / 3, 1e-7)
                    improved = rel > 1e-6
                    break
                lam *= 10
            if not improved:
                break
        if best is None or cost < best[0]:
            best = (cost, q)
    assert best is not None
    p, x0 = decode(best[1])
    fit_r = residuals(best[1])[:len(idx)]
    return FitResult(p, x0, math.sqrt(sum(v * v for v in fit_r) / len(idx)), len(idx), table)


def params_valid(params: Sequence[float]) -> bool:
    if len(params) != len(NAMES):
        return False
    return all(math.isfinite(v) and lo <= v <= hi for v, (lo, hi) in zip(params, PARAM_BOUNDS))


def _rolling_4h_rmse(
    p: Sequence[float],
    duty_tbl: dict[str, Any] | None,
    data: ThermalData,
    eval_start: int,
) -> float | None:
    """在 [eval_start, end) 上计算 4 小时滚推预测误差（使用已知供热计划与天气，不看未来燃烧）。"""
    data_use = with_duty(data, duty_tbl)
    tr0 = initial_room(data_use)
    if tr0 is None:
        return None
    x, d = observe(p, (tr0 + 5.0, tr0), data_use, eval_start)
    n = len(data_use.heat)
    demand = data_use.demand or data_use.heat
    errs: list[float] = []
    hz_steps = 48  # 4h
    freeze_until = -1
    for i in range(eval_start, n):
        rm = data_use.room[i]
        if _room_jump(data_use.room, i):
            freeze_until = i + 6
        x, d = correct_observer(x, d, rm, frozen=(i <= freeze_until))
        if rm is not None and (i - eval_start) % ORIGIN_STEP == 0 and i + hz_steps < n and data_use.room[i + hz_steps] is not None:
            xf = x
            for k in range(hz_steps):
                idx_f = i + k
                h_f = expected_duty(duty_tbl, data_use.mode[idx_f]) if demand[idx_f] > 0 else 0.0
                s_f = data_use.setpoint[idx_f] if demand[idx_f] > 0 else 0.0
                d_k = d * math.exp(-k * DT / TAU_D_HOURS)
                xf = step(p, xf, h_f, s_f, data_use.t_out[idx_f], data_use.sol[idx_f], d_k)
            errs.append(xf[1] - data_use.room[i + hz_steps])
        x = step(p, x, data_use.heat[i], data_use.setpoint[i], data_use.t_out[i], data_use.sol[i], d)
    return round(math.sqrt(sum(e * e for e in errs) / len(errs)), 3) if errs else None


def validate_candidate(
    candidate: FitResult,
    previous_params: tuple[float, ...] | None,
    previous_duty: dict[str, Any] | None,
    data: ThermalData,
) -> ValidationOutcome:
    """模型更新三道护栏：
    1) 物理边界合法；
    2) 单次更新相对上一版不超过 MAX_DAILY_STEP_RATIO（拟合阶段已夹紧，此处二次核验）；
    3) 近 3 天滚推验证集 4h RMSE 不显著劣于上一版（退步 ≤ 0.03°C）。
    """
    if not params_valid(candidate.params):
        return ValidationOutcome(False, "新拟合参数超出物理合理范围")
    if previous_params is None:
        return ValidationOutcome(True, "首次建立热模型，校验通过")
    for name, nv, ov in zip(NAMES, candidate.params, previous_params):
        ratio = max(nv / max(ov, 1e-9), ov / max(nv, 1e-9))
        if ratio > MAX_DAILY_STEP_RATIO + 1e-3:
            return ValidationOutcome(False, f"参数 {name} 单日变化 {ratio:.2f} 倍超过上限 {MAX_DAILY_STEP_RATIO}")

    eval_start = max(0, len(data.heat) - VAL_DAYS * 288)
    rmse_new = _rolling_4h_rmse(candidate.params, candidate.duty, data, eval_start)
    rmse_old = _rolling_4h_rmse(previous_params, previous_duty, data, eval_start)
    if rmse_new is not None and rmse_old is not None and rmse_new > rmse_old + VAL_MAX_REGRESSION_C:
        return ValidationOutcome(
            False,
            f"近 {VAL_DAYS} 天验证误差新模型 {rmse_new}°C 劣于现网 {rmse_old}°C，保留上一版模型",
            rmse_new, rmse_old,
        )
    return ValidationOutcome(True, "通过物理范围、变幅与近 3 天验证集校验", rmse_new, rmse_old)


# ---------------------------------------------------------------- 在线计划预测评分（新口径，不偷看未来）

def score_plan_predictions(
    predictions: Sequence[dict[str, Any]],
    day: str,
    room_times: Sequence[datetime],
    room_values: Sequence[float | None],
) -> dict[str, Any] | None:
    """按「决策当刻的预报 + 模型自身计划」评估指定日期的 2h/4h/6h 预测误差，并与室温不变基线对比。"""
    from bisect import bisect_left

    if not room_times:
        return None
    model_errs: dict[int, list[float]] = {h: [] for h in HORIZONS_H}
    base_errs: dict[int, list[float]] = {h: [] for h in HORIZONS_H}
    for rec in predictions:
        if rec.get("day") != day:
            continue
        at_s = rec.get("at")
        r0 = rec.get("room")
        if not at_s or r0 is None:
            continue
        try:
            at = datetime.fromisoformat(at_s)
        except ValueError:
            continue
        for h in HORIZONS_H:
            pred = rec.get(f"pred_{h}h")
            if pred is None:
                continue
            target_t = at + timedelta(hours=h)
            idx = bisect_left(room_times, target_t)
            # 允许 ±5 分钟对齐
            actual = None
            for cand in (idx, idx - 1):
                if 0 <= cand < len(room_times) and abs((room_times[cand] - target_t).total_seconds()) <= 300:
                    if room_values[cand] is not None:
                        actual = room_values[cand]
                        break
            if actual is None:
                continue
            model_errs[h].append(float(pred) - actual)
            base_errs[h].append(float(r0) - actual)

    if not any(model_errs.values()):
        return None

    def _rmse(vs: list[float]) -> float | None:
        return round(math.sqrt(sum(v * v for v in vs) / len(vs)), 3) if vs else None

    return {
        "day": day,
        "protocol": PROTOCOL,
        "horizons": {
            str(h): {
                "model_rmse": _rmse(model_errs[h]),
                "persistence_rmse": _rmse(base_errs[h]),
                "n": len(model_errs[h]),
            }
            for h in HORIZONS_H
        },
    }


# ---------------------------------------------------------------- 统一 12 小时轻量滚动决策器（Mini-MPC）

def heat_now(
    hvac: str | None,
    preset: str | None,
    setpoint: float | None,
    duty: dict[str, Any] | None = None,
    burn_fraction: float | None = None,
) -> tuple[float, float]:
    """当前供热输入。优先使用精准累计燃烧占比，未知时回退为训练期期望占比。"""
    on = hvac == "heat" and preset in HEAT_PRESETS and setpoint is not None
    if not on:
        return 0.0, 0.0
    if duty is None:
        return 1.0, float(setpoint)  # type: ignore[arg-type]
    h = expected_duty(duty, preset) if burn_fraction is None else max(0.0, min(1.0, float(burn_fraction)))
    return h, float(setpoint)  # type: ignore[arg-type]


@dataclass(frozen=True)
class PlanResult:
    heat_demand: bool
    flow: int
    preheating: bool
    preheat_for: Mode | None
    preheat_at: datetime | None
    pred_2h: float
    pred_4h: float
    pred_6h: float
    pred_at_arrival: float | None = None
    arrival_at: datetime | None = None
    arrival_target: float | None = None
    next_action_at: datetime | None = None
    next_action: str | None = None
    next_flow: int | None = None
    next_reason: str | None = None
    cost: float = 0.0
    morning_warmup: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "heat_demand": self.heat_demand,
            "flow": self.flow,
            "preheating": self.preheating,
            "preheat_for": str(self.preheat_for) if self.preheat_for else None,
            "preheat_at": self.preheat_at.isoformat() if self.preheat_at else None,
            "pred_2h": round(self.pred_2h, 2),
            "pred_4h": round(self.pred_4h, 2),
            "pred_6h": round(self.pred_6h, 2),
            "pred_at_arrival": round(self.pred_at_arrival, 2) if self.pred_at_arrival is not None else None,
            "arrival_at": self.arrival_at.isoformat() if self.arrival_at else None,
            "arrival_target": self.arrival_target,
            "next_action_at": self.next_action_at.isoformat() if self.next_action_at else None,
            "next_action": self.next_action,
            "next_flow": self.next_flow,
            "next_reason": self.next_reason,
            "morning_warmup": self.morning_warmup,
        }


def _clock_slot_candidates(
    now: datetime,
    min_k: int,
    max_k_exclusive: int,
    slot_min: int = WAIT_SLOT_MINUTES,
) -> list[tuple[int, datetime]]:
    """生成对齐到固定时钟刻度（如 :00/:15/:30/:45）的候选步数与时间戳。"""
    if min_k >= max_k_exclusive:
        return []
    base = now.replace(minute=0, second=0, microsecond=0)
    earliest_dt = now + GRID_STEP * min_k
    idx = max(0, math.floor((earliest_dt - base).total_seconds() / 60.0 / slot_min))
    slots: list[tuple[int, datetime]] = []
    seen: set[int] = set()
    while True:
        slot_dt = base + timedelta(minutes=slot_min * idx)
        k = round((slot_dt - now) / GRID_STEP)
        if k >= max_k_exclusive:
            break
        if k >= min_k and k not in seen:
            seen.add(k)
            slots.append((k, slot_dt))
        idx += 1
    return slots


@dataclass(frozen=True)
class ThermalPolicy:
    params: tuple[float, ...]
    state: tuple[float, float]
    d_est: float
    duty: float
    t_out_seq: tuple[float, ...]
    sol_seq: tuple[float, ...]
    now: datetime

    def __post_init__(self) -> None:
        if not params_valid(self.params):
            raise ValueError("热模型参数无效")
        if len(self.state) != 2 or not all(STATE_MIN <= v <= STATE_MAX for v in self.state):
            raise ValueError("热模型状态无效")
        if not math.isfinite(self.d_est) or abs(self.d_est) > D_LIMIT + 1e-6:
            raise ValueError("热模型偏差补偿无效")
        if not 0.0 <= self.duty <= 1.0:
            raise ValueError("热模型期望燃烧占比无效")
        if not self.t_out_seq or len(self.t_out_seq) != len(self.sol_seq):
            raise ValueError("热模型预报序列无效")

    def plan(
        self,
        mode_seq: Sequence[Mode],
        target_seq: Sequence[float],
        flow_min: int,
        flow_max: int,
        *,
        cur_heating: bool,
        cur_flow: int,
        room_mean: float,
        min_off_min: int,
        min_on_min: int = 30,
        can_write_now: bool = True,
        next_rise_info: tuple[datetime, Mode, float] | None = None,
        morning_warmup_window: tuple[datetime, datetime] | None = None,
    ) -> PlanResult:
        """统一 12 小时轻量滚动优化（Mini-MPC）：兼顾准点达标、防过冲、节能与林内写限频。"""
        horizon = min(len(self.t_out_seq), len(mode_seq), len(target_seq), PLAN_HORIZON_STEPS)
        cur_mode = mode_seq[0]
        cur_target = target_seq[0]

        rise_idx: int | None = None
        for k in range(1, horizon):
            if target_seq[k] > cur_target + 1e-6:
                rise_idx = k
                break

        drop_idx = next(
            (k for k in range(1, min(72, horizon)) if target_seq[k] < cur_target - 0.1),
            None,
        )
        rebound_idx: int | None = None
        if rise_idx is None and drop_idx is not None:
            low_tg = target_seq[drop_idx]
            for k in range(drop_idx + 1, horizon):
                if target_seq[k] < low_tg - 1e-6:
                    low_tg = target_seq[k]
                elif target_seq[k] > low_tg + 0.1:
                    rebound_idx = k
                    break

        eval_steps = min(horizon, max(72, (rise_idx + 24) if rise_idx is not None else 72))
        min_on_steps = max(1, math.ceil(min_on_min / 5))

        # 候选策略：(first_heat, first_flow, switch_k, later_flow)
        # - first_heat=True: 以 first_flow 供暖，至 switch_k 提前停供（或遇目标下降自动停供）
        # - first_heat=False: 停供至 switch_k 后以 later_flow 恢复供暖（到点后若再降目标则自动停供）
        candidates: list[tuple[bool, int, int, int]] = [
            (True, fl, eval_steps, fl) for fl in range(flow_min, flow_max + 1)
        ]
        if rise_idx is None and drop_idx is not None and drop_idx <= eval_steps:
            earliest_stop = 2 if cur_heating else max(2, min_on_steps)
            for stop_cand_k in range(
                drop_idx - EARLY_STOP_MAX_STEPS,
                drop_idx,
                EARLY_STOP_STEP_STRIDE,
            ):
                if stop_cand_k < earliest_stop:
                    continue
                for fl in range(flow_min, flow_max + 1):
                    candidates.append((True, fl, stop_cand_k, fl))

        allow_coast = False
        if cur_mode in (Mode.AWAY, Mode.SLEEP) and room_mean > cur_target + 0.1:
            allow_coast = True
        elif cur_mode is Mode.MORNING and room_mean > cur_target + 0.05:
            allow_coast = True
        elif rise_idx is None and drop_idx is not None:
            if (
                (drop_idx <= EARLY_STOP_MAX_STEPS and room_mean >= cur_target - 0.15)
                or (drop_idx <= min_on_steps and room_mean >= cur_target - 0.5)
                or (not cur_heating and room_mean > cur_target + 0.05)
            ):
                allow_coast = True

        wait_slot_dt: dict[int, datetime] = {}
        if allow_coast:
            min_wait = max(4, math.ceil((min_off_min + 10) / 5)) if cur_heating else 2
            if rise_idx is not None:
                for wait_k, slot_dt in _clock_slot_candidates(self.now, min_wait, min(rise_idx + 1, eval_steps)):
                    wait_slot_dt[wait_k] = slot_dt
                    for fl in range(flow_min, flow_max + 1):
                        candidates.append((False, flow_min, wait_k, fl))
                if min_wait <= rise_idx < eval_steps and rise_idx not in wait_slot_dt:
                    wait_slot_dt[rise_idx] = (
                        next_rise_info[0]
                        if next_rise_info is not None
                        else self.now + GRID_STEP * rise_idx
                    )
                    for fl in range(flow_min, flow_max + 1):
                        candidates.append((False, flow_min, rise_idx, fl))
                candidates.append((False, flow_min, eval_steps, flow_max))
            else:
                candidates.append((False, flow_min, eval_steps, flow_min))

        # 预热提前达标时开放提前停供滑行候选，配合更低的过温容忍度及时降档/刹车
        if rise_idx is not None and cur_heating and room_mean >= target_seq[rise_idx] - 0.1:
            for stop_cand_k, _ in _clock_slot_candidates(self.now, 2, min(rise_idx, eval_steps)):
                for fl in range(flow_min, flow_max + 1):
                    candidates.append((True, fl, stop_cand_k, fl))
            if not allow_coast:
                candidates.append((False, flow_min, eval_steps, flow_min))

        comfort_cap = max(max(target_seq[:eval_steps]), cur_target) + 0.25
        best_cost = float("inf")
        best_tuple: tuple[bool, int, int, int] = (
            True, max(flow_min, min(flow_max, cur_flow)), eval_steps, cur_flow
        )
        best_preds: tuple[float, float, float, float | None] = (self.state[1], self.state[1], self.state[1], None)
        best_stop_k: int | None = None

        for cand in candidates:
            first_heat, first_flow, switch_k, later_flow = cand
            xf = self.state
            cost = 0.0
            p2 = p4 = p6 = xf[1]
            p_arr: float | None = None
            stop_k: int | None = None
            prev_on = cur_heating
            switches = 0

            for k in range(eval_steps):
                tg_k = target_seq[k]
                mk = mode_seq[k]
                if not first_heat:
                    if k < switch_k:
                        on_k = False
                        fl_k = flow_min
                    else:
                        post_rise_drop = (
                            rise_idx is not None
                            and k >= rise_idx
                            and (k - switch_k) >= min_on_steps
                            and tg_k < target_seq[rise_idx] - 0.3
                            and xf[1] > tg_k + 0.2
                        )
                        if post_rise_drop:
                            on_k = False
                            fl_k = flow_min
                        else:
                            on_k = True
                            fl_k = later_flow
                else:
                    must_hold_on = (not cur_heating) and (k < min_on_steps)
                    ref_tg = (
                        max(cur_target, target_seq[rise_idx])
                        if (rise_idx is not None and k >= rise_idx)
                        else cur_target
                    )
                    if not must_hold_on and (
                        k >= switch_k or (tg_k < ref_tg - 0.3 and xf[1] > tg_k + 0.2)
                    ):
                        on_k = False
                        fl_k = flow_min
                    else:
                        on_k = True
                        fl_k = first_flow

                if first_heat and not on_k and stop_k is None:
                    stop_k = k
                if on_k != prev_on:
                    switches += 1
                    prev_on = on_k

                h_k = self.duty if on_k else 0.0
                s_k = float(fl_k) if on_k else 0.0
                d_k = self.d_est * math.exp(-k * DT / TAU_D_HOURS)
                xf = step(self.params, xf, h_k, s_k, self.t_out_seq[k], self.sol_seq[k], d_k)
                tr_k = xf[1]
                done = k + 1
                if done == 24:
                    p2 = tr_k
                elif done == 48:
                    p4 = tr_k
                elif done == 72:
                    p6 = tr_k
                if rise_idx is not None and done == rise_idx:
                    p_arr = tr_k

                rise_mode = mode_seq[rise_idx] if rise_idx is not None else None
                if (
                    rise_idx is not None
                    and rise_idx <= k < rise_idx + 12
                    and tg_k >= target_seq[rise_idx] - 1e-6
                ):
                    if rise_mode is Mode.MORNING:
                        w_cold, w_hot, hot_cap = 4.0, 4.0, tg_k + 0.20
                    else:
                        w_cold, w_hot, hot_cap = 14.0, 4.0, tg_k + 0.20
                elif rise_idx is not None and k < rise_idx:
                    w_cold = 2.0 if mk is Mode.SLEEP else 0.5
                    w_hot = 6.0 if rise_mode is Mode.COMFORT else 4.0
                    hot_cap = target_seq[rise_idx] + 0.15
                elif mk is Mode.COMFORT:
                    w_cold, w_hot, hot_cap = 5.0, 3.5, tg_k + 0.25
                elif mk is Mode.MORNING:
                    w_cold, w_hot, hot_cap = 3.0, 4.0, tg_k + 0.20
                elif mk is Mode.SLEEP:
                    w_cold = 2.5
                    if rise_idx is not None and k > rise_idx and not on_k:
                        w_hot, hot_cap = 1.5, comfort_cap
                    else:
                        w_hot, hot_cap = 1.5, tg_k + 0.25
                else:
                    w_cold = 0.5
                    w_hot, hot_cap = (0.1, tg_k + 0.50) if on_k else (0.1, comfort_cap)

                cold = max(tg_k - tr_k - 0.05, 0.0)
                hot = max(tr_k - hot_cap, 0.0)
                energy = (0.012 + 0.004 * (fl_k - flow_min)) if on_k else 0.0
                cost += (w_cold * cold * cold + w_hot * hot * hot + energy) * DT

            cost += SWITCH_BASE_COST * switches
            if first_heat != cur_heating:
                if can_write_now:
                    cost += IMMEDIATE_SWITCH_HYSTERESIS
                else:
                    cost += WRITE_LOCK_SWITCH_COST - SWITCH_BASE_COST
            elif first_heat and first_flow != cur_flow:
                cost += 0.03 * abs(first_flow - cur_flow)

            if cost < best_cost:
                best_cost = cost
                best_tuple = cand
                best_preds = (p2, p4, p6, p_arr)
                best_stop_k = stop_k

        want_heat, want_flow, best_start_k, best_later_flow = best_tuple
        p2, p4, p6, p_arr = best_preds
        preheating = bool(
            want_heat
            and rise_idx is not None
            and next_rise_info is not None
            and (
                allow_coast
                or (rise_idx <= 48 and room_mean < target_seq[rise_idx] - 0.3)
            )
        )
        mode_cn = {Mode.COMFORT: "舒适", Mode.MORNING: "晨间", Mode.SLEEP: "睡眠", Mode.AWAY: "离家"}
        next_action_at: datetime | None = None
        next_action: str | None = None
        next_flow: int | None = None
        next_reason: str | None = None

        if (
            not want_heat
            and not cur_heating
            and rise_idx is None
            and drop_idx is not None
            and rebound_idx is not None
            and drop_idx < len(self.t_out_seq)
        ):
            xf_drop = self.state
            for k in range(drop_idx):
                d_k = self.d_est * math.exp(-k * DT / TAU_D_HOURS)
                xf_drop = step(self.params, xf_drop, 0.0, 0.0, self.t_out_seq[k], self.sol_seq[k], d_k)
            sub_state = (
                min(max(xf_drop[0], STATE_MIN), STATE_MAX),
                min(max(xf_drop[1], STATE_MIN), STATE_MAX),
            )
            sub_pol = ThermalPolicy(
                params=self.params,
                state=sub_state,
                d_est=self.d_est * math.exp(-drop_idx * DT / TAU_D_HOURS),
                duty=self.duty,
                t_out_seq=self.t_out_seq[drop_idx:],
                sol_seq=self.sol_seq[drop_idx:],
                now=self.now + GRID_STEP * drop_idx,
            )
            rebound_at = self.now + GRID_STEP * rebound_idx
            sub_res = sub_pol.plan(
                mode_seq[drop_idx:], target_seq[drop_idx:], flow_min, flow_max,
                cur_heating=False, cur_flow=cur_flow, room_mean=sub_state[1],
                min_off_min=min_off_min, min_on_min=min_on_min, can_write_now=True,
                next_rise_info=(rebound_at, mode_seq[rebound_idx], target_seq[rebound_idx]),
            )
            if sub_res.next_action == "start_heat" and sub_res.next_action_at is not None:
                next_action = "start_heat"
                next_action_at = sub_res.next_action_at
                next_flow = sub_res.next_flow
                next_reason = sub_res.next_reason
                sub_start_k = max(drop_idx, round((sub_res.next_action_at - self.now) / GRID_STEP))
                xf_c = self.state
                for k in range(min(72, horizon)):
                    on_c = k >= sub_start_k
                    if (
                        on_c
                        and k >= rebound_idx
                        and (k - sub_start_k) >= min_on_steps
                        and target_seq[k] < target_seq[rebound_idx] - 0.3
                        and xf_c[1] > target_seq[k] + 0.2
                    ):
                        on_c = False
                    d_k = self.d_est * math.exp(-k * DT / TAU_D_HOURS)
                    xf_c = step(
                        self.params, xf_c,
                        self.duty if on_c else 0.0,
                        float(next_flow if next_flow is not None else flow_min) if on_c else 0.0,
                        self.t_out_seq[k], self.sol_seq[k], d_k,
                    )
                    done = k + 1
                    if done == 24:
                        p2 = xf_c[1]
                    elif done == 48:
                        p4 = xf_c[1]
                    elif done == 72:
                        p6 = xf_c[1]

        if next_action is None:
            if want_heat and not cur_heating:
                next_action_at = self.now
                next_action = "start_heat"
                next_flow = want_flow
                next_reason = (
                    f"为 {next_rise_info[0].strftime('%H:%M')} 达到 {next_rise_info[2]:g}°C 提前预热"
                    if preheating and next_rise_info is not None
                    else f"当前{mode_cn[cur_mode]}时段需恢复供暖"
                )
            elif not want_heat and cur_heating:
                next_action_at = self.now
                next_action = "stop_heat"
                next_reason = f"当前{mode_cn[cur_mode]}时段预计无需继续供暖"
            elif want_heat and cur_heating and want_flow != cur_flow:
                next_action_at = self.now
                next_action = "set_flow"
                next_flow = want_flow
                next_reason = f"建议出水温度由 {cur_flow}°C 调整为 {want_flow}°C"
            elif not want_heat and best_start_k < eval_steps:
                next_action_at = wait_slot_dt.get(best_start_k, self.now + GRID_STEP * best_start_k)
                next_action = "start_heat"
                next_flow = best_later_flow
                if next_rise_info is not None and rise_idx is not None and best_start_k < rise_idx:
                    next_reason = f"为 {next_rise_info[0].strftime('%H:%M')} 达到 {next_rise_info[2]:g}°C 提前预热"
                elif next_rise_info is not None:
                    next_reason = f"{next_rise_info[0].strftime('%H:%M')} 恢复供暖（目标 {next_rise_info[2]:g}°C）"
                else:
                    next_reason = "预计恢复供暖"
            elif want_heat and best_stop_k is not None:
                next_action_at = self.now + GRID_STEP * best_stop_k
                next_action = "stop_heat"
                if drop_idx is not None and best_stop_k < drop_idx:
                    next_reason = f"靠地暖余热提前停供，滑行至{mode_cn[mode_seq[drop_idx]]}时段"
                else:
                    next_reason = f"进入{mode_cn[mode_seq[best_stop_k]]}时段，预计停止供暖"

        morning_warmup = False
        if morning_warmup_window is not None:
            w_start, w_end = morning_warmup_window
            w_end_k = max(1, math.ceil((w_end - self.now) / GRID_STEP))
            if w_start <= self.now < w_end:
                if not want_heat:
                    want_heat = True
                    want_flow = flow_min
                    morning_warmup = True
                    preheating = False
                    xf_w = self.state
                    sim_steps = min(max(72, rise_idx or 0), horizon)
                    for k in range(sim_steps):
                        on_w = k < w_end_k
                        d_k = self.d_est * math.exp(-k * DT / TAU_D_HOURS)
                        xf_w = step(
                            self.params, xf_w,
                            self.duty if on_w else 0.0,
                            float(flow_min) if on_w else 0.0,
                            self.t_out_seq[k], self.sol_seq[k], d_k,
                        )
                        done = k + 1
                        if done == 24:
                            p2 = xf_w[1]
                        elif done == 48:
                            p4 = xf_w[1]
                        elif done == 72:
                            p6 = xf_w[1]
                        if rise_idx is not None and done == rise_idx:
                            p_arr = xf_w[1]
                    if not cur_heating:
                        next_action_at = self.now
                        next_action = "start_heat"
                        next_flow = flow_min
                        next_reason = f"晨间短时暖地（至 {w_end.strftime('%H:%M')}），改善起床体感"
                    elif cur_flow != flow_min:
                        next_action_at = self.now
                        next_action = "set_flow"
                        next_flow = flow_min
                        next_reason = (
                            f"晨间短时暖地，建议出水温度调整为 {flow_min}°C（至 {w_end.strftime('%H:%M')}）"
                        )
                    else:
                        next_action_at = w_end
                        next_action = "stop_heat"
                        next_flow = None
                        next_reason = "晨间短时暖地结束，停止供暖"
            elif self.now < w_start:
                w_start_k = max(1, round((w_start - self.now) / GRID_STEP))
                if not want_heat and (
                    next_action != "start_heat"
                    or next_action_at is None
                    or next_action_at > w_start
                ):
                    next_action = "start_heat"
                    next_action_at = w_start
                    next_flow = flow_min
                    next_reason = (
                        f"晨间短时暖地（{w_start.strftime('%H:%M')}–{w_end.strftime('%H:%M')}），"
                        "改善起床体感"
                    )
                    if w_start_k < min(72, horizon):
                        xf_w = self.state
                        sim_steps = min(max(72, rise_idx or 0), horizon)
                        for k in range(sim_steps):
                            on_w = w_start_k <= k < w_end_k
                            d_k = self.d_est * math.exp(-k * DT / TAU_D_HOURS)
                            xf_w = step(
                                self.params, xf_w,
                                self.duty if on_w else 0.0,
                                float(flow_min) if on_w else 0.0,
                                self.t_out_seq[k], self.sol_seq[k], d_k,
                            )
                            done = k + 1
                            if done == 24:
                                p2 = xf_w[1]
                            elif done == 48:
                                p4 = xf_w[1]
                            elif done == 72:
                                p6 = xf_w[1]
                            if rise_idx is not None and done == rise_idx:
                                p_arr = xf_w[1]

        arr_at = next_rise_info[0] if next_rise_info else None
        arr_mode = next_rise_info[1] if next_rise_info else None
        arr_goal = next_rise_info[2] if next_rise_info else None
        return PlanResult(
            heat_demand=want_heat,
            flow=want_flow,
            preheating=preheating,
            preheat_for=arr_mode if preheating else None,
            preheat_at=arr_at if preheating else None,
            pred_2h=p2,
            pred_4h=p4,
            pred_6h=p6,
            pred_at_arrival=p_arr,
            arrival_at=arr_at,
            arrival_target=arr_goal,
            next_action_at=next_action_at,
            next_action=next_action,
            next_flow=next_flow,
            next_reason=next_reason,
            cost=round(best_cost, 4),
            morning_warmup=morning_warmup,
        )
