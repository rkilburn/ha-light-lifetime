"""Config flow for Light Lifetime.

The flow is split across steps rather than shown as one long form: a config
flow schema is static, so fields cannot be hidden reactively. Asking for the
mode first means each following step only offers options that actually apply
to the chosen mode.
"""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import section
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    selector,
)

from .const import (
    CONF_AUTO_INHERIT,
    CONF_COUNT_DOWNTIME,
    CONF_EXCLUDE_AGGREGATES,
    CONF_EXCLUDED_ENTITIES,
    CONF_INCLUDED_ENTITIES,
    CONF_INCLUDED_SWITCHES,
    CONF_MANUFACTURERS,
    CONF_MODE,
    CONF_SENSORS,
    CONF_SUMMARY_SENSORS,
    DEFAULT_AUTO_INHERIT,
    DEFAULT_COUNT_DOWNTIME,
    DEFAULT_EXCLUDE_AGGREGATES,
    DEFAULT_MODE,
    DEFAULT_SENSORS,
    DEFAULT_SUMMARY_SENSORS,
    DOMAIN,
    MERGE_ADD,
    MERGE_REPLACE,
    MODE_ALL,
    MODE_SELECTED,
    SECTION_BRANDS,
    SENSOR_KEYS,
)

TITLE = "Light Lifetime"


def _manufacturer_options(hass: HomeAssistant) -> list[str]:
    """Distinct manufacturers across the light devices on this instance.

    Built from the registries rather than hardcoded, so the dropdown offers
    exactly the brands actually present -- and stays correct as hardware changes.
    """
    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    found: set[str] = set()
    for entry in ent_reg.entities.values():
        if entry.domain != "light" or not entry.device_id:
            continue
        device = dev_reg.async_get(entry.device_id)
        if device and device.manufacturer:
            found.add(device.manufacturer)
    return sorted(found)


def _sensors_field(defaults: dict[str, Any]) -> dict[Any, Any]:
    """Which sensors to create per light -- the same choice in both modes.

    Rendered as a checkbox list rather than a dropdown: the set is small,
    fixed, and every option should be visible without opening anything.
    """
    return {
        vol.Optional(
            CONF_SENSORS, default=list(defaults.get(CONF_SENSORS, DEFAULT_SENSORS))
        ): selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=list(SENSOR_KEYS),
                multiple=True,
                translation_key=CONF_SENSORS,
                mode=selector.SelectSelectorMode.LIST,
            )
        )
    }


def _history_fields(defaults: dict[str, Any]) -> dict[Any, Any]:
    """Switch opt-in and automatic inheritance -- the same in both modes."""
    return {
        vol.Optional(
            CONF_INCLUDED_SWITCHES,
            default=defaults.get(CONF_INCLUDED_SWITCHES, []),
        ): selector.EntitySelector(
            selector.EntitySelectorConfig(domain="switch", multiple=True)
        ),
        vol.Optional(
            CONF_AUTO_INHERIT,
            default=defaults.get(CONF_AUTO_INHERIT, DEFAULT_AUTO_INHERIT),
        ): selector.BooleanSelector(),
    }


def _mode_schema(defaults: dict[str, Any]) -> vol.Schema:
    """Step one: how to choose what gets tracked."""
    return vol.Schema(
        {
            vol.Required(
                CONF_MODE, default=defaults.get(CONF_MODE, DEFAULT_MODE)
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=[MODE_ALL, MODE_SELECTED],
                    translation_key=CONF_MODE,
                    mode=selector.SelectSelectorMode.LIST,
                )
            )
        }
    )


def _all_schema(hass: HomeAssistant, defaults: dict[str, Any]) -> vol.Schema:
    """Options that only make sense when tracking every light."""
    return vol.Schema(
        {
            # The section exists for layout: a multi-select dropdown renders its
            # label inside the "add" chip, leaving the field with no heading.
            # The section supplies the heading and the guidance above the input.
            vol.Required(SECTION_BRANDS): section(
                vol.Schema(
                    {
                        vol.Optional(
                            CONF_MANUFACTURERS,
                            default=defaults.get(CONF_MANUFACTURERS, []),
                        ): selector.SelectSelector(
                            selector.SelectSelectorConfig(
                                options=_manufacturer_options(hass),
                                multiple=True,
                                custom_value=True,
                                mode=selector.SelectSelectorMode.DROPDOWN,
                                sort=True,
                            )
                        )
                    }
                ),
                {"collapsed": False},
            ),
            vol.Optional(
                CONF_EXCLUDED_ENTITIES,
                default=defaults.get(CONF_EXCLUDED_ENTITIES, []),
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="light", multiple=True)
            ),
            vol.Optional(
                CONF_EXCLUDE_AGGREGATES,
                default=defaults.get(
                    CONF_EXCLUDE_AGGREGATES, DEFAULT_EXCLUDE_AGGREGATES
                ),
            ): selector.BooleanSelector(),
            **_history_fields(defaults),
            **_sensors_field(defaults),
            vol.Optional(
                CONF_SUMMARY_SENSORS,
                default=defaults.get(CONF_SUMMARY_SENSORS, DEFAULT_SUMMARY_SENSORS),
            ): selector.BooleanSelector(),
            vol.Optional(
                CONF_COUNT_DOWNTIME,
                default=defaults.get(CONF_COUNT_DOWNTIME, DEFAULT_COUNT_DOWNTIME),
            ): selector.BooleanSelector(),
        }
    )


def _selected_schema(defaults: dict[str, Any]) -> vol.Schema:
    """Options that only make sense when tracking an explicit allow-list."""
    return vol.Schema(
        {
            vol.Optional(
                CONF_INCLUDED_ENTITIES,
                default=defaults.get(CONF_INCLUDED_ENTITIES, []),
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="light", multiple=True)
            ),
            **_history_fields(defaults),
            **_sensors_field(defaults),
            vol.Optional(
                CONF_SUMMARY_SENSORS,
                default=defaults.get(CONF_SUMMARY_SENSORS, DEFAULT_SUMMARY_SENSORS),
            ): selector.BooleanSelector(),
            vol.Optional(
                CONF_COUNT_DOWNTIME,
                default=defaults.get(CONF_COUNT_DOWNTIME, DEFAULT_COUNT_DOWNTIME),
            ): selector.BooleanSelector(),
        }
    )


def _flatten(user_input: dict[str, Any]) -> dict[str, Any]:
    """Lift section fields to the top level so stored options stay flat."""
    flat = dict(user_input)
    flat.update(flat.pop(SECTION_BRANDS, None) or {})
    return flat


class _SharedSteps:
    """Mode-dependent steps, shared by the config and options flows."""

    _collected: dict[str, Any]
    _defaults: dict[str, Any]

    def _finish(self, options: dict[str, Any]) -> ConfigFlowResult:
        raise NotImplementedError

    async def async_step_all(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return self._finish({**self._collected, **_flatten(user_input)})
        return self.async_show_form(
            step_id="all",
            data_schema=_all_schema(self.hass, self._defaults),
        )

    async def async_step_selected(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return self._finish({**self._collected, **_flatten(user_input)})
        return self.async_show_form(
            step_id="selected",
            data_schema=_selected_schema(self._defaults),
        )

    def _route(self, mode: str) -> Any:
        return (
            self.async_step_selected()
            if mode == MODE_SELECTED
            else self.async_step_all()
        )


class LightLifetimeConfigFlow(_SharedSteps, ConfigFlow, domain=DOMAIN):
    """Single-instance config flow; the integration discovers lights itself."""

    VERSION = 1

    def __init__(self) -> None:
        self._collected = {}
        self._defaults = {}

    def _finish(self, options: dict[str, Any]) -> ConfigFlowResult:
        return self.async_create_entry(title=TITLE, data={}, options=options)

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()

        if user_input is not None:
            self._collected = dict(user_input)
            return await self._route(user_input[CONF_MODE])

        return self.async_show_form(step_id="user", data_schema=_mode_schema({}))

    @staticmethod
    @callback
    def async_get_options_flow(entry: ConfigEntry) -> OptionsFlow:
        return LightLifetimeOptionsFlow()


class LightLifetimeOptionsFlow(_SharedSteps, OptionsFlow):
    """Settings, pre-filled from the options in force, plus history tools."""

    def __init__(self) -> None:
        self._collected = {}
        self._defaults = {}
        self._transfer: dict[str, Any] = {}
        self._backup_id: str | None = None

    def _finish(self, options: dict[str, Any]) -> ConfigFlowResult:
        # Layered over the options already in force, because each mode's step
        # only shows its own fields: submitting the "selected" step would
        # otherwise drop the brand filter and the exclusions outright, and
        # switching back would offer them empty with no hint they were ever
        # set. The inactive mode's keys are simply ignored by the tracker, so
        # carrying them is free and switching modes becomes reversible.
        return self.async_create_entry(
            title="", data={**self.config_entry.options, **options}
        )

    def _tracker(self) -> Any:
        return self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id)

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self.async_show_menu(
            step_id="init", menu_options=["settings", "transfer", "restore"]
        )

    async def async_step_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        self._defaults = dict(self.config_entry.options)

        if user_input is not None:
            self._collected = dict(user_input)
            return await self._route(user_input[CONF_MODE])

        return self.async_show_form(
            step_id="settings", data_schema=_mode_schema(self._defaults)
        )

    # ------------------------------------------------------------------
    # Carry history from one light to another
    # ------------------------------------------------------------------
    async def async_step_transfer(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        tracker = self._tracker()
        if tracker is None:
            return self.async_abort(reason="not_loaded")
        errors: dict[str, str] = {}
        if user_input is not None:
            source = user_input["from_entity_id"]
            target = user_input["to_entity_id"]
            if source == target:
                errors["base"] = "same_entity"
            elif not tracker.has_record(source):
                errors["from_entity_id"] = "no_record"
            elif not tracker.should_track(target):
                errors["to_entity_id"] = "target_not_tracked"
            else:
                self._transfer = dict(user_input)
                return await self.async_step_transfer_confirm()

        dead = tracker.dead_records()
        live = sorted(e for e in tracker.tracked_entities() if e not in set(dead))
        options = [
            selector.SelectOptionDict(value=e, label=_record_label(tracker, e, True))
            for e in dead
        ] + [
            selector.SelectOptionDict(value=e, label=_record_label(tracker, e, False))
            for e in live
        ]
        if not options:
            return self.async_abort(reason="no_records")
        schema = vol.Schema(
            {
                vol.Required("from_entity_id"): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=options, mode=selector.SelectSelectorMode.DROPDOWN
                    )
                ),
                vol.Required("to_entity_id"): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain=["light", "switch"])
                ),
                vol.Required("mode", default=MERGE_ADD): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=[MERGE_ADD, MERGE_REPLACE],
                        translation_key="merge_mode",
                        mode=selector.SelectSelectorMode.LIST,
                    )
                ),
            }
        )
        return self.async_show_form(
            step_id="transfer",
            data_schema=self.add_suggested_values_to_schema(schema, user_input or {}),
            errors=errors,
            description_placeholders={"dead": str(len(dead))},
        )

    async def async_step_transfer_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        tracker = self._tracker()
        if tracker is None:
            return self.async_abort(reason="not_loaded")
        source = self._transfer["from_entity_id"]
        target = self._transfer["to_entity_id"]
        mode = self._transfer["mode"]
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input.get("confirm"):
                tracker.merge(source, target, mode)
                return self.async_abort(
                    reason="transfer_done",
                    description_placeholders={"source": source, "target": target},
                )
            errors["base"] = "confirm_required"
        return self.async_show_form(
            step_id="transfer_confirm",
            data_schema=vol.Schema(
                {vol.Required("confirm", default=False): selector.BooleanSelector()}
            ),
            errors=errors,
            description_placeholders={
                "source": source,
                "target": target,
                "mode": mode,
                "source_summary": _summary(tracker, source),
                "target_summary": _summary(tracker, target),
            },
        )

    # ------------------------------------------------------------------
    # Restore a ledger backup
    # ------------------------------------------------------------------
    async def async_step_restore(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        tracker = self._tracker()
        if tracker is None:
            return self.async_abort(reason="not_loaded")
        backups = tracker.backups.summaries()
        if not backups:
            return self.async_abort(reason="no_backups")
        if user_input is not None:
            self._backup_id = user_input["backup_id"]
            return await self.async_step_restore_confirm()
        options = [
            selector.SelectOptionDict(
                value=b["id"],
                label=(
                    f"{b['created'][:16].replace('T', ' ')} UTC -- {b['reason']} "
                    f"({b['records']} records, {b['total_hours']} h)"
                ),
            )
            for b in backups
        ]
        return self.async_show_form(
            step_id="restore",
            data_schema=vol.Schema(
                {
                    vol.Required("backup_id"): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=options, mode=selector.SelectSelectorMode.LIST
                        )
                    )
                }
            ),
        )

    async def async_step_restore_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        tracker = self._tracker()
        if tracker is None or self._backup_id is None:
            return self.async_abort(reason="not_loaded")
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input.get("confirm"):
                await tracker.async_restore(self._backup_id)
                self.hass.config_entries.async_schedule_reload(
                    self.config_entry.entry_id
                )
                return self.async_abort(reason="restored")
            errors["base"] = "confirm_required"
        return self.async_show_form(
            step_id="restore_confirm",
            data_schema=vol.Schema(
                {vol.Required("confirm", default=False): selector.BooleanSelector()}
            ),
            errors=errors,
        )


def _summary(tracker: Any, entity_id: str) -> str:
    if not tracker.has_record(entity_id):
        return "no history yet"
    info = tracker.describe(entity_id)
    return (
        f"{info['on_hours']} h on, {info['turn_on_count']} turn-ons, "
        f"{info['dropouts']} dropouts"
    )


def _record_label(tracker: Any, entity_id: str, dead: bool) -> str:
    status = "removed" if dead else "live"
    return f"{entity_id} ({status}, {_summary(tracker, entity_id)})"
