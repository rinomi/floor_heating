"""FR-02 室温测量：加权平均、失效检测，以及每个传感器自身 10 分钟变化（供 FR-05 开窗判断）。

各房间温度可能因地面材质等原因长期不同，传感器之间不做相互比较；
局部热源依靠安装位置规避（D-16）。
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum

ROLE_CONTROL = "control"
ROLE_MONITOR = "monitor"

VALID_RANGE = (0.0, 40.0)
MEAN_WINDOW = timedelta(minutes=20)
BUFFER_WINDOW = timedelta(minutes=30)
SLOPE_WINDOW = timedelta(minutes=10)
BRIEF_UNAVAILABLE_GRACE = timedelta(minutes=10)


@dataclass(frozen=True)
class RoomSensorConfig:
    entity_id: str
    name: str = ""
    weight: float = 1.0
    role: str = ROLE_CONTROL

    @classmethod
    def from_dict(cls, data: dict) -> RoomSensorConfig:
        return cls(
            entity_id=data["entity_id"],
            name=data.get("name") or data["entity_id"],
            weight=float(data.get("weight", 1.0)),
            role=data.get("role", ROLE_CONTROL),
        )

    def as_dict(self) -> dict:
        return {
            "entity_id": self.entity_id,
            "name": self.name,
            "weight": self.weight,
            "role": self.role,
        }


@dataclass(frozen=True)
class SensorReading:
    """当前 HA 状态快照；value 为 None 表示不可用 / 未知 / 非数值。"""

    value: float | None
    last_changed: datetime | None = None
    last_reported: datetime | None = None


class SensorStatus(StrEnum):
    OK = "ok"
    MONITOR = "monitor"
    INVALID = "invalid"
    STALE = "stale"
    WARMING_UP = "warming_up"


STATUS_LABELS = {
    SensorStatus.OK: "正常",
    SensorStatus.MONITOR: "仅监测",
    SensorStatus.INVALID: "不可用或超出合理范围",
    SensorStatus.STALE: "读数长时间不变（疑似异常）",
    SensorStatus.WARMING_UP: "历史不足，等待数据",
}

MASKED_NOTIFY = {SensorStatus.STALE}


@dataclass
class SensorDetail:
    entity_id: str
    name: str
    weight: float
    role: str
    status: SensorStatus
    mean_20min: float | None
    current: float | None
    note: str | None = None


@dataclass
class RoomEvent:
    entity_id: str
    kind: str  # masked / restored
    status: SensorStatus
    message: str


@dataclass
class RoomEvaluation:
    room_temp: float | None
    valid_count: int
    confidence: str  # normal / low / none
    details: list[SensorDetail]
    events: list[RoomEvent] = field(default_factory=list)
    mask_changed: bool = False
    drop_10min: float | None = None
    """参与控制的有效传感器中，自身 10 分钟降温最大者（正数表示下降）。"""
    drop_sensor: str | None = None
    rise_10min: float | None = None
    """参与控制的有效传感器中，自身 10 分钟升温最大者（正数表示上升）。"""
    rise_sensor: str | None = None


class RoomSensorTracker:
    """维护最近 30 分钟样本（采样保持），计算 20 分钟均值与斜率。"""

    def __init__(self, configs: list[RoomSensorConfig]) -> None:
        self.configs = list(configs)
        self._samples: dict[str, deque[tuple[datetime, float | None]]] = {
            c.entity_id: deque() for c in self.configs
        }
        self._prev_status: dict[str, SensorStatus] = {}

    def update_configs(self, configs: list[RoomSensorConfig]) -> None:
        self.configs = list(configs)
        for c in self.configs:
            self._samples.setdefault(c.entity_id, deque())
        for eid in list(self._samples):
            if eid not in {c.entity_id for c in self.configs}:
                del self._samples[eid]
                self._prev_status.pop(eid, None)

    def add_sample(self, entity_id: str, at: datetime, value: float | None) -> None:
        buf = self._samples.get(entity_id)
        if buf is None:
            return
        if value is not None and not VALID_RANGE[0] <= value <= VALID_RANGE[1]:
            value = None
        if buf and buf[-1][0] > at:
            # 历史回填可能乱序，保持时间有序
            items = sorted([*buf, (at, value)], key=lambda s: s[0])
            buf.clear()
            buf.extend(items)
        elif buf and buf[-1][0] == at:
            buf[-1] = (at, value)
        else:
            buf.append((at, value))

    def _prune(self, now: datetime) -> None:
        cutoff = now - BUFFER_WINDOW
        for buf in self._samples.values():
            # 保留窗口起点之前的最后一个样本，用于采样保持
            while len(buf) >= 2 and buf[1][0] <= cutoff:
                buf.popleft()

    def value_at(self, entity_id: str, at: datetime) -> float | None:
        result: float | None = None
        found = False
        for ts, value in self._samples.get(entity_id, ()):
            if ts > at:
                break
            result, found = value, True
        return result if found else None

    def _last_valid_at(self, entity_id: str) -> datetime | None:
        for ts, value in reversed(self._samples.get(entity_id, ())):
            if value is not None:
                return ts
        return None

    def mean(self, entity_id: str, now: datetime, window: timedelta = MEAN_WINDOW) -> float | None:
        """时间加权均值；要求样本覆盖窗口起点，且有效时长不少于窗口一半。"""
        buf = list(self._samples.get(entity_id, ()))
        start = now - window
        if not buf or buf[0][0] > start:
            return None
        total = 0.0
        covered = 0.0
        for i, (ts, value) in enumerate(buf):
            seg_start = max(ts, start)
            seg_end = buf[i + 1][0] if i + 1 < len(buf) else now
            seg_end = min(seg_end, now)
            if seg_end <= seg_start or value is None:
                continue
            seconds = (seg_end - seg_start).total_seconds()
            total += value * seconds
            covered += seconds
        if covered < window.total_seconds() / 2:
            return None
        return total / covered

    def evaluate(
        self,
        now: datetime,
        readings: dict[str, SensorReading],
        params: dict[str, float],
    ) -> RoomEvaluation:
        self._prune(now)
        stale_after = timedelta(hours=params["sensor_stale_hours"])
        details: list[SensorDetail] = []
        means: dict[str, float] = {}

        for cfg in self.configs:
            eid = cfg.entity_id
            reading = readings.get(eid, SensorReading(None))
            current = reading.value
            if current is not None and not VALID_RANGE[0] <= current <= VALID_RANGE[1]:
                current = None
            mean = self.mean(eid, now)
            status = SensorStatus.OK
            note = None

            if current is None:
                brief_offline = False
                if reading.value is None and mean is not None:
                    if reading.last_changed is not None:
                        elapsed = now - reading.last_changed
                        brief_offline = timedelta(0) <= elapsed <= BRIEF_UNAVAILABLE_GRACE
                    else:
                        last_valid = self._last_valid_at(eid)
                        brief_offline = (
                            last_valid is not None
                            and timedelta(0) <= now - last_valid <= BRIEF_UNAVAILABLE_GRACE
                        )
                if brief_offline:
                    status = SensorStatus.MONITOR if cfg.role == ROLE_MONITOR else SensorStatus.OK
                    note = "短暂离线，暂沿用近 20 分钟均值"
                else:
                    status = SensorStatus.INVALID
            elif reading.last_changed and now - reading.last_changed > stale_after:
                status = SensorStatus.STALE
                if reading.last_reported and now - reading.last_reported > stale_after:
                    note = "来源长时间未上报"
                else:
                    note = "来源仍在上报但数值未变，可能是稳定室温或传感器精度所致"
            elif mean is None:
                status = SensorStatus.WARMING_UP
            elif cfg.role == ROLE_MONITOR:
                status = SensorStatus.MONITOR

            if mean is not None:
                means[eid] = mean
            details.append(
                SensorDetail(eid, cfg.name, cfg.weight, cfg.role, status, mean, current, note)
            )

        valid = [d for d in details if d.status is SensorStatus.OK and d.weight > 0]
        weight_sum = sum(d.weight for d in valid)
        room = (
            sum(d.mean_20min * d.weight for d in valid) / weight_sum if weight_sum > 0 else None
        )
        confidence = "none" if not valid else ("low" if len(valid) == 1 else "normal")

        events: list[RoomEvent] = []
        mask_changed = False
        for d in details:
            prev = self._prev_status.get(d.entity_id)
            if prev is not None and prev != d.status:
                was_ok = prev in (SensorStatus.OK, SensorStatus.MONITOR)
                is_ok = d.status in (SensorStatus.OK, SensorStatus.MONITOR)
                if d.role == ROLE_CONTROL and was_ok != is_ok:
                    mask_changed = True
                if was_ok and not is_ok:
                    events.append(RoomEvent(d.entity_id, "masked", d.status,
                                            f"{d.name} 已临时屏蔽：{STATUS_LABELS[d.status]}"))
                elif not was_ok and is_ok:
                    events.append(RoomEvent(d.entity_id, "restored", prev,
                                            f"{d.name} 已恢复参与计算"))
            self._prev_status[d.entity_id] = d.status

        drop = rise = None
        drop_sensor = rise_sensor = None
        if not mask_changed:
            for d in valid:
                past = self.value_at(d.entity_id, now - SLOPE_WINDOW)
                if past is None or d.current is None:
                    continue
                change = d.current - past
                if drop is None or -change > drop:
                    drop, drop_sensor = -change, d.name
                if rise is None or change > rise:
                    rise, rise_sensor = change, d.name

        return RoomEvaluation(
            room, len(valid), confidence, details, events, mask_changed,
            drop, drop_sensor, rise, rise_sensor,
        )
