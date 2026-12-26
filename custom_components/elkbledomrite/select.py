"""Select platform for the ElkBLEDOMRite integration."""

import logging
from typing import Final, override

from homeassistant.components.select import SelectEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from .const import CONF_BRIGHTNESS_MODE, BrightnessMode, MicEffect
from .coordinator import ElkConfigEntry, ElkCoordinator
from .entity import ElkEntity

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 0  # The transport serializes commands per physical strip.

EXTENDED_MIC_EFFECT_OPTIONS: Final = [effect.name.lower() for effect in MicEffect]
BASIC_MIC_EFFECT_OPTIONS: Final = EXTENDED_MIC_EFFECT_OPTIONS[:4]
BRIGHTNESS_MODE_OPTIONS: Final = [mode.value for mode in BrightnessMode]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ElkConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the select platform."""
    coordinator = entry.runtime_data
    async_add_entities([ElkMicEffectSelect(coordinator), ElkBrightnessModeSelect(coordinator)])


class ElkMicEffectSelect(ElkEntity, RestoreEntity, SelectEntity):
    """Effect that follows the microphone."""

    _attr_current_option = EXTENDED_MIC_EFFECT_OPTIONS[0]
    _attr_translation_key = "mic_effect"

    def __init__(self, coordinator: ElkCoordinator) -> None:
        """Enable the entity by default only on models with a microphone."""
        super().__init__(coordinator, "mic_effect")
        self._attr_entity_registry_enabled_default = self._device.model.get_supports_mic(
            self._device.model_name
        )

    @property
    @override
    def options(self) -> list[str]:
        """Return the microphone effects this strip has.

        Most strips have only 4 (0x80-0x83); MELK/MODELX have all 8. Offering the
        other four elsewhere is misleading, because those strips clamp them all
        to the last valid effect.
        """
        if self._device.mic_effect_extended:
            return EXTENDED_MIC_EFFECT_OPTIONS
        return BASIC_MIC_EFFECT_OPTIONS

    @override
    async def async_select_option(self, option: str) -> None:
        """Select a microphone effect."""
        await self._device.set_mic_effect(MicEffect[option.upper()].value)
        self._attr_current_option = option
        self.async_write_ha_state()

    @override
    async def async_added_to_hass(self) -> None:
        """Restore the previous effect when it is still valid for this strip."""
        await super().async_added_to_hass()
        if (last_state := await self.async_get_last_state()) is None:
            return
        if last_state.state in self.options:
            self._attr_current_option = last_state.state
        else:
            _LOGGER.debug(
                "%s: Ignoring stored microphone effect %s", self.entity_id, last_state.state
            )

    @callback
    @override
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Handle an entity ID change; nothing here depends on the entity ID."""
        super().async_entity_id_changed(old_entity_id)


class ElkBrightnessModeSelect(ElkEntity, SelectEntity):
    """How a brightness change is sent to the strip."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_options = BRIGHTNESS_MODE_OPTIONS
    _attr_translation_key = "brightness_mode"

    def __init__(self, coordinator: ElkCoordinator) -> None:
        """Initialize the brightness mode select."""
        super().__init__(coordinator, "brightness_mode")

    @property
    @override
    def current_option(self) -> str:
        """Return the active mode.

        The config entry options seed the device and stay authoritative across
        restarts, so no recorded state is restored here.
        """
        return self._device.brightness_mode.value

    @override
    async def async_select_option(self, option: str) -> None:
        """Apply a brightness mode and store it in the config entry."""
        if option == self.current_option:
            return
        await self._device.apply_brightness_mode(BrightnessMode(option))
        entry = self.coordinator.config_entry
        self.hass.config_entries.async_update_entry(
            entry, options={**entry.options, CONF_BRIGHTNESS_MODE: option}
        )
        # Every entity, not only this one: the mode decides whether the light
        # can still be dimmed while an effect runs.
        self.coordinator.async_update_listeners()
