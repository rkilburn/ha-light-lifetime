"""A bulb's history must survive renames, re-pairing and changes of integration.

Each test here reproduces a failure seen when ~40 Hue bulbs were migrated to
Zigbee2MQTT: every bulb got a new registry entry and device, most kept their
entity_id, a few became switches.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.light_lifetime.const import (
    ATTR_DROPOUTS,
    ATTR_FIRST_SEEN,
    ATTR_FIRST_SEEN_SOURCE,
    ATTR_LEDGER_ID,
    ATTR_ON_SECONDS,
    ATTR_TRACKED_SINCE,
    ATTR_TURN_OFF_COUNT,
    ATTR_TURN_ON_COUNT,
    CONF_AUTO_INHERIT,
    CONF_INCLUDED_SWITCHES,
    COUNTER_KEYS,
    DOMAIN,
    SENSOR_KEYS,
    SERVICE_LIST_BACKUPS,
    SERVICE_LIST_RECORDS,
    SERVICE_RESTORE_BACKUP,
    SERVICE_TRANSFER_HISTORY,
    SOURCE_REGISTRY,
    SOURCE_UNKNOWN,
    STORAGE_KEY,
)
from custom_components.light_lifetime.identity import normalize_ieee

IEEE = "0x00178801026e3570"
IEEE_COLONS = "00:17:88:01:02:6e:35:70"
T0 = datetime(2025, 1, 1, tzinfo=timezone.utc)


async def _setup(hass: HomeAssistant, options: dict | None = None):
    entry = MockConfigEntry(
        domain=DOMAIN, data={}, options=options or {}, unique_id=DOMAIN
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry, hass.data[DOMAIN][entry.entry_id]


def _hue_bulb(hass: HomeAssistant, object_id: str, unique: str, ieee: str | None = IEEE_COLONS) -> str:
    """A Hue bulb: uuid unique_id, IEEE only in the device connections."""
    hue = MockConfigEntry(domain="hue")
    hue.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=hue.entry_id,
        identifiers={("hue", unique)},
        connections={("zigbee", ieee)} if ieee else set(),
        manufacturer="Signify Netherlands B.V.",
        model="Hue white spot",
        name=object_id.replace("_", " ").title(),
    )
    return er.async_get(hass).async_get_or_create(
        "light",
        "hue",
        unique,
        suggested_object_id=object_id,
        device_id=device.id,
        config_entry=hue,
    ).entity_id


def _z2m_entity(
    hass: HomeAssistant,
    object_id: str,
    ieee: str = IEEE,
    domain: str = "light",
    name: str | None = None,
    with_device: bool = True,
) -> str:
    """A Zigbee2MQTT entity: IEEE in the device identifiers and the unique_id."""
    mqtt = MockConfigEntry(domain="mqtt")
    mqtt.add_to_hass(hass)
    device_id = None
    if with_device:
        device_id = dr.async_get(hass).async_get_or_create(
            config_entry_id=mqtt.entry_id,
            identifiers={("mqtt", f"zigbee2mqtt_{ieee}")},
            manufacturer="Signify Netherlands B.V.",
            model="Hue white spot",
            name=name or object_id.replace("_", " ").title(),
        ).id
    return er.async_get(hass).async_get_or_create(
        domain,
        "mqtt",
        f"{ieee}_{domain}_zigbee2mqtt",
        suggested_object_id=object_id,
        device_id=device_id,
        config_entry=mqtt,
    ).entity_id


def _history(tracker, entity_id: str, hours: float, turns: int = 0, dropouts: int = 0) -> None:
    record = tracker._data[entity_id]
    record[ATTR_ON_SECONDS] = hours * 3600.0
    record[ATTR_TURN_ON_COUNT] = turns
    record[ATTR_TURN_OFF_COUNT] = turns
    record[ATTR_DROPOUTS] = dropouts


def _per_light_sensors(hass: HomeAssistant, entry) -> list[er.RegistryEntry]:
    return [
        e
        for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        if not e.unique_id.startswith(entry.entry_id)
    ]


def _remove(hass: HomeAssistant, entity_id: str) -> None:
    er.async_get(hass).async_remove(entity_id)
    hass.states.async_remove(entity_id)


# ----------------------------------------------------------------------
# Identity
# ----------------------------------------------------------------------
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("zigbee2mqtt_0x00178801026E3570", IEEE),
        ("0x00178801026e3570_light_zigbee2mqtt", IEEE),
        (IEEE_COLONS, IEEE),
        ("00:17:88:01:02:6e:35:70-0b", IEEE),
        ("00178801026e3570", IEEE),
        # A Hue v2 resource id is a UUID: no 16-digit run, so no address.
        ("3f2a1b4c-9d8e-4f7a-b6c5-d4e3f2a1b0c9", None),
        ("0x0000000000000000", None),
        (None, None),
    ],
)
def test_normalize_ieee(text, expected) -> None:
    assert normalize_ieee(text) == expected


# ----------------------------------------------------------------------
# A. Prune immediately
# ----------------------------------------------------------------------
async def test_sensors_pruned_as_soon_as_the_light_is_removed(hass: HomeAssistant) -> None:
    """No reload needed: the duplicate sensors were what the reload used to fix."""
    source = _hue_bulb(hass, "doomed", "bulb-doomed")
    hass.states.async_set(source, "on")
    entry, tracker = await _setup(hass)
    assert len(_per_light_sensors(hass, entry)) == len(SENSOR_KEYS)

    _remove(hass, source)
    await hass.async_block_till_done()

    assert _per_light_sensors(hass, entry) == []
    # The history itself is kept.
    assert tracker.has_record(source)


async def test_sensors_pruned_when_the_device_is_removed(hass: HomeAssistant) -> None:
    source = _hue_bulb(hass, "doomed", "bulb-doomed")
    hass.states.async_set(source, "on")
    entry, _ = await _setup(hass)
    device_id = er.async_get(hass).async_get(source).device_id

    dr.async_get(hass).async_remove_device(device_id)
    hass.states.async_remove(source)
    await hass.async_block_till_done()

    assert _per_light_sensors(hass, entry) == []


# ----------------------------------------------------------------------
# D. Renames and reuse
# ----------------------------------------------------------------------
async def test_rename_onto_an_entity_id_with_history_merges(hass: HomeAssistant) -> None:
    """The reported reset: Z2M's light.0x... renamed onto a dead light.kitchen."""
    old = _hue_bulb(hass, "kitchen", "bulb-old", ieee=None)
    hass.states.async_set(old, "off")
    entry, tracker = await _setup(hass)
    _history(tracker, old, 140, turns=444, dropouts=3)
    old_first_seen = tracker._data[old][ATTR_FIRST_SEEN]
    _remove(hass, old)
    await hass.async_block_till_done()

    new = _z2m_entity(hass, IEEE, with_device=False)
    hass.states.async_set(new, "on")
    await hass.async_block_till_done()
    assert new == f"light.{IEEE}"

    er.async_get(hass).async_update_entity(new, new_entity_id="light.kitchen")
    await hass.async_block_till_done()

    record = tracker._data["light.kitchen"]
    assert record[ATTR_ON_SECONDS] >= 140 * 3600
    assert record[ATTR_TURN_ON_COUNT] >= 444
    assert record[ATTR_DROPOUTS] == 3
    assert record[ATTR_FIRST_SEEN] == old_first_seen
    assert f"light.{IEEE}" not in tracker._data
    # The superseded record is archived, never silently dropped.
    assert any(a["entity_id"] == "light.kitchen" for a in tracker._archive)
    assert tracker.backups.summaries()


async def test_swapping_two_entity_ids_keeps_each_history(hass: HomeAssistant) -> None:
    a = _hue_bulb(hass, "a", "bulb-a", ieee="00:17:88:01:00:00:00:0a")
    b = _hue_bulb(hass, "b", "bulb-b", ieee="00:17:88:01:00:00:00:0b")
    hass.states.async_set(a, "off")
    hass.states.async_set(b, "off")
    _, tracker = await _setup(hass)
    _history(tracker, a, 10)
    _history(tracker, b, 20)

    reg = er.async_get(hass)
    # No real entity is behind these states, so move them by hand the way an
    # entity platform would.
    for old_id, new_id in ((a, "light.tmp"), (b, "light.a"), ("light.tmp", "light.b")):
        hass.states.async_remove(old_id)
        reg.async_update_entity(old_id, new_entity_id=new_id)
        hass.states.async_set(new_id, "off")
    await hass.async_block_till_done()

    assert tracker._data["light.a"][ATTR_ON_SECONDS] == 20 * 3600
    assert tracker._data["light.b"][ATTR_ON_SECONDS] == 10 * 3600
    assert "light.tmp" not in tracker._data


async def test_delete_and_recreate_same_entity_id_keeps_history(hass: HomeAssistant) -> None:
    """Re-paired under the old entity_id: totals continue and sensors return."""
    old = _hue_bulb(hass, "hall", "bulb-hall", ieee=None)
    hass.states.async_set(old, "off")
    entry, tracker = await _setup(hass)
    _history(tracker, old, 50, turns=10)
    tracked_since = tracker._data[old][ATTR_TRACKED_SINCE]
    ledger_id = tracker._data[old][ATTR_LEDGER_ID]

    _remove(hass, old)
    await hass.async_block_till_done()
    assert _per_light_sensors(hass, entry) == []

    new = _z2m_entity(hass, "hall")
    assert new == old
    hass.states.async_set(new, "on")
    await hass.async_block_till_done()

    record = tracker._data[new]
    assert record[ATTR_ON_SECONDS] == pytest.approx(50 * 3600)
    assert record[ATTR_TRACKED_SINCE] == tracked_since
    # Same ledger id, so the same sensor unique_ids (and statistics) come back.
    assert record[ATTR_LEDGER_ID] == ledger_id
    sensors = _per_light_sensors(hass, entry)
    assert len(sensors) == len(SENSOR_KEYS)
    assert all(s.unique_id.startswith(ledger_id) for s in sensors)
    on_hours = next(s for s in sensors if s.unique_id.endswith("_on_hours"))
    assert float(hass.states.get(on_hours.entity_id).state) == pytest.approx(50, abs=0.01)


# ----------------------------------------------------------------------
# B / F. Replacement on the same physical device
# ----------------------------------------------------------------------
async def test_new_entity_on_same_ieee_inherits_removed_record(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """light.kitchen_fr re-paired as light.kitchen_spot_1."""
    freezer.move_to(T0)
    old = _hue_bulb(hass, "kitchen_fr", "bulb-fr")
    hass.states.async_set(old, "off")
    entry, tracker = await _setup(hass)
    _history(tracker, old, 140, turns=444)
    first_seen = tracker._data[old][ATTR_FIRST_SEEN]
    assert tracker._data[old]["ieee"] == IEEE

    freezer.tick(timedelta(days=200))
    _remove(hass, old)
    await hass.async_block_till_done()

    new = _z2m_entity(hass, "kitchen_spot_1")
    hass.states.async_set(new, "on")
    await hass.async_block_till_done()

    record = tracker._data[new]
    assert record[ATTR_ON_SECONDS] == pytest.approx(140 * 3600)
    assert record[ATTR_TURN_ON_COUNT] == 444 + 0
    # F: the replacement's registry created_at does not make the bulb new.
    assert record[ATTR_FIRST_SEEN] == first_seen
    assert record[ATTR_FIRST_SEEN_SOURCE] == SOURCE_REGISTRY
    assert old not in tracker._data
    assert tracker._archive[-1]["entity_id"] == old
    assert tracker._archive[-1]["merged_into"] == new
    # Only the new light has sensors.
    sources = {
        hass.states.get(s.entity_id).attributes["source_entity_id"]
        for s in _per_light_sensors(hass, entry)
    }
    assert sources == {new}


async def test_old_light_removed_after_new_one_paired_hands_over(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """The usual migration order: pair in Z2M first, delete from Hue after."""
    freezer.move_to(T0)
    old = _hue_bulb(hass, "kitchen_fr", "bulb-fr")
    hass.states.async_set(old, "off")
    _, tracker = await _setup(hass)
    _history(tracker, old, 140, turns=444)

    freezer.tick(timedelta(days=200))
    new = _z2m_entity(hass, "kitchen_spot_1")
    hass.states.async_set(new, "on")
    await hass.async_block_till_done()
    # Both exist: nothing is merged while the old one is still around.
    assert tracker._data[new][ATTR_ON_SECONDS] == 0

    _remove(hass, old)
    await hass.async_block_till_done()

    assert tracker._data[new][ATTR_ON_SECONDS] >= 140 * 3600
    assert old not in tracker._data


async def test_removed_while_down_is_handed_over_at_startup(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, hass_storage
) -> None:
    freezer.move_to(T0)
    new = None
    hass_storage[STORAGE_KEY] = {
        "version": 1,
        "key": STORAGE_KEY,
        "data": {
            "entities": {
                "light.kitchen_fr": {
                    ATTR_ON_SECONDS: 3600.0 * 140,
                    ATTR_DROPOUTS: 0,
                    ATTR_TURN_ON_COUNT: 444,
                    ATTR_TURN_OFF_COUNT: 444,
                    ATTR_FIRST_SEEN: None,
                    ATTR_FIRST_SEEN_SOURCE: SOURCE_UNKNOWN,
                    ATTR_TRACKED_SINCE: (T0 - timedelta(days=300)).isoformat(),
                    "on_since": None,
                    "ieee": IEEE,
                }
            },
            "heartbeat": T0.isoformat(),
        },
    }
    new = _z2m_entity(hass, "kitchen_spot_1")
    hass.states.async_set(new, "off")
    _, tracker = await _setup(hass)
    await hass.async_start()
    await hass.async_block_till_done()

    assert tracker._data[new][ATTR_ON_SECONDS] == pytest.approx(140 * 3600)
    assert "light.kitchen_fr" not in tracker._data


async def test_lights_paired_together_on_one_device_do_not_merge(
    hass: HomeAssistant,
) -> None:
    """Two channels of one controller share an address but not a history."""
    mqtt = MockConfigEntry(domain="mqtt")
    mqtt.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=mqtt.entry_id,
        identifiers={("mqtt", f"zigbee2mqtt_{IEEE}")},
        name="Festiva",
    )
    reg = er.async_get(hass)
    seg1 = reg.async_get_or_create(
        "light", "mqtt", f"{IEEE}_l1", suggested_object_id="seg1", device_id=device.id
    ).entity_id
    seg2 = reg.async_get_or_create(
        "light", "mqtt", f"{IEEE}_l2", suggested_object_id="seg2", device_id=device.id
    ).entity_id
    hass.states.async_set(seg1, "off")
    hass.states.async_set(seg2, "off")
    _, tracker = await _setup(hass)
    _history(tracker, seg1, 128)
    _history(tracker, seg2, 128)

    _remove(hass, seg1)
    await hass.async_block_till_done()

    assert tracker._data[seg2][ATTR_ON_SECONDS] == 128 * 3600
    assert tracker._data[seg1][ATTR_ON_SECONDS] == pytest.approx(128 * 3600)


async def test_several_candidates_are_not_guessed(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Festiva segments 1..5 -> light.stairs_festiva: ambiguous, left alone."""
    freezer.move_to(T0)
    segments = [
        _hue_bulb(hass, f"festiva_segment_{i}", f"seg-{i}") for i in range(1, 4)
    ]
    for seg in segments:
        hass.states.async_set(seg, "off")
    _, tracker = await _setup(hass)
    for seg in segments:
        _history(tracker, seg, 128)
    for seg in segments:
        _remove(hass, seg)
    await hass.async_block_till_done()

    freezer.tick(timedelta(days=200))
    new = _z2m_entity(hass, "stairs_festiva")
    hass.states.async_set(new, "on")
    await hass.async_block_till_done()

    assert tracker._data[new][ATTR_ON_SECONDS] == 0
    assert set(tracker.dead_records()) == set(segments)


async def test_auto_inherit_can_be_turned_off(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    freezer.move_to(T0)
    old = _hue_bulb(hass, "kitchen_fr", "bulb-fr")
    hass.states.async_set(old, "off")
    _, tracker = await _setup(hass, {CONF_AUTO_INHERIT: False})
    _history(tracker, old, 140)
    freezer.tick(timedelta(days=200))
    _remove(hass, old)
    await hass.async_block_till_done()

    new = _z2m_entity(hass, "kitchen_spot_1")
    hass.states.async_set(new, "on")
    await hass.async_block_till_done()

    assert tracker._data[new][ATTR_ON_SECONDS] == 0
    assert tracker._data[old][ATTR_ON_SECONDS] == pytest.approx(140 * 3600)


# ----------------------------------------------------------------------
# Domain change: a light that became a switch
# ----------------------------------------------------------------------
async def test_light_that_became_an_included_switch_inherits(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    freezer.move_to(T0)
    old = _hue_bulb(hass, "fan", "plug-fan")
    hass.states.async_set(old, "off")
    _, tracker = await _setup(
        hass, {CONF_INCLUDED_SWITCHES: ["switch.heated_airer_smart_plug"]}
    )
    _history(tracker, old, 140)
    freezer.tick(timedelta(days=200))
    _remove(hass, old)
    await hass.async_block_till_done()

    plug = _z2m_entity(hass, "heated_airer_smart_plug", domain="switch")
    hass.states.async_set(plug, "on")
    await hass.async_block_till_done()

    assert plug == "switch.heated_airer_smart_plug"
    assert tracker._data[plug][ATTR_ON_SECONDS] == pytest.approx(140 * 3600)


async def test_switches_are_not_tracked_unless_included(hass: HomeAssistant) -> None:
    _, tracker = await _setup(hass)
    hass.states.async_set("switch.coffee", "on")
    await hass.async_block_till_done()
    assert not tracker.has_record("switch.coffee")
    assert tracker.should_track("switch.coffee") is False


async def test_included_switch_counts_like_a_light(hass: HomeAssistant) -> None:
    entry, tracker = await _setup(hass, {CONF_INCLUDED_SWITCHES: ["switch.xmas"]})
    hass.states.async_set("switch.xmas", "off")
    hass.states.async_set("switch.xmas", "on")
    await hass.async_block_till_done()
    assert tracker.turn_on_count("switch.xmas") == 1
    assert len(_per_light_sensors(hass, entry)) == len(SENSOR_KEYS)


# ----------------------------------------------------------------------
# C. transfer_history
# ----------------------------------------------------------------------
async def _dead_and_live(hass: HomeAssistant):
    old = _hue_bulb(hass, "kitchen_fr", "bulb-fr", ieee=None)
    new = _hue_bulb(hass, "kitchen_spot_1", "bulb-spot", ieee=None)
    hass.states.async_set(old, "off")
    hass.states.async_set(new, "off")
    entry, tracker = await _setup(hass)
    _history(tracker, old, 140, turns=444, dropouts=2)
    _history(tracker, new, 5, turns=7)
    _remove(hass, old)
    await hass.async_block_till_done()
    return entry, tracker, old, new


async def test_transfer_history_add(hass: HomeAssistant) -> None:
    _, tracker, old, new = await _dead_and_live(hass)

    response = await hass.services.async_call(
        DOMAIN,
        SERVICE_TRANSFER_HISTORY,
        {"from_entity_id": old, "to_entity_id": new},
        blocking=True,
        return_response=True,
    )

    assert response["on_hours"] == pytest.approx(145, abs=0.01)
    record = tracker._data[new]
    assert record[ATTR_TURN_ON_COUNT] == 451
    assert record[ATTR_DROPOUTS] == 2
    assert old not in tracker._data
    archived = tracker._archive[-1]
    assert archived["entity_id"] == old
    assert archived["record"][ATTR_ON_SECONDS] == pytest.approx(140 * 3600)


async def test_transfer_history_replace(hass: HomeAssistant) -> None:
    _, tracker, old, new = await _dead_and_live(hass)

    await hass.services.async_call(
        DOMAIN,
        SERVICE_TRANSFER_HISTORY,
        {"from_entity_id": old, "to_entity_id": new, "mode": "replace"},
        blocking=True,
    )

    record = tracker._data[new]
    assert record[ATTR_ON_SECONDS] == pytest.approx(140 * 3600)
    assert record[ATTR_TURN_ON_COUNT] == 444
    # Both the replaced target history and the source are kept.
    reasons = {a["entity_id"] for a in tracker._archive}
    assert reasons == {old, new}


async def test_transfer_history_validates(hass: HomeAssistant) -> None:
    _, _, old, new = await _dead_and_live(hass)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_TRANSFER_HISTORY,
            {"from_entity_id": "light.never_was", "to_entity_id": new},
            blocking=True,
        )
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_TRANSFER_HISTORY,
            {"from_entity_id": old, "to_entity_id": "switch.not_included"},
            blocking=True,
        )


async def test_list_records_shows_dead_lights(hass: HomeAssistant) -> None:
    _, _, old, new = await _dead_and_live(hass)
    response = await hass.services.async_call(
        DOMAIN, SERVICE_LIST_RECORDS, {}, blocking=True, return_response=True
    )
    status = {r["entity_id"]: r["status"] for r in response["records"]}
    assert status == {old: "dead", new: "live"}


# ----------------------------------------------------------------------
# G. Backups
# ----------------------------------------------------------------------
async def test_restore_backup_undoes_a_transfer(hass: HomeAssistant) -> None:
    entry, tracker, old, new = await _dead_and_live(hass)
    await hass.services.async_call(
        DOMAIN,
        SERVICE_TRANSFER_HISTORY,
        {"from_entity_id": old, "to_entity_id": new},
        blocking=True,
    )
    backups = (
        await hass.services.async_call(
            DOMAIN, SERVICE_LIST_BACKUPS, {}, blocking=True, return_response=True
        )
    )["backups"]
    before_transfer = next(b for b in backups if "transfer_history" in b["reason"])

    await hass.services.async_call(
        DOMAIN, SERVICE_RESTORE_BACKUP, {"backup_id": before_transfer["id"]}, blocking=True
    )
    await hass.async_block_till_done()

    tracker = hass.data[DOMAIN][entry.entry_id]
    assert tracker._data[old][ATTR_ON_SECONDS] == pytest.approx(140 * 3600)
    assert tracker._data[new][ATTR_ON_SECONDS] == pytest.approx(5 * 3600)
    # The restore itself was backed up, so it can be undone too.
    assert any("before restoring" in b["reason"] for b in tracker.backups.summaries())


async def test_backups_are_capped(hass: HomeAssistant) -> None:
    _, tracker = await _setup(hass)
    for i in range(25):
        tracker.backups.snapshot(tracker._serialize(), f"n{i}")
    summaries = tracker.backups.summaries()
    assert len(summaries) == 10
    assert summaries[0]["reason"] == "n24"


# ----------------------------------------------------------------------
# Migration of an existing ledger
# ----------------------------------------------------------------------
async def test_existing_ledger_keeps_its_sensor_unique_ids(
    hass: HomeAssistant, hass_storage
) -> None:
    source = _hue_bulb(hass, "kitchen", "bulb-k")
    registry_id = er.async_get(hass).async_get(source).id
    hass_storage[STORAGE_KEY] = {
        "version": 1,
        "key": STORAGE_KEY,
        "data": {
            "entities": {
                source: {
                    ATTR_ON_SECONDS: 3600.0,
                    ATTR_DROPOUTS: 0,
                    ATTR_TURN_ON_COUNT: 1,
                    ATTR_TURN_OFF_COUNT: 1,
                    ATTR_FIRST_SEEN: None,
                    ATTR_FIRST_SEEN_SOURCE: SOURCE_UNKNOWN,
                    ATTR_TRACKED_SINCE: T0.isoformat(),
                    "on_since": None,
                }
            },
            "heartbeat": T0.isoformat(),
        },
    }
    hass.states.async_set(source, "off")
    entry, tracker = await _setup(hass)

    assert tracker._data[source][ATTR_LEDGER_ID] == registry_id
    assert {s.unique_id for s in _per_light_sensors(hass, entry)} == {
        f"{registry_id}_{key}" for key in SENSOR_KEYS
    }


# ----------------------------------------------------------------------
# E. Naming
# ----------------------------------------------------------------------
async def test_sensor_created_before_device_is_renamed_and_reattached(
    hass: HomeAssistant,
) -> None:
    """sensor.0x00178801026e3570_on_hours must not outlive the bulb's naming."""
    mqtt = MockConfigEntry(domain="mqtt")
    mqtt.add_to_hass(hass)
    reg = er.async_get(hass)
    source = reg.async_get_or_create(
        "light", "mqtt", f"{IEEE}_light_zigbee2mqtt", suggested_object_id=IEEE
    ).entity_id
    hass.states.async_set(source, "off")
    entry, _ = await _setup(hass)
    on_hours = next(
        s for s in _per_light_sensors(hass, entry) if s.unique_id.endswith("_on_hours")
    )
    assert on_hours.entity_id == f"sensor.{IEEE}_on_hours"
    assert on_hours.device_id is None

    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=mqtt.entry_id,
        identifiers={("mqtt", f"zigbee2mqtt_{IEEE}")},
        name="Kitchen spot 1",
    )
    reg.async_update_entity(source, device_id=device.id)
    await hass.async_block_till_done()

    fixed = reg.async_get_entity_id("sensor", DOMAIN, on_hours.unique_id)
    assert fixed == "sensor.kitchen_spot_1_on_hours"
    assert reg.async_get(fixed).device_id == device.id


async def test_sensor_without_device_is_named_from_the_light_name(
    hass: HomeAssistant,
) -> None:
    hass.states.async_set("light.yaml_lamp", "off", {"friendly_name": "Reading lamp"})
    entry, _ = await _setup(hass)
    on_hours = next(
        s for s in _per_light_sensors(hass, entry) if s.unique_id.endswith("_on_hours")
    )
    assert hass.states.get(on_hours.entity_id).name == "Reading lamp on hours"


# ----------------------------------------------------------------------
# No history ever shrinks
# ----------------------------------------------------------------------
async def test_no_history_ever_shrinks(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Across renames, reuse, replacement and transfers, totals only grow.

    The invariant: the sum of every counter over live records plus the
    archive never falls, and the history reachable from each surviving
    record is at least what any record merged into it had.
    """
    freezer.move_to(T0)
    _, tracker = await _setup(hass)

    def total() -> dict[str, float]:
        sums = dict.fromkeys(COUNTER_KEYS, 0.0)
        for record in tracker._data.values():
            for key in COUNTER_KEYS:
                sums[key] += float(record.get(key, 0) or 0)
        return sums

    def check(previous: dict[str, float]) -> dict[str, float]:
        now = total()
        for key in COUNTER_KEYS:
            assert now[key] >= previous[key] - 1e-6, key
        return now

    a = _hue_bulb(hass, "a", "bulb-a")
    b = _hue_bulb(hass, "b", "bulb-b", ieee="00:17:88:01:00:00:00:0b")
    for eid in (a, b):
        hass.states.async_set(eid, "off")
    await hass.async_block_till_done()
    _history(tracker, a, 10, turns=3)
    _history(tracker, b, 20, turns=5)
    seen = check(dict.fromkeys(COUNTER_KEYS, 0.0))

    reg = er.async_get(hass)
    reg.async_update_entity(a, new_entity_id="light.a2")
    await hass.async_block_till_done()
    seen = check(seen)

    _remove(hass, "light.a2")
    await hass.async_block_till_done()
    seen = check(seen)

    freezer.tick(timedelta(days=100))
    replacement = _z2m_entity(hass, "a3")
    hass.states.async_set(replacement, "on")
    await hass.async_block_till_done()
    seen = check(seen)
    assert tracker._data[replacement][ATTR_ON_SECONDS] >= 10 * 3600

    reg.async_update_entity(b, new_entity_id="light.a2")
    await hass.async_block_till_done()
    seen = check(seen)

    await hass.services.async_call(
        DOMAIN,
        SERVICE_TRANSFER_HISTORY,
        {"from_entity_id": "light.a2", "to_entity_id": replacement},
        blocking=True,
    )
    seen = check(seen)
    assert tracker._data[replacement][ATTR_ON_SECONDS] >= 30 * 3600


# ----------------------------------------------------------------------
# Options flow: transfer and restore
# ----------------------------------------------------------------------
async def test_options_flow_transfer_lists_dead_lights_and_needs_confirming(
    hass: HomeAssistant,
) -> None:
    entry, tracker, old, new = await _dead_and_live(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] == "menu"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "transfer"}
    )
    assert result["step_id"] == "transfer"
    options = result["data_schema"].schema["from_entity_id"].config["options"]
    # Removed lights first, with their totals in the label.
    assert options[0]["value"] == old
    assert "removed" in options[0]["label"] and "140.0 h" in options[0]["label"]

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"from_entity_id": old, "to_entity_id": new, "mode": "add"},
    )
    assert result["step_id"] == "transfer_confirm"

    # Not confirmed: nothing moves.
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"confirm": False}
    )
    assert result["errors"] == {"base": "confirm_required"}
    assert tracker.has_record(old)

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"confirm": True}
    )
    assert result["type"] == "abort"
    assert result["reason"] == "transfer_done"
    assert not tracker.has_record(old)
    assert tracker._data[new][ATTR_ON_SECONDS] == pytest.approx(145 * 3600)
    # Finishing the tool does not touch the settings.
    assert dict(entry.options) == {}


async def test_options_flow_restore(hass: HomeAssistant) -> None:
    entry, tracker, old, new = await _dead_and_live(hass)
    tracker.merge(old, new)
    backup_id = next(
        b["id"] for b in tracker.backups.summaries() if "transfer_history" in b["reason"]
    )

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "restore"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"backup_id": backup_id}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"confirm": True}
    )
    assert result["reason"] == "restored"
    await hass.async_block_till_done()
    tracker = hass.data[DOMAIN][entry.entry_id]
    assert tracker._data[old][ATTR_ON_SECONDS] == pytest.approx(140 * 3600)


# ----------------------------------------------------------------------
# H. Recorder seed for records that start from nothing
# ----------------------------------------------------------------------
async def test_fresh_record_is_seeded_from_the_recorder(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    from homeassistant.util import dt as dt_util
    from pytest_homeassistant_custom_component.common import async_fire_time_changed

    hass.config.components.add("recorder")
    _, tracker = await _setup(hass)
    calls: list[tuple] = []

    async def _fake(entity_ids=None, days=30, overwrite=False, backup=True):
        calls.append((entity_ids, overwrite, backup))
        return {"updated": 0, "skipped": 0, "entities": {}}

    tracker.async_backfill = _fake
    from unittest.mock import patch

    with patch(
        "homeassistant.components.recorder.get_instance",
        return_value=type("R", (), {"keep_days": 10})(),
    ):
        hass.states.async_set("light.reused", "on")
        await hass.async_block_till_done()
        freezer.tick(timedelta(seconds=31))
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done()

    assert calls == [(["light.reused"], True, False)]
