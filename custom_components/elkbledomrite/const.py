"""Constants for the ElkBLEDOMRite integration."""

from enum import IntEnum, StrEnum
from typing import Final

DOMAIN: Final = "elkbledomrite"
MANUFACTURER: Final = "ElkBLEDOM"

# Config entry data: CONF_ADDRESS and CONF_MODEL come from homeassistant.const.
CONF_EFFECTS_CLASS: Final = "effects_class"

# Config entry options.
CONF_BRIGHTNESS_MODE: Final = "brightness_mode"
CONF_DELAY: Final = "delay"
CONF_RESET: Final = "reset"

DEFAULT_DELAY: Final = 20
DEFAULT_RESET: Final = False
MIN_DELAY: Final = 0
MAX_DELAY: Final = 86400


class BrightnessMode(StrEnum):
    """How a brightness change is sent to the strip."""

    AUTO = "auto"
    RGB = "rgb"
    NATIVE = "native"


DEFAULT_BRIGHTNESS_MODE: Final = BrightnessMode.AUTO


class MicEffect(IntEnum):
    """Microphone (music mode) effects; the lowercase name is the option key."""

    MIC_ENERGIC = 0x80
    MIC_RHYTHM = 0x81
    MIC_SPECTRUM = 0x82
    MIC_ROLLING = 0x83
    MIC_EFFECT_4 = 0x84
    MIC_EFFECT_5 = 0x85
    MIC_EFFECT_6 = 0x86
    MIC_EFFECT_7 = 0x87


# Scheduler weekday bit masks, keyed by the value used in the schedule actions.
SCHEDULE_DAYS: Final[dict[str, int]] = {
    "monday": 0x01,
    "tuesday": 0x02,
    "wednesday": 0x04,
    "thursday": 0x08,
    "friday": 0x10,
    "saturday": 0x20,
    "sunday": 0x40,
    "all": 0x7F,
    "week_days": 0x1F,
    "weekend_days": 0x60,
}
