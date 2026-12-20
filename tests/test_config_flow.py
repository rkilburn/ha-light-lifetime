"""Tests for the multi-step config and options flows."""

from __future__ import annotations

import json
import pathlib

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr, entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.light_lifetime.const import (
    CONF_COUNT_DOWNTIME,
    CONF_EXCLUDE_AGGREGATES,
    CONF_EXCLUDED_ENTITIES,
    CONF_INCLUDED_ENTITIES,
    CONF_MANUFACTURERS,
    CONF_MODE,
    CONF_SENSORS,
    CONF_SUMMARY_SENSORS,
    DOMAIN,
    MODE_ALL,
    MODE_SELECTED,
    SECTION_BRANDS,
    SENSOR_KEYS,
)

SIGNIFY = "Signify Netherlands B.V."


def _bulb(hass: HomeAssistant, object_id: str, unique: str, manufacturer: str) -> str:
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)
    owner = MockConfigEntry(domain="hue")
    owner.add_to_hass(hass)
    device = dev_reg.async_get_or_create(
        config_entry_id=owner.entry_id,
        identifiers={("x", unique)},
        manufacturer=manufacturer,
        model="Hue white spot",
    )
    return ent_reg.async_get_or_create(
        "light", "hue", unique, suggested_object_id=object_id, device_id=device.id
    ).entity_id


async def test_all_mode_branch_stores_flat_options(hass: HomeAssistant) -> None:
    """Choosing 'all' leads to the all-mode step; the section is flattened away."""
    bulb = _bulb(hass, "kitchen_fl", "a", SIGNIFY)
    hass.states.async_set(bulb, "off")
    await hass.async_block_till_done()

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "user"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_MODE: MODE_ALL}
    )
    assert result["step_id"] == "all", "mode 'all' must route to the all-mode step"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            SECTION_BRANDS: {CONF_MANUFACTURERS: [SIGNIFY]},
            CONF_EXCLUDED_ENTITIES: [],
            "exclude_aggregates": True,
            CONF_SENSORS: list(SENSOR_KEYS),
            CONF_COUNT_DOWNTIME: False,
        },
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    options = result["options"]
    # The section key must not survive into stored options.
    assert SECTION_BRANDS not in options
    assert options[CONF_MANUFACTURERS] == [SIGNIFY]
    assert options[CONF_MODE] == MODE_ALL


async def test_selected_mode_branch_skips_all_mode_fields(
    hass: HomeAssistant,
) -> None:
    """Opt-in never asks about brands, exclusions or aggregates."""
    bulb = _bulb(hass, "kitchen_fl", "a", SIGNIFY)
    hass.states.async_set(bulb, "off")
    await hass.async_block_till_done()

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_MODE: MODE_SELECTED}
    )
    assert result["step_id"] == "selected"

    schema_keys = {str(k) for k in result["data_schema"].schema}
    assert SECTION_BRANDS not in schema_keys
    assert CONF_EXCLUDED_ENTITIES not in schema_keys
    assert "exclude_aggregates" not in schema_keys
    # Choosing the exposed sensors applies to both modes, so it stays.
    assert CONF_SENSORS in schema_keys

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_INCLUDED_ENTITIES: [bulb],
            CONF_SENSORS: ["on_hours", "turn_on_count"],
            CONF_COUNT_DOWNTIME: False,
        },
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["options"][CONF_MODE] == MODE_SELECTED
    assert result["options"][CONF_INCLUDED_ENTITIES] == [bulb]
    assert result["options"][CONF_SENSORS] == ["on_hours", "turn_on_count"]


async def test_all_mode_step_offers_brand_section(hass: HomeAssistant) -> None:
    """The brand field is present, inside its section, on the all-mode step."""
    _bulb(hass, "kitchen_fl", "a", SIGNIFY)
    await hass.async_block_till_done()

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_MODE: MODE_ALL}
    )
    schema_keys = {str(k) for k in result["data_schema"].schema}
    assert SECTION_BRANDS in schema_keys


async def test_options_flow_prefills_and_updates(hass: HomeAssistant) -> None:
    """Reconfiguring keeps existing values as defaults and writes flat options."""
    bulb = _bulb(hass, "kitchen_fl", "a", SIGNIFY)
    hass.states.async_set(bulb, "off")
    await hass.async_block_till_done()

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={},
        options={CONF_MODE: MODE_ALL, CONF_MANUFACTURERS: [SIGNIFY]},
        unique_id=DOMAIN,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["step_id"] == "init"
    assert result["type"] == "menu"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "settings"}
    )
    assert result["step_id"] == "settings"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_MODE: MODE_ALL}
    )
    assert result["step_id"] == "all"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            SECTION_BRANDS: {CONF_MANUFACTURERS: []},
            CONF_EXCLUDED_ENTITIES: [bulb],
            "exclude_aggregates": True,
            CONF_SENSORS: ["on_hours"],
            CONF_COUNT_DOWNTIME: True,
        },
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert SECTION_BRANDS not in result["data"]
    assert result["data"][CONF_MANUFACTURERS] == []
    assert result["data"][CONF_EXCLUDED_ENTITIES] == [bulb]
    assert result["data"][CONF_SENSORS] == ["on_hours"]
    assert result["data"][CONF_COUNT_DOWNTIME] is True


async def test_single_instance_only(hass: HomeAssistant) -> None:
    """A second entry aborts before the flow asks anything.

    The reason is Home Assistant's own: with single_config_entry declared the
    flow manager refuses ahead of async_step_user, so the unique_id guard
    inside the step never gets a chance to answer "already_configured".
    """
    entry = MockConfigEntry(domain=DOMAIN, data={}, options={}, unique_id=DOMAIN)
    entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "single_instance_allowed"


async def test_sensor_picker_defaults_to_every_sensor(hass: HomeAssistant) -> None:
    """A fresh install offers all of them ticked."""
    _bulb(hass, "kitchen_fl", "a", SIGNIFY)
    await hass.async_block_till_done()

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_MODE: MODE_ALL}
    )

    field = next(
        k for k in result["data_schema"].schema if str(k) == CONF_SENSORS
    )
    assert field.default() == list(SENSOR_KEYS)


async def test_sensor_picker_prefills_from_current_options(
    hass: HomeAssistant,
) -> None:
    """Reconfiguring shows what is in force, not the defaults."""
    bulb = _bulb(hass, "kitchen_fl", "a", SIGNIFY)
    hass.states.async_set(bulb, "off")
    await hass.async_block_till_done()

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={},
        options={CONF_MODE: MODE_ALL, CONF_SENSORS: ["on_hours", "turn_off_count"]},
        unique_id=DOMAIN,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "settings"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_MODE: MODE_ALL}
    )

    field = next(
        k for k in result["data_schema"].schema if str(k) == CONF_SENSORS
    )
    assert field.default() == ["on_hours", "turn_off_count"]


async def test_manifest_declares_a_single_config_entry() -> None:
    """The flow already enforces it; the manifest is what the UI reads.

    Without the declaration Home Assistant still offers "Add entry" and only
    refuses once the user has walked the whole flow.
    """
    manifest = json.loads(
        (
            pathlib.Path(__file__).parent.parent
            / "custom_components"
            / "light_lifetime"
            / "manifest.json"
        ).read_text()
    )
    assert manifest["single_config_entry"] is True


async def test_switching_modes_keeps_the_other_mode_settings(
    hass: HomeAssistant,
) -> None:
    """Visiting the opt-in step must not throw away the opt-out settings.

    Each mode's step shows only its own fields, so submitting one used to
    write an options dict with the other mode's keys missing entirely -- and
    switching back offered them empty, with no hint they had ever been set.
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={},
        options={
            CONF_MODE: MODE_ALL,
            CONF_MANUFACTURERS: ["Signify Netherlands B.V."],
            CONF_EXCLUDED_ENTITIES: ["light.hall"],
            CONF_SENSORS: ["on_hours"],
        },
        unique_id=DOMAIN,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "settings"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_MODE: MODE_SELECTED}
    )
    await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_INCLUDED_ENTITIES: ["light.kitchen"],
            CONF_SENSORS: ["on_hours"],
            CONF_SUMMARY_SENSORS: True,
            CONF_COUNT_DOWNTIME: False,
        },
    )
    await hass.async_block_till_done()

    assert entry.options[CONF_MODE] == MODE_SELECTED
    assert entry.options[CONF_MANUFACTURERS] == ["Signify Netherlands B.V."]
    assert entry.options[CONF_EXCLUDED_ENTITIES] == ["light.hall"]

    # ...and they are offered back, still filled in, on the way to "all".
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "settings"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_MODE: MODE_ALL}
    )
    defaults = result["data_schema"]({SECTION_BRANDS: {}})
    assert defaults[SECTION_BRANDS][CONF_MANUFACTURERS] == ["Signify Netherlands B.V."]
    assert defaults[CONF_EXCLUDED_ENTITIES] == ["light.hall"]


async def test_clearing_a_field_in_its_own_mode_still_clears_it(
    hass: HomeAssistant,
) -> None:
    """Carrying values over must not make an emptied field un-clearable."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={},
        options={
            CONF_MODE: MODE_ALL,
            CONF_MANUFACTURERS: ["Signify Netherlands B.V."],
            CONF_EXCLUDED_ENTITIES: ["light.hall"],
        },
        unique_id=DOMAIN,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "settings"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_MODE: MODE_ALL}
    )
    await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            SECTION_BRANDS: {CONF_MANUFACTURERS: []},
            CONF_EXCLUDED_ENTITIES: [],
            CONF_EXCLUDE_AGGREGATES: True,
            CONF_SENSORS: list(SENSOR_KEYS),
            CONF_SUMMARY_SENSORS: True,
            CONF_COUNT_DOWNTIME: False,
        },
    )
    await hass.async_block_till_done()

    assert entry.options[CONF_MANUFACTURERS] == []
    assert entry.options[CONF_EXCLUDED_ENTITIES] == []
