"""Shared, read-only tables of the supported LED strip models and effects."""

import json
import logging
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final, TypedDict

from homeassistant.core import HomeAssistant
from homeassistant.helpers.singleton import singleton
from homeassistant.util.hass_dict import HassKey

from .const import DOMAIN
from .limits import EffectSpeedLimits

_LOGGER = logging.getLogger(__name__)

_DEFAULT_EFFECTS_CLASS: Final = "EFFECTS"
_DEFAULT_EFFECTS_LIST: Final = "EFFECTS_list"
_DEFAULT_MIN_KELVIN: Final = 1800
_DEFAULT_MAX_KELVIN: Final = 7000

# Fixed bytes mixed with single-letter placeholders, for example "r", "g", "b".
type CommandTemplate = list[int | str]


class ModelData(TypedDict, total=False):
    """One entry of models.json."""

    name: str
    handle: int
    write_uuid: str
    read_uuid: str
    effects_class: str
    effects_list: str
    mic: bool
    capabilities: dict[str, bool]
    commands: dict[str, CommandTemplate]
    color_temp_range: dict[str, int]
    effect_speed_range: dict[str, int]


class EffectDefinitions(TypedDict, total=False):
    """The content of definitions.json."""

    effects_definitions: dict[str, dict[str, int]]
    effects_lists: dict[str, list[str]]


def _effects_list_name(class_name: str) -> str:
    """Return the name of the effect list paired with an effects class."""
    if class_name == _DEFAULT_EFFECTS_CLASS:
        return _DEFAULT_EFFECTS_LIST
    if class_name.startswith("EFFECTS_"):
        return f"EFFECTS_list_{class_name.removeprefix('EFFECTS_')}"
    return f"{class_name}_list"


def _scale_intensity(intensity: int) -> int:
    """Convert a 0-255 intensity to the strip's 0-100 value.

    A non-zero input is floored to 1 so the lowest brightness still dims the
    strip instead of mapping to 0 (off); an input of 0 stays 0 so turning the
    white channel fully off is preserved.
    """
    intensity = int(intensity)
    value = int(intensity * 100 / 255)
    if value == 0 and intensity > 0:
        value = 1
    return value


def _fill(template: CommandTemplate, **values: int) -> list[int] | None:
    """Replace the placeholders, or return None when the template lacks one.

    A captured frame without the placeholder is not evidence that the value can
    be adjusted, so it does not count as a command.
    """
    if not set(values).issubset(template):
        return None
    frame: list[int] = []
    for item in template:
        if isinstance(item, int):
            frame.append(item)
        elif item in values:
            frame.append(values[item])
        else:
            return None
    return frame


def _command_prefix(template: CommandTemplate) -> CommandTemplate:
    """Return the fixed bytes before the first placeholder.

    They identify the command. A template without a placeholder is not an
    adjustable command and has no prefix.
    """
    for index, item in enumerate(template):
        if isinstance(item, str):
            return template[:index]
    return []


def _sanitize_kelvin(value: Any, default: int) -> int:
    """Coerce a Kelvin value from JSON into Home Assistant's range."""
    try:
        kelvin = int(value)
    except TypeError, ValueError:
        return default
    return kelvin if 1000 <= kelvin <= 40000 else default


class Model:
    """The model and effect tables.

    One instance is shared by every config entry, so it is never changed after
    it is built and its methods return copies.
    """

    def __init__(self, models: Sequence[ModelData], definitions: EffectDefinitions) -> None:
        """Index the tables and check that they belong together."""
        indexed: dict[str, ModelData] = {}
        for entry in models:
            name = entry.get("name", "Unknown")
            handle = entry.get("handle")
            # Rows that share a name are told apart by their handle.
            key = name if handle is None else f"{name}#{handle}"
            indexed[key] = {**entry, "name": name}
        if not indexed:
            raise ValueError("No model definitions could be loaded")

        effects = {
            name: MappingProxyType(dict(values))
            for name, values in definitions.get("effects_definitions", {}).items()
        }
        lists = {
            name: tuple(values) for name, values in definitions.get("effects_lists", {}).items()
        }
        for class_name, values in effects.items():
            list_name = _effects_list_name(class_name)
            if list_name not in lists or not set(lists[list_name]).issubset(values):
                raise ValueError(f"Effect definitions and list do not match: {class_name}")
        if not effects.get(_DEFAULT_EFFECTS_CLASS) or not lists.get(_DEFAULT_EFFECTS_LIST):
            raise ValueError("Default effect definitions are missing")

        self._models: Mapping[str, ModelData] = MappingProxyType(indexed)
        self._effects: Mapping[str, Mapping[str, int]] = MappingProxyType(effects)
        self._effect_lists: Mapping[str, tuple[str, ...]] = MappingProxyType(lists)

    def _data(self, internal_key: str) -> ModelData:
        """Return a model's row, or an empty one for an unknown model."""
        data = self._models.get(internal_key)
        return {} if data is None else data

    def _template(self, internal_key: str, command: str) -> CommandTemplate:
        """Return a model's command template, empty when it has none."""
        return self._data(internal_key).get("commands", {}).get(command, [])

    # Model lookup

    def get_models(self) -> list[str]:
        """Return the unique names of all supported models."""
        return list({data["name"] for data in self._models.values()})

    def get_models_display_dict(self) -> dict[str, str]:
        """Return the display name of every model, by internal key."""
        return {key: self._display_name(data) for key, data in self._models.items()}

    @staticmethod
    def _display_name(data: ModelData) -> str:
        """Return a model's name, with its handle when it has one."""
        handle = data.get("handle")
        return data["name"] if handle is None else f"{data['name']} (handle {handle})"

    def get_display_name_for_model(self, internal_key: str) -> str | None:
        """Return the display name of a model, or the key itself when unknown."""
        if (data := self._models.get(internal_key)) is None:
            return internal_key
        return self._display_name(data)

    def get_model_name_from_display(self, value: str) -> str:
        """Return the internal key for a form value, which already is that key."""
        return value

    def is_supported(self, name: str | None) -> bool:
        """Return whether an advertised name belongs to a known model."""
        return self.detect_model(name or "") is not None

    def _name_matches(self, device_name: str) -> list[tuple[str, ModelData]]:
        """Return the models whose name starts the device name, longest first."""
        lowered = device_name.lower()
        matches = [
            (key, data)
            for key, data in self._models.items()
            if lowered.startswith(data["name"].lower())
        ]
        matches.sort(key=lambda match: len(match[1]["name"]), reverse=True)
        return matches

    def detect_model(self, device_name: str) -> str | None:
        """Return the internal key of the model that matches a device name."""
        matches = self._name_matches(device_name)
        if not matches:
            return None
        # Without a handle to compare, prefer a generic row over a handle's row.
        return next((key for key, data in matches if data.get("handle") is None), matches[0][0])

    def detect_model_by_handle(self, device_name: str, char_handle: int) -> str | None:
        """Return the model for a device name and write characteristic handle."""
        matches = self._name_matches(device_name)
        if not matches:
            return None
        # A handle only tells apart rows that share one model name. Keep only the
        # most specific name; otherwise a shorter prefix would replace the right
        # model on every connect (ELK-BTCW -> ELK-BTC, ELK-BLEDOM0E on handle 13
        # -> ELK-BLEDOM#13).
        longest = len(matches[0][1]["name"])
        rows = [(key, data) for key, data in matches if len(data["name"]) == longest]
        if len(rows) > 1:
            for wanted in (char_handle, None):
                for key, data in rows:
                    if data.get("handle") == wanted:
                        return key
        return rows[0][0]

    def get_handle(self, internal_key: str) -> int | None:
        """Return the write characteristic handle that identifies a model."""
        return self._data(internal_key).get("handle")

    def get_write_uuid(self, internal_key: str) -> str | None:
        """Return a model's write characteristic UUID."""
        return self._data(internal_key).get("write_uuid")

    def get_read_uuid(self, internal_key: str) -> str | None:
        """Return a model's notification characteristic UUID."""
        return self._data(internal_key).get("read_uuid")

    # Capabilities

    def get_supports_mic(self, internal_key: str) -> bool:
        """Return whether the model is known to support the external microphone.

        Models opt in through models.json. For all others the microphone
        entities are created but disabled, so they do not clutter the device.
        """
        data = self._data(internal_key)
        return bool(data.get("mic", False) or data.get("capabilities", {}).get("microphone", False))

    def supports_effect_speed(self, internal_key: str) -> bool:
        """Return whether the effect speed is adjustable.

        A fixed captured frame is not evidence of an adjustable speed control.
        """
        return "v" in self._template(internal_key, "effect_speed")

    def get_effect_speed_limits(self, internal_key: str) -> EffectSpeedLimits:
        """Return the model's limits without assuming a full-byte range."""
        limits = self._data(internal_key).get("effect_speed_range", {})
        if not isinstance(limits, dict):
            raise ValueError(f"Invalid effect_speed_range for {internal_key}")
        return EffectSpeedLimits(limits.get("min", 0), limits.get("max", 100))

    def get_min_color_temp_kelvin(self, internal_key: str) -> int:
        """Return the model's warmest colour temperature."""
        limits = self._data(internal_key).get("color_temp_range", {})
        return _sanitize_kelvin(limits.get("min_kelvin"), _DEFAULT_MIN_KELVIN)

    def get_max_color_temp_kelvin(self, internal_key: str) -> int:
        """Return the model's coolest colour temperature."""
        limits = self._data(internal_key).get("color_temp_range", {})
        maximum = _sanitize_kelvin(limits.get("max_kelvin"), _DEFAULT_MAX_KELVIN)
        minimum = self.get_min_color_temp_kelvin(internal_key)
        return maximum if maximum > minimum else max(minimum + 100, _DEFAULT_MAX_KELVIN)

    # Commands

    def _fixed_cmd(self, internal_key: str, command: str) -> list[int] | None:
        """Return a command that has no placeholders."""
        template = self._data(internal_key).get("commands", {}).get(command)
        return None if template is None else _fill(template)

    def get_turn_on_cmd(self, internal_key: str) -> list[int] | None:
        """Return the turn-on frame."""
        return self._fixed_cmd(internal_key, "turn_on")

    def get_turn_off_cmd(self, internal_key: str) -> list[int] | None:
        """Return the turn-off frame."""
        return self._fixed_cmd(internal_key, "turn_off")

    def get_query_cmd(self, internal_key: str) -> list[int] | None:
        """Return the state query frame."""
        return self._fixed_cmd(internal_key, "query")

    def get_white_cmd(self, internal_key: str, intensity: int) -> list[int] | None:
        """Return the white frame for a 0-255 intensity."""
        return _fill(self._template(internal_key, "white"), i=_scale_intensity(intensity))

    def get_brightness_cmd(self, internal_key: str, intensity: int) -> list[int] | None:
        """Return the native brightness frame for a 0-255 intensity."""
        return _fill(self._template(internal_key, "brightness"), i=_scale_intensity(intensity))

    def get_effect_speed_cmd(self, internal_key: str, value: float) -> list[int] | None:
        """Return the effect speed frame, or raise ValueError when out of range."""
        if not self.supports_effect_speed(internal_key):
            return None
        speed = self.get_effect_speed_limits(internal_key).validate(value)
        return _fill(self._template(internal_key, "effect_speed"), v=speed)

    def get_effect_cmd(self, internal_key: str, value: int) -> list[int] | None:
        """Return the frame that starts an effect, or None for an invalid value."""
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 255:
            return None
        return _fill(self._template(internal_key, "effect"), v=value)

    def get_color_cmd(self, internal_key: str, r: int, g: int, b: int) -> list[int] | None:
        """Return the RGB colour frame."""
        return _fill(self._template(internal_key, "color"), r=r, g=g, b=b)

    def get_color_temp_cmd(self, internal_key: str, warm: int, cold: int) -> list[int] | None:
        """Return the colour temperature frame for warm and cold percentages."""
        return _fill(self._template(internal_key, "color_temp"), w=int(warm), c=int(cold))

    def get_color_temp_brightness_cmd(self, internal_key: str, intensity: int) -> list[int] | None:
        """Return the frame that applies brightness after a colour temperature.

        Normally this is the ``white`` command, which dims the white channels.
        On a model whose ``white`` template IS its colour temperature command
        (the same fixed bytes up to the first placeholder, e.g. DMRRBA-007:
        ``5a 06 01 i 00`` versus ``5a 06 01 w c``), sending it would replace the
        temperature just selected with "warmest at i%". Those models are dimmed
        with their native ``brightness`` command instead.
        """
        white_prefix = _command_prefix(self._template(internal_key, "white"))
        if white_prefix and white_prefix == _command_prefix(
            self._template(internal_key, "color_temp")
        ):
            return self.get_brightness_cmd(internal_key, intensity)
        return self.get_white_cmd(internal_key, intensity)

    def get_sync_time_cmd(
        self, internal_key: str, hour: int, minute: int, second: int, day_of_week: int
    ) -> list[int]:
        """Return the clock frame, which is the same for all models.

        Frame: 7E 07 83 <hour> <min> <sec> <weekday Sun=0..Sat=6> FF EF.
        byte[1]=0x07 and byte[7]=0xFF per the vendor app; a form with 0x00 in
        both places was never accepted by the firmware.
        """
        return [0x7E, 0x07, 0x83, hour, minute, second, day_of_week, 0xFF, 0xEF]

    def get_custom_time_cmd(
        self, internal_key: str, hour: int, minute: int, second: int, day_of_week: int
    ) -> list[int]:
        """Return the clock frame for a chosen time."""
        return self.get_sync_time_cmd(internal_key, hour, minute, second, day_of_week)

    # Effects

    def get_effects_class(self, internal_key: str) -> str:
        """Return the name of the model's own effects class."""
        return self._data(internal_key).get("effects_class", _DEFAULT_EFFECTS_CLASS)

    def get_effects_list(self, internal_key: str) -> str:
        """Return the name of the model's own effect list."""
        return self._data(internal_key).get("effects_list", _DEFAULT_EFFECTS_LIST)

    def get_effect_value(self, effects_class_name: str, effect_name: str) -> int | None:
        """Return the value of an effect in one effects class."""
        return self._effects.get(effects_class_name, {}).get(effect_name)

    def get_effects_list_values(self, effects_list_name: str) -> list[str]:
        """Return the names in one effect list."""
        return list(self._effect_lists.get(effects_list_name, ()))

    def get_all_effects_definitions(self) -> dict[str, dict[str, int]]:
        """Return a serializable copy of all effects classes."""
        return {name: dict(values) for name, values in self._effects.items()}

    def get_all_effects_lists(self) -> dict[str, list[str]]:
        """Return a serializable copy of all effect lists."""
        return {name: list(values) for name, values in self._effect_lists.items()}

    def effect_classes(self) -> list[str]:
        """Return the effects classes that can replace a model's own class."""
        return list(self._effects)

    def _effect_values(self, model_name: str, effects_class: str | None) -> Mapping[str, int]:
        """Return the effect values in use; an unknown class means the default."""
        class_name = effects_class or self.get_effects_class(model_name)
        return self._effects.get(class_name) or self._effects[_DEFAULT_EFFECTS_CLASS]

    def effect_names(self, model_name: str, effects_class: str | None = None) -> list[str]:
        """Return the effects the model can run, in display order."""
        list_name = (
            _effects_list_name(effects_class)
            if effects_class
            else self.get_effects_list(model_name)
        )
        names = self._effect_lists.get(list_name, self._effect_lists[_DEFAULT_EFFECTS_LIST])
        values = self._effect_values(model_name, effects_class)
        return [
            name
            for name in names
            if name in values and self.get_effect_cmd(model_name, values[name])
        ]

    def effect_value(
        self, model_name: str, effect: str, effects_class: str | None = None
    ) -> int | None:
        """Return the value that starts an effect, or None when it is unknown."""
        return self._effect_values(model_name, effects_class).get(effect)

    def effect_name(
        self, model_name: str, value: int, effects_class: str | None = None
    ) -> str | None:
        """Return the name of an effect value, or None when it is unknown."""
        return next(
            (
                name
                for name, known in self._effect_values(model_name, effects_class).items()
                if known == value
            ),
            None,
        )


DATA_MODELS: HassKey[Model] = HassKey(f"{DOMAIN}_models")


def _load_models() -> Model:
    """Read both JSON tables from disk."""
    folder = Path(__file__).parent
    try:
        models = json.loads((folder / "models.json").read_text(encoding="utf-8"))
        definitions = json.loads((folder / "definitions.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as err:
        raise ValueError(f"The model tables could not be loaded: {err}") from err
    model = Model(models, definitions)
    _LOGGER.debug("Loaded %d models", len(model.get_models_display_dict()))
    return model


@singleton(DATA_MODELS, async_=True)
async def async_get_models(hass: HomeAssistant) -> Model:
    """Return the shared model tables, loading them on first use."""
    return await hass.async_add_executor_job(_load_models)
