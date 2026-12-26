"""The integration's own actions."""

from datetime import UTC, datetime
from typing import Any
from unittest.mock import patch

import probatio
import pytest
from homeassistant.auth.models import User
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import Unauthorized
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util.yaml import load_yaml_dict
from pytest_homeassistant.common import MockUser

import custom_components.elkbledomrite as integration
from custom_components.elkbledomrite.const import DOMAIN, SCHEDULE_DAYS
from custom_components.elkbledomrite.services import SERVICES, async_setup_services

from .common import (
    COMPONENT,
    EFFECT_SPEED,
    LIGHT,
    OFF,
    ON,
    FakeStrip,
    brightness_frame,
    call,
    color_frame,
    color_temp_frame,
    lose_advertisements,
    setup_entry,
)

SECOND_ADDRESS = "AA:BB:CC:DD:EE:02"
RGB: dict[str, Any] = {"r": 10, "g": 20, "b": 30}
TIMER: dict[str, Any] = {"hour": 7, "minute": 30}
ACTION_DATA: dict[str, dict[str, Any]] = {
    "set_random_color": {},
    "set_rgb_color": RGB,
    "sync_time": {},
    "schedule_on": TIMER,
    "schedule_off": TIMER,
}


def timer_frame(days: int, *, off: bool) -> bytes:
    """Return the timer frame for 07:30."""
    return bytes([0x7E, 0x08, 0x82, 7, 30, 0x00, int(off), days, 0xEF])


async def test_the_actions_are_registered_once(hass: HomeAssistant, strip: FakeStrip) -> None:
    with patch.object(integration, "async_setup_services", wraps=async_setup_services) as register:
        assert await async_setup_component(hass, DOMAIN, {})
        assert set(hass.services.async_services()[DOMAIN]) == set(ACTION_DATA)
        entry = await setup_entry(hass)
        await setup_entry(hass, address=SECOND_ADDRESS, title="Porch")
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
    register.assert_called_once()

    # An automation can be checked even while no strip is loaded.
    for loaded in hass.config_entries.async_entries(DOMAIN):
        await hass.config_entries.async_unload(loaded.entry_id)
    assert set(hass.services.async_services()[DOMAIN]) == set(ACTION_DATA)


# Colours


async def test_set_rgb_color(hass: HomeAssistant, strip: FakeStrip) -> None:
    await setup_entry(hass)
    await call(hass, f"{DOMAIN}.set_rgb_color", LIGHT, **RGB)
    await call(hass, f"{DOMAIN}.set_rgb_color", LIGHT, **RGB, brightness=128)
    assert strip.writes == [
        ON,
        color_frame(10, 20, 30),
        brightness_frame(100),
        ON,
        color_frame(10, 20, 30),
        brightness_frame(50),
    ]
    state = hass.states.get(LIGHT)
    assert state is not None
    assert state.attributes["rgb_color"] == (10, 20, 30)


async def test_set_random_color(hass: HomeAssistant, strip: FakeStrip) -> None:
    await setup_entry(hass)
    with patch(
        "custom_components.elkbledomrite.light.random.randint", side_effect=[1, 2, 3]
    ) as randint:
        await call(hass, f"{DOMAIN}.set_random_color", LIGHT, brightness=128)
    assert [args.args for args in randint.call_args_list] == [(0, 255)] * 3
    assert strip.writes == [ON, color_frame(1, 2, 3), brightness_frame(50)]


@pytest.mark.parametrize("action", ["set_rgb_color", "set_random_color"])
async def test_a_color_with_brightness_zero_turns_the_light_off(
    hass: HomeAssistant, strip: FakeStrip, action: str
) -> None:
    await setup_entry(hass)
    await call(hass, f"{DOMAIN}.{action}", LIGHT, **ACTION_DATA[action], brightness=0)
    assert strip.writes == [OFF]


async def test_a_color_is_converted_for_a_light_without_rgb(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    await setup_entry(hass, "ELK-BTCW")
    await call(hass, f"{DOMAIN}.set_rgb_color", LIGHT, r=255, g=180, b=107, brightness=128)
    sent = list(strip.writes)
    strip.clear()

    # Exactly what Home Assistant's own action does with the same colour.
    await call(hass, "light.turn_on", LIGHT, rgb_color=[255, 180, 107], brightness=128)
    assert sent == strip.writes
    assert len(sent) == 3
    assert sent[0] == ON
    assert sent[1][:4] == color_temp_frame(0, 0)[:4]


# Clock and timers


async def test_sync_time(hass: HomeAssistant, strip: FakeStrip) -> None:
    await setup_entry(hass)
    sunday = datetime(2026, 12, 27, 10, 20, 30, tzinfo=UTC)
    with patch("custom_components.elkbledomrite.device.dt_util.now", return_value=sunday):
        await call(hass, f"{DOMAIN}.sync_time", LIGHT)
    assert strip.writes == [bytes([0x7E, 0x07, 0x83, 10, 20, 30, 0, 0xFF, 0xEF])]


@pytest.mark.parametrize(("action", "off"), [("schedule_on", False), ("schedule_off", True)])
@pytest.mark.parametrize(
    ("data", "days"),
    [
        ({}, 0xFF),
        ({"days": "monday"}, 0x81),
        ({"days": ["monday", "friday"]}, 0x91),
        ({"days": ["week_days"]}, 0x9F),
        ({"days": ["weekend_days"], "enabled": False}, 0x60),
    ],
)
async def test_timers(
    hass: HomeAssistant,
    strip: FakeStrip,
    action: str,
    off: bool,
    data: dict[str, Any],
    days: int,
) -> None:
    await setup_entry(hass)
    await call(hass, f"{DOMAIN}.{action}", LIGHT, **TIMER, **data)
    assert strip.writes == [timer_frame(days, off=off)]


# Validation


@pytest.mark.parametrize(
    ("action", "data"),
    [
        ("set_rgb_color", {"r": 1, "g": 2}),
        ("set_rgb_color", {**RGB, "r": 256}),
        ("set_rgb_color", {**RGB, "brightness": -1}),
        ("set_random_color", {"brightness": 256}),
        ("schedule_on", {"hour": 7}),
        ("schedule_on", {**TIMER, "hour": 24}),
        ("schedule_off", {**TIMER, "minute": 60}),
        ("schedule_off", {**TIMER, "days": []}),
        ("schedule_on", {**TIMER, "days": ["someday"]}),
        ("sync_time", {"hour": 7}),
    ],
)
async def test_invalid_data_is_refused(
    hass: HomeAssistant, strip: FakeStrip, action: str, data: dict[str, Any]
) -> None:
    await setup_entry(hass)
    with pytest.raises(probatio.Invalid):
        await call(hass, f"{DOMAIN}.{action}", LIGHT, **data)
    assert strip.attempts == []


# Targets


@pytest.mark.parametrize("action", ACTION_DATA)
async def test_only_lights_of_this_integration_are_targets(
    hass: HomeAssistant, strip: FakeStrip, action: str
) -> None:
    await setup_entry(hass)
    hass.states.async_set("light.other", "off")
    data = ACTION_DATA[action]
    await call(hass, f"{DOMAIN}.{action}", [EFFECT_SPEED, "light.other"], **data)
    assert strip.attempts == []
    await call(hass, f"{DOMAIN}.{action}", LIGHT, **data)
    assert strip.attempts != []


async def test_a_device_and_several_lights_are_targets(
    hass: HomeAssistant, strip: FakeStrip, entity_registry: er.EntityRegistry
) -> None:
    await setup_entry(hass)
    await setup_entry(hass, address=SECOND_ADDRESS, title="Porch")
    registered = entity_registry.async_get(LIGHT)
    assert registered is not None

    await hass.services.async_call(
        DOMAIN, "schedule_on", TIMER, blocking=True, target={"device_id": registered.device_id}
    )
    assert strip.writes == [timer_frame(0xFF, off=False)]

    strip.clear()
    await call(hass, f"{DOMAIN}.schedule_on", [LIGHT, "light.porch"], **TIMER)
    assert strip.writes == [timer_frame(0xFF, off=False)] * 2


async def test_an_unavailable_light_is_skipped(hass: HomeAssistant, strip: FakeStrip) -> None:
    await setup_entry(hass)
    await lose_advertisements(hass)
    strip.client.close()
    await hass.async_block_till_done()
    await call(hass, f"{DOMAIN}.sync_time", LIGHT)
    assert strip.attempts == []


@pytest.mark.parametrize("action", ACTION_DATA)
async def test_the_permissions_of_the_caller_apply(
    hass: HomeAssistant, strip: FakeStrip, hass_read_only_user: User, action: str
) -> None:
    await setup_entry(hass)

    async def run(user: User) -> None:
        await hass.services.async_call(
            DOMAIN,
            action,
            ACTION_DATA[action],
            blocking=True,
            target={"entity_id": LIGHT},
            context=Context(user_id=user.id),
        )

    with pytest.raises(Unauthorized):
        await run(hass_read_only_user)
    assert strip.attempts == []

    owner = MockUser(is_owner=True).add_to_hass(hass)
    await run(owner)
    assert strip.attempts != []


# Descriptions


def test_the_descriptions_match_the_schemas() -> None:
    descriptions = load_yaml_dict(str(COMPONENT / "services.yaml"))
    schemas = {str(name): schema or {} for name, schema, _func in SERVICES}
    assert set(descriptions) == set(schemas) == set(ACTION_DATA)

    for name, schema in schemas.items():
        description = descriptions[name]
        assert description["target"] == {"entity": {"integration": DOMAIN, "domain": "light"}}
        fields = description.get("fields", {})
        markers = {str(marker): marker for marker in schema}
        assert set(fields) == set(markers), name
        for field, marker in markers.items():
            shown = fields[field]
            required = isinstance(marker, probatio.Required)
            assert shown.get("required", False) is required, (name, field)
            if required:
                assert "default" not in shown
                validator_input = shown["example"]
            else:
                assert shown["default"] == marker.default(), (name, field)
                validator_input = shown["default"]
            probatio.Schema(schema[marker])(validator_input)
            if limits := shown["selector"].get("number"):
                validate = probatio.Schema(schema[marker])
                validate(limits["min"])
                validate(limits["max"])
                for outside in (limits["min"] - 1, limits["max"] + 1):
                    with pytest.raises(probatio.Invalid):
                        validate(outside)
        if "days" in fields:
            assert fields["days"]["selector"]["select"]["options"] == list(SCHEDULE_DAYS)
