"""Number platform for the ElkBLEDOMRite integration."""

import logging
from abc import abstractmethod
from typing import override

from homeassistant.components.number import DOMAIN as NUMBER_DOMAIN
from homeassistant.components.number import RestoreNumber
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN
from .coordinator import ElkConfigEntry, ElkCoordinator
from .entity import ElkEntity

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 0  # The transport serializes commands per physical strip.

EFFECT_SPEED_KEY = "effect_speed"
DEFAULT_MIC_SENSITIVITY = 50
MIN_MIC_SENSITIVITY = 0
MAX_MIC_SENSITIVITY = 100


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ElkConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the number platform."""
    coordinator = entry.runtime_data
    device = coordinator.device
    entities: list[ElkNumber] = [ElkMicSensitivityNumber(coordinator)]
    if device.model.supports_effect_speed(device.model_name):
        entities.append(ElkEffectSpeedNumber(coordinator))
    else:
        # The model can be changed afterwards. Do not leave the entity of the
        # previous model behind as a dead control.
        registry = er.async_get(hass)
        if entity_id := registry.async_get_entity_id(
            NUMBER_DOMAIN, DOMAIN, f"{device.address}_{EFFECT_SPEED_KEY}"
        ):
            registry.async_remove(entity_id)
    async_add_entities(entities)


class ElkNumber(ElkEntity, RestoreNumber):
    """Base class for numbers that restore their last value."""

    _attr_native_step = 1

    @abstractmethod
    def _restore_native_value(self, value: float | str) -> None:
        """Apply a restored value without sending it to the strip."""

    @override
    async def async_added_to_hass(self) -> None:
        """Restore the previous value."""
        await super().async_added_to_hass()
        if (
            data := await self.async_get_last_number_data()
        ) is not None and data.native_value is not None:
            self._restore_native_value(data.native_value)

    @callback
    @override
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Handle an entity ID change; nothing here depends on the entity ID."""
        super().async_entity_id_changed(old_entity_id)


class ElkEffectSpeedNumber(ElkNumber):
    """Speed of the light effects."""

    _attr_translation_key = "effect_speed"

    def __init__(self, coordinator: ElkCoordinator) -> None:
        """Take the speed limits from the model."""
        super().__init__(coordinator, EFFECT_SPEED_KEY)
        limits = self._device.model.get_effect_speed_limits(self._device.model_name)
        self._attr_native_min_value = limits.minimum
        self._attr_native_max_value = limits.maximum
        # Bring the default speed within the limits of this model.
        self._device.restore_effect_speed(self._device.state.effect_speed)

    @property
    @override
    def native_value(self) -> int:
        """Return the last commanded effect speed."""
        return self._device.state.effect_speed

    @override
    async def async_set_native_value(self, value: float) -> None:
        """Set the effect speed."""
        await self._device.set_effect_speed(value)
        self.async_write_ha_state()

    @override
    def _restore_native_value(self, value: float | str) -> None:
        """Restore the speed; it wins over the one stored with the light."""
        self._device.restore_effect_speed(value, from_number=True)


class ElkMicSensitivityNumber(ElkNumber):
    """Sensitivity of the microphone."""

    _attr_native_max_value = MAX_MIC_SENSITIVITY
    _attr_native_min_value = MIN_MIC_SENSITIVITY
    _attr_native_value: int = DEFAULT_MIC_SENSITIVITY
    _attr_translation_key = "mic_sensitivity"

    def __init__(self, coordinator: ElkCoordinator) -> None:
        """Enable the entity by default only on models with a microphone."""
        super().__init__(coordinator, "mic_sensitivity")
        self._attr_entity_registry_enabled_default = self._device.model.get_supports_mic(
            self._device.model_name
        )

    @override
    async def async_set_native_value(self, value: float) -> None:
        """Set the microphone sensitivity."""
        sensitivity = int(value)
        await self._device.set_mic_sensitivity(sensitivity)
        self._attr_native_value = sensitivity
        # The device does not push this change, so publish it here.
        self.async_write_ha_state()

    @override
    def _restore_native_value(self, value: float | str) -> None:
        """Restore the sensitivity, limited to the valid range."""
        try:
            sensitivity = int(float(value))
        except ValueError, TypeError, OverflowError:
            _LOGGER.debug("%s: Ignoring invalid stored value %s", self.entity_id, value)
            return
        self._attr_native_value = max(MIN_MIC_SENSITIVITY, min(sensitivity, MAX_MIC_SENSITIVITY))
