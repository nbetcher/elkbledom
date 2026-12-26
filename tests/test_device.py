"""Device intents: frames, optimistic state and value limits."""

from collections.abc import Callable
from typing import Any

import pytest
from bleak.exc import BleakError
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant

from custom_components.elkbledomrite.const import BrightnessMode
from custom_components.elkbledomrite.device import ElkDevice
from custom_components.elkbledomrite.exceptions import NotConnectedError, UnsupportedCommandError
from custom_components.elkbledomrite.limits import EffectSpeedLimits
from custom_components.elkbledomrite.state import ElkState

from .common import (
    MIC_OFF,
    MIC_ON,
    OFF,
    ON,
    FakeStrip,
    brightness_frame,
    build_model,
    color_frame,
    color_temp_frame,
    effect_frame,
    speed_frame,
    white_frame,
)

type DeviceFactory = Callable[..., ElkDevice]


async def test_power_commands(strip: FakeStrip, make_device: DeviceFactory) -> None:
    device = make_device()
    await device.turn_on()
    assert device.state.is_on is True
    await device.turn_off()
    assert device.state.is_on is False
    assert strip.writes == [ON, OFF]


async def test_update_proves_the_connection_and_seeds_the_state(
    strip: FakeStrip, make_device: DeviceFactory
) -> None:
    device = make_device()
    await device.update()

    assert device.is_connected is True
    assert strip.writes == []
    assert device.state == ElkState(
        is_on=False, rgb_color=(0, 0, 0), color_temp_kelvin=5000, brightness=255
    )

    await device.turn_on()
    await device.update()
    assert device.state.is_on is True


async def test_update_reports_an_unreachable_strip(
    strip: FakeStrip, make_device: DeviceFactory
) -> None:
    strip.connect_errors = [BleakError("no slot")] * 3
    with pytest.raises(NotConnectedError):
        await make_device().update()


async def test_the_characteristic_handle_refines_the_model(
    strip: FakeStrip, make_device: DeviceFactory
) -> None:
    strip.handle = 13
    device = make_device()
    assert device.model_name == "ELK-BLEDOM"
    assert device.forced_model is None

    await device.update()
    assert device.model_name == "ELK-BLEDOM#13"

    forced = make_device(forced_model="ELK-BLEDDM")
    await forced.update()
    assert forced.model_name == forced.forced_model == "ELK-BLEDDM"


# Colour, white and colour temperature


async def test_a_static_color_ends_the_effect_after_success(
    strip: FakeStrip, make_device: DeviceFactory
) -> None:
    device = make_device()
    await device.set_effect(139)
    strip.write_errors = [BleakError("lost")] * 3
    with pytest.raises(NotConnectedError):
        await device.set_color((20, 30, 40))
    assert device.state.effect == 139

    await device.set_color((20, 30, 40))
    assert device.state.effect is None
    assert strip.writes == [effect_frame(139), color_frame(20, 30, 40)]


@pytest.mark.parametrize(
    ("kelvin", "applied", "warm", "cold"),
    [(1000, 1800, 100, 0), (4400, 4400, 50, 50), (9000, 7000, 0, 100)],
)
async def test_color_temperature_is_limited_to_the_model(
    strip: FakeStrip, make_device: DeviceFactory, kelvin: int, applied: int, warm: int, cold: int
) -> None:
    device = make_device()
    await device.set_color_temp_kelvin(kelvin, 128)

    assert strip.writes == [color_temp_frame(warm, cold), white_frame(50)]
    assert device.state.color_temp_kelvin == applied
    assert device.state.brightness == 128


async def test_color_temperature_uses_the_current_brightness_by_default(
    strip: FakeStrip, make_device: DeviceFactory
) -> None:
    device = make_device()
    await device.set_brightness(128)
    await device.set_color_temp_kelvin(4400, None)
    assert strip.writes[-1] == white_frame(50)


async def test_color_temperature_without_a_brightness_frame_keeps_the_brightness(
    strip: FakeStrip, make_device: DeviceFactory
) -> None:
    commands = {"turn_on": [1], "turn_off": [0], "color_temp": [5, "w", "c"]}
    device = make_device(model=build_model({"ELK-BLEDOM": {"commands": commands}}))

    await device.set_color_temp_kelvin(4400, 128)

    assert strip.writes == [bytes([5, 50, 50])]
    assert device.state.color_temp_kelvin == 4400
    assert device.state.brightness == 255


async def test_color_temperature_is_emulated_with_rgb(
    strip: FakeStrip, make_device: DeviceFactory
) -> None:
    device = make_device("MELK-OA21")
    await device.update()
    strip.clear()

    await device.set_color_temp_kelvin(1800, 128)

    assert strip.writes == [color_frame(128, 69, 9)]
    assert device.state.rgb_color == (128, 69, 9)
    assert device.state.rgb_color_base == (255, 138, 18)
    assert device.state.brightness == 128


async def test_color_temperature_percentage(strip: FakeStrip, make_device: DeviceFactory) -> None:
    device = make_device()
    await device.set_color_temp(130)
    assert strip.writes == [color_temp_frame(100, 0)]
    assert device.state.color_temp == 100


async def test_white_is_full_by_default_and_never_zero(
    strip: FakeStrip, make_device: DeviceFactory
) -> None:
    device = make_device()
    await device.set_white(None)
    assert device.state.brightness == 255
    await device.set_white(0)
    assert device.state.brightness == 1
    assert strip.writes == [white_frame(100), white_frame(1)]


# Brightness


async def test_native_brightness_keeps_the_running_effect(
    strip: FakeStrip, make_device: DeviceFactory
) -> None:
    device = make_device()
    await device.set_effect(139)
    await device.set_brightness(128)
    assert device.state.effect == 139
    assert strip.writes[-1] == brightness_frame(50)


async def test_a_transient_native_failure_is_not_replaced_by_rgb_dimming(
    strip: FakeStrip, make_device: DeviceFactory
) -> None:
    device = make_device()
    await device.set_effect(139)
    strip.clear()
    strip.write_errors = [BleakError("temporary proxy failure")]

    await device.set_brightness(128)

    assert strip.attempts == [brightness_frame(50)] * 2
    assert device.state.effect == 139
    assert device.state.brightness == 128


@pytest.mark.parametrize("selected", [(255, 127, 63), (128, 64, 32), (0, 0, 0)])
async def test_rgb_dimming_never_drifts_from_the_selected_color(
    strip: FakeStrip, make_device: DeviceFactory, selected: tuple[int, int, int]
) -> None:
    device = make_device(brightness_mode=BrightnessMode.RGB)
    await device.set_color(selected, is_base_color=True)
    for brightness in (255, 128, 5, 1, 128, 255):
        await device.set_brightness(brightness)
        assert device.get_color_base() == selected
        restored = ElkState()
        restored.restore(rgb_color=device.get_color_base(), brightness=brightness)
        assert restored.rgb_color_base == selected
    assert strip.writes[-1] == color_frame(*selected)


async def test_rgb_dimming_never_turns_a_lit_color_black(
    strip: FakeStrip, make_device: DeviceFactory
) -> None:
    device = make_device(brightness_mode=BrightnessMode.RGB)
    await device.set_color((80, 0, 0), is_base_color=True)
    await device.set_brightness(3)

    assert strip.writes[-1] == color_frame(1, 0, 0)
    assert device.state.rgb_color == (1, 0, 0)
    assert device.state.rgb_color_base == (80, 0, 0)


async def test_brightness_mode_follows_the_capabilities(
    strip: FakeStrip, make_device: DeviceFactory
) -> None:
    # No native brightness command: automatic mode dims the colour.
    device = make_device(forced_model="RGB-WHITE")
    await device.set_brightness(128)
    assert strip.writes == [bytes([2, 128, 128, 128])]

    await device.apply_brightness_mode(BrightnessMode.NATIVE)
    await device.apply_brightness_mode(BrightnessMode.NATIVE)
    assert device.brightness_mode is BrightnessMode.NATIVE
    with pytest.raises(UnsupportedCommandError) as error:
        await device.set_brightness(128)
    assert error.value.translation_key == "brightness_not_supported"


@pytest.mark.parametrize("name", ["XSL-1", "LED LIGHT STRIP"])
@pytest.mark.parametrize(
    ("method", "args", "key"),
    [
        ("set_white", (50,), "white_not_supported"),
        ("set_color_temp_kelvin", (3000, 50), "color_temp_not_supported"),
        ("set_color", ((128, 64, 32),), "rgb_color_not_supported"),
        ("set_brightness", (50,), "brightness_not_supported"),
        ("set_effect", (37,), "effect_value_not_supported"),
    ],
)
async def test_unsupported_controls_do_not_leave_music_mode_or_write(
    strip: FakeStrip,
    make_device: DeviceFactory,
    name: str,
    method: str,
    args: tuple[Any, ...],
    key: str,
) -> None:
    device = make_device(name)
    device.state.restore(mic_enabled=True)

    with pytest.raises(UnsupportedCommandError) as error:
        await getattr(device, method)(*args)

    assert error.value.translation_key == key
    assert strip.attempts == []
    assert device.state.mic_enabled is True


# Effect speed


@pytest.mark.parametrize("value", [0, 50, 100, 100.0])
async def test_a_valid_speed_is_sent_unchanged(
    strip: FakeStrip, make_device: DeviceFactory, value: float
) -> None:
    device = make_device()
    await device.set_effect_speed(value)
    assert strip.writes == [speed_frame(int(value))]
    assert device.state.effect_speed == value


@pytest.mark.parametrize("value", [-1, 101, 183, 255, 25.5, float("nan"), float("inf"), True, "50"])
async def test_an_invalid_speed_fails_before_any_traffic(
    strip: FakeStrip, make_device: DeviceFactory, value: Any
) -> None:
    device = make_device()
    with pytest.raises(UnsupportedCommandError) as error:
        await device.set_effect_speed(value)
    assert error.value.translation_key == "effect_speed_out_of_range"
    assert strip.connects == []
    assert device.state.effect_speed == 50


async def test_a_failed_speed_write_keeps_the_previous_value(
    strip: FakeStrip, make_device: DeviceFactory
) -> None:
    device = make_device()
    strip.write_errors = [BleakError("lost")] * 3
    with pytest.raises(NotConnectedError):
        await device.set_effect_speed(80)
    assert device.state.effect_speed == 50


async def test_a_wider_model_range_is_used_for_commands_and_restores(
    strip: FakeStrip, make_device: DeviceFactory
) -> None:
    # Synthetic range: this tests the extension point, not a real strip.
    model = build_model({"ELK-BLEDOM": {"effect_speed_range": {"min": 60, "max": 183}}})
    device = make_device(model=model)

    await device.set_effect_speed(183)
    assert strip.writes == [speed_frame(183)]
    device.restore_effect_speed(255, from_number=True)
    assert device.state.effect_speed == 183
    device.restore_effect_speed(50)
    assert device.state.effect_speed == 183


@pytest.mark.parametrize("number_first", [False, True])
async def test_the_speed_of_the_number_wins_over_the_light(
    strip: FakeStrip, make_device: DeviceFactory, number_first: bool
) -> None:
    device = make_device()
    records = [(20, False), (80, True)]
    for value, from_number in reversed(records) if number_first else records:
        device.restore_effect_speed(value, from_number=from_number)
    assert device.state.effect_speed == 80
    assert strip.connects == []


@pytest.mark.parametrize("value", ["unavailable", None, "nan", "inf", True])
async def test_an_unusable_stored_speed_is_ignored(make_device: DeviceFactory, value: Any) -> None:
    device = make_device()
    device.restore_effect_speed(value, from_number=True)
    assert device.state.effect_speed == 50


@pytest.mark.parametrize(("low", "high"), [(-1, 100), (0, 256), (101, 100), (0, True)])
def test_speed_limits_must_be_ordered_bytes(low: int, high: int) -> None:
    with pytest.raises(ValueError, match="ordered integer bytes"):
        EffectSpeedLimits(low, high)


# Microphone


async def test_microphone_commands(strip: FakeStrip, make_device: DeviceFactory) -> None:
    device = make_device()
    pushes: list[bool] = []
    device.register_callback(lambda: pushes.append(device.state.mic_enabled))

    await device.enable_mic()
    assert device.state.mic_enabled is True
    await device.disable_mic()
    assert device.state.mic_enabled is False
    assert pushes[:2] == [True, False]
    await device.set_mic_sensitivity(30)
    assert device.state.mic_sensitivity == 30
    assert strip.writes == [MIC_ON, MIC_OFF, bytes.fromhex("7e04061effffff00ef")]

    for value in (-1, 101):
        with pytest.raises(UnsupportedCommandError) as error:
            await device.set_mic_sensitivity(value)
        assert error.value.translation_key == "mic_sensitivity_out_of_range"


@pytest.mark.parametrize(
    ("name", "extended", "value", "sent"),
    [
        ("ELK-BLEDOM", False, 0x87, 0x83),
        ("ELK-BLEDOM", False, 0x00, 0x80),
        ("MELK-OA10", True, 0x87, 0x87),
        ("MELK-OA10", True, 0xFF, 0x87),
    ],
)
async def test_microphone_effects_are_limited_to_the_strip(
    strip: FakeStrip,
    make_device: DeviceFactory,
    name: str,
    extended: bool,
    value: int,
    sent: int,
) -> None:
    device = make_device(name)
    await device.set_mic_effect(value)
    assert device.mic_effect_extended is extended
    assert strip.writes[-1] == bytes([0x7E, 0x05, 0x03, sent, 0x04, 0xFF, 0xFF, 0x00, 0xEF])
    assert device.state.mic_effect == sent
    assert device.state.mic_enabled is True


# Clock, timers and query


@pytest.mark.parametrize(
    ("moment", "weekday"),
    [("2026-12-27 10:20:30+00:00", 0), ("2026-12-26 10:20:30+00:00", 6)],
)
async def test_the_clock_uses_local_time_and_a_sunday_based_weekday(
    hass: HomeAssistant,
    strip: FakeStrip,
    make_device: DeviceFactory,
    freezer: FrozenDateTimeFactory,
    moment: str,
    weekday: int,
) -> None:
    await hass.config.async_set_time_zone("Europe/Berlin")
    device = make_device()
    freezer.move_to(moment)
    await device.sync_time()
    await device.custom_time(1, 2, 3, 4)
    assert strip.writes == [
        bytes([0x7E, 0x07, 0x83, 11, 20, 30, weekday, 0xFF, 0xEF]),
        bytes([0x7E, 0x07, 0x83, 1, 2, 3, 4, 0xFF, 0xEF]),
    ]


async def test_timers(strip: FakeStrip, make_device: DeviceFactory) -> None:
    device = make_device()
    await device.set_scheduler_on(0x11, 7, 30, True)
    await device.set_scheduler_off(0x7F, 23, 5, False)
    assert strip.writes == [
        bytes([0x7E, 0x08, 0x82, 7, 30, 0x00, 0x00, 0x91, 0xEF]),
        bytes([0x7E, 0x08, 0x82, 23, 5, 0x00, 0x01, 0x7F, 0xEF]),
    ]


async def test_the_state_query_is_optional(strip: FakeStrip, make_device: DeviceFactory) -> None:
    device = make_device()
    await device.query_state()
    assert strip.connects == []

    await device.update()
    await device.query_state()
    assert strip.writes == [bytes.fromhex("7e0001fa00000000ef")]

    strip.write_errors = [BleakError("lost")]
    await device.query_state()
    assert len(strip.attempts) == 2

    without_query = make_device("MELK-OA21")
    await without_query.update()
    strip.clear()
    await without_query.query_state()
    assert strip.attempts == []


# State cache


def test_restore_limits_values() -> None:
    state = ElkState()
    state.restore(
        is_on=True,
        brightness=300,
        effect_speed=255,
        rgb_color=(-1, 100, 999),
        color_temp_kelvin=99999,
    )
    assert state.is_on is True
    assert state.brightness == 255
    assert state.effect_speed == 100
    assert state.rgb_color == state.rgb_color_base == (0, 100, 255)
    assert state.color_temp_kelvin == 40000


def test_restore_ignores_missing_and_unusable_values() -> None:
    state = ElkState()
    state.restore(is_on=None, brightness=None, color_temp_kelvin=None, effect_speed=None)
    state.restore(
        brightness="bright", rgb_color=(1, 2), color_temp_kelvin=[], effect_speed="unknown"
    )
    assert state == ElkState()

    state.restore(rgb_color=(1, 2, 3), couple_base=False)
    assert state.rgb_color == (1, 2, 3)
    assert state.rgb_color_base == (255, 255, 255)


async def test_identify_flashes_and_leaves_the_strip_off(
    strip: FakeStrip, make_device: DeviceFactory
) -> None:
    """The setup flow uses this to show which strip is about to be named."""
    device = make_device()
    events: list[bool | None] = []
    device.register_callback(lambda: events.append(device.state.is_on))

    await device.identify()

    assert strip.writes == [ON, OFF] * 3
    assert device.state.is_on is False
    # One state push for the whole sequence, not one per flash.
    assert events == [False]
    assert len(strip.clients) == 1
