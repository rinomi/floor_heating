"""常量（v0.3 纯热模型精简版）。"""

from __future__ import annotations

from typing import Final

DOMAIN: Final = "floor_heating"
NAME: Final = "地暖锅炉自动控制"

# 实体配置键（已移除节能设定回读与南阳台照度）
CONF_CLIMATE: Final = "climate_entity"
CONF_SETPOINT_NORMAL: Final = "setpoint_normal_entity"
CONF_BURNER: Final = "burner_entity"
CONF_OUTDOOR: Final = "outdoor_entity"
CONF_WEATHER: Final = "weather_entity"
CONF_GAS: Final = "gas_entity"
# 旧版本选择的外部 helper，仅用于首次启用内置开关时继承状态
CONF_SEASON: Final = "season_entity"
CONF_MANUAL: Final = "manual_entity"
CONF_HOME_TODAY: Final = "home_today_entity"
CONF_WORKDAY: Final = "workday_entity"
CONF_WINDOW: Final = "window_entity"
CONF_RETURN_PIPE: Final = "return_pipe_entity"
CONF_NOTIFY: Final = "notify_service"
CONF_ROOM_SENSORS: Final = "room_sensors"

ENTITY_KEYS: Final = (
    CONF_CLIMATE, CONF_SETPOINT_NORMAL, CONF_BURNER, CONF_OUTDOOR,
    CONF_WEATHER, CONF_GAS, CONF_WORKDAY, CONF_WINDOW, CONF_RETURN_PIPE,
)

ENTITY_LABELS: Final = {
    CONF_CLIMATE: "锅炉采暖 climate（唯一写入白名单）",
    CONF_SETPOINT_NORMAL: "普通模式采暖设定回读",
    CONF_BURNER: "锅炉燃烧状态",
    CONF_OUTDOOR: "室外温度",
    CONF_WEATHER: "天气（逐小时预报）",
    CONF_GAS: "燃气表累计读数",
    CONF_WORKDAY: "工作日",
    CONF_WINDOW: "门窗状态",
    CONF_RETURN_PIPE: "回水管壁温度（仅观察）",
}

# 集成内置开关（持久化，看门狗读取 season / manual；auto_tune 保持原实体 ID）
SWITCH_SEASON: Final = "season"
SWITCH_MANUAL: Final = "manual"
SWITCH_HOME_TODAY: Final = "home_today"
SWITCH_AWAY_TODAY: Final = "away_today"
SWITCH_MODEL_UPDATE: Final = "auto_tune"
SWITCH_LABELS: Final = {
    SWITCH_SEASON: "采暖季总控",
    SWITCH_MANUAL: "暂停自动控制",
    SWITCH_HOME_TODAY: "工作日休假",
    SWITCH_AWAY_TODAY: "今天离家",
    SWITCH_MODEL_UPDATE: "每日自动更新模型",
}
# 只对当天有效、零点自动关闭的开关；二者互斥
DAY_SWITCHES: Final = {SWITCH_HOME_TODAY: SWITCH_AWAY_TODAY, SWITCH_AWAY_TODAY: SWITCH_HOME_TODAY}
SWITCH_LEGACY: Final = {
    SWITCH_SEASON: CONF_SEASON,
    SWITCH_MANUAL: CONF_MANUAL,
    SWITCH_HOME_TODAY: CONF_HOME_TODAY,
}

# 工作日实体可来自这两个集成，二者都提供 <domain>.check_date
WORKDAY_INTEGRATIONS: Final = ("cn_workday", "workday")

# 时段
CONF_SLEEP_START: Final = "sleep_start"
CONF_SLEEP_END: Final = "sleep_end"
CONF_AWAY_START: Final = "away_start"
CONF_AWAY_END: Final = "away_end"
SCHEDULE_DEFAULTS: Final = {
    CONF_SLEEP_START: "23:00",
    CONF_SLEEP_END: "07:00",
    CONF_AWAY_START: "09:00",
    CONF_AWAY_END: "18:00",
}

CONF_PARAMS: Final = "params"
CONF_PARAMS_MIGRATION: Final = "params_migration_v3"

# 停供方式选项（固定普通模式供暖，裁决 4A；默认停供切户外防冻）
CONF_OUTDOOR_STOP: Final = "outdoor_stop_enabled"
STOP_MODE_DEFAULTS: Final = {CONF_OUTDOOR_STOP: True}

MODE_OPTIONS: Final = (
    "comfort",
    "morning",
    "sleep",
    "away",
    "preheat->comfort",
    "preheat->morning",
    "preheat->sleep",
)

# 升级清理时需移除的旧实体 key（(platform, unique_id_suffix)）
DEPRECATED_ENTITIES: Final = (
    ("switch", "model_control"),
    ("sensor", "integral"),
    ("sensor", "takeover"),
    ("sensor", "outdoor_effective"),
    ("sensor", "thermal_shadow"),
    ("sensor", "param_version"),
    ("sensor", "report_error"),
    ("binary_sensor", "sunlight"),
    ("binary_sensor", "heat_demand"),
    ("binary_sensor", "inputs_problem"),
    ("binary_sensor", "writes_paused"),
    ("button", "run_calibration"),
    ("datetime", "calibration_start"),
    ("datetime", "calibration_end"),
)

# 林内 0F06000C 预设模式标签（来自集成设备配置，§4.4）
RINNAI_PRESETS: Final = {
    "Normal Heating": "normal",
    "Heating Energy Saving": "energy_saving",
    "Heating Outdoor": "outdoor",
    "Fast Heating": "rapid",
}
PRESET_LABELS: Final = {v: k for k, v in RINNAI_PRESETS.items()}
BURNER_FAULT_STATES: Final = ("Error", "错误", "33")
# 采暖燃烧（「热水加热」为生活热水，不计入）
BURNER_BURNING_STATES: Final = ("Burning", "燃烧中", "32")

# 运行状态（供看门狗区分）
STATUS_SEASON_OFF: Final = "season_off"
STATUS_RECOVERING: Final = "recovering"
STATUS_MANUAL: Final = "manual"
STATUS_WAITING_CONFIG: Final = "waiting_config"
STATUS_RUNNING: Final = "running"
STATUS_PAUSED_FAULT: Final = "paused_fault"
STATUSES: Final = (
    STATUS_SEASON_OFF, STATUS_RECOVERING, STATUS_MANUAL, STATUS_WAITING_CONFIG,
    STATUS_RUNNING, STATUS_PAUSED_FAULT,
)

SIGNAL_UPDATE: Final = "floor_heating_update_{}"

EVENT_ADVICE: Final = "floor_heating_advice"
EVENT_EXECUTION: Final = "floor_heating_execution"
EVENT_SKIP: Final = "floor_heating_skip"
EVENT_RECOVERY: Final = "floor_heating_recovery"
EVENT_DAILY: Final = "floor_heating_daily_summary"
EVENT_PARAMS: Final = "floor_heating_param_change"
EVENT_ALERT: Final = "floor_heating_alert"
EVENT_SWITCH: Final = "floor_heating_switch"

DAILY_ANALYSIS_TIME: Final = (6, 30)
ANALYSIS_DAYS: Final = 3
RAW_HISTORY_DAYS: Final = 10
REPORT_MAX_DAYS: Final = 31
REPORT_KEEP: Final = 5
REPORT_DIR: Final = "floor_heating_reports"
REPORT_URL: Final = "/api/floor_heating/report/{report_id}"
REPORT_LINK_HOURS: Final = 24

SERVICE_GENERATE_REPORT: Final = "generate_report"
SERVICE_RUN_ANALYSIS: Final = "run_daily_analysis"
SERVICE_RESUME_WRITES: Final = "resume_writes"
