"""Model selection and the frames that are the same for every model.

This layer performs no Bluetooth I/O. Frames that differ per model come from
``models.json`` through ``Model``.
"""

import logging
from collections.abc import Callable
from typing import Final

from .model import Model

_LOGGER = logging.getLogger(__name__)

# Used when neither the name nor the characteristic handle identifies a model.
FALLBACK_MODEL: Final = "ELK-BLEDOM"

_LOGIN_FRAMES: Final = (bytes([0x7E, 0x07, 0x83]), bytes([0x7E, 0x04, 0x04]))
_LOGIN_STEP_DELAY: Final = 1.0


class ElkProtocol:
    """Hold the selected model for the transport and the device.

    ``read_uuid()`` and ``write_uuid()`` are model-table lookups. The resolved
    characteristics that writes use live only on ``BLETransport``; keeping a copy
    here would bypass the refinement by characteristic handle.
    """

    def __init__(
        self,
        model: Model,
        name_getter: Callable[[], str | None],
        forced_model: str | None = None,
    ) -> None:
        """Initialize the protocol.

        The name getter returns the current advertised name, or None while the
        strip has not advertised one.
        """
        self._model = model
        self._get_name = name_getter
        self._forced_model = forced_model
        self._model_name: str | None = None

    @property
    def model(self) -> Model:
        """Return the shared model table."""
        return self._model

    @property
    def model_name(self) -> str:
        """Return the internal key of the selected model."""
        return self._model_name or FALLBACK_MODEL

    @property
    def forced_model(self) -> str | None:
        """Return the model chosen by the user, or None for automatic detection."""
        return self._forced_model

    def detect_model(self, char_handle: int | None = None) -> None:
        """Select the model.

        A forced model always wins. Otherwise the advertised name decides,
        refined by the write characteristic handle when it is known.
        """
        name = self._get_name()

        if self._forced_model:
            self._model_name = self._forced_model
            _LOGGER.debug("%s: Using forced model %s", name, self._forced_model)
            return

        if char_handle is None:
            self._model_name = self._model.detect_model(name or "")
            _LOGGER.debug("%s: Auto-detected model %s", name, self._model_name)
            if not self._model_name:
                _LOGGER.warning("Unknown model for device %s, using %s", name, FALLBACK_MODEL)
                self._model_name = FALLBACK_MODEL
            return

        if not name and self._model_name:
            # This record carries no advertised name, so there is nothing to
            # refine with. Keep the model already chosen instead of replacing it
            # with the generic fallback.
            _LOGGER.debug(
                "Keeping model %s: no device name to refine with handle 0x%04x",
                self._model_name,
                char_handle,
            )
            return

        detected = self._model.detect_model_by_handle(name or "", char_handle)
        if not detected:
            _LOGGER.debug("Unknown model for device %s with handle 0x%04x", name, char_handle)
            detected = FALLBACK_MODEL
        elif self._model_name and detected != self._model_name:
            _LOGGER.debug(
                "%s: Model refined from %s to %s based on handle 0x%04x",
                name,
                self._model_name,
                detected,
                char_handle,
            )
        self._model_name = detected

    def refine_by_handle(self, char_handle: int) -> None:
        """Refine the model once the write characteristic handle is known."""
        self.detect_model(char_handle)

    def read_uuid(self) -> str | None:
        """Return the model's notification characteristic UUID."""
        return self._model.get_read_uuid(self.model_name)

    def write_uuid(self) -> str | None:
        """Return the model's write characteristic UUID."""
        return self._model.get_write_uuid(self.model_name)

    def requires_login(self, name: str) -> bool:
        """Return whether the strip ignores commands until it gets login frames."""
        return name.lower().startswith(("melk", "modelx"))

    def requires_read_uuid(self, name: str) -> bool:
        """Return whether the strip family normally has a notify characteristic."""
        return not name.lower().startswith(("melk", "modelx"))

    def uses_notifications(self, name: str) -> bool:
        """Return whether notifications should be enabled for the strip."""
        return not name.lower().startswith(("melk", "ledble"))

    def mic_effect_extended(self, name: str) -> bool:
        """Return whether the strip has eight microphone effects instead of four."""
        return name.lower().startswith(("melk", "modelx"))

    def login_frames(self) -> tuple[bytes, bytes]:
        """Return the two login frames, in sending order."""
        return _LOGIN_FRAMES

    def login_step_delay(self) -> float:
        """Return the pause in seconds after each login frame."""
        return _LOGIN_STEP_DELAY

    @staticmethod
    def mic_power(on: bool) -> list[int]:
        """Return the frame that turns the microphone (music mode) on or off."""
        return [0x7E, 0x04, 0x07, 0x01 if on else 0x00, 0xFF, 0xFF, 0xFF, 0x00, 0xEF]

    @staticmethod
    def mic_eq(value: int, *, extended: bool) -> list[int]:
        """Return the microphone effect frame, clamped to the strip's range."""
        value = min(max(int(value), 0x80), 0x87 if extended else 0x83)
        return [0x7E, 0x05, 0x03, value, 0x04, 0xFF, 0xFF, 0x00, 0xEF]

    @staticmethod
    def mic_sensitivity(value: int) -> list[int]:
        """Return the microphone sensitivity frame."""
        return [0x7E, 0x04, 0x06, value, 0xFF, 0xFF, 0xFF, 0x00, 0xEF]

    @staticmethod
    def scheduler(days: int, hours: int, minutes: int, enabled: bool, *, off: bool) -> list[int]:
        """Return the frame that programs the on timer or the off timer."""
        value = days + 0x80 if enabled else days
        return [0x7E, 0x08, 0x82, hours, minutes, 0x00, 0x01 if off else 0x00, value, 0xEF]
