"""Guard against one strip being run by the original ElkBLEDOM integration too.

Both integrations can be installed side by side, and each can run its own
strips. One strip in both is the problem: a strip accepts a single Bluetooth
connection, so the two would keep taking it from each other and both would
report the strip as unreachable at random.
"""

from typing import Final

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback

from .address import addresses_equal

ORIGINAL_DOMAIN: Final = "elkbledom"
# The original integration stores the address under this key.
ORIGINAL_CONF_ADDRESS: Final = "mac"


@callback
def async_original_entry(hass: HomeAssistant, address: str) -> ConfigEntry | None:
    """Return the active entry of the original integration for a strip, if any."""
    for entry in hass.config_entries.async_entries(
        ORIGINAL_DOMAIN, include_ignore=False, include_disabled=False
    ):
        for candidate in (entry.unique_id, entry.data.get(ORIGINAL_CONF_ADDRESS)):
            if candidate and addresses_equal(str(candidate), address):
                return entry
    return None
