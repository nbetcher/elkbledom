"""Diagnostics never expose what identifies the strip or its owner."""

import json

from homeassistant.components.bluetooth import async_ble_device_from_address
from homeassistant.core import HomeAssistant
from pytest_homeassistant.components.diagnostics import get_diagnostics_for_config_entry
from pytest_homeassistant.typing import ClientSessionGenerator

from custom_components.elkbledomrite.const import CONF_BRIGHTNESS_MODE

from .common import ADDRESS, LIGHT, FakeStrip, advertise, call, mock_entry, settle, setup_entry

PRIVATE_TITLE = "Private room"


def assert_private(diagnostics: object) -> None:
    """Check that no identifier is left."""
    text = json.dumps(diagnostics).lower()
    assert ADDRESS.lower() not in text
    assert "private" not in text


async def test_diagnostics_of_a_loaded_entry(
    hass: HomeAssistant, strip: FakeStrip, hass_client: ClientSessionGenerator
) -> None:
    # This title keeps the entity ID of the shared constants out of the way.
    entry = await setup_entry(
        hass,
        model="ELK-BLEDOM",
        title=PRIVATE_TITLE,
        options={CONF_BRIGHTNESS_MODE: "rgb"},
    )
    # The changed advertisement also records a discovery key with the address.
    advertise(hass, rssi=-42, manufacturer_data={1: b"new"})
    await settle(hass)
    await call(
        hass,
        "light.turn_on",
        LIGHT.replace("kitchen", "private_room"),
        rgb_color=[1, 2, 3],
        brightness=128,
    )

    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    assert_private(diagnostics)
    assert diagnostics["entry"]["data"] == {"address": "**REDACTED**", "model": "ELK-BLEDOM"}
    assert diagnostics["entry"]["options"] == {"delay": 0, "brightness_mode": "rgb"}
    assert diagnostics["entry"]["title"] == "**REDACTED**"
    assert diagnostics["entry"]["unique_id"] == "**REDACTED**"
    device = diagnostics["device"]
    state = device.pop("state")
    assert device == {
        "model_name": "ELK-BLEDOM",
        "connected": True,
        "available": True,
        "rssi": -42,
        "brightness_mode": "rgb",
    }
    assert state["is_on"] is True
    assert state["rgb_color_base"] == [1, 2, 3]
    assert state["brightness"] == 128
    assert diagnostics["coordinator"] == {"last_update_success": True}


async def test_diagnostics_of_an_entry_that_could_not_be_set_up(
    hass: HomeAssistant, strip: FakeStrip, hass_client: ClientSessionGenerator
) -> None:
    entry = mock_entry(title=PRIVATE_TITLE)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    assert async_ble_device_from_address(hass, ADDRESS) is None

    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    assert_private(diagnostics)
    assert set(diagnostics) == {"entry"}
