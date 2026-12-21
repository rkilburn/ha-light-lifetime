"""On-time must survive a lit light being renamed, reloaded or re-added.

These use a real LightEntity where Home Assistant's own ordering matters: a
rename or a disable removes and re-adds the state, which tests that only call
``hass.states.async_set`` never see.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from homeassistant.components.light import ColorMode, LightEntity
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    MockEntityPlatform,
    async_fire_time_changed,
)

from custom_components.light_lifetime.const import DOMAIN, STORAGE_KEY

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
HOUR = 3600.0


class FakeLight(LightEntity):
    """A minimal on/off light that starts lit."""

    _attr_supported_color_modes = {ColorMode.ONOFF}
    _attr_color_mode = ColorMode.ONOFF
    _attr_should_poll = False
    _attr_is_on = True
    _attr_unique_id = "lamp-uid"
    _attr_name = "lamp"


async def _setup(hass: HomeAssistant, options: dict | None = None):
    entry = MockConfigEntry(
        domain=DOMAIN, data={}, options=options or {}, unique_id=DOMAIN
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry, hass.data[DOMAIN][entry.entry_id]


async def _add_lamp(hass: HomeAssistant) -> FakeLight:
    platform = MockEntityPlatform(hass, domain="light", platform_name="test")
    lamp = FakeLight()
    await platform.async_add_entities([lamp])
    await hass.async_block_till_done()
    assert lamp.entity_id == "light.lamp"
    return lamp


async def test_rename_while_lit_keeps_the_open_interval(
    hass: HomeAssistant, freezer
) -> None:
    freezer.move_to(T0)
    _, tracker = await _setup(hass)
    lamp = await _add_lamp(hass)
    freezer.tick(timedelta(hours=100))

    er.async_get(hass).async_update_entity(
        "light.lamp", new_entity_id="light.renamed"
    )
    await hass.async_block_till_done()
    assert hass.states.get("light.renamed").state == "on"
    assert tracker.on_seconds("light.renamed") == pytest.approx(100 * HOUR)

    # And it still stops when the light does.
    freezer.tick(timedelta(hours=1))
    lamp._attr_is_on = False
    lamp.async_write_ha_state()
    await hass.async_block_till_done()
    freezer.tick(timedelta(hours=50))
    assert tracker.on_seconds("light.renamed") == pytest.approx(101 * HOUR)


async def test_disabling_a_lit_light_stops_the_clock(
    hass: HomeAssistant, freezer
) -> None:
    freezer.move_to(T0)
    _, tracker = await _setup(hass)
    await _add_lamp(hass)
    freezer.tick(timedelta(hours=1))
    er.async_get(hass).async_update_entity(
        "light.lamp", disabled_by=er.RegistryEntryDisabler.USER
    )
    await hass.async_block_till_done()
    assert hass.states.get("light.lamp") is None
    freezer.tick(timedelta(hours=100))
    assert tracker.on_seconds("light.lamp") == pytest.approx(HOUR)


@pytest.mark.parametrize(("back_as", "expected"), [("on", 150), ("off", 100)])
async def test_yaml_light_reloaded_while_lit(
    hass: HomeAssistant, freezer, back_as: str, expected: int
) -> None:
    freezer.move_to(T0)
    _, tracker = await _setup(hass)
    hass.states.async_set("light.yaml", "on")
    await hass.async_block_till_done()
    freezer.tick(timedelta(hours=100))
    hass.states.async_remove("light.yaml")
    hass.states.async_set("light.yaml", back_as)
    await hass.async_block_till_done()
    freezer.tick(timedelta(hours=50))
    assert tracker.on_seconds("light.yaml") == pytest.approx(expected * HOUR)


@pytest.mark.parametrize(
    ("states", "running_after"),
    [
        (["on"], True),
        (["unavailable", "on"], True),
        (["unknown", "on"], True),
        (["off"], False),
        (["unavailable", "off"], False),
        (["unavailable"], False),
    ],
)
async def test_count_downtime_when_the_light_loads_after_the_tracker(
    hass: HomeAssistant, hass_storage, freezer, states: list[str], running_after: bool
) -> None:
    """The normal boot order: this integration is up before the light is."""
    freezer.move_to(T0)
    on_since = (T0 - timedelta(hours=72)).isoformat()
    hass_storage[STORAGE_KEY] = {
        "version": 1,
        "key": STORAGE_KEY,
        "data": {
            "entities": {
                "light.yaml": {
                    "on_seconds": 0.0,
                    "dropouts": 0,
                    "on_since": on_since,
                    "tracked_since": on_since,
                }
            },
            "heartbeat": (T0 - timedelta(hours=1)).isoformat(),
        },
    }
    hass.set_state(CoreState.starting)
    _, tracker = await _setup(hass, {"count_downtime": True})
    for state in states:
        hass.states.async_set("light.yaml", state)
        await hass.async_block_till_done()
        # A slow boot: time spent waiting for the light still counts.
        if state != "off":
            freezer.tick(timedelta(hours=1))
    await hass.async_start()
    await hass.async_block_till_done()

    booting = sum(state != "off" for state in states)
    assert tracker.on_seconds("light.yaml") == pytest.approx(
        (72 + booting) * HOUR, abs=1
    )
    freezer.tick(timedelta(hours=10))
    expected = booting + (82 if running_after else 72)
    assert tracker.on_seconds("light.yaml") == pytest.approx(expected * HOUR, abs=1)


async def test_excluding_a_lit_light_stops_the_clock(
    hass: HomeAssistant, freezer
) -> None:
    """Even with count_downtime, which otherwise leaves intervals open."""
    freezer.move_to(T0)
    hass.states.async_set("light.yaml", "on")
    entry, _ = await _setup(hass, {"count_downtime": True})
    freezer.tick(timedelta(hours=1))
    hass.config_entries.async_update_entry(
        entry, options={"count_downtime": True, "excluded_entities": ["light.yaml"]}
    )
    await hass.async_block_till_done()
    hass.states.async_set("light.yaml", "off")
    freezer.tick(timedelta(hours=100))
    hass.config_entries.async_update_entry(entry, options={"count_downtime": True})
    await hass.async_block_till_done()
    tracker = hass.data[DOMAIN][entry.entry_id]
    assert tracker.on_seconds("light.yaml") == pytest.approx(HOUR, abs=1)


async def test_light_renamed_out_of_scope_stops_the_clock(
    hass: HomeAssistant, freezer
) -> None:
    freezer.move_to(T0)
    _, tracker = await _setup(
        hass, {"excluded_entities": ["light.renamed"]}
    )
    lamp = await _add_lamp(hass)
    freezer.tick(timedelta(hours=1))
    er.async_get(hass).async_update_entity(
        "light.lamp", new_entity_id="light.renamed"
    )
    await hass.async_block_till_done()
    lamp._attr_is_on = False
    lamp.async_write_ha_state()
    await hass.async_block_till_done()
    freezer.tick(timedelta(hours=100))
    assert tracker.on_seconds("light.renamed") == pytest.approx(HOUR)


async def test_reload_costs_a_lit_light_nothing(hass: HomeAssistant, freezer) -> None:
    freezer.move_to(T0)
    hass.states.async_set("light.yaml", "on")
    entry, tracker = await _setup(hass)
    freezer.tick(timedelta(seconds=301))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    freezer.tick(timedelta(seconds=290))
    before = tracker.on_seconds("light.yaml")

    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    tracker = hass.data[DOMAIN][entry.entry_id]
    assert tracker.on_seconds("light.yaml") == pytest.approx(before, abs=2)
