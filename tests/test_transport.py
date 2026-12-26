"""Connection, write path, availability and shutdown of one strip."""

import asyncio
import logging
from collections.abc import Callable

import pytest
from bleak.exc import BleakError
from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import BluetoothChange
from homeassistant.core import HomeAssistant

from custom_components.elkbledomrite import transport as transport_module
from custom_components.elkbledomrite.device import ElkDevice
from custom_components.elkbledomrite.exceptions import (
    CharacteristicMissingError,
    NotConnectedError,
    UnsupportedCommandError,
)

from .common import (
    ADDRESS,
    LOGIN,
    MIC_OFF,
    ON,
    READ_UUID,
    WRITE_UUID,
    FakeStrip,
    advertise,
    build_model,
    color_frame,
    lose_advertisements,
    pass_time,
    service_info,
)

type DeviceFactory = Callable[..., ElkDevice]

IDLE_DELAY = 20


async def _settle() -> None:
    """Let the tasks that are ready run."""
    for _ in range(10):
        await asyncio.sleep(0)


# Construction


async def test_a_strip_without_a_connectable_path_cannot_be_created(
    hass: HomeAssistant, strip: FakeStrip
) -> None:
    advertise(hass, connectable=False)
    with pytest.raises(NotConnectedError) as error:
        ElkDevice(hass, ADDRESS, build_model())
    assert error.value.translation_key == "no_connectable_path"
    assert error.value.translation_placeholders == {"address": ADDRESS}


async def test_signal_strength_is_unknown_until_it_is_heard(
    hass: HomeAssistant, make_device: DeviceFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patch:
        patch.setattr(transport_module, "async_last_service_info", lambda *_a, **_k: None)
        device = make_device()
        assert device.rssi is None

    advertise(hass, rssi=-48)
    device.transport.refresh_rssi()
    assert device.rssi == -48

    device.async_update_ble(service_info(rssi=-71), BluetoothChange.ADVERTISEMENT)
    assert device.rssi == -71


async def test_a_nameless_record_does_not_erase_the_known_name(make_device: DeviceFactory) -> None:
    device = make_device("MELK-OA10")

    # Some backends report the address itself when there is no local name.
    for name in (ADDRESS, ADDRESS.replace(":", "-"), ADDRESS.lower()):
        device.async_update_ble(service_info(name), BluetoothChange.ADVERTISEMENT)
        assert device.name == "MELK-OA10"
        assert device.transport.advertised_name == "MELK-OA10"
    assert device.address == device.bluetooth_address == device.transport.address == ADDRESS


async def test_a_strip_that_never_sent_a_name_is_shown_by_its_address(
    make_device: DeviceFactory,
) -> None:
    device = make_device(ADDRESS)

    assert device.transport.advertised_name is None
    assert device.name == ADDRESS
    assert device.model_name == "ELK-BLEDOM"


# Connecting


async def test_each_connection_uses_the_current_path_and_one_connector_attempt(
    hass: HomeAssistant, strip: FakeStrip, make_device: DeviceFactory
) -> None:
    device = make_device()
    advertise(hass, manufacturer_data={1: b"moved"})
    current = bluetooth.async_ble_device_from_address(hass, ADDRESS, connectable=True)

    await device.transport.connect()
    await device.transport.connect()

    assert len(strip.connects) == 1
    assert strip.connects[0] is current
    assert strip.connect_kwargs["max_attempts"] == 1
    assert device.is_connected is True


@pytest.mark.parametrize(
    ("properties", "response"),
    [
        (["write"], True),
        (["write-without-response"], False),
        (["write", "write-without-response"], False),
    ],
)
async def test_the_characteristic_decides_the_write_mode(
    strip: FakeStrip, make_device: DeviceFactory, properties: list[str], response: bool
) -> None:
    strip.write_properties = properties

    await make_device().turn_on()

    assert strip.writes == [ON]
    assert strip.responses == [response]
    assert strip.write_uuids == [WRITE_UUID]


@pytest.mark.parametrize("problem", ["missing", "read_only"])
async def test_an_unusable_service_table_is_dropped_and_the_link_closed(
    strip: FakeStrip, make_device: DeviceFactory, problem: str
) -> None:
    if problem == "missing":
        strip.write_uuid = "0000aaaa-0000-1000-8000-00805f9b34fb"
    else:
        strip.write_properties = ["read"]

    with pytest.raises(CharacteristicMissingError) as error:
        await make_device().turn_on()

    assert error.value.translation_key == "characteristic_missing"
    assert len(strip.connects) == 1
    assert strip.client.cache_cleared is True
    assert strip.open_clients == []
    assert strip.writes == []


async def test_the_original_setup_failure_survives_a_failing_cleanup(
    strip: FakeStrip, make_device: DeviceFactory
) -> None:
    strip.write_properties = ["read"]
    strip.disconnect_error = BleakError("proxy went away")

    with pytest.raises(CharacteristicMissingError):
        await make_device().turn_on()


@pytest.mark.parametrize("read_uuid", [READ_UUID, None, "0000aaaa-0000-1000-8000-00805f9b34fb"])
async def test_notifications_are_optional(
    strip: FakeStrip, make_device: DeviceFactory, read_uuid: str | None
) -> None:
    strip.read_uuid = read_uuid

    device = make_device()
    await device.turn_on()
    await device.stop()

    assert strip.writes == [ON]
    assert strip.client.stop_notify_calls == (1 if read_uuid == READ_UUID else 0)


async def test_a_notification_failure_does_not_fail_the_connection(
    strip: FakeStrip, make_device: DeviceFactory
) -> None:
    strip.notify_error = BleakError("notify not permitted")

    device = make_device()
    await device.turn_on()
    await device.stop()

    assert strip.writes == [ON]
    assert strip.client.stop_notify_calls == 0


async def test_command_echoes_never_change_the_state(
    strip: FakeStrip, make_device: DeviceFactory
) -> None:
    device = make_device()
    await device.set_color((1, 2, 3), is_base_color=True)

    strip.client.notify_callback(None, bytearray.fromhex("7e040100ff00ff00ef"))

    assert device.state.rgb_color == (1, 2, 3)
    assert device.state.brightness == 255


# Login


@pytest.mark.parametrize("name", ["MELK-OA10", "melk-oa10", "MODELX-1"])
async def test_melk_strips_get_their_login_before_the_first_command(
    strip: FakeStrip, make_device: DeviceFactory, name: str
) -> None:
    device = make_device(name)
    await device.turn_on()
    await device.turn_off()

    assert strip.writes[:2] == LOGIN
    assert len(strip.writes) == 4


async def test_a_link_lost_during_login_is_retried_with_a_new_login(
    strip: FakeStrip, make_device: DeviceFactory
) -> None:
    strip.write_errors = [None, BleakError("link lost")]

    await make_device("MELK-OA10").turn_on()

    assert len(strip.connects) == 2
    assert strip.writes[:3] == [LOGIN[0], *LOGIN]
    assert len(strip.open_clients) == 1


@pytest.mark.parametrize("problem", ["missing", "read_only"])
async def test_a_login_without_a_usable_characteristic_fails(
    strip: FakeStrip, make_device: DeviceFactory, problem: str
) -> None:
    if problem == "missing":
        strip.write_uuid = None
    else:
        strip.write_properties = ["read"]

    with pytest.raises(NotConnectedError) as error:
        await make_device("MELK-OA10").turn_on()

    assert error.value.translation_key == "login_failed"
    assert strip.client.cache_cleared is (problem == "missing")
    assert strip.open_clients == []


async def test_a_cancelled_login_releases_the_connection(
    strip: FakeStrip, make_device: DeviceFactory
) -> None:
    device = make_device("MELK-OA10")
    strip.write_gate = asyncio.Event()

    task = asyncio.create_task(device.transport.connect())
    await _settle()
    assert strip.attempts == LOGIN[:1]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert strip.open_clients == []
    assert device.is_connected is False


# Writing


async def test_concurrent_commands_are_serialized_and_paced(
    strip: FakeStrip, make_device: DeviceFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(transport_module, "COMMAND_GAP", 0.05)
    device = make_device()

    await asyncio.gather(device.set_color((1, 2, 3)), device.set_color((4, 5, 6)))

    assert strip.max_active_writes == 1
    assert strip.writes == [color_frame(1, 2, 3), color_frame(4, 5, 6)]
    assert strip.write_times[1] - strip.write_times[0] >= 0.045


async def test_a_failing_write_uses_the_retry_budget_and_publishes_nothing(
    strip: FakeStrip, make_device: DeviceFactory
) -> None:
    device = make_device()
    await device.set_color((9, 9, 9))
    strip.clear()
    strip.write_errors = [BleakError("injected write failure")] * 3

    with pytest.raises(NotConnectedError) as error:
        await device.set_color((10, 20, 30), is_base_color=True)

    assert error.value.translation_key == "communication_failed"
    assert strip.attempts == [color_frame(10, 20, 30)] * 3
    assert device.state.rgb_color == (9, 9, 9)
    assert device.state.rgb_color_base == (255, 255, 255)
    # The retries shared one link that still looked open. It is closed, so the
    # next command starts on a fresh one.
    assert len(strip.connects) == 1
    assert strip.open_clients == []
    # Home Assistant can still reach the strip. Marking it unavailable would
    # stick: an unchanged advertisement is never delivered again.
    assert device.available is True

    await device.turn_on()
    assert len(strip.connects) == 2


async def test_a_failed_recycle_does_not_hide_the_command_failure(
    strip: FakeStrip, make_device: DeviceFactory
) -> None:
    device = make_device()
    await device.turn_on()
    strip.write_errors = [BleakError("write failed")] * 3
    strip.disconnect_error = BleakError("disconnect failed")

    with pytest.raises(NotConnectedError) as error:
        await device.turn_off()
    assert error.value.translation_key == "communication_failed"


async def test_a_link_that_drops_right_before_the_write_is_replaced(
    strip: FakeStrip, make_device: DeviceFactory
) -> None:
    strip.drops_after_notify = 1
    device = make_device()

    await device.set_color((1, 2, 3))

    assert len(strip.connects) == 2
    assert strip.writes == [color_frame(1, 2, 3)]
    assert device.available is True


async def test_an_unsupported_command_never_opens_a_connection(
    strip: FakeStrip, make_device: DeviceFactory
) -> None:
    device = make_device("XSL-1")

    with pytest.raises(UnsupportedCommandError):
        await device.set_color((10, 20, 30), is_base_color=True)
    with pytest.raises(UnsupportedCommandError) as error:
        await device.transport.write_frame(None)
    await device.transport.write_frames(None, [])

    assert error.value.translation_key == "command_not_supported"
    assert strip.connects == []
    assert device.state.rgb_color is None


async def test_the_command_log_names_the_strip(
    strip: FakeStrip, make_device: DeviceFactory, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger=transport_module.__name__)
    await make_device().transport.write_frame([0x7E, 0x04, 0x02, 0x32, 0xEF])
    assert "ELK-BLEDOM: Sending BLE command: 7e 04 02 32 ef" in caplog.text


async def test_leaving_music_mode_is_repeated_when_the_next_frame_fails(
    strip: FakeStrip, make_device: DeviceFactory
) -> None:
    device = make_device()
    await device.enable_mic()
    strip.clear()
    strip.write_errors = [None, BleakError("link lost")]

    await device.set_color((1, 2, 3))

    assert strip.writes == [MIC_OFF, MIC_OFF, color_frame(1, 2, 3)]
    assert device.state.mic_enabled is False


# Batches and callbacks


async def test_a_batch_publishes_once(strip: FakeStrip, make_device: DeviceFactory) -> None:
    device = make_device()
    pushes: list[tuple[int, int, int] | None] = []
    unregister = device.register_callback(lambda: pushes.append(device.state.rgb_color))

    async with device.batch():
        await device.set_color((1, 2, 3))
        await device.set_color((4, 5, 6))
        assert pushes == []
    assert pushes == [(4, 5, 6)]

    await device.set_color((7, 8, 9))
    assert pushes == [(4, 5, 6), (7, 8, 9)]

    # The step that did land is published even when the action fails later.
    with pytest.raises(RuntimeError, match="second step failed"):
        async with device.batch():
            await device.set_color((1, 1, 1))
            raise RuntimeError("second step failed")
    assert pushes[-1] == (1, 1, 1)

    unregister()
    unregister()
    await device.set_color((2, 2, 2))
    assert len(pushes) == 3


async def test_a_failing_listener_does_not_hide_the_result_of_a_batch(
    strip: FakeStrip, make_device: DeviceFactory, caplog: pytest.LogCaptureFixture
) -> None:
    device = make_device()

    def fail() -> None:
        raise ValueError("listener failed")

    device.register_callback(fail)
    with pytest.raises(RuntimeError, match="the real failure"):
        async with device.batch():
            await device.transport.write_frame(list(ON))
            device.fire_callbacks()
            raise RuntimeError("the real failure")
    assert "State push after a batch failed" in caplog.text


# Availability


async def test_a_held_connection_outweighs_missing_advertisements(
    hass: HomeAssistant, strip: FakeStrip, make_device: DeviceFactory
) -> None:
    device = make_device()
    await device.turn_on()

    device.async_unavailable(service_info())
    assert device.available is True

    strip.client.close()
    assert device.available is False


async def test_a_requested_disconnect_says_nothing_about_reachability(
    hass: HomeAssistant, strip: FakeStrip, make_device: DeviceFactory
) -> None:
    device = make_device(delay=IDLE_DELAY)
    await device.turn_on()
    device.async_unavailable(service_info())

    await pass_time(hass, IDLE_DELAY + 1)

    assert strip.open_clients == []
    assert device.available is True


async def test_a_drop_while_the_strip_still_advertises_keeps_it_available(
    strip: FakeStrip, make_device: DeviceFactory
) -> None:
    device = make_device()
    await device.turn_on()
    strip.client.close()
    assert device.available is True


async def test_a_failed_command_marks_unavailable_only_without_a_path(
    hass: HomeAssistant, strip: FakeStrip, make_device: DeviceFactory
) -> None:
    device = make_device()
    await device.turn_on()
    await lose_advertisements(hass)
    assert device.available is True

    strip.write_errors = [BleakError("write failed")] * 3
    with pytest.raises(NotConnectedError):
        await device.turn_off()
    assert device.available is False


# Idle disconnect and stop


async def test_the_idle_timer_closes_the_link_after_the_last_command(
    hass: HomeAssistant, strip: FakeStrip, make_device: DeviceFactory
) -> None:
    device = make_device(delay=IDLE_DELAY)
    await device.turn_on()

    await pass_time(hass, IDLE_DELAY - 5)
    assert device.is_connected is True
    await pass_time(hass, IDLE_DELAY + 1)
    assert device.is_connected is False

    await device.turn_off()
    assert len(strip.connects) == 2


async def test_delay_zero_keeps_the_link_open(
    hass: HomeAssistant, strip: FakeStrip, make_device: DeviceFactory
) -> None:
    device = make_device(delay=0)
    await device.turn_on()
    await pass_time(hass, 200)
    assert device.is_connected is True


async def test_a_batch_holds_the_link_past_the_idle_delay(
    hass: HomeAssistant, strip: FakeStrip, make_device: DeviceFactory
) -> None:
    device = make_device(delay=IDLE_DELAY)
    async with device.batch():
        await device.turn_on()
        await pass_time(hass, IDLE_DELAY + 1)
        assert device.is_connected is True

    await pass_time(hass, IDLE_DELAY + 1)
    assert device.is_connected is False


async def test_a_command_queued_before_the_idle_disconnect_keeps_the_link(
    hass: HomeAssistant, strip: FakeStrip, make_device: DeviceFactory
) -> None:
    device = make_device(delay=IDLE_DELAY)
    await device.turn_on()
    strip.write_gate = asyncio.Event()
    command = asyncio.create_task(device.turn_off())
    await _settle()

    # The timer fires while the command holds the lock; the command restarts it.
    await pass_time(hass, IDLE_DELAY + 1)
    strip.write_gate.set()
    await command
    await _settle()

    assert device.is_connected is True
    assert len(strip.connects) == 1


async def test_a_failed_idle_disconnect_keeps_the_link_usable_and_tries_again(
    hass: HomeAssistant, strip: FakeStrip, make_device: DeviceFactory
) -> None:
    device = make_device(delay=IDLE_DELAY)
    await device.turn_on()
    strip.disconnect_error = BleakError("temporary proxy failure")

    await pass_time(hass, IDLE_DELAY + 1)
    assert strip.disconnect_calls == 1
    assert device.is_connected is True
    await device.turn_off()
    assert len(strip.connects) == 1

    strip.disconnect_error = None
    await pass_time(hass, IDLE_DELAY + 1)
    assert device.is_connected is False


async def test_stop_waits_for_an_idle_disconnect_in_progress(
    hass: HomeAssistant, strip: FakeStrip, make_device: DeviceFactory
) -> None:
    device = make_device(delay=IDLE_DELAY)
    await device.turn_on()
    strip.disconnect_gate = asyncio.Event()
    await pass_time(hass, IDLE_DELAY + 1)
    assert strip.disconnect_calls == 1

    stop = asyncio.create_task(device.stop())
    await _settle()
    assert stop.done() is False
    assert device.is_connected is True

    strip.disconnect_gate.set()
    await asyncio.wait_for(stop, 1)
    assert strip.disconnect_calls == 1
    assert strip.open_clients == []


async def test_stop_releases_the_link_when_notifications_cannot_be_stopped(
    strip: FakeStrip, make_device: DeviceFactory
) -> None:
    device = make_device()
    await device.turn_on()
    strip.stop_notify_error = BleakError("proxy lost the notification handle")

    await device.stop()

    assert strip.client.stop_notify_calls == 1
    assert strip.open_clients == []


async def test_stop_finishes_when_the_link_will_not_close(
    strip: FakeStrip, make_device: DeviceFactory, caplog: pytest.LogCaptureFixture
) -> None:
    device = make_device()
    await device.turn_on()
    strip.disconnect_error = BleakError("disconnect timed out")

    await device.stop()  # Must not raise: unloading has to complete.

    assert strip.disconnect_calls == 1
    assert "Could not close the connection while stopping" in caplog.text


async def test_a_stopped_strip_cannot_reconnect(
    strip: FakeStrip, make_device: DeviceFactory
) -> None:
    device = make_device()
    await device.stop()

    with pytest.raises(NotConnectedError) as error:
        await device.turn_on()
    assert error.value.translation_key == "integration_unloaded"
    assert strip.connects == []
