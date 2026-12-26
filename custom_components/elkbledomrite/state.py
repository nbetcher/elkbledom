"""Optimistic state cache of a strip.

These strips do not send reliable status frames, so the values last commanded
are the source of truth for what the entities report to Home Assistant.
"""

from contextlib import suppress
from dataclasses import dataclass
from typing import Any, Final

from .limits import DEFAULT_EFFECT_SPEED_LIMITS, EffectSpeedLimits

# Distinguishes "argument not provided" from an explicit None, so restore() can
# skip untouched fields without treating None as a real value.
_MISSING: Final[Any] = object()


@dataclass
class ElkState:
    """Last commanded values of one strip."""

    is_on: bool | None = None
    rgb_color: tuple[int, int, int] | None = None
    # The selected colour before brightness scaling.
    rgb_color_base: tuple[int, int, int] = (255, 255, 255)
    brightness: int = 255
    effect: int | None = None
    # Conservative default, constrained by the selected model.
    effect_speed: int = 50
    color_temp_kelvin: int | None = None
    mic_effect: int | None = None
    mic_sensitivity: int = 50
    mic_enabled: bool = False
    # Warm percentage (0-100), written by the set_color_temp path only.
    color_temp: int | None = None

    def get_color_base(self) -> tuple[int, int, int]:
        """Return the unscaled RGB colour that brightness scaling starts from."""
        return self.rgb_color_base

    def restore(
        self,
        *,
        is_on: Any = _MISSING,
        brightness: Any = _MISSING,
        rgb_color: Any = _MISSING,
        color_temp_kelvin: Any = _MISSING,
        effect: Any = _MISSING,
        effect_speed: Any = _MISSING,
        effect_speed_limits: EffectSpeedLimits = DEFAULT_EFFECT_SPEED_LIMITS,
        mic_enabled: Any = _MISSING,
        couple_base: bool = True,
    ) -> None:
        """Assign only the provided fields.

        The values come from the recorder, so anything that does not convert is
        ignored and numbers are clamped. A restored rgb_color also becomes the
        base colour unless couple_base is False.
        """
        if is_on is not _MISSING and is_on is not None:
            self.is_on = bool(is_on)
        if brightness is not _MISSING and brightness is not None:
            with suppress(TypeError, ValueError, OverflowError):
                self.brightness = max(1, min(int(brightness), 255))
        if rgb_color is not _MISSING:
            with suppress(TypeError, ValueError, OverflowError):
                red, green, blue = (max(0, min(int(channel), 255)) for channel in rgb_color)
                self.rgb_color = (red, green, blue)
                if couple_base:
                    self.rgb_color_base = (red, green, blue)
        if color_temp_kelvin is not _MISSING and color_temp_kelvin is not None:
            with suppress(TypeError, ValueError, OverflowError):
                self.color_temp_kelvin = max(1000, min(int(color_temp_kelvin), 40000))
        if effect is not _MISSING:
            self.effect = effect
        if effect_speed is not _MISSING and effect_speed is not None:
            with suppress(TypeError, ValueError, OverflowError):
                self.effect_speed = effect_speed_limits.clamp(effect_speed)
        if mic_enabled is not _MISSING:
            self.mic_enabled = mic_enabled
