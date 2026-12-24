"""FR-20/21 三状态灰箱 RC 模型：盲测、影子与正式调控共用的温度预测。

方法参照 Bacher & Madsen (2011) 的建筑热动态灰箱模型（doi:10.1016/j.enbuild.2011.02.005），
状态为地暖层 Tf、室温 Tr、建筑蓄热 Tm：

    dTf = a1·h·(S − Tf) − a2·(Tf − Tr)
    dTr = b1·(Tf − Tr) − b2·(Tr − To) + b3·sol + c1·(Tm − Tr)
    dTm = c2·(Tr − Tm)

h 为供热输入：有燃烧状态时取每 5 分钟内采暖燃烧占比，否则取供热标志（采暖且为普通 / 节能预设）；
S 为出水设定，To 为室外温度，sol 为日照标志（上午时段且天气云量低为 1）。预测未来时燃烧占比
未知，按训练期内需求开启时同一锅炉预设的平均燃烧占比估计；日照按起点云量不变推算。
与文献不同的简化（待影子期盲测检验）：地暖层按一阶跟随出水设定；固定增益观测器代替卡尔曼滤波；
最小二乘代替最大似然，并以弱先验让参数靠近上一版。纯 Python 实现，不依赖 numpy。
"""

from __future__ import annotations

import math
import random
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any

from .series import GRID_STEP, grid, resample, to_float, to_text, weighted_room

DT = GRID_STEP.total_seconds() / 3600
NAMES = ("a1", "a2", "b1", "b2", "b3", "c1", "c2")
DEFAULT_PARAMS = (0.9, 0.07, 0.02, 0.02, 0.0, 0.06, 0.02)
PARAM_MIN, PARAM_MAX = 1e-4, 5.0
STATE_MIN, STATE_MAX = 5.0, 60.0
OBSERVER_GAIN = (0.0, 0.3, 0.03)
HORIZONS_H = (2, 4, 6)
ORIGIN_STEP = 6
"""每 30 分钟一个预测起点。"""
EVENT_STOP_STEPS = 24
"""停供至少 2 小时后恢复供热，记为一次「停供后回温」事件。"""
EVENT_HORIZON_H = 4
HEAT_PRESETS = ("normal", "energy_saving")
SUN_HOURS = range(7, 11)
"""房间能晒到太阳的本地时段（朝东采光）。"""
CLEAR_CLOUD_MAX = 30.0
"""天气云量（%）不超过该值视为晴。"""
BURNING_STATES = ("Burning", "燃烧中", "32")
DUTY_MODE_MIN_POINTS = 36
"""同一预设至少 3 小时需求开启数据才单独取均值，否则用总体均值。"""
PRIOR_WEIGHT = 1.0
"""对数参数偏离上一版的残差权重（与室温残差 °C 同量纲比较）。"""
GUARDED = ("a1", "a2", "b1", "b2")
"""全量拟合时这些参数贴到上下界即不发布。"""

READY_EVENTS = 3
READY_RMSE = 0.3
READY_DAYS = 7
MIN_TRAIN_POINTS = timedelta(days=3) // GRID_STEP


@dataclass
class ThermalData:
    times: list[datetime]
    room: list[float | None]
    heat: list[float]
    setpoint: list[float]
    t_out: list[float]
    sol: list[float]
    demand: list[float] | None = None
    """供热需求标志（0/1），用于回温事件判定和预测；缺省等于 heat。"""
    burner: bool = False
    """heat 是否为燃烧占比。"""
    imputed: list[bool] | None = None
    """燃烧状态未知、按期望占比补齐的格；拟合和盲测按训练段占比表重新补齐。"""
    mode: list[str | None] | None = None
    """需求开启时的锅炉预设（normal / energy_saving）。"""
    cloud: list[float | None] | None = None
    """天气云量（%），用于盲测时按起点值推算未来日照。"""

    def __post_init__(self) -> None:
        if self.demand is None:
            self.demand = list(self.heat)
        if self.mode is None:
            self.mode = [None] * len(self.heat)
        if self.cloud is None:
            self.cloud = [None] * len(self.heat)


@dataclass
class FitResult:
    params: tuple[float, ...]
    x0: tuple[float, float, float]
    rmse: float
    points: int
    duty: dict[str, Any] | None = None
    """训练段的期望燃烧占比表；None 表示供热输入为需求标志。"""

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
class BlindTest:
    horizons: dict[int, dict[str, float | int | None]]
    events: list[dict[str, Any]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"horizons": {str(k): v for k, v in self.horizons.items()}, "events": self.events}


# ---------------------------------------------------------------- 数据准备

def _fill(values: Sequence[float | None], default: float | None = None) -> list[float | None]:
    out: list[float | None] = []
    last = default
    for v in values:
        if v is not None:
            last = v
        out.append(last)
    return out


def _burn_fraction(series: Sequence, points: Sequence[datetime], states: Sequence[str]) -> list[float | None]:
    """每个 5 分钟格内采暖燃烧时间占已知时间的比例；已知时间不足半格为 None。

    unavailable / unknown 经 to_text 转为 None，不计入已知时间，由调用方按期望占比补齐。
    """
    out: list[float | None] = []
    samples = [(t, to_text(v)) for t, v in series]
    j = 0
    current: str | None = None
    for t0 in points:
        t1 = t0 + GRID_STEP
        while j < len(samples) and samples[j][0] <= t0:
            current = samples[j][1]
            j += 1
        known = on = 0.0
        cursor, state, k = t0, current, j
        while True:
            nxt = samples[k][0] if k < len(samples) and samples[k][0] < t1 else t1
            span = (nxt - cursor).total_seconds()
            if state is not None:
                known += span
                if state in states:
                    on += span
            if nxt >= t1:
                break
            cursor, state = nxt, samples[k][1]
            k += 1
        out.append(on / known if known >= GRID_STEP.total_seconds() / 2 else None)
    return out


def _known_duty(data: ThermalData) -> list[float | None]:
    imputed = data.imputed or [False] * len(data.heat)
    return [None if m else v for v, m in zip(data.heat, imputed)]


def _duty_table(demand: Sequence[float], duty: Sequence[float | None], mode: Sequence[str | None],
                end: int) -> dict[str, Any] | None:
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
    """[0, end) 内需求开启时按锅炉预设区分的平均燃烧占比（不含补齐格）；供热输入不是燃烧占比时为 None。"""
    if not data.burner:
        return None
    return _duty_table(data.demand, _known_duty(data), data.mode, len(data.heat) if end is None else end)  # type: ignore[arg-type]


def with_duty(data: ThermalData, table: dict[str, Any] | None) -> ThermalData:
    """按给定占比表重新补齐燃烧状态未知的格，避免盲测用到训练段之后的燃烧数据。"""
    if not data.burner or not data.imputed or not any(data.imputed):
        return data
    heat = [expected_duty(table, mode) if m and on else h
            for h, m, on, mode in zip(data.heat, data.imputed, data.demand, data.mode)]  # type: ignore[arg-type]
    return replace(data, heat=heat)


def expected_duty(table: dict[str, Any] | None, mode: str | None) -> float:
    """需求开启时的期望供热输入；无燃烧占比表时为 1（需求标志口径）。"""
    if not table:
        return 1.0
    return float((table.get("modes") or {}).get(mode, table["mean"]))


def sunlit(at: datetime, cloud: float | None) -> float:
    """日照标志：本地上午时段且云量低；云量缺失按无日照。"""
    return 1.0 if cloud is not None and at.hour in SUN_HOURS and cloud <= CLEAR_CLOUD_MAX else 0.0


def sun_forecast(now: datetime | None, cloud: float | None, steps: int) -> list[float]:
    """假设云量保持当前值，推算之后每一步的日照标志。"""
    if now is None:
        return [0.0] * steps
    return [sunlit(now + GRID_STEP * k, cloud) for k in range(steps)]


def build_data(
    start: datetime,
    end: datetime,
    room_sensors: dict[str, tuple[float, Sequence]],
    outdoor: Sequence,
    hvac: Sequence,
    preset: Sequence,
    normal_setpoint: Sequence,
    eco_setpoint: Sequence,
    cloud: Sequence | None = None,
    burner: Sequence | None = None,
    burning_states: Sequence[str] = BURNING_STATES,
) -> ThermalData | None:
    """把状态变化序列整理成 5 分钟网格；缺少室外温度时返回 None。

    有燃烧状态历史时，供热输入取燃烧占比；燃烧状态未知的格先按全段同室外温度档的期望占比补齐（需求关闭时为 0），
    拟合和盲测再按各自训练段的占比表重新补齐。
    """
    points = grid(start, end)
    if not points:
        return None
    room = weighted_room(
        {eid: (w, resample(s, points)) for eid, (w, s) in room_sensors.items()}, len(points)
    )
    t_out = _fill(resample(outdoor, points))
    first = next((i for i, v in enumerate(t_out) if v is not None), None)
    if first is None:
        return None
    hv = resample(hvac, points, to_text)
    pr = resample(preset, points, to_text)
    normal = _fill(resample(normal_setpoint, points))
    eco = _fill(resample(eco_setpoint, points))
    clouds = resample(cloud or [], points)
    duty = _burn_fraction(burner, points, burning_states) if burner else None
    use_burner = duty is not None and any(v is not None for v in duty[first:])
    demand, setpoint, mode = [], [], []
    last = 0.0
    on_prev, s_prev, m_prev = False, None, None
    for i in range(len(points)):
        if hv[i] is None:
            # 锅炉状态未知（unavailable / 无记录）沿用上一状态，避免误判为停供后回温
            on, s, m = on_prev, s_prev, m_prev
        else:
            on = hv[i] == "heat" and pr[i] in HEAT_PRESETS
            s = (eco[i] if pr[i] == "energy_saving" else normal[i]) if on else None
            if s is None:
                on = False
            m = pr[i] if on else None
        if on:
            last = float(s)  # type: ignore[arg-type]
        on_prev, s_prev, m_prev = on, s, m
        demand.append(1.0 if on else 0.0)
        mode.append(m)
        # 燃烧占比口径下，需求关闭时残余燃烧沿用最近一次设定
        setpoint.append(float(s) if on else (last if use_burner else 0.0))
    sol = [sunlit(t, c) for t, c in zip(points, clouds)]
    t_out_f = [v for v in t_out[first:] if v is not None]
    if use_burner:
        assert duty is not None
        d, dm = duty[first:], demand[first:]
        table = _duty_table(dm, d, mode[first:], len(d))
        heat = [v if v is not None else (expected_duty(table, m) if on else 0.0)
                for v, on, m in zip(d, dm, mode[first:])]
        imputed = [v is None for v in d]
    else:
        heat = demand[first:]
        imputed = None
    return ThermalData(points[first:], room[first:], heat, setpoint[first:], t_out_f, sol[first:],
                       demand[first:], use_burner, imputed, mode[first:], clouds[first:])


# ---------------------------------------------------------------- 模型

def step(p: Sequence[float], x: Sequence[float], h: float, s: float, to: float, sol: float) -> tuple[float, float, float]:
    a1, a2, b1, b2, b3, c1, c2 = p
    tf, tr, tm = x
    dtf = a1 * h * (s - tf) - a2 * (tf - tr)
    dtr = b1 * (tf - tr) - b2 * (tr - to) + b3 * sol + c1 * (tm - tr)
    dtm = c2 * (tr - tm)
    return tf + dtf * DT, tr + dtr * DT, tm + dtm * DT


def simulate(p: Sequence[float], x0: Sequence[float], data: ThermalData, i0: int = 0, i1: int | None = None) -> list[float]:
    """从 i0 开始自由仿真，返回每个点（更新前）的室温。"""
    a1, a2, b1, b2, b3, c1, c2 = p
    tf, tr, tm = x0
    H, S, TO, SOL = data.heat, data.setpoint, data.t_out, data.sol
    out = []
    for i in range(i0, len(H) if i1 is None else i1):
        out.append(tr)
        dtf = a1 * H[i] * (S[i] - tf) - a2 * (tf - tr)
        dtr = b1 * (tf - tr) - b2 * (tr - TO[i]) + b3 * SOL[i] + c1 * (tm - tr)
        tm += c2 * (tr - tm) * DT
        tf += dtf * DT
        tr += dtr * DT
    return out


def _correct(x: Sequence[float], room: float | None) -> tuple[float, float, float]:
    e = room - x[1] if room is not None else 0.0
    return x[0] + OBSERVER_GAIN[0] * e, x[1] + OBSERVER_GAIN[1] * e, x[2] + OBSERVER_GAIN[2] * e


def observe(p: Sequence[float], x0: Sequence[float], data: ThermalData, i1: int | None = None) -> tuple[float, float, float]:
    x = tuple(x0)
    for i in range(len(data.heat) if i1 is None else i1):
        x = step(p, _correct(x, data.room[i]), data.heat[i], data.setpoint[i], data.t_out[i], data.sol[i])
    return x  # type: ignore[return-value]


def initial_room(data: ThermalData) -> float | None:
    return next((v for v in data.room if v is not None), None)


# ---------------------------------------------------------------- 拟合（带上下界的 Levenberg–Marquardt）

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


def _clip_q(q: list[float]) -> list[float]:
    lo, hi = math.log(PARAM_MIN), math.log(PARAM_MAX)
    return [min(max(v, lo), hi) for v in q[:7]] + [min(max(v, STATE_MIN), STATE_MAX) for v in q[7:]]


def _decode(q: Sequence[float], tr0: float) -> tuple[tuple[float, ...], tuple[float, float, float]]:
    return tuple(math.exp(v) for v in q[:7]), (q[7], tr0, q[8])


def fit(
    data: ThermalData,
    train_end: int | None = None,
    start: tuple[float, ...] | None = None,
    seed: int = 0,
    restarts: int = 2,
    max_iter: int = 40,
    prior: tuple[float, ...] | None = None,
) -> FitResult | None:
    """在 [0, train_end) 上拟合；仿真从头连续进行，只在有实测的训练点计算残差。

    prior 为上一版参数时，另加 PRIOR_WEIGHT·(ln p − ln p_prev) 残差，让低激励数据下参数不随意跳变。
    """
    n = len(data.heat) if train_end is None else train_end
    tr0 = initial_room(data)
    idx = [i for i in range(n) if data.room[i] is not None]
    if tr0 is None or len(idx) < MIN_TRAIN_POINTS:
        return None
    ys = [data.room[i] for i in idx]
    log_prior = [math.log(max(v, PARAM_MIN)) for v in prior] if prior else None
    table = duty_table(data, n)
    data = with_duty(data, table)

    def residuals(q: list[float]) -> list[float]:
        p, x0 = _decode(q, tr0)
        sim = simulate(p, x0, data, 0, n)
        r = [sim[i] - y for i, y in zip(idx, ys)]
        if log_prior:
            r += [PRIOR_WEIGHT * (a - b) for a, b in zip(q[:7], log_prior)]
        return r

    rng = random.Random(seed)
    starts = [list(start or DEFAULT_PARAMS)]
    if start:
        starts.append(list(DEFAULT_PARAMS))
    for _ in range(restarts):
        starts.append([math.exp(rng.uniform(math.log(0.002), math.log(2))) for _ in range(7)])
    best: tuple[float, list[float]] | None = None
    for p0 in starts:
        q = _clip_q([math.log(max(v, PARAM_MIN)) for v in p0] + [tr0 + 5, tr0])
        r = residuals(q)
        cost = sum(v * v for v in r)
        lam = 1e-2
        for _ in range(max_iter):
            jac = []
            for k in range(len(q)):
                h = 1e-4 if k < 7 else 1e-3
                qk = q[:]
                qk[k] += h
                rk = residuals(qk)
                jac.append([(a - b) / h for a, b in zip(rk, r)])
            jtj = [[sum(x * y for x, y in zip(jac[a], jac[b])) for b in range(len(q))] for a in range(len(q))]
            jtr = [sum(x * y for x, y in zip(jac[a], r)) for a in range(len(q))]
            improved = False
            while lam < 1e8:
                aug = [row[:] for row in jtj]
                for d in range(len(q)):
                    aug[d][d] += lam * (jtj[d][d] + 1e-9)
                delta = _solve(aug, [-v for v in jtr])
                if delta is None:
                    lam *= 10
                    continue
                q_new = _clip_q([a + b for a, b in zip(q, delta)])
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
    p, x0 = _decode(best[1], tr0)
    fit_r = residuals(best[1])[:len(idx)]
    return FitResult(p, x0, math.sqrt(sum(v * v for v in fit_r) / len(idx)), len(idx), table)


def bound_hits(params: Sequence[float]) -> list[str]:
    """GUARDED 中贴到上下界（5% 以内）的参数名。"""
    return [k for k, v in zip(NAMES, params)
            if k in GUARDED and (v <= PARAM_MIN * 1.05 or v >= PARAM_MAX * 0.95)]


# ---------------------------------------------------------------- 盲测

def _rmse(errors: Sequence[float]) -> float | None:
    return round(math.sqrt(sum(e * e for e in errors) / len(errors)), 3) if errors else None


def blind_test(fit_result: FitResult, data: ThermalData, test_start: int, test_end: int | None = None) -> BlindTest:
    """只在测试日取起点，跨日实测仅作评分；保持起点供暖需求、预设、设定、室外温度和云量。
    回温事件按供热需求识别，不按燃烧启停识别。燃烧占比口径下，需求开启时按训练段同一预设的期望燃烧占比预测，不读取未来实际燃烧和天气。"""
    p = fit_result.params
    data = with_duty(data, fit_result.duty)
    x = observe(p, fit_result.x0, data, test_start)
    n = len(data.heat)
    demand = data.demand or data.heat
    model: dict[int, list[float]] = {h: [] for h in HORIZONS_H}
    base: dict[int, list[float]] = {h: [] for h in HORIZONS_H}
    events: list[dict[str, Any]] = []
    for i in range(test_start, n if test_end is None else test_end):
        last = data.room[i]
        x = _correct(x, last)
        is_event = (
            demand[i] > 0 and i >= EVENT_STOP_STEPS
            and not any(demand[i - EVENT_STOP_STEPS:i])
        )
        regular = (i - test_start) % ORIGIN_STEP == 0
        if last is not None and (regular or is_event):
            duty = expected_duty(fit_result.duty, data.mode[i])
            sun = sun_forecast(data.times[i], data.cloud[i], max(HORIZONS_H) * 12)
            for hz in HORIZONS_H if regular else (EVENT_HORIZON_H,):
                k = i + hz * 12
                if k >= n or data.room[k] is None:
                    continue
                pred = _room_at(p, x, k - i, 0 if demand[i] else None, data.setpoint[i], data.t_out[i], duty, sun)
                err = pred - data.room[k]
                if is_event and hz == EVENT_HORIZON_H:
                    events.append({
                        "at": data.times[i].isoformat(),
                        "error_4h": round(err, 3),
                        "persistence_error_4h": round(last - data.room[k], 3),
                        "actual_rise_4h": round(data.room[k] - last, 3),
                    })
                if regular:
                    model[hz].append(err)
                    base[hz].append(last - data.room[k])
        x = step(p, x, data.heat[i], data.setpoint[i], data.t_out[i], data.sol[i])
    horizons = {
        h: {"model_rmse": _rmse(model[h]), "persistence_rmse": _rmse(base[h]), "n": len(model[h])}
        for h in HORIZONS_H
    }
    return BlindTest(horizons, events)


def readiness(records: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """达标判定：累计 ≥3 次停供后回温事件且其 4 小时误差 RMSE ≤0.3°C；
    最近 7 份日盲测合计的 4 小时 RMSE ≤0.3°C 且不劣于「室温不变」假设。"""
    events = [e for r in records for e in r.get("events", [])]
    ev_rmse = _rmse([e["error_4h"] for e in events])
    recent = [r for r in records if (r.get("horizons") or {}).get(str(EVENT_HORIZON_H), {}).get("n")][-READY_DAYS:]
    sq_m = sq_b = cnt = 0.0
    for r in recent:
        h = r["horizons"][str(EVENT_HORIZON_H)]
        sq_m += (h["model_rmse"] or 0) ** 2 * h["n"]
        sq_b += (h["persistence_rmse"] or 0) ** 2 * h["n"]
        cnt += h["n"]
    m4 = round(math.sqrt(sq_m / cnt), 3) if cnt else None
    b4 = round(math.sqrt(sq_b / cnt), 3) if cnt else None
    reasons = []
    if len(events) < READY_EVENTS:
        reasons.append(f"停供后回温事件 {len(events)}/{READY_EVENTS} 次")
    elif ev_rmse is None or ev_rmse > READY_RMSE:
        reasons.append(f"回温事件 4 小时预测 RMSE {ev_rmse}°C > {READY_RMSE}")
    if len(recent) < READY_DAYS:
        reasons.append(f"日盲测 {len(recent)}/{READY_DAYS} 天")
    elif m4 is None or m4 > READY_RMSE or (b4 is not None and m4 > b4):
        reasons.append(f"近 {READY_DAYS} 天 4 小时预测 RMSE {m4}°C（「室温不变」为 {b4}°C）未达标")
    return {
        "ready": not reasons,
        "events": len(events),
        "event_rmse_4h": ev_rmse,
        "days": len(recent),
        "model_rmse_4h": m4,
        "persistence_rmse_4h": b4,
        "reasons": reasons,
    }


# ---------------------------------------------------------------- 共享规划

def _room_at(p: Sequence[float], x: Sequence[float], steps: int, start_step: int | None,
             flow: float, t_out: float, duty: float = 1.0, sun: Sequence[float] | None = None) -> float:
    """start_step 之前不供热、之后按 flow 和期望供热输入 duty 持续供热（None 表示全程不供热）；sun 为逐步日照标志。"""
    for k in range(steps):
        h = duty if start_step is not None and k >= start_step else 0.0
        x = step(p, x, h, flow, t_out, sun[k] if sun else 0.0)
    return x[1]


def shadow_plan(
    p: Sequence[float],
    x: Sequence[float],
    now: datetime,
    arrival: datetime,
    target: float,
    flow: float,
    t_out: float,
    existing_start: datetime | None,
    duty: float = 1.0,
    cloud: float | None = None,
) -> dict[str, Any]:
    """按模型估算：到点达到目标的最晚开始供热时刻，以及按现有逻辑开始时刻的到点室温。"""
    steps = max(int((arrival - now) / GRID_STEP), 0)
    sun = sun_forecast(now, cloud, steps)
    def to_step(at: datetime | None) -> int:
        return 0 if at is None or at <= now else min(int((at - now) / GRID_STEP), steps)
    full = _room_at(p, x, steps, 0, flow, t_out, duty, sun)
    suggested: datetime | None = None
    if full >= target:
        lo, hi = 0, steps
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if _room_at(p, x, steps, mid, flow, t_out, duty, sun) >= target:
                lo = mid
            else:
                hi = mid - 1
        suggested = arrival if lo == steps else now + GRID_STEP * lo
    existing = _room_at(p, x, steps, to_step(existing_start), flow, t_out, duty, sun)
    return {
        "arrival_at": arrival.isoformat(),
        "target": target,
        "assumed_flow": flow,
        "assumed_t_out": round(t_out, 1),
        "model_start_at": suggested.isoformat() if suggested else None,
        "model_late": suggested is None,
        "room_at_arrival_if_start_now": round(full, 2),
        "existing_start_at": existing_start.isoformat() if existing_start else None,
        "room_at_arrival_existing": round(existing, 2),
    }


@dataclass(frozen=True)
class ThermalPolicy:
    params: tuple[float, ...]
    state: tuple[float, ...]
    outdoor: float
    duty: float = 1.0
    """供热时的期望供热输入（燃烧占比口径下为期望燃烧占比）。"""
    now: datetime | None = None
    cloud: float | None = None

    def __post_init__(self) -> None:
        if len(self.params) != len(NAMES) or not all(
            (0 if name == "b3" else PARAM_MIN) <= v <= PARAM_MAX for name, v in zip(NAMES, self.params)
        ):
            raise ValueError("热模型参数无效")
        if len(self.state) != 3 or not all(STATE_MIN <= v <= STATE_MAX for v in self.state):
            raise ValueError("热模型状态无效")
        if not math.isfinite(self.outdoor):
            raise ValueError("热模型室外温度无效")
        if not 0 <= self.duty <= 1:
            raise ValueError("热模型期望燃烧占比无效")

    def can_coast(self, minutes: float, target: float) -> bool:
        """停供后至下次允许恢复前，每一步都要能守住低目标。"""
        x = self.state
        for sol in sun_forecast(self.now, self.cloud, math.ceil(minutes / 5)):
            x = step(self.params, x, 0, 0, self.outdoor, sol)
            if x[1] <= target:
                return False
        return True

    def flow_for(self, duration: timedelta, target: float, low: int, high: int) -> int:
        """选能达到目标的最低整数设定，无法达到时保持上限。"""
        steps = max(1, duration // GRID_STEP)
        sun = sun_forecast(self.now, self.cloud, steps)
        while low < high:
            mid = (low + high) // 2
            if _room_at(self.params, self.state, steps, 0, mid, self.outdoor, self.duty, sun) >= target:
                high = mid
            else:
                low = mid + 1
        return low


def heat_now(hvac: str | None, preset: str | None, setpoint: float | None,
             duty: dict[str, Any] | None = None, burning: bool | None = None) -> tuple[float, float]:
    """当前供热输入。模型带燃烧占比表时按实际燃烧状态取 1 / 0，状态未知取期望占比。"""
    on = hvac == "heat" and preset in HEAT_PRESETS and setpoint is not None
    if not on:
        return 0.0, 0.0
    if duty is None:
        return 1.0, float(setpoint)  # type: ignore[arg-type]
    h = expected_duty(duty, preset) if burning is None else float(burning)
    return h, float(setpoint)  # type: ignore[arg-type]


def advance(p: Sequence[float], x: Sequence[float], at: datetime, elapsed: timedelta, room: float | None,
            heat: tuple[float, float], t_out: float, cloud: float | None) -> tuple[float, float, float]:
    """运行时推进观测器：先用当前实测校正，再从 at 起按经过时间分步推进（最多 2 小时）。"""
    x = _correct(x, room)
    steps = min(max(round(elapsed / GRID_STEP), 0), 24)
    for sol in sun_forecast(at, cloud, steps):
        x = step(p, x, heat[0], heat[1], t_out, sol)
    return x  # type: ignore[return-value]
