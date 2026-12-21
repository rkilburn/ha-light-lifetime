"""Physical identity of a light, independent of its entity_id and registry id.

An entity_id is a name and a registry id lasts only as long as one
integration's entry for the bulb. Re-pairing a bulb, or moving it from the Hue
bridge to Zigbee2MQTT or ZHA, changes both. The bulb's IEEE address does not:
every Zigbee integration exposes it somewhere -- in the device identifiers
(Zigbee2MQTT ``zigbee2mqtt_0x...``, ZHA, deCONZ), the device connections
(``("zigbee", "00:17:88:...")``) or the entity's own unique_id.

Only those places are read. Sixteen hex digits anywhere else are not an address:
a Matter identifier, for one, starts with an id shared by every Matter device in
the house, and reading it as an address makes them all the same bulb.
"""

from __future__ import annotations

import re
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er

# Eight hex octets, either "0x"-prefixed, colon/dash separated, or a bare run
# of exactly sixteen digits. The look-arounds stop it matching inside longer
# hex such as a UUID segment.
_IEEE_RE = re.compile(
    r"(?<![0-9a-f])(0x)?((?:[0-9a-f]{2}[:\-]){7}[0-9a-f]{2}|[0-9a-f]{16})(?![0-9a-f])",
    re.IGNORECASE,
)
_ZERO = "0x" + "0" * 16


def normalize_ieee(text: Any) -> str | None:
    """Return the first IEEE address in ``text`` as ``0x`` + 16 hex, or None."""
    if not isinstance(text, str):
        return None
    for match in _IEEE_RE.finditer(text):
        digits = re.sub(r"[:\-]", "", match.group(2)).lower()
        value = f"0x{digits}"
        if value != _ZERO:
            return value
    return None


# Kinds of device connection that carry a radio address. Some bridges file the
# Zigbee address under "mac"; an ordinary six-octet MAC is too short to match.
_CONNECTIONS = frozenset({dr.CONNECTION_ZIGBEE, dr.CONNECTION_NETWORK_MAC})
# Integrations that put the bulb's address in identifiers and unique_ids.
_ZIGBEE_INTEGRATIONS = frozenset({"zha", "deconz"})
# MQTT carries every kind of device, so only Zigbee2MQTT's own format counts.
_MQTT_RE = re.compile(r"^(?:zigbee2mqtt_)?(0x[0-9a-f]{16})(?![0-9a-f])", re.IGNORECASE)


def _ieee_from(integration: str, value: Any) -> str | None:
    """The address in an identifier or unique_id, if that integration uses one."""
    if integration in _ZIGBEE_INTEGRATIONS:
        return normalize_ieee(value)
    if integration == "mqtt" and isinstance(value, str):
        match = _MQTT_RE.match(value)
        return normalize_ieee(match.group(1)) if match else None
    return None


def ieee_for_entity(hass: HomeAssistant, entity_id: str) -> str | None:
    """The IEEE address behind a registered entity, if any integration shows it."""
    entry = er.async_get(hass).async_get(entity_id)
    if entry is None:
        return None
    if entry.device_id:
        device = dr.async_get(hass).async_get(entry.device_id)
        if device is not None:
            # Connections first: ("zigbee", "00:17:88:...") is unambiguous.
            for kind, value in device.connections:
                if kind in _CONNECTIONS and (found := normalize_ieee(value)):
                    return found
            # Identifiers are pairs by convention, but not every integration
            # sticks to it.
            for identifier in device.identifiers:
                if len(identifier) == 2 and (found := _ieee_from(*identifier)):
                    return found
    return _ieee_from(entry.platform, entry.unique_id)


def ieee_for_deleted_entity(hass: HomeAssistant, entity_id: str) -> str | None:
    """Best effort for a bulb already gone: its deleted registry entry's unique_id.

    Home Assistant keeps deleted entries for a while so they can be restored.
    They do not keep the device, so this only finds an address that the
    integration put in the unique_id (Zigbee2MQTT and ZHA do; Hue does not).
    """
    registry = er.async_get(hass)
    for deleted in registry.deleted_entities.values():
        if deleted.entity_id == entity_id:
            found = _ieee_from(deleted.platform, deleted.unique_id)
            if found:
                return found
    return None
