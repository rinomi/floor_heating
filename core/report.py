"""FR-18 自包含 Markdown 分析报告的渲染（纯函数，不读取 HA）。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from .params import PARAM_SPECS
from .series import Series, to_float

ANALYSIS_PROMPT = (
    "请依据本报告分析地暖锅炉系统的运行表现。先说明数据覆盖、缺失和结论可信度，再评估舒适达标、"
    "温度过冲、预热、燃气消耗及可辨别的启停情况；安全优先，舒适与节能同等重要。区分事实与推测，指出可能原因，并给出有优先级的"
    "参数或算法改进建议、预期风险、验证方法和回退条件。不要假定缺失数据存在，也不要仅凭启停次数或"
    "历史回放宣称节气。安全范围未知时不要建议突破限制；不要直接操作设备或修改参数，所有建议由用户确认。"
)

SYSTEM_OVERVIEW = """\
- 燃气锅炉（林内，型号代码 0F06000C，经林内云端集成接入 HA）+ 五回路地暖；各回路温控面板独立控制，本系统不控制面板。
- 主卧、次卧、书房为木地板，其余为地砖。
- 本系统是 HA 自建集成：每 10 分钟按时间表、室外温度和室温计算出水温度与供暖需求，经唯一控制闸门下发。
- 天气（和风天气）与锅炉接入均依赖云端。"""

CONTROL_LOGIC = """\
1. 模式：睡眠 / 离家（工作日且「今天在家」关闭，或「今天离家」）/ 舒适，各有目标室温；预热按完整目标减 min(P-11, 回温速度 × P-12 / 60) 规划，实际仍向完整目标控制；到点及宽限内达标均非保证。
2. 室温：参与控制的传感器 20 分钟均值加权平均；失效或读数长期不变时临时屏蔽；传感器之间不相互比较，局部热源靠安装位置规避。
3. 出水 = P-04 + P-05 ×（20 − 有效室外温度）+（目标 − 20）× 目标平移系数 + 积分；有效室外温度取当前值与未来 2 小时逐小时预报的平均值（降温、回暖都提前反映）；室外温度超出 X-28～X-29 视为输入无效。
4. 积分：P-06 ×（目标 − 室温）× 周期小时数，限制在 ±P-07，含防饱和；开窗冻结（门窗传感器开窗，或任一参与控制的传感器自身 10 分钟内快速下降 / 关窗后快速回升）、供暖需求关闭、暂停或执行失败时不累加。
5. 供暖需求：离家 / 睡眠按 X-04 回差；室温高于舒适目标 0.5°C 时先建议出水下限，确认低设定及持续过热均满足 X-13 / X-15 后，若启用节能阶段则先切林内节能模式并再等 X-15，仍过热才请求停供；降至目标 − P-11 恢复并退出节能阶段。停供默认切林内户外模式（防冻待机）而非关机。锅炉处于燃烧中且本段燃烧不足 X-31 分钟时推迟停供，最多推迟 X-32 分钟。请求开停不等于燃烧器点火。
6. 闸门：校验总控、暂停自动控制开关、输入、建议、上下限和锅炉模式；已确认设备设定下限为 45°C；林内写操作间隔 ≥ P-15、24 小时 ≤ P-16 次，只操作采暖 climate，不操作生活热水；仅以独立设定回读确认执行。
7. 每日分析：每天 06:30 自动运行，也可手动触发；在 HA 本地按固定规则复盘最近 3 个完整日，不调用 AI。数据覆盖率不足 90% 或到点 / 过冲证据不足时不调参；回温不足与过冲并存时同时记录证据，不片面调整。已接管（FR-17 初始校准通过）且证据充分、通过留出日期验证时，每次最多自动调整一个参数（P-04 / P-05 / P-10），相对用户设定或校准值的累计变化有上限（P-04 ±3°C、P-05 ±0.3、P-10 ±0.2°C/h），超出则只提示；「每日分析与自动调参」开关关闭时不运行定时分析，手动运行也只记录建议。分析可能更新掉温系数估计，该估计不属于参数表中的配置值。
8. AI 报告分析：由用户将本报告交给 AI 后进行，与上述每日固定规则分析不同。可依据证据评估全部参数、时段和传感器配置，不受固定规则候选范围限制；安全边界和林内写入限制不得绕过，建议均须用户确认后实施。"""

LIMITATIONS = """\
- 燃气表读数包含生活热水及其他生活用气，无法分离纯采暖用气；每度日用气量仅供参考。
- 林内 climate 的 current_temperature 是目标值副本，不是实测出水水温；设温命令后本地目标值可能乐观更新。
- 燃烧状态 32「燃烧中」按采暖燃烧计入点火统计（「热水加热」不计）；该对应关系由用户观察确认，未经厂家文档核实。
- 锅炉内部在低负荷时的自行启停无法被外部控制消除；节能 / 户外模式的实际回水与防冻行为以林内设备为准。
- 回水管壁温度不代表水温；南阳台照度 1000 lx 封顶，只能粗略标记明亮时段，不能测量太阳辐射。
- 室温不能代表地面温度；出水安全范围须依据设备和地暖构造确认。
- 原始状态历史默认保留约 10 天，超出部分不可恢复。"""

MAX_ROWS_PER_SERIES = 3000
TEMPERATURE_REPORT_INTERVAL = timedelta(minutes=10)
MODE_NAMES = {"off": "关闭", "heat": "采暖（预设未知）", "normal": "普通", "energy_saving": "节能",
              "outdoor": "户外", "rapid": "快速"}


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
    """「原始状态变化」或「长期统计（小时均值/最小/最大）」等。"""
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
    add("控制目标：安全 > 舒适与节能（并列）> 可追溯 > 可迭代。舒适示意：在家 20–21°C、睡眠约 18°C、离家暂定 17°C。")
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
    add("下表最后一列表示每日固定规则分析是否可自动调整该参数（受累计变化上限约束），"
        "不限制 AI 报告分析可以评估的参数范围。「否」不代表该值已验证合理或永远不能调整。")
    add("")
    out += _table(("编号", "名称", "值", "单位", "允许范围", "每日分析可自动调整"), [
        (spec.code, spec.label, data.params.get(key), spec.unit,
         f"{spec.minimum}–{spec.maximum}", "是" if spec.auto_tunable else "否")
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
    add("## 5. 每日指标")
    add("")
    add("口径：度日数 = max(度日基准 − 室外日均温, 0)；燃气为燃气表累计读数差（跳过归零/换表）；"
        "度日数为零时每度日用气量标为不适用。燃气含生活用气。到点低于容差统计至首次达到目标 − P-11；"
        "完整目标迟到从 P-12 宽限结束起统计至首次达到完整目标；已在宽限内达到则为零。"
        "按计划目标的历史变化及 5 分钟采样估计，缺失 / 排除数据标为未知。"
        "使用分析时参数重新计算历史，不代表历史当时的策略效果；不同口径不能直接比较。"
        "旧口径仅表示宽限后低于容差的时长，不与新指标混同。")
    add("燃烧时长按 5 分钟采样估计；每次燃烧时长与短周期仅统计当日内起止均可确认的完整周期。")
    add("")
    if data.daily:
        out += _table(
            ("日期", "覆盖率", "燃气 m³", "度日", "m³/度日", "室外均温", "室温均值", "最大过冲",
             "到点低于容差(分)", "宽限后未达完整目标(分)", "旧口径：宽限后低于容差(分)", "统计口径 P-11 / P-12",
             "积分均值", "日照标记(分)", "需求切换", "供暖启停切换", "燃烧器点火",
             "燃烧时长(分)", "每次燃烧时长(分)", "短周期次数", "过渡期"),
            [(
                d["day"],
                ", ".join(f"{k} {v:.0%}" for k, v in d["coverage"].items()),
                d["gas_m3"], d["degree_days"],
                _known(d.get("gas_per_degree_day")) if d.get("degree_days") != 0 else "不适用",
                d["t_out_mean"], d["room_mean"], d["max_overshoot"],
                _known(d.get("arrival_below_tolerance_minutes")), _known(d.get("full_target_late_minutes")),
                _known(d.get("arrival_miss_minutes")),
                _arrival_criteria(d.get("arrival_criteria")),
                d["integral_mean"], d["sun_minutes"], d["demand_switches"], d["hvac_switches"],
                d["burner_starts"] if d["burner_starts"] is not None else "未知",
                d.get("burner_minutes") if d.get("burner_minutes") is not None else "未知",
                ", ".join(str(v) for v in d.get("burner_runs", [])) or "无完整周期或未知",
                d.get("short_cycles") if d.get("short_cycles") is not None else "未知",
                "是" if d["transition_day"] else "否",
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
            add("用于对比普通 / 节能 / 户外模式下的燃烧器启停频率（A/B 观察）。点火次数按点火时刻所在模式归类；"
                "平均停歇 = (模式时长 − 燃烧时长) / 点火次数；燃气表含生活用气，不按模式拆分。")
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
