"""集成持久化：控制状态快照、参数版本、审计环形缓冲，以及独立的 60 天热模型特征库（§10、FR-12）。"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import DOMAIN
from .core.recovery import SNAPSHOT_VERSION

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
HISTORY_STORAGE_VERSION = 1
AUDIT_KEEP = timedelta(days=10)
AUDIT_MAX = 6000
PARAM_HISTORY_MAX = 200
PLAN_PREDICTIONS_MAX = 700  # 约 14 天 × 每 30 分钟一条
CONTROL_HISTORY_MAX = 20


class FloorHeatingStore:
    """高频状态快照（每 10 分钟保存一次），保持精简小巧。"""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}")
        self.data: dict[str, Any] = {}
        self.load_error: str | None = None

    async def async_load(self) -> dict[str, Any]:
        try:
            loaded = await self._store.async_load()
        except Exception as err:  # noqa: BLE001 - 损坏时不假装恢复成功
            _LOGGER.exception("读取持久化快照失败")
            self.load_error = f"读取持久化快照失败：{err}"
            loaded = None
        self.data = loaded if isinstance(loaded, dict) else {}
        self.data.setdefault("audit", [])
        self.data.setdefault("param_versions", [])
        self.data.setdefault("control_history", [])
        return self.data

    async def async_save(self, *, stamp: bool = True) -> str | None:
        """立即保存；返回错误说明（成功时为 None）。"""
        if stamp:
            self.data["version"] = SNAPSHOT_VERSION
        try:
            await self._store.async_save(self.data)
        except Exception as err:  # noqa: BLE001
            _LOGGER.exception("保存持久化快照失败")
            return f"保存持久化快照失败：{err}"
        return None

    async def async_remove(self) -> None:
        await self._store.async_remove()

    # ---------------------------------------------------------------- 审计

    def audit(self, now: datetime, kind: str, data: dict[str, Any]) -> None:
        entries: list[dict[str, Any]] = self.data["audit"]
        entries.append({"at": now.isoformat(), "type": kind, **data})
        cutoff = now - AUDIT_KEEP
        while entries and (len(entries) > AUDIT_MAX or datetime.fromisoformat(entries[0]["at"]) < cutoff):
            entries.pop(0)

    def audit_between(self, start: datetime, end: datetime) -> list[dict[str, Any]]:
        return [
            e for e in self.data["audit"]
            if start <= datetime.fromisoformat(e["at"]) <= end
        ]

    # ---------------------------------------------------------------- 参数版本

    @property
    def param_versions(self) -> list[dict[str, Any]]:
        return self.data["param_versions"]

    def latest_params(self) -> dict[str, Any] | None:
        return self.param_versions[-1] if self.param_versions else None

    def add_param_version(
        self,
        now: datetime,
        params: dict[str, float],
        source: str,
        changes: dict[str, list[Any]],
        note: str = "",
    ) -> str:
        number = (self.param_versions[-1]["number"] + 1) if self.param_versions else 1
        version = f"v{number}"
        self.param_versions.append({
            "number": number,
            "version": version,
            "at": now.isoformat(),
            "source": source,
            "changes": changes,
            "reason": note,
            "params": dict(params),
        })
        del self.param_versions[:-PARAM_HISTORY_MAX]
        return version

    # ---------------------------------------------------------------- 真实调控流水

    def add_control_history(self, record: dict[str, Any]) -> None:
        items: list[dict[str, Any]] = self.data.setdefault("control_history", [])
        items.append(record)
        del items[:-CONTROL_HISTORY_MAX]

    # ---------------------------------------------------------------- 在线决策计划预测日志

    def add_plan_prediction(self, record: dict[str, Any]) -> None:
        preds: list[dict[str, Any]] = self.data.setdefault("plan_predictions", [])
        if preds and preds[-1].get("at") == record.get("at"):
            preds[-1] = record
        else:
            preds.append(record)
        del preds[:-PLAN_PREDICTIONS_MAX]


class ThermalHistoryStore:
    """独立的 60 天 5 分钟热模型特征库（每天仅在 06:30 读写一次，不随 10 分钟快照重写）。"""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self._store: Store[dict[str, Any]] = Store(
            hass, HISTORY_STORAGE_VERSION, f"{DOMAIN}.{entry_id}.history"
        )

    async def async_load(self) -> tuple[list[list[Any]], str | None]:
        """读取 60 天特征行与对应的控制传感器配置指纹。"""
        try:
            loaded = await self._store.async_load()
        except Exception:  # noqa: BLE001
            _LOGGER.exception("读取热模型 60 天特征库失败，将从 Recorder 重新构建")
            return [], None
        if isinstance(loaded, dict) and isinstance(loaded.get("rows"), list):
            sig = loaded.get("sensor_signature")
            return loaded["rows"], (str(sig) if isinstance(sig, str) else None)
        return [], None

    async def async_load_rows(self) -> list[list[Any]]:
        rows, _ = await self.async_load()
        return rows

    async def async_save_rows(
        self,
        rows: list[list[Any]],
        updated_at: datetime,
        *,
        sensor_signature: str | None = None,
    ) -> str | None:
        try:
            payload: dict[str, Any] = {
                "updated_at": updated_at.isoformat(),
                "count": len(rows),
                "rows": rows,
            }
            if sensor_signature is not None:
                payload["sensor_signature"] = sensor_signature
            await self._store.async_save(payload)
        except Exception as err:  # noqa: BLE001
            _LOGGER.exception("保存热模型 60 天特征库失败")
            return f"保存热模型 60 天特征库失败：{err}"
        return None

    async def async_remove(self) -> None:
        await self._store.async_remove()
