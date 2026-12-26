"""Config, reconfigure and options flows."""

import asyncio
from typing import Any
from unittest.mock import patch

import pytest
from bleak.exc import BleakError
from homeassistant.config_entries import (
    SOURCE_BLUETOOTH,
    SOURCE_IGNORE,
    SOURCE_USER,
    ConfigEntryDisabler,
    ConfigEntryState,
    ConfigFlowResult,
)
from homeassistant.const import CONF_ADDRESS, CONF_MODEL, CONF_NAME
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from pytest_homeassistant.common import MockConfigEntry

from custom_components.elkbledomrite import config_flow
from custom_components.elkbledomrite.const import (
    CONF_BRIGHTNESS_MODE,
    CONF_DELAY,
    CONF_EFFECTS_CLASS,
    CONF_RESET,
    DOMAIN,
)

from .common import (
    ADDRESS,
    LIGHT,
    OFF,
    ON,
    FakeStrip,
    advertise,
    call,
    device_of,
    mock_entry,
    service_info,
    settle,
    setup_entry,
)

# What the flow suggests as a name, from the Bluetooth name and the address.
TITLE = "ELK-BLEDOM (EE01)"
# The name the user gives the strip.
NAME = "Shelf"
# The strip shows itself before it is named: three off/on cycles, ending off.
FLASH = [ON, OFF] * 3
CORE_BLUETOOTH_ID = "12345678-1234-1234-1234-1234567890AB"
AUTOMATIC = {CONF_MODEL: "automatic", CONF_EFFECTS_CLASS: "automatic"}


async def start_user_flow(hass: HomeAssistant) -> ConfigFlowResult:
    """Start a flow by hand."""
    return await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})


async def submit(
    hass: HomeAssistant, result: ConfigFlowResult, data: dict[str, Any]
) -> ConfigFlowResult:
    """Submit the current form of a config flow."""
    result = await hass.config_entries.flow.async_configure(result["flow_id"], data)
    await hass.async_block_till_done()
    return result


async def discover(hass: HomeAssistant, name: str = "ELK-BLEDOM") -> ConfigFlowResult:
    """Let Home Assistant discover a strip and return the pending flow."""
    advertise(hass, name)
    await settle(hass)
    (flow,) = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert flow["context"]["title_placeholders"] == {"name": f"{name} (EE01)"}
    return await hass.config_entries.flow.async_configure(flow["flow_id"])


def assert_form(
    result: ConfigFlowResult, step_id: str, errors: dict[str, str] | None = None
) -> None:
    """Check that a form is shown."""
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == step_id
    assert (result["errors"] or {}) == (errors or {})


def defaults(result: ConfigFlowResult) -> dict[str, Any]:
    """Return the default value of every field that has one."""
    schema = result["data_schema"]
    assert schema is not None
    return {str(marker): marker.default() for marker in schema.schema if callable(marker.default)}


def suggested(result: ConfigFlowResult, key: str) -> Any:
    """Return the value a form suggests for a field."""
    schema = result["data_schema"]
    assert schema is not None
    marker = next(marker for marker in schema.schema if marker == key)
    return (marker.description or {}).get("suggested_value")


def settings(delay: float = 0, name: str = NAME, *, flash_again: bool = False) -> dict[str, Any]:
    """Return the input of the last step: the name and the connection timeout."""
    return {CONF_NAME: name, CONF_DELAY: delay, config_flow.CONF_FLASH_AGAIN: flash_again}


# Discovery


async def test_discovery(hass: HomeAssistant, strip: FakeStrip) -> None:
    result = await discover(hass)
    assert_form(result, "bluetooth_confirm")
    assert result["description_placeholders"] == {"name": TITLE}
    assert strip.connects == []

    result = await submit(hass, result, {})
    assert_form(result, "settings")
    assert defaults(result) == {CONF_DELAY: 20, config_flow.CONF_FLASH_AGAIN: False}
    assert suggested(result, CONF_NAME) == TITLE
    assert result["description_placeholders"] == {"flashes": "3"}
    # The connection was proven and closed again, and the strip flashed before
    # its name is asked for: many strips share one Bluetooth name.
    assert len(strip.clients) == 1
    assert strip.open_clients == []
    assert strip.writes == FLASH

    result = await submit(hass, result, settings(30))
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == NAME
    assert result["data"] == {CONF_ADDRESS: ADDRESS}
    assert result["options"] == {CONF_DELAY: 30}
    entry = result["result"]
    assert entry.unique_id == ADDRESS
    assert (entry.version, entry.minor_version) == (1, 1)
    assert entry.state is ConfigEntryState.LOADED


@pytest.mark.parametrize(
    ("name", "connectable", "reason"),
    [
        ("ELK-BLEDOM", False, "not_connectable"),
        ("DMRRBA-001", True, "not_supported"),
        ("ELK-OTHER", True, "not_supported"),
    ],
)
async def test_an_unusable_discovery_is_dropped(
    hass: HomeAssistant, strip: FakeStrip, name: str, connectable: bool, reason: str
) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_BLUETOOTH},
        data=service_info(name, connectable=connectable),
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == reason


async def test_a_configured_strip_is_not_discovered_again(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    await setup_entry(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=service_info()
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_a_second_discovery_of_the_same_strip_is_dropped(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    await discover(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=service_info()
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_in_progress"


# Connection proof


@pytest.mark.parametrize("step_id", ["bluetooth_confirm", "user", "manual"])
async def test_a_failed_connection_can_be_retried_from_every_form(
    hass: HomeAssistant, strip: FakeStrip, step_id: str
) -> None:
    result = await discover(hass)
    data: dict[str, Any] = {}
    if step_id != "bluetooth_confirm":
        result = await start_user_flow(hass)
        data = {CONF_ADDRESS: ADDRESS}
    if step_id == "manual":
        result = await submit(hass, result, {CONF_ADDRESS: "manual"})
        data |= AUTOMATIC
    strip.connect_errors = [BleakError("no slot")] * 3

    result = await submit(hass, result, data)
    assert_form(result, step_id, {"base": "cannot_connect"})
    assert strip.open_clients == []

    result = await submit(hass, result, data)
    assert_form(result, "settings")
    assert strip.open_clients == []


async def test_an_unexpected_error_is_shown_and_logged(
    hass: HomeAssistant, strip: FakeStrip, caplog: pytest.LogCaptureFixture
) -> None:
    result = await discover(hass)
    strip.notify_error = ValueError("a bug")

    result = await submit(hass, result, {})

    assert_form(result, "bluetooth_confirm", {"base": "unknown"})
    assert "Unexpected error while connecting" in caplog.text
    assert len(strip.clients) == 1
    assert strip.open_clients == []


async def test_a_strip_that_does_not_match_the_model_is_reported_as_such(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    result = await discover(hass)
    strip.write_uuid = "0000aaaa-0000-1000-8000-00805f9b34fb"

    result = await submit(hass, result, {})

    assert_form(result, "bluetooth_confirm", {"base": "unsupported_device"})
    assert len(strip.clients) == 1
    assert strip.open_clients == []


async def test_a_connection_that_takes_too_long_is_closed(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    result = await discover(hass, "MELK-OA10")
    strip.write_gate = asyncio.Event()  # The login never finishes.

    with patch.object(config_flow, "CONNECTION_TIMEOUT", 0.05):
        result = await submit(hass, result, {})

    assert_form(result, "bluetooth_confirm", {"base": "cannot_connect"})
    assert len(strip.clients) == 1
    assert strip.open_clients == []


async def test_a_strip_that_left_the_range_cannot_be_added(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    result = await start_user_flow(hass)
    data = {CONF_ADDRESS: ADDRESS, **AUTOMATIC}
    result = await submit(hass, result, data)
    assert_form(result, "manual", {"base": "cannot_connect"})
    assert strip.connects == []

    advertise(hass)
    await settle(hass)
    result = await submit(hass, result, data)
    assert_form(result, "settings")


# Picking a strip


async def test_picking_a_strip_with_a_pending_discovery(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    await discover(hass)
    # Neither an unsupported nor a configured strip is offered.
    advertise(hass, "ELK-OTHER", "AA:BB:CC:DD:EE:02")
    await setup_entry(hass, address="AA:BB:CC:DD:EE:03", title="Configured")

    result = await start_user_flow(hass)
    assert_form(result, "user")
    assert result["data_schema"] is not None
    options = result["data_schema"].schema[CONF_ADDRESS].config["options"]
    assert options == [
        {"value": ADDRESS, "label": TITLE},
        {"value": "manual", "label": "manual"},
    ]

    result = await submit(hass, result, {CONF_ADDRESS: ADDRESS})
    assert_form(result, "settings")
    result = await submit(hass, result, settings(0))
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == NAME
    assert result["data"] == {CONF_ADDRESS: ADDRESS}
    # Home Assistant closes the leftover discovery.
    assert hass.config_entries.flow.async_progress_by_handler(DOMAIN) == []


@pytest.mark.parametrize("step_id", ["user", "manual"])
async def test_a_strip_configured_meanwhile_is_refused(
    hass: HomeAssistant, strip: FakeStrip, step_id: str
) -> None:
    await discover(hass)
    result = await start_user_flow(hass)
    data: dict[str, Any] = {CONF_ADDRESS: ADDRESS}
    if step_id == "manual":
        result = await submit(hass, result, {CONF_ADDRESS: "manual"})
        data |= AUTOMATIC
    assert_form(result, step_id)
    mock_entry().add_to_hass(hass)

    result = await submit(hass, result, data)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_an_ignored_strip_can_be_added_by_hand(hass: HomeAssistant, strip: FakeStrip) -> None:
    await discover(hass)
    await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_IGNORE},
        data={"unique_id": ADDRESS, "title": TITLE},
    )
    assert hass.config_entries.flow.async_progress_by_handler(DOMAIN) == []

    result = await start_user_flow(hass)
    result = await submit(hass, result, {CONF_ADDRESS: ADDRESS})
    result = await submit(hass, result, settings(0))

    assert result["type"] is FlowResultType.CREATE_ENTRY
    (entry,) = hass.config_entries.async_entries(DOMAIN)
    assert entry.source == SOURCE_USER
    assert entry.state is ConfigEntryState.LOADED


# Typing an address


@pytest.mark.parametrize(
    ("typed", "address", "title"),
    [
        ("aa:bb:cc:dd:ee:01", ADDRESS, TITLE),
        ("AA-BB-CC-DD-EE-01", ADDRESS, TITLE),
        ("aabb.ccdd.ee01", ADDRESS, TITLE),
        (" AABBCCDDEE01 ", ADDRESS, TITLE),
        (CORE_BLUETOOTH_ID.lower(), CORE_BLUETOOTH_ID, "ELK-BLEDOM (90AB)"),
    ],
)
async def test_an_address_in_any_notation(
    hass: HomeAssistant, strip: FakeStrip, typed: str, address: str, title: str
) -> None:
    result = await start_user_flow(hass)
    assert_form(result, "manual")
    assert set(result["data_schema"].schema) == {CONF_ADDRESS, CONF_MODEL, CONF_EFFECTS_CLASS}
    advertise(hass, address=address)

    result = await submit(hass, result, {CONF_ADDRESS: typed, **AUTOMATIC})
    assert suggested(result, CONF_NAME) == title
    result = await submit(hass, result, settings(0))

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == NAME
    assert result["data"] == {CONF_ADDRESS: address}
    assert result["result"].unique_id == address
    assert result["result"].state is ConfigEntryState.LOADED


async def test_a_nameless_strip_is_titled_with_its_address(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    advertise(hass, ADDRESS)
    result = await start_user_flow(hass)
    assert_form(result, "manual")
    result = await submit(hass, result, {CONF_ADDRESS: ADDRESS, **AUTOMATIC})
    assert suggested(result, CONF_NAME) == ADDRESS
    result = await submit(hass, result, settings(0))
    assert result["title"] == NAME


@pytest.mark.parametrize("typed", ["kitchen", "AA:BB:CC:DD:EE", "AA:BB:CC:DD:EE:0G", ""])
async def test_an_invalid_address_can_be_corrected(
    hass: HomeAssistant, strip: FakeStrip, typed: str
) -> None:
    result = await start_user_flow(hass)
    result = await submit(hass, result, {CONF_ADDRESS: typed, **AUTOMATIC})
    assert_form(result, "manual", {CONF_ADDRESS: "invalid_address"})

    advertise(hass)
    result = await submit(hass, result, {CONF_ADDRESS: ADDRESS, **AUTOMATIC})
    assert_form(result, "settings")


async def test_a_fixed_model_and_effect_list(hass: HomeAssistant, strip: FakeStrip) -> None:
    result = await start_user_flow(hass)
    advertise(hass)
    result = await submit(
        hass,
        result,
        {
            CONF_ADDRESS: ADDRESS,
            CONF_MODEL: "ELK-BLEDOM#13",
            CONF_EFFECTS_CLASS: "EFFECTS_DMRRBA",
        },
    )
    result = await submit(hass, result, settings(0))

    assert result["data"] == {
        CONF_ADDRESS: ADDRESS,
        CONF_MODEL: "ELK-BLEDOM#13",
        CONF_EFFECTS_CLASS: "EFFECTS_DMRRBA",
    }
    assert result["result"].runtime_data.device.model_name == "ELK-BLEDOM#13"


@pytest.mark.parametrize(("typed", "stored"), [(0, 0), (45.0, 45), (86400, 86400)])
async def test_the_delay_is_stored_as_whole_seconds(
    hass: HomeAssistant, strip: FakeStrip, typed: float, stored: int
) -> None:
    result = await submit(hass, await discover(hass), {})
    result = await submit(hass, result, settings(typed))
    assert result["options"] == {CONF_DELAY: stored}
    assert isinstance(result["options"][CONF_DELAY], int)


@pytest.mark.parametrize("typed", [-1, 86401])
async def test_a_delay_out_of_range_is_refused(
    hass: HomeAssistant, strip: FakeStrip, typed: int
) -> None:
    # A negative number must not become 0, which means "never disconnect".
    result = await submit(hass, await discover(hass), {})
    with pytest.raises(InvalidData) as error:
        await submit(hass, result, settings(typed))
    assert set(error.value.schema_errors) == {CONF_DELAY}

    result = await submit(hass, result, settings(5))
    assert result["type"] is FlowResultType.CREATE_ENTRY


# Reconfigure


async def reconfigure(
    hass: HomeAssistant, entry: MockConfigEntry, data: dict[str, str]
) -> dict[str, Any]:
    """Submit the reconfigure form and return the defaults it showed."""
    result = await entry.start_reconfigure_flow(hass)
    assert_form(result, "reconfigure")
    shown = defaults(result)
    result = await submit(hass, result, data)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    return shown


async def test_reconfigure_sets_and_clears_the_overrides(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    entry = await setup_entry(hass, options={CONF_BRIGHTNESS_MODE: "rgb"})
    options = dict(entry.options)
    chosen = {CONF_MODEL: "ELK-BLEDDM", CONF_EFFECTS_CLASS: "EFFECTS_DMRRBA"}

    assert await reconfigure(hass, entry, chosen) == AUTOMATIC
    assert entry.data == {CONF_ADDRESS: ADDRESS, **chosen}
    assert entry.state is ConfigEntryState.LOADED
    assert device_of(entry).model_name == "ELK-BLEDDM"
    await call(hass, "light.turn_on", LIGHT, effect="breath")

    assert await reconfigure(hass, entry, AUTOMATIC) == chosen
    assert entry.data == {CONF_ADDRESS: ADDRESS}
    assert device_of(entry).model_name == "ELK-BLEDOM"
    assert entry.options == options
    assert len(strip.connects) == 3
    assert len(strip.open_clients) == 1


async def test_reconfigure_offers_automatic_for_a_model_that_is_gone(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    entry = await setup_entry(hass, model="ELK-GONE")
    assert await reconfigure(hass, entry, AUTOMATIC) == AUTOMATIC


# Options


async def test_options_reload_the_entry_and_keep_the_brightness_mode(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    entry = await setup_entry(hass, options={CONF_BRIGHTNESS_MODE: "rgb"})
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "init"
    assert defaults(result) == {CONF_RESET: False, CONF_DELAY: 0}

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_RESET: True, CONF_DELAY: 600}
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == {
        CONF_RESET: True,
        CONF_DELAY: 600,
        CONF_BRIGHTNESS_MODE: "rgb",
    }
    assert entry.state is ConfigEntryState.LOADED
    assert len(strip.connects) == 2
    assert device_of(entry).delay == 600
    assert entry.runtime_data.reset is True


# Naming the strip


async def test_the_strip_can_flash_again_before_it_is_named(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    result = await submit(hass, await discover(hass), {})
    assert strip.writes == FLASH

    result = await submit(hass, result, settings(45, "Desk", flash_again=True))
    assert_form(result, "settings")
    assert strip.writes == FLASH * 2
    assert strip.open_clients == []
    # What was typed is kept, and the switch is off again.
    assert suggested(result, CONF_NAME) == "Desk"
    assert suggested(result, CONF_DELAY) == 45
    assert suggested(result, config_flow.CONF_FLASH_AGAIN) is False

    result = await submit(hass, result, settings(45, "Desk"))
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Desk"
    assert strip.writes == FLASH * 2


async def test_a_failed_second_flash_is_reported(hass: HomeAssistant, strip: FakeStrip) -> None:
    result = await submit(hass, await discover(hass), {})
    strip.connect_errors = [BleakError("out of range")] * 3

    result = await submit(hass, result, settings(flash_again=True))
    assert_form(result, "settings", {"base": "cannot_connect"})

    result = await submit(hass, result, settings())
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_a_name_is_required_and_trimmed(hass: HomeAssistant, strip: FakeStrip) -> None:
    result = await submit(hass, await discover(hass), {})

    result = await submit(hass, result, settings(name="   "))
    assert_form(result, "settings", {CONF_NAME: "name_required"})

    result = await submit(hass, result, settings(name="  Hallway  "))
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Hallway"
    # The name is the device name, so strips with one Bluetooth name stay apart.
    assert hass.states.get("light.hallway") is not None


# The original ElkBLEDOM integration


def original_entry(hass: HomeAssistant, **kwargs: Any) -> MockConfigEntry:
    """Add the same strip as an entry of the original integration."""
    entry = MockConfigEntry(
        domain="elkbledom",
        title="Old strip",
        unique_id="aa:bb:cc:dd:ee:01",
        data={"mac": "aa:bb:cc:dd:ee:01", "name": "Old strip"},
        **kwargs,
    )
    entry.add_to_hass(hass)
    return entry


async def test_a_strip_of_the_original_integration_is_not_discovered(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    original_entry(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=service_info()
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "configured_in_original"
    assert strip.connects == []


async def test_a_strip_of_the_original_integration_is_not_offered_or_accepted(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    original_entry(hass)
    advertise(hass)
    await settle(hass)

    # It is the only strip nearby, so the picker has nothing to offer.
    result = await start_user_flow(hass)
    assert_form(result, "manual")

    result = await submit(hass, result, {CONF_ADDRESS: ADDRESS, **AUTOMATIC})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "configured_in_original"
    assert strip.connects == []


async def test_a_strip_added_to_the_original_while_picking_is_refused(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    advertise(hass)
    await settle(hass)
    result = await start_user_flow(hass)
    assert_form(result, "user")
    original_entry(hass)

    result = await submit(hass, result, {CONF_ADDRESS: ADDRESS})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "configured_in_original"


@pytest.mark.parametrize(
    "kwargs", [{"source": SOURCE_IGNORE}, {"disabled_by": ConfigEntryDisabler.USER}]
)
async def test_an_inactive_entry_of_the_original_does_not_block(
    hass: HomeAssistant, strip: FakeStrip, kwargs: dict[str, Any]
) -> None:
    original_entry(hass, **kwargs)
    result = await submit(hass, await discover(hass), {})
    assert_form(result, "settings")
