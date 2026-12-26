"""Exceptions raised by the ElkBLEDOMRite device layer."""

from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from .const import DOMAIN


class ElkError(HomeAssistantError):
    """Base class for failures of the strip or its Bluetooth connection."""

    def __init__(self, translation_key: str, **placeholders: str) -> None:
        """Initialize the error with a translation key and its placeholders."""
        super().__init__(
            translation_domain=DOMAIN,
            translation_key=translation_key,
            translation_placeholders=placeholders or None,
        )


class NotConnectedError(ElkError):
    """The strip cannot be reached, or a connection or write failed for good."""


class CharacteristicMissingError(ElkError):
    """The strip does not expose a usable GATT layout."""


class UnsupportedCommandError(ServiceValidationError):
    """The selected model cannot do this, or the value is out of range."""

    def __init__(self, translation_key: str, **placeholders: str) -> None:
        """Initialize the error with a translation key and its placeholders."""
        super().__init__(
            translation_domain=DOMAIN,
            translation_key=translation_key,
            translation_placeholders=placeholders or None,
        )
