"""Switch platform for the ElkBLEDOMRite integration."""

from typing import Any, override

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import STATE_ON
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from .coordinator import ElkConfigEntry, ElkCoordinator
from .entity import ElkEntity

PARALLEL_UPDATES = 0  # The transport serializes commands per physical strip.


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ElkConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the switch platform."""
    async_add_entities([ElkMicrophoneSwitch(entry.runtime_data)])


class ElkMicrophoneSwitch(ElkEntity, RestoreEntity, SwitchEntity):
    """Microphone (music mode) switch.

    Any normal color, effect or brightness command also ends music mode, so this
    switch always reads the shared device state instead of keeping its own copy.
    The device pushes every microphone transition through the coordinator, which
    refreshes this switch even when a light command caused the change.
    """

    # Optimistic (no readback): show explicit on/off controls.
    _attr_assumed_state = True
    _attr_translation_key = "microphone"

    def __init__(self, coordinator: ElkCoordinator) -> None:
        """Enable the entity by default only on models with a microphone."""
        super().__init__(coordinator, "mic_enable")
        self._attr_entity_registry_enabled_default = self._device.model.get_supports_mic(
            self._device.model_name
        )

    @property
    @override
    def is_on(self) -> bool:
        """Return whether music mode is active."""
        return self._device.state.mic_enabled

    @override
    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn the microphone on."""
        await self._device.enable_mic()

    @override
    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn the microphone off."""
        await self._device.disable_mic()

    @override
    async def async_added_to_hass(self) -> None:
        """Restore music mode when it was on before the restart."""
        await super().async_added_to_hass()
        # Seed the shared flag so the next normal command still sends an explicit
        # microphone-off first. That is harmless when the strip lost power in the
        # meantime: microphone-off on a static strip does nothing.
        if (
            last_state := await self.async_get_last_state()
        ) is not None and last_state.state == STATE_ON:
            self._device.state.restore(mic_enabled=True)

    @callback
    @override
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Handle an entity ID change; nothing here depends on the entity ID."""
        super().async_entity_id_changed(old_entity_id)
