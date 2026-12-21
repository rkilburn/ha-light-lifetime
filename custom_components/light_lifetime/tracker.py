"""Persistent lifetime tracking for light entities.

The tracker owns a single JSON document in ``.storage`` that survives restarts
and is entirely independent of the recorder, so counters are unaffected by
``purge_keep_days``.
"""

from __future__ import annotations

import logging
import math
import uuid
from datetime import datetime, timedelta
from typing import Any, NamedTuple

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_RESTORED,
    EVENT_HOMEASSISTANT_STOP,
    EVENT_STATE_CHANGED,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
)
from homeassistant.core import CoreState, Event, HomeAssistant, callback
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)
from homeassistant.components import persistent_notification
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    AGGREGATE_DEVICES,
    AGGREGATE_MODELS,
    AGGREGATE_PLATFORMS,
    ATTR_DEVICE_ID,
    ATTR_DROPOUTS,
    ATTR_FIRST_SEEN,
    ATTR_FIRST_SEEN_SOURCE,
    ATTR_IEEE,
    ATTR_LEDGER_ID,
    ATTR_MERGED_FROM,
    ATTR_NO_INHERIT,
    ATTR_ON_SECONDS,
    ATTR_ON_SINCE,
    ATTR_PREVIOUS_IDS,
    ATTR_REGISTRY_ID,
    ATTR_TRACKED_SINCE,
    ATTR_TURN_OFF_COUNT,
    ATTR_TURN_ON_COUNT,
    BACKUP_DAILY_SECONDS,
    BACKUP_REASON_DAILY,
    CONF_AUTO_INHERIT,
    CONF_COUNT_DOWNTIME,
    CONF_EXCLUDE_AGGREGATES,
    CONF_EXCLUDED_ENTITIES,
    CONF_INCLUDED_ENTITIES,
    CONF_INCLUDED_SWITCHES,
    CONF_MANUFACTURERS,
    CONF_MODE,
    COUNTER_KEYS,
    DOMAIN,
    DEFAULT_AUTO_INHERIT,
    DEFAULT_COUNT_DOWNTIME,
    DEFAULT_EXCLUDE_AGGREGATES,
    DEFAULT_MODE,
    EPOCH_SENTINEL_YEAR,
    HEARTBEAT_INTERVAL,
    ISSUE_LEDGER_MISSING,
    MERGE_ADD,
    MERGE_REPLACE,
    MODE_SELECTED,
    SAVE_DELAY,
    SIGNAL_NEW_ENTITY,
    SIGNAL_REFRESH,
    SIGNAL_REMOVED,
    SIGNAL_RENAMED,
    SIGNAL_SOURCE_CHANGED,
    SIGNAL_UPDATED,
    SOURCE_MANUAL,
    SOURCE_REGISTRY,
    SOURCE_UNKNOWN,
    STORAGE_KEY,
    STORAGE_VERSION,
)
from .backup import LedgerBackups
from .identity import ieee_for_deleted_entity, ieee_for_entity

_LOGGER = logging.getLogger(__name__)

LIGHT_DOMAIN = "light"
SWITCH_DOMAIN = "switch"
TRACKED_DOMAINS = (LIGHT_DOMAIN, SWITCH_DOMAIN)
# A successor must have been registered at least this long after its
# predecessor. Channels of one multi-endpoint device are registered together
# at pairing; a replacement bulb is registered when it is paired, much later.
SUCCESSOR_MIN_GAP = timedelta(minutes=10)
# Fresh records are seeded from the recorder once it has committed the state
# that created them.
AUTO_BACKFILL_DELAY = 30


class ReplayResult(NamedTuple):
    """What a recorder history replay recovered for one light."""

    on_seconds: float
    dropouts: int
    turn_on_count: int
    turn_off_count: int
    first_ts: datetime | None


def _parse(value: Any) -> datetime | None:
    """Parse a stored ISO timestamp, tolerating nulls and malformed values."""
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    return dt_util.parse_datetime(str(value))


def _is_empty(record: dict[str, Any]) -> bool:
    """No history worth keeping: nothing counted and nothing running."""
    return not record.get(ATTR_ON_SINCE) and all(
        not (record.get(key) or 0) for key in COUNTER_KEYS
    )


def _clean_counters(record: dict[str, Any]) -> None:
    """Make every counter a usable number.

    ``nan`` passed to set_values by an earlier version was stored as null, and
    one such record stopped its own sensor and the fleet total from loading.
    """
    for key in COUNTER_KEYS:
        value = record.get(key)
        try:
            number = float(value or 0)
        except (TypeError, ValueError):
            number = 0.0
        if not math.isfinite(number) or number < 0:
            number = 0.0
        record[key] = number if key == ATTR_ON_SECONDS else int(number)


def _after_floor(states: list[Any], floor: datetime) -> list[tuple[str, datetime]]:
    """(state, when) pairs from ``floor`` on, led by the state it began in."""
    before: list[tuple[str, datetime]] = []
    after: list[tuple[str, datetime]] = []
    for state in states:
        if state.last_updated <= floor:
            before = [(state.state, floor)]
        else:
            after.append((state.state, state.last_updated))
    return before + after


def _remember_previous(record: dict[str, Any], entity_id: str) -> None:
    previous = record.setdefault(ATTR_PREVIOUS_IDS, [])
    if entity_id not in previous:
        previous.append(entity_id)


def _merge_dates(primary: dict[str, Any], secondary: dict[str, Any]) -> None:
    """Keep the earliest evidence of the bulb's existence.

    first_seen is the earliest date either record can vouch for. If either
    record was already being tracked before that date, the date cannot be the
    bulb's real first connection -- a replacement entity's registry
    ``created_at`` is the usual culprit -- so it is reported as unknown rather
    than as a confidently wrong, too-recent age.
    """
    dated = [
        (when, record.get(ATTR_FIRST_SEEN_SOURCE, SOURCE_UNKNOWN))
        for record in (primary, secondary)
        if (when := _parse(record.get(ATTR_FIRST_SEEN))) is not None
    ]
    tracked = [
        when
        for record in (primary, secondary)
        if (when := _parse(record.get(ATTR_TRACKED_SINCE))) is not None
    ]
    earliest_tracked = min(tracked) if tracked else None
    if earliest_tracked is not None:
        primary[ATTR_TRACKED_SINCE] = earliest_tracked.isoformat()
    if not dated:
        primary[ATTR_FIRST_SEEN] = None
        primary[ATTR_FIRST_SEEN_SOURCE] = SOURCE_UNKNOWN
        return
    when, source = min(dated, key=lambda item: item[0])
    if earliest_tracked is not None and earliest_tracked < when:
        primary[ATTR_FIRST_SEEN] = None
        primary[ATTR_FIRST_SEEN_SOURCE] = SOURCE_UNKNOWN
        return
    primary[ATTR_FIRST_SEEN] = when.isoformat()
    primary[ATTR_FIRST_SEEN_SOURCE] = source


class LightLifetimeTracker:
    """Accumulates lifetime on-time and dropout counts for every light."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self._store = Store[dict[str, Any]](hass, STORAGE_VERSION, STORAGE_KEY)
        self._data: dict[str, dict[str, Any]] = {}
        # Records taken out of the ledger by a merge or transfer. Nothing is
        # ever dropped from here automatically: it is the paper trail that
        # makes every merge reversible by hand.
        self._archive: list[dict[str, Any]] = []
        self.backups = LedgerBackups(hass)
        self._heartbeat: datetime | None = None
        self._unsubs: list[Any] = []
        # Entity_ids removed from the entity registry during this run. Their
        # state can linger for a moment after the registry event, so they are
        # treated as gone straight away rather than when the state goes.
        self._gone: set[str] = set()
        # Entity_ids whose sensors have been asked for this run.
        self._announced: set[str] = set()
        # entity_id -> when its recorder history stopped being its own: the
        # light was reset, or its history now lives in another record. Anything
        # recorded earlier belongs to a different bulb or is already counted.
        self._replay_after: dict[str, str] = {}
        # ledger_id -> how often something other than live tracking wrote to
        # the record, so a slow recorder query can tell it was overtaken.
        self._edits: dict[str, int] = {}
        self._save_pending = False
        self._closed = False
        # Options this tracker wrote itself, which need no reload.
        self.synced_options: dict[str, Any] | None = None

    # ------------------------------------------------------------------
    # Options
    # ------------------------------------------------------------------
    @property
    def _exclude_aggregates(self) -> bool:
        return self.entry.options.get(
            CONF_EXCLUDE_AGGREGATES, DEFAULT_EXCLUDE_AGGREGATES
        )

    @property
    def _count_downtime(self) -> bool:
        return self.entry.options.get(CONF_COUNT_DOWNTIME, DEFAULT_COUNT_DOWNTIME)

    @property
    def _mode(self) -> str:
        return self.entry.options.get(CONF_MODE, DEFAULT_MODE)

    @property
    def _excluded_entities(self) -> set[str]:
        return set(self.entry.options.get(CONF_EXCLUDED_ENTITIES, []))

    @property
    def _included_entities(self) -> set[str]:
        return set(self.entry.options.get(CONF_INCLUDED_ENTITIES, []))

    @property
    def _included_switches(self) -> set[str]:
        return set(self.entry.options.get(CONF_INCLUDED_SWITCHES, []))

    @property
    def _auto_inherit(self) -> bool:
        return self.entry.options.get(CONF_AUTO_INHERIT, DEFAULT_AUTO_INHERIT)

    @property
    def _manufacturers(self) -> set[str]:
        """Allowed manufacturers; empty means no brand filtering at all."""
        return {m for m in self.entry.options.get(CONF_MANUFACTURERS, []) if m}

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    async def async_setup(self) -> None:
        """Load persisted state and start listening."""
        stored = await self._store.async_load()
        if stored:
            self._data = stored.get("entities", {}) or {}
            self._archive = list(stored.get("archived", []) or [])
            self._replay_after = dict(stored.get("replay_after", {}) or {})
            self._heartbeat = _parse(stored.get("heartbeat"))
        await self.backups.async_load()
        if stored is None:
            self._report_missing_ledger()

        self._migrate_records()
        self._close_stale_intervals()

        self._unsubs.append(
            self.hass.bus.async_listen(EVENT_STATE_CHANGED, self._handle_state_changed)
        )
        self._unsubs.append(
            self.hass.bus.async_listen(
                er.EVENT_ENTITY_REGISTRY_UPDATED, self._handle_registry_updated
            )
        )
        self._unsubs.append(
            self.hass.bus.async_listen(
                dr.EVENT_DEVICE_REGISTRY_UPDATED, self._handle_device_updated
            )
        )
        self._unsubs.append(
            self.hass.bus.async_listen_once(
                EVENT_HOMEASSISTANT_STOP, self._handle_stop
            )
        )
        self._unsubs.append(
            async_track_time_interval(
                self.hass, self._handle_heartbeat, timedelta(seconds=HEARTBEAT_INTERVAL)
            )
        )
        self._unsubs.append(async_at_started(self.hass, self._handle_started))

    async def async_unload(self) -> None:
        """Detach listeners and flush pending writes."""
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        self._closed = True
        # Home Assistant is demonstrably still running, so an open interval is
        # good up to now, not just up to the last periodic heartbeat. Without
        # this every reload costs each lit light up to five minutes.
        self._heartbeat = dt_util.utcnow()
        await self._async_flush()
        await self.backups.async_flush()

    @callback
    def _report_missing_ledger(self) -> None:
        """Say so if the ledger is gone or unreadable but backups survive.

        Home Assistant sets an unreadable storage file aside and carries on as
        if there had never been one. Which backup is right is for the person
        to decide, so nothing is restored automatically.
        """
        backup = self.backups.latest_with_history()
        if backup is None:
            return
        _LOGGER.error(
            "The ledger is missing or unreadable, so counting starts from zero. "
            "Backup %s from %s holds %s records",
            backup["id"],
            backup["created"],
            backup["records"],
        )
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            ISSUE_LEDGER_MISSING,
            is_fixable=False,
            is_persistent=True,
            severity=ir.IssueSeverity.ERROR,
            translation_key=ISSUE_LEDGER_MISSING,
            translation_placeholders={
                "created": backup["created"][:16].replace("T", " "),
                "records": str(backup["records"]),
                "hours": str(backup["total_hours"]),
            },
        )

    # ------------------------------------------------------------------
    # Identity
    # ------------------------------------------------------------------
    @callback
    def _migrate_records(self) -> None:
        """Give every record a ledger_id and whatever identity is still knowable.

        The ledger_id of an existing record is exactly what the sensors were
        keyed on before ledger ids existed -- the registry id, or the entity_id
        for an unregistered light -- so every existing sensor keeps its
        unique_id, its entity_id and its statistics.
        """
        registry = er.async_get(self.hass)
        seen: set[str] = set()
        for entity_id, record in self._data.items():
            _clean_counters(record)
            if not record.get(ATTR_LEDGER_ID):
                entry = registry.async_get(entity_id)
                record[ATTR_LEDGER_ID] = entry.id if entry is not None else entity_id
            if record[ATTR_LEDGER_ID] in seen:
                # Never let two records share sensors.
                record[ATTR_LEDGER_ID] = uuid.uuid4().hex
            seen.add(record[ATTR_LEDGER_ID])
            if (entry := registry.async_get(entity_id)) is not None:
                if entry.device_id:
                    # Read afresh: an address stored by an earlier version may
                    # not have been one.
                    record.pop(ATTR_IEEE, None)
                self._refresh_identity(entity_id, record)
            elif not record.get(ATTR_IEEE):
                ieee = ieee_for_deleted_entity(self.hass, entity_id)
                if ieee:
                    record[ATTR_IEEE] = ieee

    @callback
    def _refresh_identity(self, entity_id: str, record: dict[str, Any]) -> None:
        """Note the registry id, device and IEEE address now behind a record.

        Only ever adds or updates: a bulb that is currently unregistered keeps
        the identity it last had, which is what lets a successor be matched.
        """
        entry = er.async_get(self.hass).async_get(entity_id)
        if entry is None:
            return
        record[ATTR_REGISTRY_ID] = entry.id
        created = getattr(entry, "created_at", None)
        if isinstance(created, datetime) and created.year > EPOCH_SENTINEL_YEAR:
            record["registry_created_at"] = dt_util.as_utc(created).isoformat()
        if entry.device_id:
            record[ATTR_DEVICE_ID] = entry.device_id
        ieee = ieee_for_entity(self.hass, entity_id)
        if ieee:
            record[ATTR_IEEE] = ieee

    @callback
    def _is_live(self, entity_id: str) -> bool:
        """Whether Home Assistant still has this entity at all."""
        if er.async_get(self.hass).async_get(entity_id) is not None:
            return True
        if entity_id in self._gone:
            return False
        return self.hass.states.get(entity_id) is not None

    @callback
    def _same_bulb(self, a: dict[str, Any], b: dict[str, Any]) -> bool:
        """Whether two records describe the same physical device.

        The IEEE address decides when both records know one; the device id is
        only a fallback, and never overrides two different addresses.
        """
        ieee_a, ieee_b = a.get(ATTR_IEEE), b.get(ATTR_IEEE)
        if ieee_a and ieee_b:
            return ieee_a == ieee_b
        dev_a, dev_b = a.get(ATTR_DEVICE_ID), b.get(ATTR_DEVICE_ID)
        return bool(dev_a and dev_a == dev_b)

    @callback
    def _is_successor(self, old: dict[str, Any], new_entity_id: str) -> bool:
        """Whether new_entity_id was registered after ``old`` stopped being new.

        Guards multi-endpoint devices, where two lights share one address and
        one device but are not each other's history.
        """
        entry = er.async_get(self.hass).async_get(new_entity_id)
        created = getattr(entry, "created_at", None) if entry else None
        if not isinstance(created, datetime) or created.year <= EPOCH_SENTINEL_YEAR:
            return False
        reference = _parse(old.get("registry_created_at")) or _parse(
            old.get(ATTR_TRACKED_SINCE)
        )
        if reference is None:
            return False
        return dt_util.as_utc(created) - reference >= SUCCESSOR_MIN_GAP

    @callback
    def _identity_of(self, entity_id: str) -> dict[str, Any]:
        probe: dict[str, Any] = {}
        self._refresh_identity(entity_id, probe)
        return probe

    @callback
    def _predecessors(self, entity_id: str) -> list[str]:
        """Records, live or dead, that this entity could have taken over from."""
        probe = self._identity_of(entity_id)
        if not probe.get(ATTR_IEEE) and not probe.get(ATTR_DEVICE_ID):
            return []
        return [
            key
            for key, record in self._data.items()
            if key != entity_id
            and self._same_bulb(record, probe)
            and self._is_successor(record, entity_id)
        ]

    @callback
    def _sole_predecessor(self, entity_id: str) -> str | None:
        """The one vanished record that was this entity's bulb, or None.

        Lights that still exist count towards the ambiguity: the segments of a
        strip are deleted one at a time, and the first to go must not be taken
        for the whole strip. Once a match has been ambiguous it stays off
        limits, or transferring some of the candidates by hand would leave the
        last one looking like a certain match.
        """
        candidates = self._predecessors(entity_id)
        dead = [key for key in candidates if not self._is_live(key)]
        if not dead:
            return None
        if len(candidates) > 1:
            self._forbid_inherit(candidates, entity_id)
            _LOGGER.info(
                "%s matches several earlier lights (%s); not guessing. Use "
                "light_lifetime.transfer_history to carry one over",
                entity_id,
                ", ".join(sorted(candidates)),
            )
            return None
        entry = er.async_get(self.hass).async_get(entity_id)
        if entry and entry.id in self._data[dead[0]].get(ATTR_NO_INHERIT, []):
            return None
        return dead[0]

    @callback
    def _forbid_inherit(self, record_ids: list[str], entity_id: str) -> None:
        """Never merge these records into this entity without being asked."""
        entry = er.async_get(self.hass).async_get(entity_id)
        if entry is None:
            return
        for key in record_ids:
            blocked = self._data[key].setdefault(ATTR_NO_INHERIT, [])
            if entry.id not in blocked:
                blocked.append(entry.id)

    @callback
    def _live_successors(self, entity_id: str) -> list[str]:
        """Tracked, live entities that took over this (vanished) entity's bulb."""
        record = self._data.get(entity_id)
        if record is None or not (record.get(ATTR_IEEE) or record.get(ATTR_DEVICE_ID)):
            return []
        out = []
        for key in self._data:
            if key == entity_id or not self._is_live(key):
                continue
            if not self._should_track(key):
                continue
            if self._same_bulb(record, self._identity_of(key)) and self._is_successor(
                record, key
            ):
                out.append(key)
        return out

    # ------------------------------------------------------------------
    # Startup reconciliation
    # ------------------------------------------------------------------
    @callback
    def _close_stale_intervals(self) -> None:
        """Settle "on" intervals left open by the previous run.

        With ``count_downtime`` disabled an open interval is truncated at the
        last heartbeat -- the last moment we know Home Assistant was running --
        so an outage (or an unclean kill, where no shutdown handler ran) does
        not get silently counted as on-time.
        """
        if self._count_downtime:
            return
        for entity_id, record in self._data.items():
            on_since = _parse(record.get(ATTR_ON_SINCE))
            if on_since is None:
                continue
            end = self._heartbeat
            if end is None or end < on_since:
                end = on_since
            self._accumulate(record, (end - on_since).total_seconds())
            record[ATTR_ON_SINCE] = None
            _LOGGER.debug("Truncated open interval for %s at %s", entity_id, end)

    @callback
    def _handle_started(self, _hass: HomeAssistant) -> None:
        """Discover lights once the state machine is populated."""
        now = dt_util.utcnow()
        self._backup_daily(now)

        discovered: list[str] = []
        for state in self.hass.states.async_all(TRACKED_DOMAINS):
            if not self._should_track(state.entity_id):
                continue
            discovered.append(state.entity_id)
            record = self._ensure(state.entity_id)
            self._refresh_identity(state.entity_id, record)
            # Re-open an interval for anything already lit at startup.
            if state.state == STATE_ON and record.get(ATTR_ON_SINCE) is None:
                record[ATTR_ON_SINCE] = now.isoformat()

        self._settle_unlit_intervals(now)
        # A bulb removed while Home Assistant was down never sent a removal
        # event, so its successor is looked for here instead.
        if self._auto_inherit:
            with self.backups.batch():
                for entity_id in list(self._data):
                    if entity_id in self._data and not self._is_live(entity_id):
                        self._hand_over(entity_id)
        self._schedule_save()
        for entity_id in discovered:
            self._announce(entity_id)
        # Sensors of unregistered lights were left alone while Home Assistant
        # was starting; by now a light that still has no state is gone.
        async_dispatcher_send(self.hass, SIGNAL_REMOVED, None)

    @callback
    def _backup_daily(self, now: datetime) -> None:
        latest = self.backups.latest_daily()
        if latest is not None and (now - latest).total_seconds() < BACKUP_DAILY_SECONDS:
            return
        # A ledger with nothing in it is not worth a place among those that
        # have: after losing the ledger they are the only copy.
        if any(not _is_empty(record) for record in self._data.values()):
            self.backups.snapshot(self._serialize(), BACKUP_REASON_DAILY)

    @callback
    def _announce(self, entity_id: str) -> None:
        """Ask the sensor platform for this entity's sensors (idempotent there)."""
        self._announced.add(entity_id)
        async_dispatcher_send(self.hass, SIGNAL_NEW_ENTITY, entity_id)

    @callback
    def _settle_unlit_intervals(self, now: datetime) -> None:
        """Close intervals an outage left open on lights that are not lit now.

        With ``count_downtime`` enabled ``_close_stale_intervals`` deliberately
        leaves an interval open so the outage counts as on-time. Nothing else
        ever closes it: the light's next transition is ``off -> on``, which only
        re-anchors ``on_since``, so a light that came back dark would accrue
        on-time indefinitely while sitting off. Startup is the honest end of
        such an interval -- the light was assumed on through the outage, and is
        demonstrably off now.

        Lights with no state at all are settled the same way; a bulb removed
        while Home Assistant was down is never visited by the discovery loop.
        So are lights that are no longer in scope: their transitions are not
        followed, so nothing else would ever end the interval.
        """
        for entity_id, record in self._data.items():
            if not record.get(ATTR_ON_SINCE):
                continue
            state = self.hass.states.get(entity_id)
            if (
                state is None
                or state.state != STATE_ON
                or not self._should_track(entity_id)
            ):
                self._close_interval(record, now)
                _LOGGER.debug("Settled open interval for %s at startup", entity_id)

    # ------------------------------------------------------------------
    # Event handling
    # ------------------------------------------------------------------
    @callback
    def _handle_state_changed(self, event: Event) -> None:
        entity_id: str | None = event.data.get("entity_id")
        if not entity_id or entity_id.split(".", 1)[0] not in TRACKED_DOMAINS:
            return
        new_state = event.data.get("new_state")
        if new_state is None:
            # Gone from the state machine: deleted, disabled, or a YAML light
            # mid-reload. Whatever it does next is unobserved, so its interval
            # ends here. (On a rename the registry event has already moved the
            # record to the new entity_id, so there is nothing to close.)
            self._settle_interval(entity_id, event.time_fired)
            return
        old_state = event.data.get("old_state")
        if old_state is None:
            # Added to the state machine again: an unregistered (YAML) light
            # that was removed earlier is back.
            self._gone.discard(entity_id)
        old_value = old_state.state if old_state else None
        # Attribute-only churn (brightness/colour from adaptive lighting and the
        # like) carries no lifetime signal and is by far the bulk of the traffic.
        if old_value == new_state.state:
            return
        if not self._should_track(entity_id):
            # It may have been lit when it left scope; do not let it run on.
            self._settle_interval(entity_id, event.time_fired)
            return

        record = self._ensure(entity_id)
        self._apply_transition(
            record,
            old_value,
            new_state.state,
            event.time_fired,
            # Home Assistant's own placeholder while an integration is
            # reloaded or not yet set up; the light itself did not drop out.
            placeholder=bool(new_state.attributes.get(ATTR_RESTORED)),
        )
        self._schedule_save()

        if entity_id not in self._announced:
            self._announce(entity_id)
        async_dispatcher_send(self.hass, SIGNAL_UPDATED, entity_id)

    @callback
    def _settle_interval(self, entity_id: str, when: datetime) -> None:
        """End an open interval on a light that can no longer be observed."""
        record = self._data.get(entity_id)
        if record is None or not record.get(ATTR_ON_SINCE):
            return
        self._close_interval(record, when)
        self._schedule_save()
        async_dispatcher_send(self.hass, SIGNAL_UPDATED, entity_id)

    @callback
    def _apply_transition(
        self,
        record: dict[str, Any],
        old_value: str | None,
        new_value: str,
        when: datetime,
        placeholder: bool = False,
    ) -> None:
        was_on = old_value == STATE_ON
        is_on = new_value == STATE_ON

        if is_on:
            # An interval already open here is one this light never left: it
            # was renamed while lit, or the interval was carried over a restart
            # by `count_downtime`. Re-anchoring it would discard that time.
            if not was_on and not record.get(ATTR_ON_SINCE):
                record[ATTR_ON_SINCE] = when.isoformat()
        elif new_value == STATE_OFF or was_on or self.hass.state is CoreState.running:
            # While Home Assistant starts, lights pass through `unavailable`
            # before their integration is up. That says nothing about the bulb,
            # so an interval carried over by `count_downtime` stays open until
            # `_settle_unlit_intervals` rules on it once startup is complete.
            self._close_interval(record, when)

        # Switch cycles count only observed off <-> on transitions. A light
        # going unavailable is a dropout, not somebody turning it off, and
        # coming back lit is a recovery, not somebody turning it on -- counting
        # either would turn a flaky radio into thousands of phantom cycles.
        if old_value == STATE_OFF and is_on:
            record[ATTR_TURN_ON_COUNT] = int(record.get(ATTR_TURN_ON_COUNT, 0)) + 1
        elif was_on and new_value == STATE_OFF:
            record[ATTR_TURN_OFF_COUNT] = int(record.get(ATTR_TURN_OFF_COUNT, 0)) + 1

        # `old_value is None` means the entity was just added to the state
        # machine, which happens on every restart -- not a real dropout.
        if (
            new_value == STATE_UNAVAILABLE
            and old_value not in (None, STATE_UNAVAILABLE)
            and not placeholder
        ):
            record[ATTR_DROPOUTS] = int(record.get(ATTR_DROPOUTS, 0)) + 1

    @callback
    def _handle_registry_updated(self, event: Event) -> None:
        """Keep the ledger attached to the bulb through every registry change."""
        action = event.data.get("action")
        entity_id: str | None = event.data.get("entity_id")
        if not entity_id or entity_id.split(".", 1)[0] not in TRACKED_DOMAINS:
            return

        if action == "create":
            self._gone.discard(entity_id)
            if not self._should_track(entity_id):
                return
            record = self._ensure(entity_id)
            self._refresh_identity(entity_id, record)
            self._schedule_save()
            self._announce(entity_id)
            return

        if action == "remove":
            self._handle_entity_removed(entity_id)
            return

        if action != "update":
            return
        changes = event.data.get("changes") or {}
        if "entity_id" in changes:
            old_id = changes["entity_id"]
            if old_id and old_id != entity_id:
                self._rename_in_options(old_id, entity_id)
                self._rename(old_id, entity_id)
        record = self._data.get(entity_id)
        if record is not None and ("device_id" in changes or "entity_id" in changes):
            self._refresh_identity(entity_id, record)
            # A light that only gets its device after it was first seen (a
            # Zigbee2MQTT discovery race) is matched to its predecessor now.
            if self._auto_inherit and self._should_track(entity_id):
                self._inherit(entity_id)
            self._schedule_save()
        if record is not None and changes.keys() & {
            "entity_id",
            "device_id",
            "name",
            "original_name",
        }:
            async_dispatcher_send(self.hass, SIGNAL_SOURCE_CHANGED, entity_id)

    @callback
    def _handle_device_updated(self, event: Event) -> None:
        """Prune after a device removal; re-name sensors after a device rename."""
        action = event.data.get("action")
        device_id = event.data.get("device_id")
        if not device_id:
            return
        affected = [
            key
            for key, record in self._data.items()
            if record.get(ATTR_DEVICE_ID) == device_id
        ]
        if action == "remove":
            # The entity registry removes the device's entities itself and
            # each one arrives as its own event; this is the safety net for an
            # integration that removes the device first.
            for key in affected:
                if not self._is_live(key):
                    async_dispatcher_send(self.hass, SIGNAL_REMOVED, key)
        elif action == "update":
            changes = event.data.get("changes") or {}
            if changes.keys() & {"name", "name_by_user"}:
                for key in affected:
                    async_dispatcher_send(self.hass, SIGNAL_SOURCE_CHANGED, key)

    @callback
    def _handle_entity_removed(self, entity_id: str) -> None:
        """The light left the entity registry: settle it and prune its sensors.

        The record itself is kept -- a light can be removed and re-added under
        the same entity_id, and its history must still be there when it is.
        """
        self._gone.add(entity_id)
        self._announced.discard(entity_id)
        record = self._data.get(entity_id)
        if record is not None:
            self._close_interval(record, dt_util.utcnow())
            self._schedule_save()
            if self._auto_inherit:
                self._hand_over(entity_id)
        async_dispatcher_send(self.hass, SIGNAL_REMOVED, entity_id)
        _LOGGER.debug("%s left the entity registry; pruning its sensors", entity_id)

    @callback
    def _rename_in_options(self, old_id: str, new_id: str) -> None:
        """Keep a renamed light in the lists that name it.

        The options hold entity_ids, so without this a rename silently drops a
        light from the ones chosen, or puts an ignored one back in.
        """
        options = dict(self.entry.options)
        changed = False
        for key in (
            CONF_INCLUDED_ENTITIES,
            CONF_EXCLUDED_ENTITIES,
            CONF_INCLUDED_SWITCHES,
        ):
            listed = options.get(key) or []
            if old_id in listed:
                options[key] = list(
                    dict.fromkeys(new_id if e == old_id else e for e in listed)
                )
                changed = True
        if changed:
            # Read live from the entry, so the reload that normally follows an
            # options change has nothing to do.
            self.synced_options = options
            self.hass.config_entries.async_update_entry(self.entry, options=options)

    @callback
    def _rename(self, old_id: str, new_id: str) -> None:
        """Move a record to a new entity_id without ever losing what is there.

        If ``new_id`` already has history -- a dead bulb whose entity_id is
        being reused -- the two are merged rather than one replacing the other.
        The moving record stays primary: its ledger id is what the renamed
        entity's sensors are keyed on.
        """
        if old_id not in self._data:
            return
        existing = self._data.get(new_id)
        if existing is not None and not _is_empty(existing):
            self.backups.snapshot(self._serialize(), f"rename {old_id} -> {new_id}")
        moving = self._data.pop(old_id)
        if existing is not None and not _is_empty(existing):
            self._combine(moving, existing, new_id, "entity_id reused by a rename")
            self._archive_record(new_id, existing, "entity_id reused by a rename", new_id)
            _LOGGER.info(
                "Merged the existing history of %s into %s, renamed onto it",
                new_id,
                old_id,
            )
        _remember_previous(moving, old_id)
        self._data[new_id] = moving
        # The recorder moves the light's history to the new id along with it,
        # so what is left under the old one is not a future light's.
        if (floor := self._replay_after.get(old_id)) is not None:
            self._replay_after[new_id] = floor
        self._mark_replayed(old_id)
        self._touch(moving)
        self._schedule_save()
        # Sensors capture their source entity_id at construction, so moving the
        # ledger key alone would leave them reading an id that no longer has a
        # record -- reporting 0 and never updating again.
        async_dispatcher_send(self.hass, SIGNAL_RENAMED, old_id, new_id)
        if existing is not None:
            # The superseded record's sensors, if any survived, go now.
            async_dispatcher_send(self.hass, SIGNAL_REMOVED, None)
        _LOGGER.debug("Migrated lifetime counters %s -> %s", old_id, new_id)

    # ------------------------------------------------------------------
    # Inheritance and merging
    # ------------------------------------------------------------------
    @callback
    def _inherit(self, entity_id: str) -> bool:
        """Fold the one vanished record that was this bulb into its record."""
        predecessor = self._sole_predecessor(entity_id)
        if predecessor is None:
            return False
        self.merge(predecessor, entity_id, MERGE_ADD, reason="same device", notify=True)
        return True

    @callback
    def _hand_over(self, entity_id: str) -> bool:
        """Fold a vanished record into the one live entity that replaced it."""
        successors = self._live_successors(entity_id)
        if len(successors) != 1:
            return False
        if self._sole_predecessor(successors[0]) != entity_id:
            return False
        self.merge(entity_id, successors[0], MERGE_ADD, reason="same device", notify=True)
        return True

    @callback
    def _mark_replayed(self, entity_id: str) -> None:
        """Rule out what the recorder holds for this id up to now."""
        self._replay_after[entity_id] = dt_util.utcnow().isoformat()

    @callback
    def _touch(self, record: dict[str, Any]) -> None:
        """Note a write by something other than live tracking."""
        ledger_id = record.get(ATTR_LEDGER_ID, "")
        self._edits[ledger_id] = self._edits.get(ledger_id, 0) + 1

    @callback
    def _edit_count(self, record: dict[str, Any]) -> int:
        return self._edits.get(record.get(ATTR_LEDGER_ID, ""), 0)

    @callback
    def _combine(
        self,
        primary: dict[str, Any],
        secondary: dict[str, Any],
        secondary_id: str,
        reason: str,
    ) -> None:
        """Add secondary's history into primary, in place. Nothing shrinks."""
        provenance: dict[str, Any] = {
            "entity_id": secondary_id,
            "at": dt_util.utcnow().isoformat(),
            "reason": reason,
        }
        for key in COUNTER_KEYS:
            value = secondary.get(key, 0) or 0
            provenance[key] = value
            if key == ATTR_ON_SECONDS:
                primary[key] = float(primary.get(key, 0.0) or 0.0) + float(value)
            else:
                primary[key] = int(primary.get(key, 0) or 0) + int(value)
        provenance[ATTR_FIRST_SEEN] = secondary.get(ATTR_FIRST_SEEN)
        _merge_dates(primary, secondary)
        for previous in secondary.get(ATTR_PREVIOUS_IDS, []) + [secondary_id]:
            _remember_previous(primary, previous)
        primary.setdefault(ATTR_MERGED_FROM, []).append(provenance)
        for key in (ATTR_IEEE, ATTR_DEVICE_ID):
            if not primary.get(key) and secondary.get(key):
                primary[key] = secondary[key]

    @callback
    def _archive_record(
        self, entity_id: str, record: dict[str, Any], reason: str, into: str | None
    ) -> None:
        if _is_empty(record) and not record.get(ATTR_FIRST_SEEN):
            return
        self._archive.append(
            {
                "entity_id": entity_id,
                "archived_at": dt_util.utcnow().isoformat(),
                "reason": reason,
                "merged_into": into,
                "record": record,
            }
        )

    @callback
    def merge(
        self,
        source_id: str,
        target_id: str,
        mode: str = MERGE_ADD,
        *,
        reason: str = "transfer_history",
        notify: bool = False,
    ) -> dict[str, Any]:
        """Carry ``source_id``'s history onto ``target_id``.

        add: counters are summed, the earliest first-seen date wins.
        replace: the target takes the source's counters and dates outright;
        what the target had is archived, not discarded.

        The source record leaves the ledger but is archived, and a backup is
        taken first, so nothing here destroys history.
        """
        if source_id == target_id:
            raise ValueError("source and target are the same")
        source = self._data.get(source_id)
        if source is None:
            raise KeyError(source_id)
        self.backups.snapshot(
            self._serialize(), f"{reason}: {source_id} -> {target_id} ({mode})"
        )
        now = dt_util.utcnow()
        self._close_interval(source, now)
        self._data.pop(source_id)
        target = self._data.get(target_id)
        if target is None:
            target = self._ensure(target_id, inherit=False)

        if mode == MERGE_REPLACE:
            self._archive_record(target_id, dict(target), f"replaced by {source_id}", None)
            was_open = bool(target.get(ATTR_ON_SINCE))
            for key in COUNTER_KEYS:
                target[key] = source.get(key, 0)
            for key in (ATTR_FIRST_SEEN, ATTR_FIRST_SEEN_SOURCE, ATTR_TRACKED_SINCE):
                target[key] = source.get(key)
            target[ATTR_ON_SINCE] = now.isoformat() if was_open else None
            target.setdefault(ATTR_MERGED_FROM, []).append(
                {
                    "entity_id": source_id,
                    "at": now.isoformat(),
                    "reason": f"{reason} (replace)",
                    **{key: source.get(key, 0) for key in COUNTER_KEYS},
                }
            )
            _remember_previous(target, source_id)
        else:
            self._combine(target, source, source_id, reason)
        self._archive_record(source_id, source, reason, target_id)
        # The source's recorder history is part of the target's record now; a
        # new light reusing the id must not be given it a second time.
        self._mark_replayed(source_id)
        self._touch(target)

        if self._is_live(source_id) and self._should_track(source_id):
            # Transferring away from a light that still exists leaves it with
            # a fresh record, so it keeps counting from here.
            fresh = self._ensure(source_id, inherit=False)
            state = self.hass.states.get(source_id)
            if state is not None and state.state == STATE_ON:
                fresh[ATTR_ON_SINCE] = now.isoformat()
            async_dispatcher_send(self.hass, SIGNAL_UPDATED, source_id)
        else:
            async_dispatcher_send(self.hass, SIGNAL_REMOVED, source_id)
        self._schedule_save()
        if self._should_track(target_id):
            self._announce(target_id)
        async_dispatcher_send(self.hass, SIGNAL_UPDATED, target_id)
        _LOGGER.info(
            "Carried lifetime history %s -> %s (%s, %s)", source_id, target_id, mode, reason
        )
        if notify:
            persistent_notification.async_create(
                self.hass,
                (
                    f"`{target_id}` looks like the same bulb as `{source_id}` "
                    f"(same device), so its lifetime history was carried over: "
                    f"{float(source.get(ATTR_ON_SECONDS, 0.0)) / 3600.0:.1f} h on, "
                    f"{int(source.get(ATTR_TURN_ON_COUNT, 0))} turn-ons. A backup "
                    "was taken first; restore it with `light_lifetime.restore_backup` "
                    "if this was wrong."
                ),
                title="Light Lifetime carried history over",
                notification_id=f"{DOMAIN}_inherit_{target_id}",
            )
        return target

    async def _handle_heartbeat(self, _now: datetime) -> None:
        self._heartbeat = dt_util.utcnow()
        self._backup_daily(self._heartbeat)
        self._schedule_save()
        # Nudge sensors so open intervals tick forward in the UI and in
        # long-term statistics rather than only moving on transitions.
        async_dispatcher_send(self.hass, SIGNAL_REFRESH)

    async def _handle_stop(self, _event: Event) -> None:
        now = dt_util.utcnow()
        if not self._count_downtime:
            for record in self._data.values():
                self._close_interval(record, now)
        self._heartbeat = now
        await self._async_flush()

    # ------------------------------------------------------------------
    # Accumulation helpers
    # ------------------------------------------------------------------
    @callback
    def _accumulate(self, record: dict[str, Any], seconds: float) -> None:
        if seconds <= 0:
            return
        record[ATTR_ON_SECONDS] = float(record.get(ATTR_ON_SECONDS, 0.0)) + seconds

    @callback
    def _close_interval(self, record: dict[str, Any], end: datetime) -> None:
        on_since = _parse(record.get(ATTR_ON_SINCE))
        if on_since is None:
            return
        self._accumulate(record, (end - on_since).total_seconds())
        record[ATTR_ON_SINCE] = None

    @staticmethod
    def _open_seconds(record: dict[str, Any], now: datetime) -> float:
        """How long the interval now open has been running."""
        on_since = _parse(record.get(ATTR_ON_SINCE))
        return max(0.0, (now - on_since).total_seconds()) if on_since else 0.0

    # ------------------------------------------------------------------
    # Entity selection
    # ------------------------------------------------------------------
    @callback
    def should_track(self, entity_id: str) -> bool:
        """Public wrapper so the sensor platform can apply the same rules."""
        return self._should_track(entity_id)

    @callback
    def _should_track(self, entity_id: str) -> bool:
        entry = er.async_get(self.hass).async_get(entity_id)
        # A light that exists nowhere in Home Assistant any more -- a deleted
        # bulb, or an id that was never one -- keeps its history in the ledger
        # but stops counting. Otherwise it inflates the fleet totals forever
        # and its sensors are rebuilt on every reload under a fresh unique_id,
        # because it has no registry entry left. The state machine is checked
        # too: YAML lights are real but never registered.
        if entry is None and not self._is_live(entity_id):
            return False

        # Switches are strictly opt-in, in either mode, and an explicit pick is
        # not second-guessed by the brand or aggregate filters.
        if entity_id.startswith(f"{SWITCH_DOMAIN}."):
            return entity_id in self._included_switches
        if not entity_id.startswith(f"{LIGHT_DOMAIN}."):
            return False

        # Opt-in mode: only the explicitly chosen lights, nothing else. New
        # lights are deliberately not picked up -- that is the point of opting in.
        if self._mode == MODE_SELECTED:
            return entity_id in self._included_entities
        if entity_id in self._excluded_entities:
            return False

        device = None
        if entry is not None and entry.device_id:
            device = dr.async_get(self.hass).async_get(entry.device_id)

        # Brand filter. An empty selection means "any brand". When a filter is
        # set, a light with no device or no manufacturer cannot match it, so it
        # is excluded rather than silently let through.
        allowed = self._manufacturers
        if allowed:
            manufacturer = (device.manufacturer or "") if device else ""
            if manufacturer not in allowed:
                return False

        if not self._exclude_aggregates:
            return True
        if entry is None:
            return True
        if entry.platform in AGGREGATE_PLATFORMS:
            return False
        if device:
            model = (device.model or "").strip().lower()
            manufacturer = (device.manufacturer or "").strip().lower()
            if model in AGGREGATE_MODELS or (manufacturer, model) in AGGREGATE_DEVICES:
                return False
        return True

    @callback
    def _resolve_first_seen(self, entity_id: str) -> tuple[str | None, str]:
        """Return a trustworthy creation timestamp, or None.

        Home Assistant backfilled ``created_at`` into registry entries that
        predate the field using the Unix epoch. Those sentinels are reported as
        unknown rather than dressed up as a real date.
        """
        entry = er.async_get(self.hass).async_get(entity_id)
        candidates: list[Any] = []
        if entry is not None:
            candidates.append(getattr(entry, "created_at", None))
            if entry.device_id:
                device = dr.async_get(self.hass).async_get(entry.device_id)
                if device is not None:
                    candidates.append(getattr(device, "created_at", None))
        for value in candidates:
            if isinstance(value, datetime) and value.year > EPOCH_SENTINEL_YEAR:
                return dt_util.as_utc(value).isoformat(), SOURCE_REGISTRY
        return None, SOURCE_UNKNOWN

    @callback
    def _ensure(self, entity_id: str, inherit: bool = True) -> dict[str, Any]:
        """The entity's record, creating -- or inheriting -- one if it has none."""
        record = self._data.get(entity_id)
        if record is not None:
            return record
        first_seen, source = self._resolve_first_seen(entity_id)
        ledger_id = self._new_ledger_id(entity_id)
        record = {
            ATTR_ON_SECONDS: 0.0,
            ATTR_DROPOUTS: 0,
            ATTR_TURN_ON_COUNT: 0,
            ATTR_TURN_OFF_COUNT: 0,
            ATTR_FIRST_SEEN: first_seen,
            ATTR_FIRST_SEEN_SOURCE: source,
            ATTR_TRACKED_SINCE: dt_util.utcnow().isoformat(),
            ATTR_ON_SINCE: None,
            ATTR_LEDGER_ID: ledger_id,
        }
        self._data[entity_id] = record
        self._refresh_identity(entity_id, record)
        _LOGGER.debug("Tracking %s (first_seen=%s)", entity_id, source)
        if inherit and self._auto_inherit and self._inherit(entity_id):
            return self._data[entity_id]
        if inherit:
            self._schedule_auto_backfill(entity_id)
        return record

    @callback
    def _new_ledger_id(self, entity_id: str) -> str:
        """Registry id where there is one, as sensors were always keyed."""
        entry = er.async_get(self.hass).async_get(entity_id)
        ledger_id = entry.id if entry is not None else entity_id
        if any(r.get(ATTR_LEDGER_ID) == ledger_id for r in self._data.values()):
            ledger_id = uuid.uuid4().hex
        return ledger_id

    @callback
    def _schedule_auto_backfill(self, entity_id: str) -> None:
        """Seed a brand-new record from whatever the recorder still holds.

        Only for records that inherited nothing: a light already in the
        recorder under this entity_id (one tracked before it was excluded, or
        one whose record was lost) gets that history back. Delayed so the
        recorder has committed the state that created the record; the replay
        then replaces the few live seconds counted meanwhile.
        """
        if "recorder" not in self.hass.config.components:
            return
        created = self._data[entity_id]
        edits = self._edit_count(created)

        async def _run(_now: datetime) -> None:
            # Only the record this was scheduled for, and only if nobody has
            # reset it, set it or merged into it since.
            if (
                self._data.get(entity_id) is not created
                or self._edit_count(created) != edits
            ):
                return
            try:
                from homeassistant.components.recorder import get_instance

                days = max(1, int(get_instance(self.hass).keep_days))
                await self.async_backfill(
                    [entity_id], days=days, overwrite=True, backup=False
                )
            except Exception:  # noqa: BLE001 - a seed is best effort
                _LOGGER.debug("Automatic backfill of %s failed", entity_id, exc_info=True)

        self._unsubs.append(async_call_later(self.hass, AUTO_BACKFILL_DELAY, _run))

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------
    @callback
    def _serialize(self) -> dict[str, Any]:
        return {
            "entities": self._data,
            "archived": self._archive,
            "replay_after": self._replay_after,
            "heartbeat": (self._heartbeat or dt_util.utcnow()).isoformat(),
        }

    @callback
    def _schedule_save(self) -> None:
        # Store pushes a pending write back on every call, so asking again
        # would let one flapping bulb postpone the write for as long as it
        # flaps. The data is only collected when the write happens, so the
        # pending one will include this change anyway.
        if self._save_pending:
            return
        self._save_pending = True
        self._store.async_delay_save(self._collect, SAVE_DELAY)

    @callback
    def _collect(self) -> dict[str, Any]:
        self._save_pending = False
        return self._serialize()

    async def _async_flush(self) -> None:
        self._save_pending = False
        await self._store.async_save(self._serialize())

    # ------------------------------------------------------------------
    # Public read API (used by sensors and services)
    # ------------------------------------------------------------------
    @callback
    def tracked_entities(self) -> list[str]:
        return list(self._data)

    @callback
    def ledger_id(self, entity_id: str) -> str | None:
        record = self._data.get(entity_id)
        return record.get(ATTR_LEDGER_ID) if record else None

    @callback
    def ledger_ids(self) -> dict[str, str]:
        """ledger_id -> entity_id, for every record."""
        return {
            record[ATTR_LEDGER_ID]: entity_id
            for entity_id, record in self._data.items()
            if record.get(ATTR_LEDGER_ID)
        }

    @callback
    def has_record(self, entity_id: str) -> bool:
        return entity_id in self._data

    @callback
    def is_live(self, entity_id: str) -> bool:
        return self._is_live(entity_id)

    @callback
    def dead_records(self) -> list[str]:
        """Records whose entity no longer exists, most hours first."""
        dead = [e for e in self._data if not self._is_live(e)]
        return sorted(dead, key=lambda e: -self.on_seconds(e))

    @callback
    def describe(self, entity_id: str) -> dict[str, Any]:
        record = self._data.get(entity_id, {})
        first_seen = _parse(record.get(ATTR_FIRST_SEEN))
        return {
            "entity_id": entity_id,
            "status": "live" if self._is_live(entity_id) else "dead",
            "tracked": self._should_track(entity_id),
            "on_hours": round(self.on_seconds(entity_id) / 3600.0, 2),
            "turn_on_count": self.turn_on_count(entity_id),
            "turn_off_count": self.turn_off_count(entity_id),
            "dropouts": self.dropouts(entity_id),
            "first_seen": first_seen.isoformat() if first_seen else None,
            "ieee": record.get(ATTR_IEEE),
            "previous_entity_ids": list(record.get(ATTR_PREVIOUS_IDS, [])),
        }

    @callback
    def list_records(self) -> dict[str, Any]:
        return {
            "records": [self.describe(e) for e in sorted(self._data)],
            "archived": [
                {
                    "entity_id": item["entity_id"],
                    "archived_at": item["archived_at"],
                    "reason": item["reason"],
                    "merged_into": item.get("merged_into"),
                    "on_hours": round(
                        float(item["record"].get(ATTR_ON_SECONDS, 0.0)) / 3600.0, 2
                    ),
                }
                for item in self._archive
            ],
        }

    async def async_restore(self, backup_id: str) -> None:
        """Put a backed-up ledger back, after backing up the current one."""
        ledger = self.backups.get(backup_id)
        if ledger is None:
            raise KeyError(backup_id)
        self.backups.snapshot(self._serialize(), f"before restoring {backup_id}")
        self._data = ledger.get("entities", {}) or {}
        self._archive = list(ledger.get("archived", []) or [])
        self._replay_after = dict(ledger.get("replay_after", {}) or {})
        self._migrate_records()
        # Restoring from before an automatic merge is how it is undone, so the
        # startup pass must not find the same pair and merge it again.
        registry = er.async_get(self.hass)
        for entity_id in list(registry.entities):
            if self._should_track(entity_id):
                vanished = [
                    key
                    for key in self._predecessors(entity_id)
                    if not self._is_live(key)
                ]
                self._forbid_inherit(vanished, entity_id)
        # Intervals in the snapshot were open at snapshot time; whatever is lit
        # now is re-opened from now by the reload's startup pass.
        for record in self._data.values():
            record[ATTR_ON_SINCE] = None
        await self._async_flush()
        await self.backups.async_flush()
        ir.async_delete_issue(self.hass, DOMAIN, ISSUE_LEDGER_MISSING)

    @callback
    def on_seconds(self, entity_id: str) -> float:
        """Lifetime on-time including any interval currently open."""
        record = self._data.get(entity_id)
        if record is None:
            return 0.0
        total = float(record.get(ATTR_ON_SECONDS, 0.0))
        on_since = _parse(record.get(ATTR_ON_SINCE))
        if on_since is not None:
            total += max(0.0, (dt_util.utcnow() - on_since).total_seconds())
        return total

    @callback
    def dropouts(self, entity_id: str) -> int:
        record = self._data.get(entity_id)
        return int(record.get(ATTR_DROPOUTS, 0)) if record else 0

    @callback
    def turn_on_count(self, entity_id: str) -> int:
        record = self._data.get(entity_id)
        return int(record.get(ATTR_TURN_ON_COUNT, 0)) if record else 0

    @callback
    def turn_off_count(self, entity_id: str) -> int:
        record = self._data.get(entity_id)
        return int(record.get(ATTR_TURN_OFF_COUNT, 0)) if record else 0

    @callback
    def first_seen(self, entity_id: str) -> datetime | None:
        record = self._data.get(entity_id)
        return _parse(record.get(ATTR_FIRST_SEEN)) if record else None

    @callback
    def first_seen_source(self, entity_id: str) -> str:
        record = self._data.get(entity_id)
        return record.get(ATTR_FIRST_SEEN_SOURCE, SOURCE_UNKNOWN) if record else SOURCE_UNKNOWN

    @callback
    def tracked_since(self, entity_id: str) -> datetime | None:
        record = self._data.get(entity_id)
        return _parse(record.get(ATTR_TRACKED_SINCE)) if record else None

    # ------------------------------------------------------------------
    # Whole-collection totals
    # ------------------------------------------------------------------
    # The ledger retains history for lights that have since been excluded, so
    # each aggregate filters to what is currently in scope.
    @callback
    def total_on_hours(self) -> float:
        return (
            sum(self.on_seconds(e) for e in self._data if self._should_track(e))
            / 3600.0
        )

    @callback
    def total_dropouts(self) -> int:
        return sum(self.dropouts(e) for e in self._data if self._should_track(e))

    @callback
    def lights_tracked(self) -> int:
        return sum(1 for e in self._data if self._should_track(e))

    @callback
    def lights_on(self) -> int:
        return sum(
            1 for e in self._data if self._should_track(e) and self.is_on(e)
        )

    @callback
    def is_on(self, entity_id: str) -> bool:
        record = self._data.get(entity_id)
        return bool(record and record.get(ATTR_ON_SINCE))


    # ------------------------------------------------------------------
    # Backfill from the recorder
    # ------------------------------------------------------------------
    async def async_backfill(
        self,
        entity_ids: list[str] | None = None,
        days: int = 30,
        overwrite: bool = False,
        backup: bool = True,
    ) -> dict[str, Any]:
        """Seed counters from recorder history.

        Recovers only what the recorder still holds -- `purge_keep_days`, 10 by
        default -- so this is a partial seed, never a lifetime total. Entities
        that already carry counters, or that have been on for longer than the
        recorder remembers, are skipped unless `overwrite` is set, so running it
        twice does not double-count and running it late does not lose time.
        """
        # Imported lazily: the recorder is an optional dependency and may be
        # absent on instances that have disabled it.
        from homeassistant.components.recorder import get_instance, history

        targets = entity_ids or list(self._data)
        targets = [e for e in targets if e in self._data]
        if not targets:
            return {"updated": 0, "skipped": 0, "entities": {}}

        before = {
            e: (self._data[e], self._edit_count(self._data[e])) for e in targets
        }
        end = dt_util.utcnow()
        start = end - timedelta(days=days)

        # state_changes_during_period requires a single entity_id, so fetch per
        # entity inside one recorder executor job rather than one job each.
        def _fetch_all() -> dict[str, list[Any]]:
            out: dict[str, list[Any]] = {}
            for entity_id in targets:
                result = history.state_changes_during_period(
                    self.hass,
                    start,
                    end,
                    entity_id=entity_id,
                    no_attributes=True,
                    include_start_time_state=True,
                )
                out[entity_id] = result.get(entity_id, [])
            return out

        recorded = await get_instance(self.hass).async_add_executor_job(_fetch_all)

        if self._closed:
            # Reloaded while the recorder was busy: this ledger is no longer
            # the one on disk, and writing it would undo whatever came since.
            return {"updated": 0, "skipped": len(targets), "entities": {}}

        updated = 0
        skipped = 0
        backed_up = not backup
        summary: dict[str, Any] = {}
        for entity_id, states in recorded.items():
            record = self._data.get(entity_id)
            expected, edits = before[entity_id]
            if record is not expected or self._edit_count(expected) != edits:
                # Renamed, merged, reset or set by hand during the query.
                skipped += 1
                continue
            if not overwrite and any(record.get(key) for key in COUNTER_KEYS):
                skipped += 1
                continue

            replayed = self._replay(
                states, end, _parse(self._replay_after.get(entity_id))
            )
            if not overwrite and replayed.on_seconds < self._open_seconds(record, end):
                skipped += 1
                continue
            if (
                replayed.on_seconds <= 0
                and replayed.dropouts == 0
                and replayed.turn_on_count == 0
                and replayed.turn_off_count == 0
            ):
                skipped += 1
                continue

            if not backed_up and not _is_empty(record):
                self.backups.snapshot(self._serialize(), "backfill")
                backed_up = True
            self._touch(record)
            record[ATTR_ON_SECONDS] = replayed.on_seconds
            record[ATTR_DROPOUTS] = replayed.dropouts
            record[ATTR_TURN_ON_COUNT] = replayed.turn_on_count
            record[ATTR_TURN_OFF_COUNT] = replayed.turn_off_count
            record["backfilled_at"] = end.isoformat()
            record["backfilled_seconds"] = replayed.on_seconds
            # An open interval is re-anchored to now so live accrual continues
            # from the backfilled total without re-counting the tail.
            if record.get(ATTR_ON_SINCE):
                record[ATTR_ON_SINCE] = end.isoformat()
            if record.get(ATTR_FIRST_SEEN) is None and replayed.first_ts is not None:
                # The oldest retained state proves the light existed by then;
                # it is a floor, so first_seen_source stays "unknown".
                record[ATTR_TRACKED_SINCE] = replayed.first_ts.isoformat()
            updated += 1
            summary[entity_id] = round(replayed.on_seconds / 3600.0, 2)
            async_dispatcher_send(self.hass, SIGNAL_UPDATED, entity_id)

        await self._async_flush()
        _LOGGER.info(
            "Backfilled %s light(s) from recorder history, skipped %s", updated, skipped
        )
        return {"updated": updated, "skipped": skipped, "entities": summary}

    @staticmethod
    def _replay(
        states: list[Any], end: datetime, floor: datetime | None = None
    ) -> ReplayResult:
        """Replay recorded states into on-seconds, dropouts and switch cycles.

        Nothing before ``floor`` is counted.
        """
        total = 0.0
        dropouts = 0
        turn_on_count = 0
        turn_off_count = 0
        on_since: datetime | None = None
        previous: str | None = None
        first_ts: datetime | None = None

        timeline = (
            _after_floor(states, floor)
            if floor is not None
            else [(state.state, state.last_updated) for state in states]
        )
        for value, when in timeline:
            if first_ts is None:
                first_ts = when
            if value == STATE_ON and on_since is None:
                on_since = when
            elif value != STATE_ON and on_since is not None:
                total += max(0.0, (when - on_since).total_seconds())
                on_since = None
            if value == STATE_UNAVAILABLE and previous not in (
                None,
                STATE_UNAVAILABLE,
            ):
                dropouts += 1
            # Same rule as live tracking: only observed off <-> on transitions
            # are switch cycles. The first recorded state has no predecessor,
            # so it starts no cycle.
            if previous == STATE_OFF and value == STATE_ON:
                turn_on_count += 1
            elif previous == STATE_ON and value == STATE_OFF:
                turn_off_count += 1
            previous = value

        if on_since is not None:
            total += max(0.0, (end - on_since).total_seconds())
        return ReplayResult(total, dropouts, turn_on_count, turn_off_count, first_ts)

    # ------------------------------------------------------------------
    # Mutations (services)
    # ------------------------------------------------------------------
    @callback
    def reset(self, entity_id: str) -> None:
        """Zero an entity's counters -- use after physically replacing a bulb."""
        now = dt_util.utcnow()
        state = self.hass.states.get(entity_id)
        previous = self._data.get(entity_id)
        if previous is not None and not _is_empty(previous):
            self.backups.snapshot(self._serialize(), f"reset {entity_id}")
            # A reset is a deliberate new bulb, so the old one's history is
            # archived rather than thrown away.
            self._archive_record(entity_id, dict(previous), "reset", None)
        ledger_id = (previous or {}).get(ATTR_LEDGER_ID)
        self._data[entity_id] = {
            ATTR_ON_SECONDS: 0.0,
            ATTR_DROPOUTS: 0,
            ATTR_TURN_ON_COUNT: 0,
            ATTR_TURN_OFF_COUNT: 0,
            ATTR_FIRST_SEEN: now.isoformat(),
            ATTR_FIRST_SEEN_SOURCE: SOURCE_MANUAL,
            ATTR_TRACKED_SINCE: now.isoformat(),
            ATTR_ON_SINCE: now.isoformat()
            if state is not None and state.state == STATE_ON
            else None,
        }
        if ledger_id:
            self._data[entity_id][ATTR_LEDGER_ID] = ledger_id
        else:
            self._data[entity_id][ATTR_LEDGER_ID] = self._new_ledger_id(entity_id)
        self._refresh_identity(entity_id, self._data[entity_id])
        self._mark_replayed(entity_id)
        self._touch(self._data[entity_id])
        self._schedule_save()
        async_dispatcher_send(self.hass, SIGNAL_UPDATED, entity_id)

    @callback
    def set_values(
        self,
        entity_id: str,
        on_hours: float | None = None,
        dropouts: int | None = None,
        turn_on_count: int | None = None,
        turn_off_count: int | None = None,
        first_seen: datetime | None = None,
    ) -> None:
        """Seed counters, e.g. from a known install date or a prior estimate."""
        record = self._ensure(entity_id, inherit=False)
        lowers = (
            (on_hours is not None and on_hours * 3600.0 < self.on_seconds(entity_id))
            or (dropouts is not None and dropouts < int(record.get(ATTR_DROPOUTS, 0)))
            or (turn_on_count is not None and turn_on_count < int(record.get(ATTR_TURN_ON_COUNT, 0)))
            or (turn_off_count is not None and turn_off_count < int(record.get(ATTR_TURN_OFF_COUNT, 0)))
        )
        if lowers:
            self.backups.snapshot(self._serialize(), f"set_values lowered {entity_id}")
        self._touch(record)
        if on_hours is not None:
            record[ATTR_ON_SECONDS] = float(on_hours) * 3600.0
            if record.get(ATTR_ON_SINCE):
                # Re-anchor so the open interval is not double-counted.
                record[ATTR_ON_SINCE] = dt_util.utcnow().isoformat()
        if dropouts is not None:
            record[ATTR_DROPOUTS] = int(dropouts)
        if turn_on_count is not None:
            record[ATTR_TURN_ON_COUNT] = int(turn_on_count)
        if turn_off_count is not None:
            record[ATTR_TURN_OFF_COUNT] = int(turn_off_count)
        if first_seen is not None:
            record[ATTR_FIRST_SEEN] = dt_util.as_utc(first_seen).isoformat()
            record[ATTR_FIRST_SEEN_SOURCE] = SOURCE_MANUAL
        self._schedule_save()
        async_dispatcher_send(self.hass, SIGNAL_UPDATED, entity_id)
