"""Diagnostics support for the ElkBLEDOMRite integration."""

from dataclasses import asdict
from typing import Any, Final

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import HomeAssistant

from .coordinator import ElkConfigEntry

# The unique ID and the discovery keys contain the Bluetooth address.
TO_REDACT: Final = frozenset({CONF_ADDRESS, "discovery_keys", "title", "unique_id"})


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ElkConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    diagnostics: dict[str, Any] = {"entry": async_redact_data(entry.as_dict(), TO_REDACT)}
    # There is no runtime data while the strip could not be set up, which is
    # exactly when diagnostics are often requested.
    if entry.state is not ConfigEntryState.LOADED:
        return diagnostics

    coordinator = entry.runtime_data
    device = coordinator.device
    diagnostics["device"] = {
        "model_name": device.model_name,
        "connected": device.is_connected,
        "available": device.available,
        "rssi": device.rssi,
        "brightness_mode": device.brightness_mode,
        "state": asdict(device.state),
    }
    diagnostics["coordinator"] = {"last_update_success": coordinator.last_update_success}
    return diagnostics
