"""Rolling backups of the lifetime ledger.

Every operation that can lose or move history -- merging, inheriting, a
transfer, a reset, overwriting with set_values or backfill, a restore -- takes
a snapshot first. Snapshots live in their own ``.storage`` file next to the
ledger, so the ledger file itself is never rewritten by this module, and the
newest ``BACKUP_KEEP`` are kept.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import BACKUP_KEEP, BACKUP_STORAGE_KEY, BACKUP_STORAGE_VERSION


class LedgerBackups:
    """A capped list of ledger snapshots."""

    def __init__(self, hass: HomeAssistant, keep: int = BACKUP_KEEP) -> None:
        self._store = Store[dict[str, Any]](
            hass, BACKUP_STORAGE_VERSION, BACKUP_STORAGE_KEY
        )
        self._keep = keep
        self._backups: list[dict[str, Any]] = []

    async def async_load(self) -> None:
        stored = await self._store.async_load()
        self._backups = list((stored or {}).get("backups", []))

    @callback
    def snapshot(self, ledger: dict[str, Any], reason: str) -> str:
        """Copy the ledger now; persisted shortly after.

        The copy is taken synchronously so it reflects the ledger exactly as it
        was before the caller goes on to change it.
        """
        backup_id = uuid.uuid4().hex[:12]
        self._backups.append(
            {
                "id": backup_id,
                "created": dt_util.utcnow().isoformat(),
                "reason": reason,
                # A JSON round trip is both a deep copy and a guarantee that
                # the snapshot can be written.
                "ledger": json.loads(json.dumps(ledger)),
            }
        )
        del self._backups[: -self._keep]
        self._store.async_delay_save(self._serialize, 1)
        return backup_id

    @callback
    def _serialize(self) -> dict[str, Any]:
        return {"backups": self._backups}

    async def async_flush(self) -> None:
        await self._store.async_save(self._serialize())

    @callback
    def latest_created(self) -> datetime | None:
        if not self._backups:
            return None
        return dt_util.parse_datetime(self._backups[-1]["created"])

    @callback
    def summaries(self) -> list[dict[str, Any]]:
        """Newest first, without the payload."""
        out = []
        for backup in reversed(self._backups):
            entities = backup["ledger"].get("entities", {}) or {}
            out.append(
                {
                    "id": backup["id"],
                    "created": backup["created"],
                    "reason": backup["reason"],
                    "records": len(entities),
                    "total_hours": round(
                        sum(float(r.get("on_seconds", 0.0)) for r in entities.values())
                        / 3600.0,
                        1,
                    ),
                }
            )
        return out

    @callback
    def get(self, backup_id: str) -> dict[str, Any] | None:
        for backup in self._backups:
            if backup["id"] == backup_id:
                return json.loads(json.dumps(backup["ledger"]))
        return None
