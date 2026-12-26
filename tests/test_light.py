"""The light entity through Home Assistant's own actions and states."""

from typing import Any

import pytest
from bleak.exc import BleakError
from homeassistant.components.light import (
    ColorMode,
    valid_supported_color_modes,
)
from homeassistant.const import EVENT_STATE_CHANGED, STATE_OFF, STATE_ON
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_capture_events,
    mock_restore_cache,
    mock_restore_cache_with_extra_data,
)

from custom_components.elkbledomrite.const import (
    CONF_BRIGHTNESS_MODE,
    CONF_EFFECTS_CLASS,
    CONF_RESET,
    DOMAIN,
)
from custom_components.elkbledomrite.model import DATA_MODELS

from .common import (
    ADDRESS,
    LIGHT,
    MODEL_KEYS,
    OFF,
    ON,
    ROWS_BY_KEY,
    SYNTHETIC_ROWS,
    TITLE,
    FakeStrip,
    brightness_frame,
    build_model,
    call,
    color_frame,
    color_temp_frame,
    device_of,
    effect_frame,
    setup_entry,
    speed_frame,
    white_frame,
)

NATIVE_DATA: dict[str, Any] = {
    "version": 1,
    "color_mode": "rgb",
    "is_on": True,
    "brightness": 90,
    "rgb_color": [128, 64, 32],
    "color_temp_kelvin": 3000,
    "effect": "off",
}


@pytest.fixture
def synthetic_models(hass: HomeAssistant) -> None:
    """Add capability combinations that no shipped model has."""
    hass.data[DATA_MODELS] = build_model()


def light_state(hass: HomeAssistant) -> State:
    """Return the state of the light."""
    state = hass.states.get(LIGHT)
    assert state is not None
    return state


# Identity and capabilities


async def test_the_light_is_the_main_entity_of_the_device(
    hass: HomeAssistant,
    strip: FakeStrip,
    entity_registry: er.EntityRegistry,
    device_registry: dr.DeviceRegistry,
) -> None:
    entry = await setup_entry(hass)

    registered = entity_registry.async_get(LIGHT)
    assert registered is not None
    assert registered.unique_id == ADDRESS
    assert registered.device_id is not None
    device = device_registry.async_get(registered.device_id)
    assert device is not None
    assert device.name == TITLE
    assert device.identifiers == {(DOMAIN, ADDRESS)}
    assert device.connections == {(dr.CONNECTION_BLUETOOTH, ADDRESS)}
    assert device.manufacturer == "ElkBLEDOM"
    assert device.model == "ELK-BLEDOM"

    entity_ids = {
        item.unique_id
        for item in er.async_entries_for_config_entry(entity_registry, entry.entry_id)
    }
    assert entity_ids == {
        ADDRESS,
        f"{ADDRESS}_effect_speed",
        f"{ADDRESS}_mic_sensitivity",
        f"{ADDRESS}_mic_effect",
        f"{ADDRESS}_brightness_mode",
        f"{ADDRESS}_mic_enable",
    }

    state = light_state(hass)
    assert state.state == STATE_OFF
    assert state.attributes["assumed_state"] is True
    assert state.attributes["min_color_temp_kelvin"] == 1800
    assert state.attributes["max_color_temp_kelvin"] == 7000
    # Setting up a strip must not change what it shows.
    assert strip.writes == []


@pytest.mark.parametrize("key", [*MODEL_KEYS, *(row["name"] for row in SYNTHETIC_ROWS)])
async def test_every_model_makes_a_valid_light(
    hass: HomeAssistant, strip: FakeStrip, synthetic_models: None, key: str
) -> None:
    row = ROWS_BY_KEY.get(key)
    if row is not None:
        strip.write_uuid = row["write_uuid"]
        strip.read_uuid = row["read_uuid"]

    await setup_entry(hass, model=key)
    await call(hass, "light.turn_on", LIGHT)

    attributes = light_state(hass).attributes
    modes = valid_supported_color_modes(attributes["supported_color_modes"])
    assert attributes["color_mode"] in modes
    assert not {ColorMode.WHITE, ColorMode.COLOR_TEMP} <= modes


@pytest.mark.parametrize(
    ("model", "modes", "active"),
    [
        ("ELK-BLEDOM", {"color_temp", "rgb"}, "rgb"),
        ("ELK-BTCW", {"color_temp"}, "color_temp"),
        ("MELK-OA21", {"rgb"}, "rgb"),
        ("XSL-", {"onoff"}, "onoff"),
        ("RGB-WHITE", {"rgb", "white"}, "rgb"),
        ("WHITE-ONLY", {"brightness"}, "brightness"),
        ("POWER-ONLY", {"onoff"}, "onoff"),
    ],
)
async def test_color_modes_follow_the_commands_of_the_model(
    hass: HomeAssistant,
    strip: FakeStrip,
    synthetic_models: None,
    model: str,
    modes: set[str],
    active: str,
) -> None:
    await setup_entry(hass, model=model)
    await call(hass, "light.turn_on", LIGHT)
    attributes = light_state(hass).attributes
    assert set(attributes["supported_color_modes"]) == modes
    assert attributes["color_mode"] == active


# Turning on and off


async def test_a_plain_on_and_off_only_switch_the_power(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    await setup_entry(hass, options={CONF_RESET: True})
    await call(hass, "light.turn_on", LIGHT)
    strip.clear()

    # The cache can be wrong after the IR remote was used, so "on" is always
    # sent. Repeating it is no reason to reset the colour again.
    await call(hass, "light.turn_on", LIGHT)
    assert strip.writes == [ON]
    assert light_state(hass).state == STATE_ON

    await call(hass, "light.turn_off", LIGHT)
    assert strip.writes == [ON, OFF]
    assert light_state(hass).state == STATE_OFF

    await call(hass, "light.turn_on", LIGHT, brightness=0)
    assert strip.writes == [ON, OFF, OFF]


async def test_a_color_is_sent_with_its_brightness(hass: HomeAssistant, strip: FakeStrip) -> None:
    await setup_entry(hass)
    await call(hass, "light.turn_on", LIGHT, rgb_color=[10, 20, 30], brightness=128)

    assert strip.writes == [ON, color_frame(10, 20, 30), brightness_frame(50)]
    attributes = light_state(hass).attributes
    assert attributes["color_mode"] == ColorMode.RGB
    assert attributes["rgb_color"] == (10, 20, 30)
    assert attributes["brightness"] == 128
    assert attributes["effect"] == "off"


@pytest.mark.parametrize("data", [{}, {"brightness": 255}])
async def test_full_brightness_is_sent_although_the_cache_already_has_it(
    hass: HomeAssistant, strip: FakeStrip, data: dict[str, int]
) -> None:
    await setup_entry(hass)
    await call(hass, "light.turn_on", LIGHT, rgb_color=[128, 64, 32], **data)
    assert strip.writes == [ON, color_frame(128, 64, 32), brightness_frame(100)]


async def test_a_color_temperature_is_sent_with_its_brightness(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    await setup_entry(hass)
    await call(hass, "light.turn_on", LIGHT, color_temp_kelvin=4400, brightness=128)

    assert strip.writes == [ON, color_temp_frame(50, 50), white_frame(50)]
    attributes = light_state(hass).attributes
    assert attributes["color_mode"] == ColorMode.COLOR_TEMP
    assert attributes["color_temp_kelvin"] == 4400
    assert attributes["brightness"] == 128

    # Without a brightness the current one is kept.
    strip.clear()
    await call(hass, "light.turn_on", LIGHT, color_temp_kelvin=1800)
    assert strip.writes == [ON, color_temp_frame(100, 0), white_frame(50)]


@pytest.mark.usefixtures("synthetic_models")
async def test_white_mode(hass: HomeAssistant, strip: FakeStrip) -> None:
    await setup_entry(hass, model="RGB-WHITE")
    on = bytes([9, 1])

    await call(hass, "light.turn_on", LIGHT, white=128)
    assert strip.writes == [on, bytes([1, 50])]
    assert light_state(hass).attributes["color_mode"] == ColorMode.WHITE

    strip.clear()
    await call(hass, "light.turn_on", LIGHT, brightness=64)
    assert strip.writes == [on, bytes([1, 25])]
    assert light_state(hass).attributes["brightness"] == 64

    strip.clear()
    await call(hass, "light.turn_on", LIGHT, effect="crossfade_red")
    await call(hass, "light.turn_on", LIGHT, effect="off")
    assert strip.writes == [on, bytes([3, 139]), on, bytes([1, 25])]
    assert light_state(hass).attributes["color_mode"] == ColorMode.WHITE


async def test_white_only_turns_on_a_light_without_white_mode(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    await setup_entry(hass)
    await call(hass, "light.turn_on", LIGHT, white=128)
    assert strip.writes == [ON]
    assert light_state(hass).attributes["color_mode"] == ColorMode.RGB


# Reset to white


@pytest.mark.parametrize(
    ("model", "frames", "color_mode"),
    [
        ("ELK-BLEDOM", [ON, color_frame(255, 255, 255), brightness_frame(98)], "rgb"),
        ("ELK-BTCW", [ON, color_temp_frame(50, 50), white_frame(98)], "color_temp"),
        ("WHITE-ONLY", [bytes([9, 1]), bytes([1, 98])], "brightness"),
        ("POWER-ONLY", [bytes([9, 1])], "onoff"),
    ],
)
@pytest.mark.usefixtures("synthetic_models")
async def test_reset_shows_white_when_the_light_turns_on(
    hass: HomeAssistant, strip: FakeStrip, model: str, frames: list[bytes], color_mode: str
) -> None:
    await setup_entry(hass, model=model, options={CONF_RESET: True})
    await call(hass, "light.turn_on", LIGHT)
    assert strip.writes == frames
    assert light_state(hass).attributes["color_mode"] == color_mode


async def test_reset_replaces_the_remembered_color(hass: HomeAssistant, strip: FakeStrip) -> None:
    await setup_entry(hass, options={CONF_RESET: True})
    await call(hass, "light.turn_on", LIGHT, rgb_color=[10, 20, 30])
    await call(hass, "light.turn_off", LIGHT)
    await call(hass, "light.turn_on", LIGHT)

    attributes = light_state(hass).attributes
    assert attributes["rgb_color"] == (255, 255, 255)
    assert attributes["brightness"] == 250


async def test_the_request_wins_over_the_reset(hass: HomeAssistant, strip: FakeStrip) -> None:
    await setup_entry(hass, options={CONF_RESET: True})
    await call(hass, "light.turn_on", LIGHT, rgb_color=[10, 20, 30], brightness=128)
    assert strip.writes == [
        ON,
        color_frame(255, 255, 255),
        brightness_frame(98),
        color_frame(10, 20, 30),
        brightness_frame(50),
    ]


async def test_reset_records_the_color_mode_before_the_dimming_step(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    await setup_entry(hass, options={CONF_RESET: True})
    await call(hass, "light.turn_on", LIGHT, color_temp_kelvin=4400)
    await call(hass, "light.turn_off", LIGHT)
    strip.write_errors = [None, None, *[BleakError("link lost")] * 3]

    with pytest.raises(HomeAssistantError):
        await call(hass, "light.turn_on", LIGHT)
    assert light_state(hass).attributes["color_mode"] == ColorMode.RGB


# Brightness


@pytest.mark.parametrize("mode", ["auto", "native"])
async def test_native_brightness(hass: HomeAssistant, strip: FakeStrip, mode: str) -> None:
    await setup_entry(hass, options={CONF_BRIGHTNESS_MODE: mode})
    await call(hass, "light.turn_on", LIGHT, rgb_color=[200, 100, 50])
    strip.clear()
    await call(hass, "light.turn_on", LIGHT, brightness=1)
    assert strip.writes == [ON, brightness_frame(1)]
    assert light_state(hass).attributes["rgb_color"] == (200, 100, 50)


async def test_rgb_brightness_scales_the_selected_color(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    await setup_entry(hass, options={CONF_BRIGHTNESS_MODE: "rgb"})
    await call(hass, "light.turn_on", LIGHT, rgb_color=[200, 100, 50])
    strip.clear()
    for brightness in (128, 64):
        await call(hass, "light.turn_on", LIGHT, brightness=brightness)
    assert strip.writes == [ON, color_frame(100, 50, 25), ON, color_frame(50, 25, 12)]
    attributes = light_state(hass).attributes
    assert attributes["rgb_color"] == (200, 100, 50)
    assert attributes["brightness"] == 64


async def test_brightness_in_color_temperature_mode_keeps_the_temperature(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    await setup_entry(hass)
    await call(hass, "light.turn_on", LIGHT, color_temp_kelvin=4400)
    strip.clear()
    await call(hass, "light.turn_on", LIGHT, brightness=128)
    assert strip.writes == [ON, color_temp_frame(50, 50), white_frame(50)]
    assert light_state(hass).attributes["color_temp_kelvin"] == 4400


async def test_the_color_mode_is_recorded_even_if_the_dimming_step_fails(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    await setup_entry(hass)
    await call(hass, "light.turn_on", LIGHT, color_temp_kelvin=4400)
    strip.clear()
    strip.write_errors = [None, None, *[BleakError("link lost")] * 3]

    with pytest.raises(HomeAssistantError) as error:
        await call(hass, "light.turn_on", LIGHT, rgb_color=[255, 0, 0], brightness=128)
    assert error.value.translation_key == "communication_failed"

    # The strip already shows red. In colour temperature mode the next brightness
    # change would turn it white.
    assert strip.writes == [ON, color_frame(255, 0, 0)]
    attributes = light_state(hass).attributes
    assert attributes["color_mode"] == ColorMode.RGB
    assert attributes["rgb_color"] == (255, 0, 0)
    assert attributes["brightness"] == 255

    strip.clear()
    await call(hass, "light.turn_on", LIGHT, brightness=128)
    assert strip.writes == [ON, brightness_frame(50)]


async def test_an_action_writes_one_state(hass: HomeAssistant, strip: FakeStrip) -> None:
    await setup_entry(hass, options={CONF_RESET: True})
    events = async_capture_events(hass, EVENT_STATE_CHANGED)

    await call(hass, "light.turn_on", LIGHT, rgb_color=[10, 20, 30], brightness=128)

    changes = [event for event in events if event.data["entity_id"] == LIGHT]
    assert len(changes) == 1
    assert changes[0].data["new_state"].attributes["rgb_color"] == (10, 20, 30)
    assert changes[0].data["new_state"].attributes["brightness"] == 128


# Effects


async def test_an_effect_is_sent_with_its_speed(hass: HomeAssistant, strip: FakeStrip) -> None:
    await setup_entry(hass)
    await call(hass, "light.turn_on", LIGHT, effect="crossfade_red")

    assert strip.writes == [ON, effect_frame(139), speed_frame(50)]
    attributes = light_state(hass).attributes
    assert attributes["effect"] == "crossfade_red"
    assert attributes["color_mode"] == ColorMode.BRIGHTNESS
    assert attributes["effect_speed"] == 50
    assert attributes["effect_list"][0] == "off"
    assert "crossfade_red" in attributes["effect_list"]


async def test_stopping_an_effect_returns_to_the_selected_color(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    await setup_entry(hass)
    await call(hass, "light.turn_on", LIGHT, rgb_color=[10, 20, 30], brightness=128)
    await call(hass, "light.turn_on", LIGHT, effect="crossfade_red")
    strip.clear()

    await call(hass, "light.turn_on", LIGHT, effect="off")

    assert strip.writes == [ON, color_frame(10, 20, 30), brightness_frame(50)]
    attributes = light_state(hass).attributes
    assert attributes["effect"] == "off"
    assert attributes["color_mode"] == ColorMode.RGB


async def test_stopping_an_effect_returns_to_the_color_temperature(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    await setup_entry(hass)
    await call(hass, "light.turn_on", LIGHT, color_temp_kelvin=4400)
    await call(hass, "light.turn_on", LIGHT, effect="crossfade_red")
    strip.clear()

    await call(hass, "light.turn_on", LIGHT, effect="off")

    assert strip.writes == [ON, color_temp_frame(50, 50), white_frame(100)]
    assert light_state(hass).attributes["color_mode"] == ColorMode.COLOR_TEMP


async def test_dimming_during_an_effect(hass: HomeAssistant, strip: FakeStrip) -> None:
    await setup_entry(hass)
    await call(hass, "light.turn_on", LIGHT, color_temp_kelvin=4400)
    await call(hass, "light.turn_on", LIGHT, effect="crossfade_red")
    strip.clear()

    # Native dimming leaves the running effect alone.
    await call(hass, "light.turn_on", LIGHT, brightness=128)
    assert strip.writes == [ON, brightness_frame(50)]
    assert light_state(hass).attributes["effect"] == "crossfade_red"

    # Dimming by RGB would end the effect and show the old colour while the
    # light still reports a colour temperature, so the static mode is sent again.
    strip.clear()
    await call(hass, "select.select_option", "select.kitchen_brightness_mode", option="rgb")
    assert light_state(hass).attributes["color_mode"] == ColorMode.ONOFF
    strip.clear()
    await call(hass, "light.turn_on", LIGHT, brightness=128)
    assert strip.writes == [ON, color_temp_frame(50, 50), white_frame(50)]
    assert light_state(hass).attributes["color_mode"] == ColorMode.COLOR_TEMP
    assert light_state(hass).attributes["effect"] == "off"


async def test_an_effect_that_cannot_be_encoded_is_not_offered(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    await setup_entry(hass, "MELK-OA21")
    effects = light_state(hass).attributes["effect_list"]
    assert len(effects) > 1
    assert not any(name.startswith("music_") for name in effects)
    strip.clear()

    with pytest.raises(ServiceValidationError) as error:
        await call(hass, "light.turn_on", LIGHT, effect="music_flow_flash")
    assert error.value.translation_key == "unsupported_effect"
    assert strip.attempts == []


async def test_a_chosen_effect_list_replaces_the_one_of_the_model(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    await setup_entry(hass, data={CONF_EFFECTS_CLASS: "EFFECTS_DMRRBA"})
    await call(hass, "light.turn_on", LIGHT, effect="breath")
    assert strip.writes == [ON, effect_frame(6), speed_frame(50)]
    assert light_state(hass).attributes["effect"] == "breath"
    assert "crossfade_red" not in light_state(hass).attributes["effect_list"]


async def test_a_light_without_effects_or_speed(hass: HomeAssistant, strip: FakeStrip) -> None:
    await setup_entry(hass, "XSL-1")
    await call(hass, "light.turn_on", LIGHT, effect="crossfade_red")
    attributes = light_state(hass).attributes
    assert "effect_list" not in attributes
    assert "effect" not in attributes
    assert "effect_speed" not in attributes
    assert hass.states.get("number.kitchen_effect_speed") is None
    assert len(strip.writes) == 1


# Restoring


@pytest.mark.parametrize("color_mode", [ColorMode.RGB, ColorMode.COLOR_TEMP])
@pytest.mark.parametrize("is_on", [False, True])
async def test_the_selection_survives_a_reload(
    hass: HomeAssistant, strip: FakeStrip, color_mode: ColorMode, is_on: bool
) -> None:
    entry = await setup_entry(hass)
    selections: dict[ColorMode, dict[str, Any]] = {
        ColorMode.RGB: {"rgb_color": [128, 64, 32]},
        ColorMode.COLOR_TEMP: {"color_temp_kelvin": 3000},
    }
    last = selections.pop(color_mode)
    for data in (*selections.values(), last):
        await call(hass, "light.turn_on", LIGHT, brightness=90, **data)
    if not is_on:
        await call(hass, "light.turn_off", LIGHT)
        # Home Assistant hides these while off, so the light stores them itself.
        assert light_state(hass).attributes["brightness"] is None
        assert light_state(hass).attributes["rgb_color"] is None
    strip.clear()

    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert strip.writes == []
    assert light_state(hass).state == (STATE_ON if is_on else STATE_OFF)
    state = device_of(entry).state
    assert state.brightness == 90
    assert state.rgb_color_base == (128, 64, 32)
    assert state.color_temp_kelvin == 3000
    await call(hass, "light.turn_on", LIGHT)
    assert light_state(hass).attributes["color_mode"] == color_mode


async def test_a_running_effect_is_remembered_while_off(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    entry = await setup_entry(hass)
    await call(hass, "light.turn_on", LIGHT, effect="crossfade_red")
    await call(hass, "light.turn_off", LIGHT)

    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert light_state(hass).state == STATE_OFF
    assert device_of(entry).state.effect == 139
    await call(hass, "light.turn_on", LIGHT)
    assert light_state(hass).attributes["effect"] == "crossfade_red"


async def test_a_light_without_history_starts_off(hass: HomeAssistant, strip: FakeStrip) -> None:
    entry = await setup_entry(hass)
    assert light_state(hass).state == STATE_OFF
    assert device_of(entry).state.brightness == 255


@pytest.mark.parametrize(
    ("attributes", "color_mode", "expected"),
    [
        # Home Assistant adds a derived RGB colour to a colour temperature.
        (
            {"color_mode": "color_temp", "color_temp_kelvin": 3000, "rgb_color": [255, 180, 107]},
            "color_temp",
            {"color_temp_kelvin": 3000, "rgb_color_base": (255, 255, 255)},
        ),
        ({"color_mode": "rgb", "rgb_color": [1, 2, 3]}, "rgb", {"rgb_color_base": (1, 2, 3)}),
        ({"rgb_color": [1, 2, 3]}, "rgb", {"rgb_color_base": (1, 2, 3)}),
        ({"color_temp_kelvin": 3000}, "color_temp", {"color_temp_kelvin": 3000}),
        ({"color_mode": "rgb", "rgb_color": 5}, "rgb", {"rgb_color_base": (255, 255, 255)}),
        ({"brightness": None, "effect": "no such effect"}, "rgb", {"effect": None}),
        ({"effect_speed": 20}, "rgb", {"effect_speed": 20}),
    ],
)
async def test_restoring_from_plain_attributes(
    hass: HomeAssistant,
    strip: FakeStrip,
    attributes: dict[str, Any],
    color_mode: str,
    expected: dict[str, Any],
) -> None:
    mock_restore_cache(hass, [State(LIGHT, STATE_ON, {"brightness": 90, **attributes})])
    entry = await setup_entry(hass)

    state = light_state(hass)
    assert state.state == STATE_ON
    assert state.attributes["color_mode"] == color_mode
    device_state = device_of(entry).state
    for name, value in expected.items():
        assert getattr(device_state, name) == value
    assert device_state.brightness == (90 if "brightness" not in attributes else 255)


@pytest.mark.usefixtures("synthetic_models")
async def test_white_mode_is_restored(hass: HomeAssistant, strip: FakeStrip) -> None:
    mock_restore_cache(hass, [State(LIGHT, STATE_ON, {"color_mode": "white", "brightness": 90})])
    await setup_entry(hass, model="RGB-WHITE")
    assert light_state(hass).attributes["color_mode"] == ColorMode.WHITE
    assert light_state(hass).attributes["brightness"] == 90


async def test_what_the_model_no_longer_supports_is_not_restored(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    extra = {**NATIVE_DATA, "color_mode": "color_temp", "effect": "crossfade_red"}
    mock_restore_cache_with_extra_data(hass, [(State(LIGHT, STATE_ON), extra)])
    entry = await setup_entry(hass, "XSL-1")
    assert light_state(hass).attributes["color_mode"] == ColorMode.ONOFF
    assert device_of(entry).state.effect is None


async def test_stored_data_of_another_version_is_ignored(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    attributes = {"color_mode": "color_temp", "color_temp_kelvin": 3000, "brightness": 90}
    extra = {"version": 99, "brightness": 255}
    mock_restore_cache_with_extra_data(hass, [(State(LIGHT, STATE_ON, attributes), extra)])
    await setup_entry(hass)
    restored = light_state(hass).attributes
    assert restored["brightness"] == 90
    assert restored["color_temp_kelvin"] == 3000


async def test_malformed_stored_data_does_not_break_the_light(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    extra = {
        "version": 1,
        "color_mode": [],
        "is_on": "yes",
        "brightness": float("inf"),
        "rgb_color": [float("inf"), 0, 0],
        "color_temp_kelvin": float("inf"),
        "effect": [],
    }
    mock_restore_cache_with_extra_data(hass, [(State(LIGHT, STATE_OFF), extra)])
    entry = await setup_entry(hass)
    state = device_of(entry).state
    assert light_state(hass).state == STATE_OFF
    assert state.brightness == 255
    assert state.rgb_color_base == (255, 255, 255)
    assert state.effect is None


@pytest.mark.parametrize(
    ("last_state", "extra", "expected"),
    [
        ("unavailable", NATIVE_DATA, STATE_ON),
        ("unavailable", {**NATIVE_DATA, "is_on": False}, STATE_OFF),
        # No usable power state on record.
        ("unavailable", {"version": 1, "brightness": 90}, STATE_OFF),
        ("unavailable", {**NATIVE_DATA, "is_on": "yes"}, STATE_OFF),
        ("unknown", NATIVE_DATA, STATE_OFF),
        # A real last state wins over the stored one.
        (STATE_OFF, NATIVE_DATA, STATE_OFF),
    ],
)
async def test_the_power_state_after_the_strip_was_out_of_reach(
    hass: HomeAssistant,
    strip: FakeStrip,
    last_state: str,
    extra: dict[str, Any],
    expected: str,
) -> None:
    mock_restore_cache_with_extra_data(hass, [(State(LIGHT, last_state), extra)])
    entry = await setup_entry(hass)
    assert light_state(hass).state == expected
    assert device_of(entry).state.brightness == 90


async def test_the_entity_id_can_change_while_loaded(
    hass: HomeAssistant, strip: FakeStrip, entity_registry: er.EntityRegistry
) -> None:
    entry: MockConfigEntry = await setup_entry(hass, "MELK-OA10")
    for registered in er.async_entries_for_config_entry(entity_registry, entry.entry_id):
        entity_registry.async_update_entity(
            registered.entity_id, new_entity_id=f"{registered.entity_id}_moved"
        )
    await hass.async_block_till_done()
    strip.clear()

    await call(hass, "light.turn_on", f"{LIGHT}_moved")

    assert len(strip.writes) == 1
    assert hass.states.get(LIGHT) is None
    state = hass.states.get(f"{LIGHT}_moved")
    assert state is not None
    assert state.state == STATE_ON


async def test_update_entity_checks_the_connection(hass: HomeAssistant, strip: FakeStrip) -> None:
    """A requested update reconnects; the strip itself cannot report its state."""
    await setup_entry(hass)
    strip.client.close()
    assert await async_setup_component(hass, "homeassistant", {})

    await call(hass, "homeassistant.update_entity", LIGHT)

    assert len(strip.connects) == 2
    assert len(strip.open_clients) == 1
    assert strip.writes == []


async def test_the_color_temperature_range_follows_a_refined_model(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    """A later connection can refine the model; the range must not stay frozen."""
    entry = await setup_entry(hass)
    device_of(entry).protocol._model_name = "DMRRBA-007"
    entry.runtime_data.async_update_listeners()
    await hass.async_block_till_done()

    attributes = light_state(hass).attributes
    assert attributes["min_color_temp_kelvin"] == 1000
    assert attributes["max_color_temp_kelvin"] == 40000
