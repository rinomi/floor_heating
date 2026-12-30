"""接口数据结构（需求 §9）。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any


class Mode(StrEnum):
    COMFORT = "comfort"
    MORNING = "morning"
    SLEEP = "sleep"
    AWAY = "away"


class AdviceKind(StrEnum):
    NORMAL = "normal"
    FALLBACK = "fallback"


class ExecStatus(StrEnum):
    """§9.2 的结果分类：未执行 / 被限制、调用失败、等待反馈、反馈确认、反馈超时。"""

    NOT_EXECUTED = "not_executed"
    CALL_FAILED = "call_failed"
    AWAITING_FEEDBACK = "awaiting_feedback"
    CONFIRMED = "confirmed"
    FEEDBACK_TIMEOUT = "feedback_timeout"


EXEC_STATUS_LABELS = {
    ExecStatus.NOT_EXECUTED: "无需调整",
    ExecStatus.CALL_FAILED: "下发失败",
    ExecStatus.AWAITING_FEEDBACK: "等待设备确认",
    ExecStatus.CONFIRMED: "已执行并确认",
    ExecStatus.FEEDBACK_TIMEOUT: "设备确认超时",
}


@dataclass(frozen=True)
class Advice:
    """§9.1 集成内部建议（计算 → 控制闸门）。"""

    advice_id: str
    kind: AdviceKind
    generated_at: datetime
    heat_demand: bool
    flow_setpoint_c: int | None
    param_version: str
    reason: dict[str, Any] = field(default_factory=dict)
    preset: str | None = None
    """供暖时希望锅炉处于的预设（normal）；None 表示不指定。"""

    def as_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["kind"] = str(self.kind)
        data["generated_at"] = self.generated_at.isoformat()
        return data


@dataclass
class ExecutionResult:
    """§9.2 集成内部执行结果（闸门 → 记录）。"""

    advice_id: str
    status: ExecStatus
    at: datetime
    action: str | None = None
    old_flow: float | None = None
    new_flow: float | None = None
    old_mode: str | None = None
    new_mode: str | None = None
    feedback_source: str | None = None
    error: str | None = None

    @property
    def executed(self) -> bool:
        """旧草稿兼容字段：仅在设备回读确认后为真。"""
        return self.status is ExecStatus.CONFIRMED

    def as_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["status"] = str(self.status)
        data["status_label"] = EXEC_STATUS_LABELS[self.status]
        data["executed"] = self.executed
        data["at"] = self.at.isoformat()
        return data
