"""Actions of the ElkBLEDOMRite integration."""

from enum import StrEnum
from typing import Final

import probatio
from homeassistant.components.light import DOMAIN as LIGHT_DOMAIN
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import service
from homeassistant.helpers.typing import VolDictType

from .const import DOMAIN, SCHEDULE_DAYS


class ElkService(StrEnum):
    """Names of the actions."""

    SCHEDULE_OFF = "schedule_off"
    SCHEDULE_ON = "schedule_on"
    SET_RANDOM_COLOR = "set_random_color"
    SET_RGB_COLOR = "set_rgb_color"
    SYNC_TIME = "sync_time"


class ElkServiceArgument(StrEnum):
    """Names of the action fields."""

    BLUE = "b"
    BRIGHTNESS = "brightness"
    DAYS = "days"
    ENABLED = "enabled"
    GREEN = "g"
    HOUR = "hour"
    MINUTE = "minute"
    RED = "r"


DEFAULT_BRIGHTNESS: Final = 255

SET_RANDOM_COLOR_SCHEMA: Final[VolDictType] = {
    probatio.Optional(ElkServiceArgument.BRIGHTNESS, default=DEFAULT_BRIGHTNESS): cv.byte,
}

SET_RGB_COLOR_SCHEMA: Final[VolDictType] = {
    probatio.Required(ElkServiceArgument.RED): cv.byte,
    probatio.Required(ElkServiceArgument.GREEN): cv.byte,
    probatio.Required(ElkServiceArgument.BLUE): cv.byte,
    probatio.Optional(ElkServiceArgument.BRIGHTNESS, default=DEFAULT_BRIGHTNESS): cv.byte,
}

SCHEDULE_SCHEMA: Final[VolDictType] = {
    probatio.Required(ElkServiceArgument.HOUR): probatio.All(
        probatio.Coerce(int), probatio.Range(min=0, max=23)
    ),
    probatio.Required(ElkServiceArgument.MINUTE): probatio.All(
        probatio.Coerce(int), probatio.Range(min=0, max=59)
    ),
    probatio.Optional(ElkServiceArgument.ENABLED, default=True): cv.boolean,
    # At least one day: an empty list would program an enabled timer that never
    # applies to any day.
    probatio.Optional(ElkServiceArgument.DAYS, default=["all"]): probatio.All(
        cv.ensure_list, probatio.Length(min=1), [probatio.In(SCHEDULE_DAYS)]
    ),
}

# Action, schema and the light entity method that carries it out.
SERVICES: Final[tuple[tuple[ElkService, VolDictType | None, str], ...]] = (
    (ElkService.SET_RANDOM_COLOR, SET_RANDOM_COLOR_SCHEMA, "async_set_random_color"),
    (ElkService.SET_RGB_COLOR, SET_RGB_COLOR_SCHEMA, "async_set_rgb_color"),
    (ElkService.SYNC_TIME, None, "async_sync_time"),
    (ElkService.SCHEDULE_ON, SCHEDULE_SCHEMA, "async_schedule_on"),
    (ElkService.SCHEDULE_OFF, SCHEDULE_SCHEMA, "async_schedule_off"),
)


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register the actions."""
    for name, schema, func in SERVICES:
        service.async_register_platform_entity_service(
            hass,
            DOMAIN,
            name,
            entity_domain=LIGHT_DOMAIN,
            schema=schema,
            func=func,
        )
