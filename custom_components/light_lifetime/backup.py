"""Rolling backups of the lifetime ledger.

Every operation that can lose or move history -- merging, inheriting, a
transfer, a reset, overwriting with set_values or backfill, a restore -- takes
a snapshot first, and one is taken daily. Snapshots live in their own
``.storage`` file next to the ledger, so the ledger file itself is never
rewritten by this module. The newest ``BACKUP_KEEP`` operation backups and the
newest ``BACKUP_KEEP_DAILY`` daily ones are kept.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    BACKUP_KEEP,
    BACKUP_KEEP_DAILY,
    BACKUP_REASON_DAILY,
    BACKUP_STORAGE_KEY,
    BACKUP_STORAGE_VERSION,
    COUNTER_KEYS,
)


class LedgerBackups:
    """A capped list of ledger snapshots."""

    def __init__(self, hass: HomeAssistant, keep: int = BACKUP_KEEP) -> None:
        self._store = Store[dict[str, Any]](
            hass, BACKUP_STORAGE_VERSION, BACKUP_STORAGE_KEY
        )
        self._keep = keep
        self._backups: list[dict[str, Any]] = []
        self._batch: list[str] | None = None

    async def async_load(self) -> None:
        stored = await self._store.async_load()
        self._backups = list((stored or {}).get("backups", []))

    @contextmanager
    def batch(self) -> Iterator[None]:
        """Group one operation over many lights under its first snapshot.

        The first snapshot is the one from before anything changed; the rest
        would only push older backups out. Must not span an await.
        """
        if self._batch is not None:
            yield
            return
        self._batch = []
        try:
            yield
        finally:
            self._batch = None

    def _prune(self) -> None:
        """Drop the oldest beyond each kind's allowance."""
        room = {True: BACKUP_KEEP_DAILY, False: self._keep}
        kept: list[dict[str, Any]] = []
        for backup in reversed(self._backups):
            daily = backup["reason"] == BACKUP_REASON_DAILY
            if room[daily] > 0:
                room[daily] -= 1
                kept.append(backup)
        self._backups = kept[::-1]

    @callback
    def snapshot(self, ledger: dict[str, Any], reason: str) -> str:
        """Copy the ledger now; persisted shortly after.

        The copy is taken synchronously so it reflects the ledger exactly as it
        was before the caller goes on to change it.
        """
        if self._batch:
            return self._batch[0]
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
        if self._batch is not None:
            self._batch.append(backup_id)
        self._prune()
        self._store.async_delay_save(self._serialize, 1)
        return backup_id

    @callback
    def _serialize(self) -> dict[str, Any]:
        return {"backups": self._backups}

    async def async_flush(self) -> None:
        await self._store.async_save(self._serialize())

    @callback
    def latest_daily(self) -> datetime | None:
        """When the last daily backup was taken."""
        for backup in reversed(self._backups):
            if backup["reason"] == BACKUP_REASON_DAILY:
                return dt_util.parse_datetime(backup["created"])
        return None

    @callback
    def latest_with_history(self) -> dict[str, Any] | None:
        """Summary of the newest backup that has anything worth restoring."""
        with_history = {
            backup["id"]
            for backup in self._backups
            if any(
                record.get(key)
                for record in (backup["ledger"].get("entities") or {}).values()
                for key in COUNTER_KEYS
            )
        }
        return next((s for s in self.summaries() if s["id"] in with_history), None)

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
                        sum(float(r.get("on_seconds") or 0.0) for r in entities.values())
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
