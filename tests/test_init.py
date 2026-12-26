"""Setup, unload, removal and availability of a config entry."""

from typing import Any
from unittest.mock import patch

import pytest
from bleak.exc import BleakError
from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, STATE_OFF, STATE_ON, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant.common import MockConfigEntry

from custom_components.elkbledomrite import bluetooth
from custom_components.elkbledomrite.const import CONF_DELAY, DOMAIN

from .common import (
    ADDRESS,
    BRIGHTNESS_MODE,
    EFFECT_SPEED,
    LIGHT,
    NAME,
    ON,
    FakeStrip,
    advertise,
    call,
    device_of,
    lose_advertisements,
    mock_entry,
    pass_time,
    settle,
    setup_entry,
)


def state_of(hass: HomeAssistant, entity_id: str = LIGHT) -> str:
    """Return the state of an entity."""
    state = hass.states.get(entity_id)
    assert state is not None
    return state.state


# Setup


async def test_setup_and_unload(hass: HomeAssistant, strip: FakeStrip) -> None:
    entry = await setup_entry(hass)
    assert entry.state is ConfigEntryState.LOADED
    assert len(strip.connects) == 1
    assert len(strip.open_clients) == 1

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert strip.open_clients == []
    assert state_of(hass) == STATE_UNAVAILABLE


async def test_setup_waits_for_a_strip_that_is_not_in_range(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    entry = mock_entry()
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert entry.error_reason_translation_key == "device_unreachable"
    assert entry.error_reason_translation_placeholders is not None
    assert entry.error_reason_translation_placeholders["address"] == ADDRESS
    assert entry.error_reason_translation_placeholders["reason"]
    assert strip.connects == []

    # Seeing the strip again reloads the waiting entry at once.
    advertise(hass)
    await settle(hass)
    assert entry.state is ConfigEntryState.LOADED


@pytest.mark.parametrize("problem", ["no_slot", "no_characteristic", "link_lost_in_login"])
async def test_entities_are_added_only_after_a_proven_connection(
    hass: HomeAssistant, strip: FakeStrip, problem: str
) -> None:
    name = NAME
    if problem == "no_slot":
        strip.connect_errors = [BleakError("no free connection slot")] * 3
    elif problem == "no_characteristic":
        strip.write_uuid = None
    else:
        name = "MELK-OA10"
        strip.write_errors = [BleakError("link lost")] * 3

    entry = await setup_entry(hass, name)

    assert entry.state is ConfigEntryState.SETUP_RETRY
    # A strip that answers but does not fit the model is not "out of range".
    assert entry.error_reason_translation_key == (
        "characteristic_missing" if problem == "no_characteristic" else "device_unreachable"
    )
    assert hass.states.get(LIGHT) is None
    # A strip accepts one connection. A leaked one would block every retry.
    assert strip.open_clients == []


async def test_a_failing_platform_setup_closes_the_connection(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    with patch.object(
        hass.config_entries,
        "async_forward_entry_setups",
        side_effect=RuntimeError("platform failed"),
    ):
        entry = await setup_entry(hass)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert len(strip.connects) == 1
    assert strip.open_clients == []


async def test_a_reload_connects_again_after_closing_the_old_link(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    entry = await setup_entry(hass)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert len(strip.connects) == 2
    assert len(strip.open_clients) == 1
    assert strip.client.is_connected is True


async def test_unload_finishes_when_the_link_will_not_close(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    entry = await setup_entry(hass)
    strip.disconnect_error = BleakError("proxy went away")
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED


async def test_stopping_home_assistant_closes_the_connection(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    await setup_entry(hass)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    assert strip.open_clients == []


async def test_a_removed_strip_is_discovered_again(hass: HomeAssistant, strip: FakeStrip) -> None:
    entry = await setup_entry(hass)
    assert hass.config_entries.flow.async_progress_by_handler(DOMAIN) == []

    with patch.object(
        bluetooth, "async_rediscover_address", wraps=bluetooth.async_rediscover_address
    ) as rediscover:
        await hass.config_entries.async_remove(entry.entry_id)
        await settle(hass)

    rediscover.assert_called_once_with(hass, ADDRESS)
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [flow["context"]["unique_id"] for flow in flows] == [ADDRESS]


async def test_the_idle_delay_comes_from_the_options(hass: HomeAssistant, strip: FakeStrip) -> None:
    entry = await setup_entry(hass, options={CONF_DELAY: 5})
    await pass_time(hass, 6)
    assert strip.open_clients == []
    assert entry.state is ConfigEntryState.LOADED
    assert state_of(hass) == STATE_OFF

    await call(hass, "light.turn_on", LIGHT)
    assert strip.writes == [ON]
    assert len(strip.connects) == 2


# Availability


async def test_availability_follows_the_advertisements(
    hass: HomeAssistant, strip: FakeStrip, caplog: pytest.LogCaptureFixture
) -> None:
    await setup_entry(hass, options={CONF_DELAY: 5})
    await pass_time(hass, 6)

    await lose_advertisements(hass)
    await lose_advertisements(hass)
    for entity_id in (LIGHT, EFFECT_SPEED, BRIGHTNESS_MODE):
        assert state_of(hass, entity_id) == STATE_UNAVAILABLE

    advertise(hass)
    advertise(hass, manufacturer_data={1: b"changed"})
    await hass.async_block_till_done()
    assert state_of(hass) == STATE_OFF
    assert state_of(hass, EFFECT_SPEED) == "50"

    messages = [
        record.getMessage()
        for record in caplog.records
        if record.name.startswith("custom_components.elkbledomrite") and record.levelname == "INFO"
    ]
    assert messages == ["ELK-BLEDOM is unavailable", "ELK-BLEDOM is available again"]


async def test_a_connected_strip_may_stop_advertising(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    await setup_entry(hass)
    await lose_advertisements(hass)
    assert state_of(hass) == STATE_OFF

    strip.client.close()
    await hass.async_block_till_done()
    assert state_of(hass) == STATE_UNAVAILABLE

    advertise(hass)
    await settle(hass)
    assert state_of(hass) == STATE_OFF


async def test_a_failed_command_keeps_a_reachable_strip_available(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    await setup_entry(hass)
    strip.write_errors = [BleakError("lost")] * 3
    with pytest.raises(HomeAssistantError) as error:
        await call(hass, "light.turn_on", LIGHT)
    assert error.value.translation_domain == DOMAIN
    assert error.value.translation_key == "communication_failed"
    assert state_of(hass) == STATE_OFF

    await call(hass, "light.turn_on", LIGHT)
    assert state_of(hass) == STATE_ON


async def test_a_failed_command_without_a_path_marks_the_strip_unavailable(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    await setup_entry(hass)
    await lose_advertisements(hass)
    strip.write_errors = [BleakError("lost")] * 3
    with pytest.raises(HomeAssistantError):
        await call(hass, "light.turn_on", LIGHT)
    await hass.async_block_till_done()
    assert state_of(hass) == STATE_UNAVAILABLE


async def test_advertisements_update_the_signal_strength(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    entry = await setup_entry(hass)
    advertise(hass, rssi=-42, manufacturer_data={1: b"new"})
    assert device_of(entry).rssi == -42


async def test_a_second_shutdown_closes_a_link_whose_first_disconnect_failed(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    """Home Assistant shuts the coordinator down twice on unload; both must try."""
    entry = await setup_entry(hass)
    coordinator = entry.runtime_data
    strip.disconnect_error = BleakError("proxy timeout")
    await coordinator.async_shutdown()
    assert len(strip.open_clients) == 1

    strip.disconnect_error = None
    await coordinator.async_shutdown()
    assert strip.open_clients == []


# The same strip in the original ElkBLEDOM integration


def original_entry(**kwargs: Any) -> MockConfigEntry:
    """Return an entry of the original integration for the same strip."""
    return MockConfigEntry(
        domain="elkbledom",
        title="Old strip",
        unique_id="aa:bb:cc:dd:ee:01",
        data={"mac": "aa:bb:cc:dd:ee:01", "name": "Old strip"},
        **kwargs,
    )


def conflict_issue(hass: HomeAssistant, entry: MockConfigEntry) -> ir.IssueEntry | None:
    """Return the repair that explains why a strip does not start."""
    return ir.async_get(hass).async_get_issue(DOMAIN, f"original_conflict_{entry.entry_id}")


async def test_a_strip_of_the_original_integration_is_not_started(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    """A strip accepts one connection, so two integrations must not share it."""
    original_entry().add_to_hass(hass)

    entry = await setup_entry(hass)

    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert strip.connects == []
    issue = conflict_issue(hass, entry)
    assert issue is not None
    assert issue.translation_placeholders == {"name": entry.title}
    assert issue.severity is ir.IssueSeverity.ERROR


async def test_the_strip_starts_once_it_is_gone_from_the_original(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    original = original_entry()
    original.add_to_hass(hass)
    entry = await setup_entry(hass)
    assert entry.state is ConfigEntryState.SETUP_ERROR

    await hass.config_entries.async_remove(original.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert conflict_issue(hass, entry) is None
    assert len(strip.open_clients) == 1


async def test_adding_the_strip_to_the_original_stops_it_here(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    entry = await setup_entry(hass)
    assert entry.state is ConfigEntryState.LOADED

    await hass.config_entries.async_add(original_entry())
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert strip.open_clients == []
    assert conflict_issue(hass, entry) is not None


async def test_other_strips_of_the_original_integration_do_not_matter(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    other = MockConfigEntry(
        domain="elkbledom", unique_id="aa:bb:cc:dd:ee:99", data={"mac": "aa:bb:cc:dd:ee:99"}
    )
    other.add_to_hass(hass)
    original_entry(disabled_by=ConfigEntryDisabler.USER).add_to_hass(hass)

    entry = await setup_entry(hass)
    assert entry.state is ConfigEntryState.LOADED

    await hass.config_entries.async_remove(other.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert len(strip.connects) == 1
