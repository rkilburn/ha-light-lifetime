"""Backfill against a real recorder database, with nothing faked."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from homeassistant.components.recorder import Recorder
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.light_lifetime.const import DOMAIN

HOUR = 3600.0


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(
    recorder_mock: Recorder, enable_custom_integrations: None
) -> None:
    """The shared fixture, but with the recorder set up before ``hass``."""


async def test_backfill_reads_the_recorder(hass: HomeAssistant, freezer) -> None:
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    freezer.move_to(start)
    # off, on for 3 h, a dropout for 1 h, on for 2 h, off, on (still lit) for 1 h
    for state, hours in (
        ("off", 1), ("on", 3), ("unavailable", 1), ("on", 2), ("off", 4), ("on", 1),
    ):
        hass.states.async_set("light.y", state)
        await hass.async_block_till_done()
        freezer.tick(timedelta(hours=hours))
    await async_wait_recording_done(hass)

    entry = MockConfigEntry(domain=DOMAIN, data={}, options={}, unique_id=DOMAIN)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    tracker = hass.data[DOMAIN][entry.entry_id]
    assert tracker.on_seconds("light.y") == pytest.approx(0, abs=1)

    result = await hass.services.async_call(
        DOMAIN, "backfill", {}, blocking=True, return_response=True
    )
    assert result["updated"] == 1
    assert tracker.on_seconds("light.y") == pytest.approx(6 * HOUR, abs=5)
    assert tracker.turn_on_count("light.y") == 2
    assert tracker.dropouts("light.y") == 1

    # A reset puts everything recorded so far out of reach.
    tracker.reset("light.y")
    freezer.tick(timedelta(hours=2))
    await hass.services.async_call(
        DOMAIN, "backfill", {"overwrite": True}, blocking=True, return_response=True
    )
    assert tracker.on_seconds("light.y") == pytest.approx(2 * HOUR, abs=5)
