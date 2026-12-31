"""FR-18 自包含 Markdown 分析报告的渲染（纯函数，不读取 HA；纯热模型版）。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from .params import DEGREE_DAY_BASE, LIMIT_LOW_MINUTES, LIMIT_OVERSHOOT_MINUTES, PARAM_SPECS
from .series import Series, to_float

ANALYSIS_PROMPT = (
    "请依据本报告分析地暖锅炉纯热模型系统的运行表现。先说明数据覆盖、缺失和结论可信度，再评估控温误差"
    "（稳态舒适 95% 分位偏差、剧变天气恢复表现、到点达标与过冲）、热模型参数稳定性、预测误差、燃气消耗及可辨别的启停情况；"
    "安全优先，舒适与节能同等重要。区分事实与推测，指出可能原因，并给出有优先级的改进建议、预期风险与验证方法。"
    "不要假定缺失数据存在，也不要仅凭启停次数或总燃气量（含生活用气）宣称节气。安全范围未知时不要建议突破限制；"
    "不要直接操作设备或修改参数，所有建议由用户确认。"
)

SYSTEM_OVERVIEW = """\
- 燃气锅炉（林内，型号代码 0F06000C，经林内云端集成接入 HA）+ 五回路地暖；各回路温控面板独立控制，本系统不控制面板。
- 主卧、次卧、书房为木地板，其余为地砖。
- 本系统是 HA 自建集成：基于 2 状态灰箱 RC 热模型 + 温和在线偏差观测器 + 12 小时逐小时天气预报，每 10 分钟通过 12 小时滚动优化（Mini-MPC）计算供暖需求与普通模式出水设定，经唯一控制闸门下发。
- 天气（和风天气）与锅炉接入均依赖云端。"""

CONTROL_LOGIC = f"""\
1. 模式：睡眠 / 离家（工作日且「工作日休假」关闭，或「今天离家」）/ 舒适，各有目标室温；到点容差 P-11、完整目标宽限 P-12。
2. 室温：参与控制的传感器 20 分钟均值加权平均；失效或读数长期不变时临时屏蔽；传感器之间不相互比较，局部热源靠安装位置规避。
3. 热模型：2 状态灰箱 RC 模型（地暖层 Tf、室温 Tr，5 个带独立物理边界的参数 a1/a2/b1/b2/b3），配合温和在线偏差补偿 d（开窗或传感器变动时冻结 d）与 5 分钟精准累计燃烧占比。
4. 决策：每 10 分钟接入未来 12 小时逐小时温度与云量预报，在 [P-08, P-09] 整数出水档位与开停时机上做统一 12 小时轻量滚动优化，同时内置林内写入限频与最短开停约束。供暖固定使用普通模式。
5. 安全护栏与停供：舒适过热（高于目标 0.5°C）先降出水下限，确认处于下限 {LIMIT_LOW_MINUTES} 分钟且过热 {LIMIT_OVERSHOOT_MINUTES} 分钟后直接停供（默认切林内户外模式防冻待机），降至目标 − P-11 恢复；停供前受燃烧保护 X-31/X-32 约束。室温低于目标 0.8°C 以上时硬防呆禁止停供或降档。全部室温或室外温度失联超时时按 FR-09 执行 45°C 安全保底。
6. 闸门：校验总控、暂停开关、热模型就绪、输入、上下限（独立 ≥45°C）与锅炉模式；林内写操作间隔 ≥P-15、24 小时 ≤P-16 次，只操作采暖 climate，仅以普通模式独立设定回读确认执行。
7. 每日任务：每天 06:30 运行，汇总近 3 日控温与启停指标、将 5 分钟特征追加写入独立 60 天历史文件、按「决策当刻预报 + 模型计划」对昨日预测评分；若「每日自动更新模型」开启，拟合新参数并经物理范围、单日 1.5 倍变幅上限与近 3 天验证集三道护栏检验，不通过则沿用上一版稳定模型并通知，永不自动停机或切回旧曲线。"""

LIMITATIONS = """\
- 燃气表读数包含生活热水及其他生活用气，无法分离纯采暖用气；每度日用气量仅供参考。
- 林内 climate 的 current_temperature 是目标值副本，不是实测出水水温；设温命令后本地目标值可能乐观更新。
- 燃烧状态 32「燃烧中」按采暖燃烧计入点火统计与热模型输入（「热水加热」不计）；该对应关系由用户观察确认，未经厂家文档核实。
- 锅炉内部在低负荷时的自行启停无法被外部控制消除；户外防冻模式实际行为以林内设备为准。
- 回水管壁温度不代表水温，仅记录观察，不参与控制与安全校验。
- 室温不能代表地面温度；出水安全范围须依据设备和地暖构造确认。
- HA Recorder 原始状态历史默认保留约 10 天；热模型另独立保留最近 60 天 5 分钟特征数据。"""

MAX_ROWS_PER_SERIES = 3000
TEMPERATURE_REPORT_INTERVAL = timedelta(minutes=10)
MODE_NAMES = {
    "off": "关闭",
    "heat": "采暖（预设未知）",
    "normal": "普通",
    "energy_saving": "节能",
    "outdoor": "户外",
    "rapid": "快速",
}


def sample_temperature_history(series: Series) -> Series:
    """保留间隔至少 10 分钟的实测值，以及缺失和恢复状态。"""
    result: Series = []
    last_sample: datetime | None = None
    for at, value in sorted(series, key=lambda sample: sample[0]):
        if to_float(value) is None:
            result.append((at, value))
            last_sample = None
        elif last_sample is None or at - last_sample >= TEMPERATURE_REPORT_INTERVAL:
            result.append((at, value))
            last_sample = at
    return result


@dataclass
class ReportSeries:
    name: str
    entity_id: str | None
    unit: str
    kind: str
    rows: list[tuple[str, ...]] = field(default_factory=list)
    columns: tuple[str, ...] = ("时间", "值")
    note: str | None = None


@dataclass
class ReportData:
    generated_at: datetime
    start: datetime
    end: datetime
    timezone: str
    params: dict[str, float]
    param_version: str
    param_history: list[dict[str, Any]]
    schedule: dict[str, str]
    sensors: list[dict[str, Any]]
    entities: dict[str, str | None]
    safety: dict[str, bool]
    status: dict[str, Any]
    series: list[ReportSeries]
    events: list[dict[str, Any]]
    daily: list[dict[str, Any]]
    thermal: dict[str, Any] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)


def _cell(value: Any) -> str:
    if value is None:
        return "—"
    return str(value).replace("|", "\\|").replace("\n", " ")


def _known(value: Any) -> Any:
    return value if value is not None else "未知"


def _arrival_criteria(value: dict[str, float] | None) -> str:
    if not value or "comfort_tolerance" not in value or "arrival_grace" not in value:
        return "口径未知"
    return f"{value['comfort_tolerance']}°C / {value['arrival_grace']} 分钟"


def _table(columns: tuple[str, ...] | list[str], rows: list[tuple[Any, ...]] | list[list[Any]]) -> list[str]:
    lines = ["| " + " | ".join(columns) + " |", "|" + "---|" * len(columns)]
    lines += ["| " + " | ".join(_cell(c) for c in row) + " |" for row in rows]
    return lines


def render(data: ReportData) -> str:
    out: list[str] = []
    add = out.append
    add("# 地暖锅炉自动控制系统 运行分析报告")
    add("")
    add("> 本报告可能包含家庭作息和设备使用信息，分享前请审阅。报告不包含令牌、密码或密钥。")
    add("")
    add("## 1. 分析提示词")
    add("")
    add("> " + ANALYSIS_PROMPT)
    add("")
    add("## 2. 报告范围")
    add("")
    out += _table(("项目", "内容"), [
        ("生成时间", data.generated_at.isoformat()),
        ("时间范围", f"{data.start.isoformat()} ~ {data.end.isoformat()}"),
        ("时区", data.timezone),
        ("当前参数版本", data.param_version),
    ])
    add("")
    add("## 3. 系统概况、控制目标与逻辑")
    add("")
    add(SYSTEM_OVERVIEW)
    add("")
    add("控制目标：安全 > 舒适与节能（并列）> 可追溯 > 可迭代。"
        "控温验收目标：天气稳定时舒适 95% 偏差 ≤0.5°C、到点不低于目标 − 0.5°C 且 60 分钟内达标；"
        "天气剧变时最大偏离 ≤0.8°C，3～6 小时内拉回 ±0.3°C 内。")
    add("")
    add(CONTROL_LOGIC)
    add("")
    add("### 已知限制")
    add("")
    add(LIMITATIONS)
    add("")
    add("## 4. 当前有效配置")
    add("")
    add("### 4.1 运行状态与安全核实")
    add("")
    out += _table(("项目", "值"), [(k, v) for k, v in data.status.items()])
    add("")
    out += _table(("安全 / 能力核实项", "状态"), [
        (k, "已由用户确认" if v else "未确认（视为未知）") for k, v in data.safety.items()
    ])
    add("")
    add("### 4.2 实体")
    add("")
    out += _table(("用途", "实体 ID"), [(k, v or "未配置") for k, v in data.entities.items()])
    add("")
    add("### 4.3 时段")
    add("")
    out += _table(("时段", "时间"), list(data.schedule.items()))
    add("")
    add("### 4.4 室温传感器")
    add("")
    out += _table(("实体", "名称", "权重", "用途"), [
        (s["entity_id"], s.get("name"), s.get("weight"),
         "参与控制" if s.get("role") == "control" else "仅监测")
        for s in data.sensors
    ])
    add("")
    add("### 4.5 参数")
    add("")
    out += _table(("编号", "名称", "值", "单位", "允许范围"), [
        (spec.code, spec.label, data.params.get(key), spec.unit, f"{spec.minimum}–{spec.maximum}")
        for key, spec in PARAM_SPECS.items()
    ])
    add("")
    add("### 4.6 参数变更记录")
    add("")
    if data.param_history:
        out += _table(("版本", "时间", "来源", "变更", "依据"), [
            (h.get("version"), h.get("at"), h.get("source"),
             "; ".join(f"{k}: {v[0]} → {v[1]}" for k, v in (h.get("changes") or {}).items()),
             h.get("reason"))
            for h in data.param_history
        ])
    else:
        add("无可获得的参数变更记录。")
    add("")
    add("### 4.7 热模型状态与近期在线评估")
    add("")
    th = data.thermal or {}
    model = th.get("model")
    if model:
        obs = th.get("state") or {}
        out += _table(("项目", "值"), [
            ("协议", model.get("protocol")),
            ("最近拟合时间", model.get("fitted_at")),
            ("训练样本点 / 拟合 RMSE", f"{model.get('points')} 点 / {model.get('rmse')}°C"),
            ("参数 (a1, a2, b1, b2, b3)", model.get("params")),
            ("期望燃烧占比", model.get("duty")),
            ("最近观测状态 (Tf, Tr, d)", obs),
            ("最近更新结果", th.get("last_update")),
        ])
        tests = [t for t in (th.get("tests") or []) if t.get("horizons")][-14:]
        if tests:
            add("")
            out += _table(
                ("日期", "2h 模型/基线 (°C)", "4h 模型/基线 (°C)", "6h 模型/基线 (°C)", "4h 样本数"),
                [(
                    t.get("day"),
                    f"{_known((t['horizons'].get('2') or {}).get('model_rmse'))} / {_known((t['horizons'].get('2') or {}).get('persistence_rmse'))}",
                    f"{_known((t['horizons'].get('4') or {}).get('model_rmse'))} / {_known((t['horizons'].get('4') or {}).get('persistence_rmse'))}",
                    f"{_known((t['horizons'].get('6') or {}).get('model_rmse'))} / {_known((t['horizons'].get('6') or {}).get('persistence_rmse'))}",
                    _known((t['horizons'].get('4') or {}).get('n')),
                ) for t in tests],
            )
    else:
        add("尚未建立热模型。")
    add("")
    add("## 5. 每日指标")
    add("")
    add(f"口径：度日数 = max({DEGREE_DAY_BASE}°C − 室外日均温, 0)；燃气为燃气表累计读数差（含生活用气）；"
        "舒适 95% 偏差为舒适时段（排除开窗冻结）室温与目标绝对偏差的 95% 分位数；"
        "到点低于容差统计至首次达到目标 − P-11；完整目标迟到从 P-12 宽限结束起统计至首次达到完整目标。")
    add("")
    if data.daily:
        out += _table(
            ("日期", "覆盖率", "燃气 m³", "度日", "m³/度日", "室外均温", "室温均值", "舒适 P95 偏差",
             "最大过冲", "到点低于容差(分)", "宽限后未达完整目标(分)", "统计口径 P-11 / P-12",
             "需求切换", "供暖启停切换", "燃烧器点火", "燃烧时长(分)", "每次燃烧时长(分)"),
            [(
                d["day"],
                ", ".join(f"{k} {v:.0%}" for k, v in d["coverage"].items()),
                d["gas_m3"], d["degree_days"],
                _known(d.get("gas_per_degree_day")) if d.get("degree_days") != 0 else "不适用",
                d["t_out_mean"], d["room_mean"], _known(d.get("comfort_p95_error")), d["max_overshoot"],
                _known(d.get("arrival_below_tolerance_minutes")), _known(d.get("full_target_late_minutes")),
                _arrival_criteria(d.get("arrival_criteria")),
                d["demand_switches"], d["hvac_switches"],
                d["burner_starts"] if d["burner_starts"] is not None else "未知",
                d.get("burner_minutes") if d.get("burner_minutes") is not None else "未知",
                ", ".join(str(v) for v in d.get("burner_runs", [])) or "无完整周期或未知",
            ) for d in data.daily],
        )
        preset_rows = [
            (d["day"], MODE_NAMES.get(m, m), st.get("minutes"), _known(st.get("t_out_mean")),
             _known(st.get("burner_starts")), _known(st.get("starts_per_hour")), _known(st.get("burn_minutes")),
             _known(st.get("mean_run_minutes")), _known(st.get("mean_idle_minutes")))
            for d in data.daily for m, st in (d.get("preset_stats") or {}).items()
        ]
        if preset_rows:
            add("")
            add("### 按锅炉实际模式分组的燃烧启停")
            add("")
            out += _table(
                ("日期", "模式", "时长(分)", "室外均温", "燃烧器点火", "点火/小时", "燃烧时长(分)",
                 "平均每次燃烧(分)", "平均停歇(分)"),
                preset_rows,
            )
    else:
        add("所选时段没有可计算的每日指标。")
    add("")
    add("## 6. 控制事件、执行结果与告警")
    add("")
    if data.events:
        out += _table(("时间", "类型", "说明"), [
            (e.get("at"), e.get("type"), e.get("message")) for e in data.events
        ])
    else:
        add("所选时段没有可获得的控制事件记录（记录可能已超出保留期或集成未运行）。")
    add("")
    add("## 7. 详细历史")
    add("")
    add("区分：原始状态变化（HA Recorder 状态记录，状态不变时不产生新记录）与长期统计聚合值；设定值、累计值与实测值分别标注。")
    add("")
    for s in data.series:
        add(f"### {s.name}")
        add("")
        add(f"- 实体：`{s.entity_id or '未配置'}`；单位：{s.unit or '—'}；数据类型：{s.kind}")
        if s.note:
            add(f"- 说明：{s.note}")
        rows = s.rows
        if len(rows) > MAX_ROWS_PER_SERIES:
            add(f"- 记录 {len(rows)} 条，仅列出最后 {MAX_ROWS_PER_SERIES} 条")
            rows = rows[-MAX_ROWS_PER_SERIES:]
        add("")
        if rows:
            out += _table(s.columns, rows)
        else:
            add("无记录。")
        add("")
    add("## 8. 数据缺失与说明")
    add("")
    if data.notes:
        out += [f"- {n}" for n in data.notes]
    else:
        add("- 未发现读取错误。")
    add("")
    return "\n".join(out)
