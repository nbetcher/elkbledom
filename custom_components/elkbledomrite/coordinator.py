"""Push-only data update coordinator for the ElkBLEDOMRite integration.

These strips cannot be read back: they only echo commands. The coordinator
therefore never polls and never causes Bluetooth traffic. It listens to the
device's callbacks (availability changes, microphone mode changes) and hands the
optimistic state to the entities.
"""

import logging
from collections.abc import Callable
from typing import override

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .const import CONF_EFFECTS_CLASS, CONF_RESET, DEFAULT_RESET
from .device import ElkDevice
from .state import ElkState

_LOGGER = logging.getLogger(__name__)

type ElkConfigEntry = ConfigEntry[ElkCoordinator]


class ElkCoordinator(DataUpdateCoordinator[ElkState]):
    """Publish the optimistic state and the availability of one strip."""

    config_entry: ElkConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ElkConfigEntry, device: ElkDevice) -> None:
        """Initialize the coordinator and subscribe to the device."""
        # No update_interval: a periodic refresh would open connections and hold
        # a Bluetooth proxy slot for a state the strip cannot report anyway.
        super().__init__(hass, _LOGGER, config_entry=entry, name=entry.title)
        self.device = device
        self._unsubscribe: Callable[[], None] | None = device.register_callback(
            self._handle_device_update
        )

    @property
    def reset(self) -> bool:
        """Return whether the color is reset when the light turns on."""
        return bool(self.config_entry.options.get(CONF_RESET, DEFAULT_RESET))

    @property
    def effects_class(self) -> str | None:
        """Return the effect list chosen by the user, or None to follow the model."""
        effects_class: str | None = self.config_entry.data.get(CONF_EFFECTS_CLASS)
        return effects_class

    @callback
    def _handle_device_update(self) -> None:
        """Publish the current state after a device callback."""
        self.async_set_updated_data(self.device.state)

    @override
    async def _async_update_data(self) -> ElkState:
        """Return the optimistic state without any Bluetooth traffic."""
        return self.device.state

    @override
    async def async_shutdown(self) -> None:
        """Unsubscribe from the device and close its connection."""
        await super().async_shutdown()
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        # Always stop, also on a repeated call: Home Assistant calls this again
        # on unload, and that second attempt closes a link whose first
        # disconnect failed. Stopping twice is safe.
        await self.device.stop()
