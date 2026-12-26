"""Light platform for the ElkBLEDOMRite integration."""

import logging
import random
from dataclasses import asdict, dataclass
from typing import Any, override

from homeassistant.components.light import (
    EFFECT_OFF,
    ColorMode,
    LightEntity,
    LightEntityFeature,
    LightEntityStateAttribute,
    LightServiceArgument,
    filter_turn_on_params,
    process_turn_on_params,
)
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import ExtraStoredData, RestoreEntity

from .const import SCHEDULE_DAYS, BrightnessMode
from .coordinator import ElkConfigEntry, ElkCoordinator
from .entity import ElkEntity
from .exceptions import UnsupportedCommandError

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 0  # The transport serializes complete actions per physical strip.

ATTR_EFFECT_SPEED = "effect_speed"
RESET_BRIGHTNESS = 250
STORED_DATA_VERSION = 1


def _days_to_mask(days: list[str]) -> int:
    """Combine schedule day names into the bit mask the strip expects."""
    mask = 0
    for day in days:
        mask |= SCHEDULE_DAYS[day]
    return mask


@dataclass(frozen=True, kw_only=True)
class ElkLightExtraStoredData(ExtraStoredData):
    """Remember native settings even when Home Assistant hides attributes while off."""

    color_mode: ColorMode | None
    # Kept separately because the saved state string is "unavailable" (not
    # on/off) whenever the strip was out of reach at save time.
    is_on: bool | None
    brightness: int
    rgb_color: tuple[int, int, int]
    color_temp_kelvin: int | None
    effect: str | None

    @override
    def as_dict(self) -> dict[str, Any]:
        """Return the versioned data to store."""
        return {"version": STORED_DATA_VERSION, **asdict(self)}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ElkConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the light platform."""
    async_add_entities([ElkLight(entry.runtime_data)])


class ElkLight(ElkEntity, RestoreEntity, LightEntity):
    """Representation of an LED strip."""

    # The strip has no state readback, so reported state is optimistic. Declaring
    # assumed_state makes the UI show explicit on/off buttons instead of a toggle
    # that implies confirmed truth (correct for an IR-remote/power-cut-desyncable
    # device).
    _attr_assumed_state = True
    _attr_name = None
    _attr_supported_color_modes: set[ColorMode]

    def __init__(self, coordinator: ElkCoordinator) -> None:
        """Detect the capabilities of the strip from its model commands."""
        super().__init__(coordinator)
        model = self._device.model
        model_name = self._device.model_name
        has_white = bool(model.get_white_cmd(model_name, 255))
        has_color_temp = bool(model.get_color_temp_cmd(model_name, 50, 50))
        has_rgb = bool(model.get_color_cmd(model_name, 255, 255, 255))
        has_effect = bool(model.get_effect_cmd(model_name, 1))
        self._has_effect_speed = model.supports_effect_speed(model_name)

        color_modes: set[ColorMode] = set()
        if has_white and has_rgb and not has_color_temp:
            # WHITE is an extra mode for a color light, not a dimmable white-only
            # light. COLOR_TEMP and WHITE must not be combined.
            color_modes.add(ColorMode.WHITE)
        if has_color_temp:
            color_modes.add(ColorMode.COLOR_TEMP)
            self._attr_color_mode = ColorMode.COLOR_TEMP
        if has_rgb:
            color_modes.add(ColorMode.RGB)
            self._attr_color_mode = ColorMode.RGB
        if not color_modes:
            mode = ColorMode.BRIGHTNESS if has_white else ColorMode.ONOFF
            color_modes.add(mode)
            self._attr_color_mode = mode
        self._attr_supported_color_modes = color_modes
        self._attr_supported_features = (
            LightEntityFeature.EFFECT if has_effect else LightEntityFeature(0)
        )

    @property
    @override
    def is_on(self) -> bool | None:
        """Return the last commanded power state."""
        return self._device.state.is_on

    @property
    @override
    def brightness(self) -> int:
        """Return the last commanded brightness."""
        return self._device.state.brightness

    @property
    @override
    def color_temp_kelvin(self) -> int | None:
        """Return the last commanded color temperature."""
        return self._device.state.color_temp_kelvin

    # Read live: a later connection can refine the model and with it the range.
    @property
    @override
    def min_color_temp_kelvin(self) -> int:
        """Return the warmest color temperature of the model."""
        return self._device.min_color_temp_kelvin

    @property
    @override
    def max_color_temp_kelvin(self) -> int:
        """Return the coldest color temperature of the model."""
        return self._device.max_color_temp_kelvin

    @property
    @override
    def rgb_color(self) -> tuple[int, int, int] | None:
        """Return the selected color, without the dimming applied to it."""
        if self._device.state.rgb_color is None:
            return None
        # Dimming rounds the transmitted channels. Report the preserved selection
        # so the color picker and restored hue do not drift. RGB has its own
        # intensity, independent of the brightness value: expanding a dim base
        # tuple to 255 would change the saved selection.
        return self._device.get_color_base()

    @property
    @override
    def color_mode(self) -> ColorMode | None:
        """Only expose adjustments that the running effect can support."""
        if self._device.state.effect is not None:
            if self._effect_dims_natively():
                return ColorMode.BRIGHTNESS
            return ColorMode.ONOFF
        return self._attr_color_mode

    @property
    @override
    def effect_list(self) -> list[str] | None:
        """Return the effects available for this model."""
        if LightEntityFeature.EFFECT not in self.supported_features:
            return None
        return [
            EFFECT_OFF,
            *self._device.model.effect_names(
                self._device.model_name, self.coordinator.effects_class
            ),
        ]

    @property
    @override
    def effect(self) -> str | None:
        """Return the running effect."""
        value = self._device.state.effect
        if value is None:
            return EFFECT_OFF if LightEntityFeature.EFFECT in self.supported_features else None
        name = self._device.model.effect_name(
            self._device.model_name, value, self.coordinator.effects_class
        )
        return self._attr_effect if name is None else name

    @property
    @override
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the effect speed when the model can adjust it."""
        if self._has_effect_speed:
            return {ATTR_EFFECT_SPEED: self._device.state.effect_speed}
        return {}

    @property
    @override
    def extra_restore_state_data(self) -> ElkLightExtraStoredData:
        """Return the native settings to restore after a restart."""
        return ElkLightExtraStoredData(
            color_mode=self._attr_color_mode,
            is_on=self.is_on,
            brightness=self.brightness,
            rgb_color=self._device.get_color_base(),
            color_temp_kelvin=self.color_temp_kelvin,
            effect=self.effect,
        )

    def _effect_dims_natively(self) -> bool:
        """Return whether brightness can change without ending a running effect.

        Only the native brightness command leaves an effect running; dimming by
        RGB scaling writes a static color, which stops it.
        """
        return self._device.brightness_mode != BrightnessMode.RGB and bool(
            self._device.model.get_brightness_cmd(self._device.model_name, 255)
        )

    def _midpoint_color_temp(self) -> int:
        """Return the middle of the model's color temperature range."""
        return (self._device.min_color_temp_kelvin + self._device.max_color_temp_kelvin) // 2

    @override
    async def async_added_to_hass(self) -> None:
        """Restore the previous state."""
        await super().async_added_to_hass()
        await self._async_restore_state()

        # The color mode must always be valid for this model.
        if self._attr_color_mode not in self._attr_supported_color_modes:
            fallback = next(iter(self._attr_supported_color_modes), ColorMode.ONOFF)
            _LOGGER.debug(
                "%s: Color mode %s is not one of %s after restore, using %s",
                self.entity_id,
                self._attr_color_mode,
                self._attr_supported_color_modes,
                fallback,
            )
            self._attr_color_mode = fallback

    @callback
    @override
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Handle an entity ID change; nothing here depends on the entity ID."""
        super().async_entity_id_changed(old_entity_id)

    async def _async_restore_state(self) -> None:
        """Seed the optimistic state cache from the previous run."""
        state = self._device.state
        if (last_state := await self.async_get_last_state()) is None:
            _LOGGER.debug("%s: No previous state, using defaults", self.entity_id)
            state.restore(is_on=False, brightness=255)
            return

        attributes: dict[str, Any] = dict(last_state.attributes)
        native_is_on: Any = None
        if (extra := await self.async_get_last_extra_data()) is not None:
            native = extra.as_dict()
            if isinstance(native, dict) and native.get("version") == STORED_DATA_VERSION:
                attributes.update(native)
                native_is_on = native.get("is_on")
                # Native data retains both selections even when the active mode
                # is white, an effect, or the displayed state is off.
                state.restore(
                    rgb_color=native.get(LightEntityStateAttribute.RGB_COLOR),
                    color_temp_kelvin=native.get(LightEntityStateAttribute.COLOR_TEMP_KELVIN),
                )

        if last_state.state == STATE_ON:
            state.restore(is_on=True)
        elif last_state.state == STATE_OFF:
            state.restore(is_on=False)
        elif last_state.state == STATE_UNAVAILABLE:
            # The strip was out of reach when the state was saved. Keep the power
            # state this integration last commanded when it is on record,
            # otherwise assume off. Either way the entity must not stay
            # unavailable after a restart.
            state.restore(is_on=native_is_on if isinstance(native_is_on, bool) else False)

        # Guard against a saved None, which would overwrite the default.
        if (brightness := attributes.get(LightEntityStateAttribute.BRIGHTNESS)) is not None:
            state.restore(brightness=brightness)

        self._restore_color(attributes)
        self._restore_effect(attributes)

        if ATTR_EFFECT_SPEED in last_state.attributes:
            self._device.restore_effect_speed(last_state.attributes[ATTR_EFFECT_SPEED])

        _LOGGER.debug("%s: Restored previous state: %s", self.entity_id, state)

    def _restore_color(self, attributes: dict[str, Any]) -> None:
        """Restore the color, color temperature or white selection."""
        state = self._device.state
        color_modes = self._attr_supported_color_modes
        restored_mode = attributes.get(LightEntityStateAttribute.COLOR_MODE)
        if not isinstance(restored_mode, str):
            restored_mode = None
        rgb_color = attributes.get(LightEntityStateAttribute.RGB_COLOR)
        color_temp = attributes.get(LightEntityStateAttribute.COLOR_TEMP_KELVIN)

        # Home Assistant also emits derived RGB attributes for a COLOR_TEMP light.
        # Only restore the native mode, not whichever attribute happens to exist.
        if rgb_color is not None and (
            restored_mode == ColorMode.RGB or (restored_mode is None and color_temp is None)
        ):
            try:
                restored_rgb = tuple(rgb_color)
            except TypeError:
                _LOGGER.debug("%s: Ignoring invalid stored RGB color", self.entity_id)
                return
            # couple_base=True also restores the unscaled base color. Without this
            # the first brightness change after a restart scales the default white
            # base and the restored color is lost (strip goes white).
            state.restore(rgb_color=restored_rgb, couple_base=True)
            if ColorMode.RGB in color_modes:
                self._attr_color_mode = ColorMode.RGB
        elif color_temp is not None and restored_mode in (ColorMode.COLOR_TEMP, None):
            state.restore(color_temp_kelvin=color_temp)
            if ColorMode.COLOR_TEMP in color_modes:
                self._attr_color_mode = ColorMode.COLOR_TEMP
        elif restored_mode == ColorMode.WHITE and ColorMode.WHITE in color_modes:
            self._attr_color_mode = ColorMode.WHITE

    def _restore_effect(self, attributes: dict[str, Any]) -> None:
        """Restore the effect when this model still offers it."""
        if LightEntityStateAttribute.EFFECT not in attributes:
            return
        effect = attributes[LightEntityStateAttribute.EFFECT]
        value: int | None = None
        if isinstance(effect, str) and effect in (self.effect_list or ()):
            value = self._device.model.effect_value(
                self._device.model_name, effect, self.coordinator.effects_class
            )
        self._attr_effect = None if value is None else effect
        self._device.state.restore(effect=value)

    @override
    async def async_turn_on(self, **kwargs: Any) -> None:
        """Apply a complete light action without cross-platform interleaving."""
        async with self._device.batch():
            await self._async_turn_on_batched(**kwargs)
        self.async_write_ha_state()

    async def _async_turn_on_batched(self, **kwargs: Any) -> None:
        """Send the frames of one turn-on request while holding the batch."""
        _LOGGER.debug(
            "%s: Turning on with %s in color mode %s",
            self.entity_id,
            kwargs,
            self._attr_color_mode,
        )
        # Validate before power/mode writes, including direct entity callers.
        if LightServiceArgument.EFFECT in kwargs and kwargs[LightServiceArgument.EFFECT] not in (
            self.effect_list or ()
        ):
            raise UnsupportedCommandError(
                "unsupported_effect", effect=str(kwargs[LightServiceArgument.EFFECT])
            )
        was_on = self.is_on
        # Assumed state can be stale after an IR command or a power cycle.
        # An explicit ON must reach the strip even when the cache already says ON.
        await self._device.turn_on()
        if not was_on and self.coordinator.reset:
            await self._async_reset_to_white()

        brightness: int | None = kwargs.get(LightServiceArgument.BRIGHTNESS)
        # Whether a color/temp/white write below already applied the requested
        # brightness, so a redundant second brightness command is never sent.
        brightness_handled = False

        if LightServiceArgument.COLOR_TEMP_KELVIN in kwargs:
            await self._device.set_color_temp_kelvin(
                kwargs[LightServiceArgument.COLOR_TEMP_KELVIN],
                brightness if brightness is not None else self.brightness,
            )
            self._attr_effect = None
            self._attr_color_mode = ColorMode.COLOR_TEMP
            brightness_handled = True

        if LightServiceArgument.WHITE in kwargs:
            await self._device.set_white(kwargs[LightServiceArgument.WHITE])
            self._attr_color_mode = ColorMode.WHITE
            self._attr_effect = None
            brightness_handled = True

        if LightServiceArgument.RGB_COLOR in kwargs:
            red, green, blue = kwargs[LightServiceArgument.RGB_COLOR]
            target_brightness = brightness if brightness is not None else self.brightness
            # Always write the color: cached state is not a reliable proxy for
            # what the strip physically shows (mode switches, running effects,
            # IR-remote changes), so an explicit color request is always sent.
            await self._device.set_color((red, green, blue), is_base_color=True)
            # The strip shows the new color from here on. Record the mode before
            # the dimming step: if that step fails, a mode left at COLOR_TEMP
            # would make the next brightness change turn the color white.
            self._attr_color_mode = ColorMode.RGB
            self._attr_effect = None
            # Apply the complete requested selection, including 255. An optimistic
            # cached 255 cannot prove that the independent native register was not
            # dimmed by the IR remote. RGB-only models also apply the same
            # preserved base/brightness pair.
            await self._device.set_brightness(target_brightness)
            brightness_handled = True

        if brightness is not None and not brightness_handled:
            await self._async_apply_brightness(brightness)

        if LightServiceArgument.EFFECT in kwargs:
            effect: str = kwargs[LightServiceArgument.EFFECT]
            if effect == EFFECT_OFF:
                await self._async_stop_effect()
            else:
                await self._async_start_effect(effect)

    async def _async_reset_to_white(self) -> None:
        """Show white first, to recover from changes made by the IR remote."""
        _LOGGER.debug("%s: Resetting to white after turning on", self.entity_id)
        color_modes = self._attr_supported_color_modes
        if ColorMode.RGB in color_modes:
            # Reset is a new static selection, not a dimmed copy of the previous
            # hue. Keep the preserved/reportable base in sync.
            await self._device.set_color((255, 255, 255), is_base_color=True)
            # The strip shows this color from here on, even if the dimming step
            # below fails: record the mode now, not after both writes.
            self._attr_color_mode = ColorMode.RGB
            await self._device.set_brightness(RESET_BRIGHTNESS)
        elif color_modes & {ColorMode.WHITE, ColorMode.BRIGHTNESS}:
            await self._device.set_white(RESET_BRIGHTNESS)
        elif ColorMode.COLOR_TEMP in color_modes:
            await self._device.set_color_temp_kelvin(self._midpoint_color_temp(), RESET_BRIGHTNESS)
        self._attr_effect = None

    async def _async_apply_brightness(self, brightness: int) -> None:
        """Change only the brightness, in the way the active mode needs."""
        if self._device.state.effect is not None and self._effect_dims_natively():
            # Native dimming leaves the running effect untouched. Dimming by RGB
            # scaling would end it, so that case falls through to the static mode
            # below and the reported mode stays truthful.
            await self._device.set_brightness(brightness)
        elif self._attr_color_mode == ColorMode.COLOR_TEMP:
            await self._device.set_color_temp_kelvin(
                self.color_temp_kelvin or self._midpoint_color_temp(), brightness
            )
            self._attr_effect = None
        elif self._attr_color_mode in (ColorMode.WHITE, ColorMode.BRIGHTNESS):
            await self._device.set_white(brightness)
        else:
            await self._device.set_brightness(brightness)

    async def _async_stop_effect(self) -> None:
        """Return to the static selection that was active before the effect."""
        if self._attr_color_mode == ColorMode.COLOR_TEMP:
            await self._device.set_color_temp_kelvin(
                self.color_temp_kelvin or self.min_color_temp_kelvin, self.brightness
            )
        elif self._attr_color_mode in (ColorMode.WHITE, ColorMode.BRIGHTNESS):
            await self._device.set_white(self.brightness)
        else:
            await self._device.set_color(self._device.get_color_base(), is_base_color=True)
            await self._device.set_brightness(self.brightness)
        self._attr_effect = None

    async def _async_start_effect(self, effect: str) -> None:
        """Start an effect at the selected speed."""
        value = self._device.model.effect_value(
            self._device.model_name, effect, self.coordinator.effects_class
        )
        if value is None:
            raise UnsupportedCommandError("unsupported_effect", effect=effect)
        await self._device.set_effect(value)
        # Also send the effect speed to ensure it is applied.
        if self._has_effect_speed:
            await self._device.set_effect_speed(self._device.state.effect_speed)
        self._attr_effect = effect

    @override
    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn the strip off."""
        await self._device.turn_off()
        self.async_write_ha_state()

    @override
    async def async_update(self) -> None:
        """Check the connection when an update is requested by hand.

        Nothing polls this entity. The homeassistant.update_entity action ends
        up here: the strip cannot report its state, but connecting shows
        whether it can still be reached.
        """
        await self._device.update()

    async def async_set_random_color(self, brightness: int) -> None:
        """Show a random color."""
        await self.async_set_rgb_color(
            random.randint(0, 255), random.randint(0, 255), random.randint(0, 255), brightness
        )

    async def async_set_rgb_color(self, r: int, g: int, b: int, brightness: int) -> None:
        """Show a color, following the same rules as the light.turn_on action."""
        # The light helpers convert the color for models without RGB and drop what
        # the model does not support. Like light.turn_on, brightness 0 means off.
        params = process_turn_on_params(
            self.hass,
            self,
            {
                LightServiceArgument.RGB_COLOR: (r, g, b),
                LightServiceArgument.BRIGHTNESS: brightness,
            },
        )
        if params.get(LightServiceArgument.BRIGHTNESS) == 0:
            await self.async_turn_off()
            return
        await self.async_turn_on(**filter_turn_on_params(self, params))

    async def async_sync_time(self) -> None:
        """Set the clock of the strip to the current local time."""
        await self._device.sync_time()

    async def async_schedule_on(
        self, hour: int, minute: int, enabled: bool, days: list[str]
    ) -> None:
        """Program the timer that turns the strip on."""
        await self._device.set_scheduler_on(_days_to_mask(days), hour, minute, enabled)

    async def async_schedule_off(
        self, hour: int, minute: int, enabled: bool, days: list[str]
    ) -> None:
        """Program the timer that turns the strip off."""
        await self._device.set_scheduler_off(_days_to_mask(days), hour, minute, enabled)
