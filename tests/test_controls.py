"""The number, select and switch entities."""

from typing import Any

import pytest
from bleak.exc import BleakError
from homeassistant.components.number import NumberExtraStoredData
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import mock_restore_cache, mock_restore_cache_with_extra_data

from custom_components.elkbledomrite.const import CONF_BRIGHTNESS_MODE, CONF_DELAY
from custom_components.elkbledomrite.model import DATA_MODELS

from .common import (
    BRIGHTNESS_MODE,
    EFFECT_SPEED,
    LIGHT,
    MIC_EFFECT,
    MIC_OFF,
    MIC_ON,
    MIC_SENSITIVITY,
    MICROPHONE,
    ON,
    FakeStrip,
    brightness_frame,
    build_model,
    call,
    color_frame,
    device_of,
    effect_frame,
    setup_entry,
    speed_frame,
)

MELK = "MELK-OA10"
MIC_ENTITIES = (MIC_SENSITIVITY, MIC_EFFECT, MICROPHONE)


def value(hass: HomeAssistant, entity_id: str) -> str:
    """Return the state of an entity."""
    state = hass.states.get(entity_id)
    assert state is not None, entity_id
    return state.state


# Which entities exist


async def test_microphone_entities_are_enabled_only_where_supported(
    hass: HomeAssistant, strip: FakeStrip, entity_registry: er.EntityRegistry
) -> None:
    await setup_entry(hass)
    for entity_id in MIC_ENTITIES:
        registered = entity_registry.async_get(entity_id)
        assert registered is not None
        assert registered.disabled_by is er.RegistryEntryDisabler.INTEGRATION
        assert hass.states.get(entity_id) is None
    assert value(hass, EFFECT_SPEED) == "50"
    assert value(hass, BRIGHTNESS_MODE) == "auto"
    mode = entity_registry.async_get(BRIGHTNESS_MODE)
    assert mode is not None
    assert mode.entity_category is EntityCategory.CONFIG


async def test_microphone_entities_of_a_melk_strip(hass: HomeAssistant, strip: FakeStrip) -> None:
    await setup_entry(hass, MELK)
    assert value(hass, MIC_SENSITIVITY) == "50"
    assert value(hass, MIC_EFFECT) == "mic_energic"
    assert value(hass, MICROPHONE) == "off"
    state = hass.states.get(MICROPHONE)
    assert state is not None
    assert state.attributes["assumed_state"] is True


@pytest.mark.parametrize("name", ["XSL-1", "LED LIGHT STRIP", "ELK-BTCW"])
async def test_no_speed_number_without_an_adjustable_speed(
    hass: HomeAssistant, strip: FakeStrip, entity_registry: er.EntityRegistry, name: str
) -> None:
    await setup_entry(hass, name)
    assert entity_registry.async_get(EFFECT_SPEED) is None


async def test_the_speed_number_goes_when_the_new_model_has_no_speed(
    hass: HomeAssistant, strip: FakeStrip, entity_registry: er.EntityRegistry
) -> None:
    entry = await setup_entry(hass)
    assert entity_registry.async_get(EFFECT_SPEED) is not None

    result = await entry.start_reconfigure_flow(hass)
    await hass.config_entries.flow.async_configure(
        result["flow_id"], {"model": "XSL-", "effects_class": "automatic"}
    )
    await hass.async_block_till_done()

    assert entity_registry.async_get(EFFECT_SPEED) is None
    assert hass.states.get(EFFECT_SPEED) is None
    assert value(hass, LIGHT) == "off"


# Effect speed


async def test_effect_speed_is_shared_with_the_light(hass: HomeAssistant, strip: FakeStrip) -> None:
    await setup_entry(hass)
    await call(hass, "number.set_value", EFFECT_SPEED, value=80)

    assert strip.writes == [speed_frame(80)]
    assert value(hass, EFFECT_SPEED) == "80"
    light = hass.states.get(LIGHT)
    assert light is not None
    assert light.attributes["effect_speed"] == 80

    strip.clear()
    await call(hass, "light.turn_on", LIGHT, effect="crossfade_red")
    assert strip.writes == [ON, effect_frame(139), speed_frame(80)]


@pytest.mark.parametrize("speed", [-1, 101, 25.5])
async def test_an_invalid_effect_speed_is_refused(
    hass: HomeAssistant, strip: FakeStrip, speed: float
) -> None:
    await setup_entry(hass)
    with pytest.raises(ServiceValidationError):
        await call(hass, "number.set_value", EFFECT_SPEED, value=speed)
    assert strip.attempts == []
    assert value(hass, EFFECT_SPEED) == "50"


async def test_a_failed_effect_speed_keeps_the_previous_value(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    await setup_entry(hass)
    strip.write_errors = [BleakError("lost")] * 3
    with pytest.raises(HomeAssistantError):
        await call(hass, "number.set_value", EFFECT_SPEED, value=80)
    assert value(hass, EFFECT_SPEED) == "50"


async def test_the_speed_limits_come_from_the_model(hass: HomeAssistant, strip: FakeStrip) -> None:
    # Synthetic range: this tests the extension point, not a real strip.
    hass.data[DATA_MODELS] = build_model(
        {"ELK-BLEDOM": {"effect_speed_range": {"min": 60, "max": 183}}}
    )
    await setup_entry(hass)
    state = hass.states.get(EFFECT_SPEED)
    assert state is not None
    assert (state.attributes["min"], state.attributes["max"]) == (60, 183)
    assert state.state == "60"  # The default is brought within the limits.
    await call(hass, "number.set_value", EFFECT_SPEED, value=183)
    assert strip.writes == [speed_frame(183)]


# Microphone sensitivity


async def test_microphone_sensitivity(hass: HomeAssistant, strip: FakeStrip) -> None:
    await setup_entry(hass, MELK)
    strip.clear()
    await call(hass, "number.set_value", MIC_SENSITIVITY, value=30)
    assert strip.writes == [bytes.fromhex("7e04061effffff00ef")]
    assert value(hass, MIC_SENSITIVITY) == "30"


# Restoring the numbers


@pytest.mark.parametrize("entity_id", [EFFECT_SPEED, MIC_SENSITIVITY])
async def test_numbers_restore_the_native_value_within_the_limits(
    hass: HomeAssistant, strip: FakeStrip, entity_id: str
) -> None:
    extra = NumberExtraStoredData(255, 0, 1, None, 183).as_dict()
    mock_restore_cache_with_extra_data(hass, [(State(entity_id, "10"), extra)])
    await setup_entry(hass, MELK)
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == "100"
    assert state.attributes["max"] == 100


@pytest.mark.parametrize("entity_id", [EFFECT_SPEED, MIC_SENSITIVITY])
@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        (74.0, "74"),
        (-5, "0"),
        (None, "50"),
        (float("nan"), "50"),
        (float("inf"), "50"),
        ("x", "50"),
    ],
)
async def test_numbers_ignore_an_unusable_stored_value(
    hass: HomeAssistant, strip: FakeStrip, entity_id: str, stored: Any, expected: str
) -> None:
    extra = NumberExtraStoredData(100, 0, 1, None, stored).as_dict()
    mock_restore_cache_with_extra_data(hass, [(State(entity_id, "10"), extra)])
    await setup_entry(hass, MELK)
    assert value(hass, entity_id) == expected


@pytest.mark.parametrize("entity_id", [EFFECT_SPEED, MIC_SENSITIVITY])
async def test_a_displayed_state_is_not_a_native_value(
    hass: HomeAssistant, strip: FakeStrip, entity_id: str
) -> None:
    mock_restore_cache(hass, [State(entity_id, "80", {"unit_of_measurement": "%"})])
    await setup_entry(hass, MELK)
    assert value(hass, entity_id) == "50"


async def test_the_restored_number_wins_over_the_speed_of_the_light(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    extra = NumberExtraStoredData(100, 0, 1, None, 80).as_dict()
    mock_restore_cache_with_extra_data(
        hass,
        [(State(LIGHT, "on", {"effect_speed": 20}), {}), (State(EFFECT_SPEED, "80"), extra)],
    )
    await setup_entry(hass)
    assert value(hass, EFFECT_SPEED) == "80"


# Brightness mode


async def test_the_brightness_mode_applies_and_is_stored_without_a_reload(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    entry = await setup_entry(hass)
    device = device_of(entry)
    await call(hass, "light.turn_on", LIGHT, rgb_color=[200, 100, 50])
    strip.clear()

    await call(hass, "select.select_option", BRIGHTNESS_MODE, option="rgb")

    assert value(hass, BRIGHTNESS_MODE) == "rgb"
    assert entry.options == {CONF_DELAY: 0, CONF_BRIGHTNESS_MODE: "rgb"}
    assert device_of(entry) is device
    assert len(strip.connects) == 1
    assert strip.writes == []
    await call(hass, "light.turn_on", LIGHT, brightness=128)
    assert strip.writes == [ON, color_frame(100, 50, 25)]

    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert value(hass, BRIGHTNESS_MODE) == "rgb"


async def test_choosing_the_current_brightness_mode_changes_nothing(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    entry = await setup_entry(hass)
    await call(hass, "select.select_option", BRIGHTNESS_MODE, option="auto")
    assert entry.options == {CONF_DELAY: 0}
    await call(hass, "light.turn_on", LIGHT, brightness=128)
    assert strip.writes == [ON, brightness_frame(50)]


async def test_an_unknown_brightness_mode_is_refused(hass: HomeAssistant, strip: FakeStrip) -> None:
    await setup_entry(hass)
    with pytest.raises(ServiceValidationError):
        await call(hass, "select.select_option", BRIGHTNESS_MODE, option="strobe")
    assert value(hass, BRIGHTNESS_MODE) == "auto"


# Microphone effect


@pytest.mark.parametrize(
    ("name", "count", "option", "code"),
    [("ELK-BLEDOM", 4, "mic_rolling", 0x83), (MELK, 8, "mic_effect_7", 0x87)],
)
@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_microphone_effects_fit_the_strip(
    hass: HomeAssistant, strip: FakeStrip, name: str, count: int, option: str, code: int
) -> None:
    await setup_entry(hass, name)
    strip.clear()
    state = hass.states.get(MIC_EFFECT)
    assert state is not None
    assert len(state.attributes["options"]) == count

    await call(hass, "select.select_option", MIC_EFFECT, option=option)

    assert strip.writes == [bytes([0x7E, 0x05, 0x03, code, 0x04, 0xFF, 0xFF, 0x00, 0xEF])]
    assert value(hass, MIC_EFFECT) == option
    # Choosing an effect starts music mode.
    assert value(hass, MICROPHONE) == "on"


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_a_microphone_effect_the_strip_lacks_is_refused(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    await setup_entry(hass)
    with pytest.raises(ServiceValidationError):
        await call(hass, "select.select_option", MIC_EFFECT, option="mic_effect_7")
    assert strip.attempts == []


@pytest.mark.parametrize(
    ("name", "stored", "expected"),
    [
        (MELK, "mic_effect_7", "mic_effect_7"),
        ("ELK-BLEDOM", "mic_effect_7", "mic_energic"),
        ("ELK-BLEDOM", "mic_rhythm", "mic_rhythm"),
        ("ELK-BLEDOM", "unavailable", "mic_energic"),
    ],
)
@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_the_microphone_effect_is_restored_when_valid(
    hass: HomeAssistant, strip: FakeStrip, name: str, stored: str, expected: str
) -> None:
    mock_restore_cache(hass, [State(MIC_EFFECT, stored)])
    await setup_entry(hass, name)
    assert value(hass, MIC_EFFECT) == expected


# Microphone switch


async def test_the_microphone_switch(hass: HomeAssistant, strip: FakeStrip) -> None:
    await setup_entry(hass, MELK)
    strip.clear()
    await call(hass, "switch.turn_on", MICROPHONE)
    assert value(hass, MICROPHONE) == "on"
    await call(hass, "switch.turn_off", MICROPHONE)
    assert value(hass, MICROPHONE) == "off"
    assert strip.writes == [MIC_ON, MIC_OFF]


@pytest.mark.parametrize(
    "data", [{"rgb_color": [1, 2, 3]}, {"effect": "Magic_Back"}, {"brightness": 100}]
)
async def test_the_switch_follows_a_light_command_that_ends_music_mode(
    hass: HomeAssistant, strip: FakeStrip, data: dict[str, Any]
) -> None:
    await setup_entry(hass, MELK)
    await call(hass, "switch.turn_on", MICROPHONE)
    strip.clear()

    await call(hass, "light.turn_on", LIGHT, **data)

    assert strip.writes[1] == MIC_OFF
    assert strip.writes.count(MIC_OFF) == 1
    assert value(hass, MICROPHONE) == "off"


@pytest.mark.parametrize(("stored", "leaves_music_mode"), [("on", True), ("off", False)])
async def test_a_restored_music_mode_is_left_by_the_next_command(
    hass: HomeAssistant, strip: FakeStrip, stored: str, leaves_music_mode: bool
) -> None:
    mock_restore_cache(hass, [State(MICROPHONE, stored)])
    await setup_entry(hass, MELK)
    assert value(hass, MICROPHONE) == stored
    strip.clear()

    await call(hass, "light.turn_on", LIGHT, rgb_color=[1, 2, 3])

    assert (MIC_OFF in strip.writes) is leaves_music_mode
    assert value(hass, MICROPHONE) == "off"
