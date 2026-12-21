"""The Light Lifetime integration."""

from __future__ import annotations

import logging
import math
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_ENTITY_ID, Platform
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv, entity_registry as er
from homeassistant.helpers.typing import ConfigType

from .const import (
    DOMAIN,
    MERGE_ADD,
    MERGE_REPLACE,
    SERVICE_BACKFILL,
    SERVICE_LIST_BACKUPS,
    SERVICE_LIST_RECORDS,
    SERVICE_RESET,
    SERVICE_RESTORE_BACKUP,
    SERVICE_SET_VALUES,
    SERVICE_TRANSFER_HISTORY,
)
from .tracker import LightLifetimeTracker

LIGHT_DOMAIN = "light"
SWITCH_DOMAIN = "switch"

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.SENSOR]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

# Every one of these actions addresses lights (or switches opted in as
# lights), so the domain is part of the contract rather than a UI nicety --
# the selectors in services.yaml only constrain the picker, not a call made
# from an automation or the API. Whether a given switch is opted in is checked
# when the call runs, against the options.
_DOMAINS = [LIGHT_DOMAIN, SWITCH_DOMAIN]
_ENTITY_SELECTOR = vol.All(cv.ensure_list, [cv.entity_domain(_DOMAINS)])

RESET_SCHEMA = vol.Schema({vol.Required(ATTR_ENTITY_ID): _ENTITY_SELECTOR})

BACKFILL_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_ENTITY_ID): _ENTITY_SELECTOR,
        vol.Optional("days", default=30): vol.All(vol.Coerce(int), vol.Range(min=1, max=3650)),
        vol.Optional("overwrite", default=False): cv.boolean,
    }
)



def _finite(value: Any) -> float:
    """A real number. ``nan`` would pass any range check, and is stored as null."""
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as err:
        raise vol.Invalid("expected a number") from err
    if not math.isfinite(number):
        raise vol.Invalid("expected a finite number")
    return number


_HOURS = vol.All(_finite, vol.Range(min=0))
_COUNT = vol.All(_finite, vol.Coerce(int), vol.Range(min=0))

SET_VALUES_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_ENTITY_ID): _ENTITY_SELECTOR,
        vol.Optional("on_hours"): _HOURS,
        vol.Optional("dropouts"): _COUNT,
        vol.Optional("turn_on_count"): _COUNT,
        vol.Optional("turn_off_count"): _COUNT,
        vol.Optional("first_seen"): cv.datetime,
    }
)

TRANSFER_SCHEMA = vol.Schema(
    {
        # Any entity_id with a ledger record: the source is usually a light
        # that no longer exists, so it cannot be checked against Home
        # Assistant -- only against the ledger.
        vol.Required("from_entity_id"): cv.entity_id,
        vol.Required("to_entity_id"): cv.entity_domain(_DOMAINS),
        vol.Optional("mode", default=MERGE_ADD): vol.In([MERGE_ADD, MERGE_REPLACE]),
    }
)

RESTORE_SCHEMA = vol.Schema({vol.Required("backup_id"): cv.string})


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register services once, regardless of how many entries exist."""

    def _trackers() -> list[LightLifetimeTracker]:
        return list(hass.data.get(DOMAIN, {}).values())

    def _verified(call: ServiceCall) -> list[str]:
        """Reject lights Home Assistant does not have.

        Both of these actions write a ledger record for whatever they are
        given, so a typo used to leave a permanent entry in .storage for a
        light that never existed -- one that then counted towards the fleet
        totals and grew sensors of its own.
        """
        entity_ids: list[str] = call.data[ATTR_ENTITY_ID]
        registry = er.async_get(hass)
        unknown = [
            entity_id
            for entity_id in entity_ids
            if registry.async_get(entity_id) is None
            and hass.states.get(entity_id) is None
        ]
        if unknown:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="unknown_entity",
                translation_placeholders={"entity_id": ", ".join(sorted(unknown))},
            )
        # A switch is only a light here once it has been opted in.
        not_included = [
            entity_id
            for entity_id in entity_ids
            if entity_id.startswith(f"{SWITCH_DOMAIN}.")
            and not any(t.should_track(entity_id) for t in _trackers())
        ]
        if not_included:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="switch_not_included",
                translation_placeholders={"entity_id": ", ".join(sorted(not_included))},
            )
        return entity_ids

    async def _handle_reset(call: ServiceCall) -> None:
        entity_ids = _verified(call)
        for tracker in _trackers():
            with tracker.backups.batch():
                for entity_id in entity_ids:
                    tracker.reset(entity_id)

    async def _handle_set_values(call: ServiceCall) -> None:
        entity_ids = _verified(call)
        for tracker in _trackers():
            with tracker.backups.batch():
                for entity_id in entity_ids:
                    tracker.set_values(
                        entity_id,
                        on_hours=call.data.get("on_hours"),
                        dropouts=call.data.get("dropouts"),
                        turn_on_count=call.data.get("turn_on_count"),
                        turn_off_count=call.data.get("turn_off_count"),
                        first_seen=call.data.get("first_seen"),
                    )

    async def _handle_backfill(call: ServiceCall) -> ServiceResponse:
        entity_ids = call.data.get(ATTR_ENTITY_ID)
        totals: dict[str, float] = {}
        updated = skipped = 0
        for tracker in _trackers():
            result = await tracker.async_backfill(
                entity_ids=entity_ids,
                days=call.data["days"],
                overwrite=call.data["overwrite"],
            )
            updated += result["updated"]
            skipped += result["skipped"]
            totals.update(result["entities"])
        return {
            "updated": updated,
            "skipped": skipped,
            "total_hours": round(sum(totals.values()), 2),
            "entities": totals,
        }

    async def _handle_transfer(call: ServiceCall) -> ServiceResponse:
        source = call.data["from_entity_id"]
        target = call.data["to_entity_id"]
        if source == target:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="same_entity"
            )
        trackers = [t for t in _trackers() if t.has_record(source)]
        if not trackers:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="no_record",
                translation_placeholders={"entity_id": source},
            )
        if not any(t.should_track(target) for t in trackers):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="target_not_tracked",
                translation_placeholders={"entity_id": target},
            )
        result: dict[str, object] = {}
        for tracker in trackers:
            tracker.merge(source, target, call.data["mode"])
            result = tracker.describe(target)
        return result

    async def _handle_list_records(call: ServiceCall) -> ServiceResponse:
        records: list[object] = []
        archived: list[object] = []
        for tracker in _trackers():
            listing = tracker.list_records()
            records += listing["records"]
            archived += listing["archived"]
        return {"records": records, "archived": archived}

    async def _handle_list_backups(call: ServiceCall) -> ServiceResponse:
        backups: list[object] = []
        for tracker in _trackers():
            backups += tracker.backups.summaries()
        return {"backups": backups}

    async def _handle_restore(call: ServiceCall) -> None:
        backup_id = call.data["backup_id"]
        restored = False
        for entry_id, tracker in list(hass.data.get(DOMAIN, {}).items()):
            try:
                await tracker.async_restore(backup_id)
            except KeyError:
                continue
            restored = True
            # Sensors are rebuilt from the restored ledger.
            hass.config_entries.async_schedule_reload(entry_id)
        if not restored:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="unknown_backup",
                translation_placeholders={"backup_id": backup_id},
            )

    hass.services.async_register(
        DOMAIN, SERVICE_RESET, _handle_reset, schema=RESET_SCHEMA
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_TRANSFER_HISTORY,
        _handle_transfer,
        schema=TRANSFER_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_LIST_RECORDS,
        _handle_list_records,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_LIST_BACKUPS,
        _handle_list_backups,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN, SERVICE_RESTORE_BACKUP, _handle_restore, schema=RESTORE_SCHEMA
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_BACKFILL,
        _handle_backfill,
        schema=BACKFILL_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN, SERVICE_SET_VALUES, _handle_set_values, schema=SET_VALUES_SCHEMA
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Light Lifetime from a config entry."""
    tracker = LightLifetimeTracker(hass, entry)
    await tracker.async_setup()
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = tracker

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_reload_entry))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        tracker: LightLifetimeTracker = hass.data[DOMAIN].pop(entry.entry_id)
        await tracker.async_unload()
    return unloaded


async def _async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload when options change, unless the tracker changed them itself."""
    tracker: LightLifetimeTracker | None = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if tracker is not None and tracker.synced_options == dict(entry.options):
        return
    await hass.config_entries.async_reload(entry.entry_id)
