"""Ways a bulb's history could be misattributed, inflated or overwritten.

Each of these failed before it was fixed. Where Home Assistant's own ordering
matters the light is a real entity, and scenarios about merging are followed by
a reload, because the startup pass looks for merges too.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import voluptuous as vol
from homeassistant.core import CoreState, HomeAssistant, State
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.light_lifetime.const import (
    BACKUP_KEEP,
    BACKUP_KEEP_DAILY,
    BACKUP_STORAGE_KEY,
    DOMAIN,
    ISSUE_LEDGER_MISSING,
    STORAGE_KEY,
)

from .test_intervals import HOUR, T0, _add_lamp, _setup

IEEE = "00:17:88:01:02:6e:35:70"
ZIGBEE = {("zigbee", IEEE)}
Z2M = {("mqtt", "zigbee2mqtt_0x00178801026e3570")}


def _light(
    hass: HomeAssistant,
    object_id: str,
    unique_id: str,
    platform: str = "hue",
    identifiers: set | None = None,
    connections: set | None = None,
    **device,
) -> str:
    config = MockConfigEntry(domain=platform)
    config.add_to_hass(hass)
    device_id = (
        dr.async_get(hass)
        .async_get_or_create(
            config_entry_id=config.entry_id,
            identifiers=identifiers or {(platform, unique_id)},
            connections=connections or set(),
            name=object_id,
            **device,
        )
        .id
    )
    entity_id = (
        er.async_get(hass)
        .async_get_or_create(
            "light",
            platform,
            unique_id,
            suggested_object_id=object_id,
            device_id=device_id,
            config_entry=config,
        )
        .entity_id
    )
    hass.states.async_set(entity_id, "off")
    return entity_id


def _z2m(hass: HomeAssistant, object_id: str) -> str:
    return _light(
        hass, object_id, "0x00178801026e3570_light_zigbee2mqtt", "mqtt", Z2M
    )


def _matter(hass: HomeAssistant, object_id: str, node: int) -> str:
    """Identifiers as Home Assistant's Matter integration builds them."""
    operational = f"A1B2C3D4E5F60718-{node:016X}"
    return _light(
        hass,
        object_id,
        f"{operational}-MatterNodeDevice-1-MatterLight-6-0",
        "matter",
        {("matter", f"deviceid_{operational}-MatterNodeDevice")},
    )


def _remove(hass: HomeAssistant, entity_id: str) -> None:
    er.async_get(hass).async_remove(entity_id)
    hass.states.async_remove(entity_id)


def _give(tracker, entity_id: str, hours: float) -> None:
    tracker._data[entity_id]["on_seconds"] = hours * HOUR


async def _reload(hass: HomeAssistant, entry):
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    return hass.data[DOMAIN][entry.entry_id]


async def _pass_time(hass: HomeAssistant, freezer, **delta) -> None:
    freezer.tick(timedelta(**delta))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()


async def _call(hass: HomeAssistant, service: str, data: dict, response=False):
    result = await hass.services.async_call(
        DOMAIN, service, data, blocking=True, return_response=response
    )
    await hass.async_block_till_done()
    return result


# ----------------------------------------------------------------------
# Which lights are the same bulb
# ----------------------------------------------------------------------
@pytest.mark.parametrize("old_goes_first", [True, False])
async def test_matter_lights_are_different_bulbs(
    hass: HomeAssistant, freezer, old_goes_first: bool
) -> None:
    freezer.move_to(T0)
    old = _matter(hass, "porch", 1)
    entry, tracker = await _setup(hass)
    _give(tracker, old, 500)
    freezer.tick(timedelta(days=30))
    if old_goes_first:
        _remove(hass, old)
        await hass.async_block_till_done()
    new = _matter(hass, "desk", 2)
    await hass.async_block_till_done()
    if not old_goes_first:
        _remove(hass, old)
        await hass.async_block_till_done()
    assert tracker.on_seconds(new) == 0
    tracker = await _reload(hass, entry)
    assert tracker.on_seconds(new) == 0
    assert tracker.on_seconds(old) == 500 * HOUR


async def test_a_wrong_address_on_record_is_dropped(
    hass: HomeAssistant, hass_storage
) -> None:
    """Early builds stored the Matter fabric id as if it were an address."""
    light = _matter(hass, "porch", 1)
    hass_storage[STORAGE_KEY] = {
        "version": 1,
        "key": STORAGE_KEY,
        "data": {
            "entities": {light: {"on_seconds": 5.0, "ieee": "0xa1b2c3d4e5f60718"}},
            "heartbeat": T0.isoformat(),
        },
    }
    _, tracker = await _setup(hass)
    assert "ieee" not in tracker._data[light]


@pytest.mark.parametrize("new_first", [True, False])
async def test_segments_of_a_strip_are_never_guessed(
    hass: HomeAssistant, freezer, new_first: bool
) -> None:
    freezer.move_to(T0)
    segments = [
        _light(hass, f"segment_{i}", f"seg-{i}", connections=ZIGBEE) for i in range(3)
    ]
    entry, tracker = await _setup(hass)
    for segment in segments:
        _give(tracker, segment, 128)
    freezer.tick(timedelta(days=200))
    if new_first:
        new = _z2m(hass, "strip")
        await hass.async_block_till_done()
    for segment in segments:
        _remove(hass, segment)
        await hass.async_block_till_done()
    if not new_first:
        new = _z2m(hass, "strip")
        await hass.async_block_till_done()
    assert tracker.on_seconds(new) == 0
    tracker = await _reload(hass, entry)
    assert tracker.on_seconds(new) == 0
    assert set(tracker.dead_records()) == set(segments)

    # Choosing two by hand must not make the third look like a sure match.
    for segment in segments[:2]:
        await _call(
            hass,
            "transfer_history",
            {"from_entity_id": segment, "to_entity_id": new},
        )
    tracker = await _reload(hass, entry)
    assert tracker.on_seconds(new) == 256 * HOUR


async def test_restoring_a_backup_undoes_an_automatic_merge(
    hass: HomeAssistant, freezer
) -> None:
    freezer.move_to(T0)
    old = _light(hass, "old", "old", connections=ZIGBEE)
    entry, tracker = await _setup(hass)
    _give(tracker, old, 140)
    freezer.tick(timedelta(days=9))
    new = _z2m(hass, "new")
    await hass.async_block_till_done()
    _remove(hass, old)
    await hass.async_block_till_done()
    assert tracker.on_seconds(new) == 140 * HOUR

    backup_id = next(
        b["id"] for b in tracker.backups.summaries() if "same device" in b["reason"]
    )
    await _call(hass, "restore_backup", {"backup_id": backup_id})
    for _ in range(2):
        tracker = await _reload(hass, entry)
        assert tracker.on_seconds(old) == 140 * HOUR
        assert tracker.on_seconds(new) == 0

    # Asking for it explicitly still works.
    await _call(hass, "transfer_history", {"from_entity_id": old, "to_entity_id": new})
    assert tracker.on_seconds(new) == 140 * HOUR


# ----------------------------------------------------------------------
# Renames and the option lists
# ----------------------------------------------------------------------
async def test_a_selected_light_stays_selected_when_renamed(
    hass: HomeAssistant, freezer
) -> None:
    freezer.move_to(T0)
    entry, tracker = await _setup(
        hass, {"mode": "selected", "included_entities": ["light.other", "light.lamp"]}
    )
    lamp = await _add_lamp(hass)
    freezer.tick(timedelta(hours=5))
    er.async_get(hass).async_update_entity("light.lamp", new_entity_id="light.renamed")
    await hass.async_block_till_done()

    assert entry.options["included_entities"] == ["light.other", "light.renamed"]
    # The options change is the tracker's own, so nothing was reloaded.
    assert hass.data[DOMAIN][entry.entry_id] is tracker
    assert tracker.should_track("light.renamed")
    lamp._attr_is_on = False
    lamp.async_write_ha_state()
    await hass.async_block_till_done()
    freezer.tick(timedelta(hours=100))
    assert tracker.on_seconds("light.renamed") == pytest.approx(5 * HOUR)

    # A change made by somebody else still reloads.
    hass.config_entries.async_update_entry(entry, options={"mode": "all"})
    await hass.async_block_till_done()
    assert hass.data[DOMAIN][entry.entry_id] is not tracker


async def test_an_ignored_light_stays_ignored_when_renamed(
    hass: HomeAssistant,
) -> None:
    entry, tracker = await _setup(hass, {"excluded_entities": ["light.lamp"]})
    await _add_lamp(hass)
    er.async_get(hass).async_update_entity("light.lamp", new_entity_id="light.renamed")
    await hass.async_block_till_done()
    assert entry.options["excluded_entities"] == ["light.renamed"]
    assert not tracker.should_track("light.renamed")


async def test_recreated_in_the_same_moment_keeps_its_sensors(
    hass: HomeAssistant,
) -> None:
    old = _light(hass, "a", "first")
    _, tracker = await _setup(hass)
    _give(tracker, old, 7)
    _remove(hass, old)
    assert _light(hass, "a", "second") == old
    await hass.async_block_till_done()
    assert float(hass.states.get("sensor.a_on_hours").state) == 7


# ----------------------------------------------------------------------
# Recorder replay. async_backfill itself runs; only the query is faked.
# ----------------------------------------------------------------------
def _recorder(states: list[tuple[str, datetime]], during=None):
    """``during`` runs on the loop while the query is in flight."""

    async def _job(func, *args):
        result = func(*args)
        if during is not None:
            await during()
        return result

    def _query(hass, start, end, entity_id=None, **kwargs):
        return {
            entity_id: [
                State(entity_id, value, last_changed=when, last_updated=when)
                for value, when in states
            ]
        }

    recorder = "homeassistant.components.recorder"
    stack = patch.multiple(
        recorder,
        get_instance=lambda hass: SimpleNamespace(
            keep_days=10, async_add_executor_job=_job
        ),
    )
    query = patch(f"{recorder}.history.state_changes_during_period", _query)
    return stack, query


async def test_backfill_seeds_an_empty_record(hass: HomeAssistant, freezer) -> None:
    freezer.move_to(T0)
    hass.states.async_set("light.y", "off")
    _, tracker = await _setup(hass)
    stack, query = _recorder(
        [("off", T0 - timedelta(hours=9)), ("on", T0 - timedelta(hours=5)),
         ("off", T0 - timedelta(hours=2))]
    )
    with stack, query:
        first = await _call(hass, "backfill", {}, response=True)
        again = await _call(hass, "backfill", {}, response=True)
    assert (first["updated"], again["updated"]) == (1, 0)
    assert tracker.on_seconds("light.y") == 3 * HOUR
    assert tracker.turn_on_count("light.y") == 1


async def test_backfill_never_shortens_a_long_open_interval(
    hass: HomeAssistant, freezer
) -> None:
    freezer.move_to(T0)
    hass.states.async_set("light.y", "on")
    _, tracker = await _setup(hass)
    freezer.tick(timedelta(days=40))
    stack, query = _recorder([("on", dt_util.utcnow() - timedelta(days=10))])
    with stack, query:
        result = await _call(hass, "backfill", {}, response=True)
    assert result["skipped"] == 1
    assert tracker.on_seconds("light.y") == pytest.approx(40 * 24 * HOUR)


async def test_overwriting_backfill_is_backed_up(hass: HomeAssistant, freezer) -> None:
    freezer.move_to(T0)
    hass.states.async_set("light.y", "off")
    _, tracker = await _setup(hass)
    _give(tracker, "light.y", 900)
    stack, query = _recorder([("on", T0 - timedelta(hours=5)), ("off", T0)])
    with stack, query:
        await _call(hass, "backfill", {"overwrite": True}, response=True)
    assert tracker.on_seconds("light.y") == 5 * HOUR
    assert tracker.backups.summaries()[0]["total_hours"] == 900


@pytest.mark.parametrize("lit", [True, False])
async def test_backfill_after_a_reset_leaves_the_old_bulb_out(
    hass: HomeAssistant, freezer, lit: bool
) -> None:
    freezer.move_to(T0)
    hass.states.async_set("light.y", "on" if lit else "off")
    entry, tracker = await _setup(hass)
    _give(tracker, "light.y", 900)
    await _call(hass, "reset", {"entity_id": "light.y"})
    tracker = await _reload(hass, entry)
    freezer.tick(timedelta(hours=2))
    states = [("on", T0 - timedelta(hours=50))]
    if not lit:
        states.append(("off", T0 - timedelta(hours=3)))
    stack, query = _recorder(states)
    with stack, query:
        await _call(hass, "backfill", {"overwrite": True}, response=True)
    expected = 2 * HOUR if lit else 0
    assert tracker.on_seconds("light.y") == pytest.approx(expected, abs=2)


async def test_a_reused_entity_id_is_not_seeded_with_moved_history(
    hass: HomeAssistant, freezer
) -> None:
    freezer.move_to(T0)
    hass.config.components.add("recorder")
    old = _light(hass, "a", "a", connections=ZIGBEE)
    stack, query = _recorder([])
    with stack, query:
        _, tracker = await _setup(hass)
        _give(tracker, old, 140)
        await _pass_time(hass, freezer, days=9)
        _remove(hass, old)
        await hass.async_block_till_done()
        new = _z2m(hass, "b")
        await hass.async_block_till_done()
        assert tracker.on_seconds(new) == 140 * HOUR
    now = dt_util.utcnow()
    stack, query = _recorder(
        [("on", now - timedelta(hours=60)), ("off", now - timedelta(hours=10))]
    )
    with stack, query:
        assert _light(hass, "a", "another-bulb") == old
        await hass.async_block_till_done()
        await _pass_time(hass, freezer, seconds=31)
    assert tracker.on_seconds(old) == 0


@pytest.mark.parametrize("touched_by", ["set_values", "reset", "nobody"])
async def test_the_automatic_seed_yields_to_anything_done_by_hand(
    hass: HomeAssistant, freezer, touched_by: str
) -> None:
    freezer.move_to(T0)
    hass.config.components.add("recorder")
    hass.states.async_set("light.y", "off")
    stack, query = _recorder(
        [("on", T0 - timedelta(hours=5)), ("off", T0 - timedelta(hours=3))]
    )
    with stack, query:
        _, tracker = await _setup(hass)
        if touched_by == "set_values":
            await _call(hass, "set_values", {"entity_id": "light.y", "on_hours": 1200})
        elif touched_by == "reset":
            await _call(hass, "reset", {"entity_id": "light.y"})
        await _pass_time(hass, freezer, seconds=31)
    expected = {"set_values": 1200, "reset": 0, "nobody": 2}[touched_by]
    assert tracker.on_seconds("light.y") == expected * HOUR


@pytest.mark.parametrize("overtaken_by", ["rename", "set_values", "reload"])
async def test_changes_made_during_the_query_win(
    hass: HomeAssistant, freezer, overtaken_by: str
) -> None:
    freezer.move_to(T0)
    light = _light(hass, "a", "a")
    entry, tracker = await _setup(hass)

    async def _during() -> None:
        if overtaken_by == "rename":
            er.async_get(hass).async_update_entity(light, new_entity_id="light.z")
        elif overtaken_by == "set_values":
            tracker.set_values(light, on_hours=77)
        else:
            current = await _reload(hass, entry)
            current.set_values(light, on_hours=77)
            await current._async_flush()

    stack, query = _recorder([("on", T0 - timedelta(hours=5)), ("off", T0)], _during)
    with stack, query:
        result = await _call(
            hass, "backfill", {"overwrite": True}, response=True
        )
    assert result["updated"] == 0
    current = await _reload(hass, entry)
    if overtaken_by == "rename":
        assert current.on_seconds("light.z") == 0
    else:
        assert current.on_seconds(light) == 77 * HOUR


# ----------------------------------------------------------------------
# Backups and the ledger file
# ----------------------------------------------------------------------
async def test_one_call_over_many_lights_takes_one_backup(
    hass: HomeAssistant,
) -> None:
    lights = [f"light.l{i}" for i in range(12)]
    for light in lights:
        hass.states.async_set(light, "off")
    _, tracker = await _setup(hass)
    for light in lights:
        _give(tracker, light, 1000)
    for service, data in (("set_values", {"on_hours": 500}), ("reset", {})):
        before = len(tracker.backups.summaries())
        await _call(hass, service, {"entity_id": lights, **data})
        assert len(tracker.backups.summaries()) == before + 1
    assert [b["total_hours"] for b in tracker.backups.summaries()] == [6000, 12000]


async def test_operations_do_not_push_out_daily_backups(
    hass: HomeAssistant, freezer
) -> None:
    freezer.move_to(T0)
    hass.states.async_set("light.y", "off")
    _, tracker = await _setup(hass)
    _give(tracker, "light.y", 1000)
    for _ in range(BACKUP_KEEP_DAILY + 3):
        await _pass_time(hass, freezer, days=1)
    for i in range(BACKUP_KEEP + 5):
        tracker.backups.snapshot(tracker._serialize(), f"merge {i}")
    reasons = [b["reason"] for b in tracker.backups.summaries()]
    assert reasons.count("daily") == BACKUP_KEEP_DAILY
    assert len(reasons) == BACKUP_KEEP_DAILY + BACKUP_KEEP


async def test_a_lost_ledger_is_reported_and_can_be_restored(
    hass: HomeAssistant, hass_storage
) -> None:
    hass_storage[BACKUP_STORAGE_KEY] = {
        "version": 1,
        "key": BACKUP_STORAGE_KEY,
        "data": {
            "backups": [
                {
                    "id": "good",
                    "created": T0.isoformat(),
                    "reason": "daily",
                    "ledger": {"entities": {"light.y": {"on_seconds": 1000 * HOUR}}},
                }
            ]
        },
    }
    hass.states.async_set("light.y", "off")
    entry, tracker = await _setup(hass)
    issues = ir.async_get(hass)
    assert issues.async_get_issue(DOMAIN, ISSUE_LEDGER_MISSING) is not None
    # The empty ledger does not take a daily slot from the good one.
    assert [b["id"] for b in tracker.backups.summaries()] == ["good"]

    await _call(hass, "restore_backup", {"backup_id": "good"})
    tracker = hass.data[DOMAIN][entry.entry_id]
    assert tracker.on_seconds("light.y") == 1000 * HOUR
    assert issues.async_get_issue(DOMAIN, ISSUE_LEDGER_MISSING) is None


async def test_a_new_install_reports_nothing(hass: HomeAssistant) -> None:
    await _setup(hass)
    assert not ir.async_get(hass).issues


async def test_constant_changes_do_not_postpone_saving(hass: HomeAssistant) -> None:
    with patch("custom_components.light_lifetime.tracker.SAVE_DELAY", 0.05):
        _, tracker = await _setup(hass)
        writes = 0
        serialize = tracker._serialize

        def _counting():
            nonlocal writes
            writes += 1
            return serialize()

        tracker._serialize = _counting
        for _ in range(40):
            tracker._schedule_save()
            await asyncio.sleep(0.01)
    assert writes >= 2


# ----------------------------------------------------------------------
# Counting and values
# ----------------------------------------------------------------------
async def test_transferring_from_a_lit_light_keeps_it_counting(
    hass: HomeAssistant, freezer
) -> None:
    freezer.move_to(T0)
    hass.states.async_set("light.a", "on")
    hass.states.async_set("light.b", "off")
    _, tracker = await _setup(hass)
    freezer.tick(timedelta(hours=3))
    await _call(
        hass,
        "transfer_history",
        {"from_entity_id": "light.a", "to_entity_id": "light.b"},
    )
    freezer.tick(timedelta(hours=10))
    assert tracker.on_seconds("light.a") == pytest.approx(10 * HOUR)
    assert tracker.on_seconds("light.b") == pytest.approx(3 * HOUR)


async def test_reloading_an_integration_is_not_a_dropout(hass: HomeAssistant) -> None:
    _, tracker = await _setup(hass)
    lamp = await _add_lamp(hass)
    await lamp.async_remove()
    await hass.async_block_till_done()
    assert hass.states.get("light.lamp").attributes["restored"]
    assert tracker.dropouts("light.lamp") == 0
    # A real one still counts.
    hass.states.async_set("light.lamp", "on")
    hass.states.async_set("light.lamp", "unavailable")
    await hass.async_block_till_done()
    assert tracker.dropouts("light.lamp") == 1


@pytest.mark.parametrize(
    ("manufacturer", "model", "tracked"),
    [("Zigbee2MQTT", "Group", False), ("Acme", "Group", True)],
)
async def test_zigbee2mqtt_groups_are_aggregates(
    hass: HomeAssistant, manufacturer: str, model: str, tracked: bool
) -> None:
    group = _light(
        hass,
        "spots",
        "1_light_zigbee2mqtt",
        "mqtt",
        {("mqtt", "zigbee2mqtt_1221051039810110150109113116116_1")},
        manufacturer=manufacturer,
        model=model,
    )
    _, tracker = await _setup(hass)
    assert tracker.should_track(group) is tracked


@pytest.mark.parametrize("key", ["on_hours", "dropouts", "turn_on_count"])
@pytest.mark.parametrize("value", ["nan", float("inf"), -5, "lots"])
async def test_set_values_rejects_impossible_numbers(
    hass: HomeAssistant, key: str, value
) -> None:
    hass.states.async_set("light.y", "off")
    await _setup(hass)
    with pytest.raises(vol.Invalid):
        await _call(hass, "set_values", {"entity_id": "light.y", key: value})


async def test_a_null_counter_on_disk_does_not_break_the_sensors(
    hass: HomeAssistant, hass_storage
) -> None:
    hass.states.async_set("light.y", "off")
    hass_storage[STORAGE_KEY] = {
        "version": 1,
        "key": STORAGE_KEY,
        "data": {
            "entities": {"light.y": {"on_seconds": None, "dropouts": 3}},
            "heartbeat": T0.isoformat(),
        },
    }
    await _setup(hass)
    assert float(hass.states.get("sensor.lights_total_hours").state) == 0
    assert hass.states.get("sensor.y_dropouts").state == "3"


async def test_yaml_light_sensors_survive_a_restart(hass: HomeAssistant) -> None:
    """The light's platform sets up after this one, so it has no state yet."""
    hass.states.async_set("light.y", "off")
    entry, _ = await _setup(hass)
    registry = er.async_get(hass)
    before = registry.async_get("sensor.y_on_hours").id
    await hass.config_entries.async_unload(entry.entry_id)
    hass.states.async_remove("light.y")
    hass.set_state(CoreState.starting)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert registry.async_get("sensor.y_on_hours").id == before
    hass.states.async_set("light.y", "off")
    await hass.async_start()
    await hass.async_block_till_done()
    assert registry.async_get("sensor.y_on_hours").id == before
    assert hass.states.get("sensor.y_on_hours").state == "0.0"


async def test_age_only_changes_hourly(hass: HomeAssistant, freezer) -> None:
    freezer.move_to(datetime(2026, 1, 1, 0, 1, tzinfo=timezone.utc))
    _light(hass, "a", "a")
    await _setup(hass)
    seen = set()
    for _ in range(11):
        await _pass_time(hass, freezer, seconds=301)
        seen.add(hass.states.get("sensor.a_age").state)
    assert seen == {"0.0"}
    await _pass_time(hass, freezer, hours=1)
    assert hass.states.get("sensor.a_age").state == "1.0"
