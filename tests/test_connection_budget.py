"""Retry budgets with the real retry connector, without a Bluetooth radio."""

import asyncio
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import AsyncMock

import bleak_retry_connector as connector
import pytest
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
from homeassistant.core import HomeAssistant
from pytest_homeassistant.components.bluetooth import generate_ble_device

from custom_components.elkbledomrite import transport as transport_module
from custom_components.elkbledomrite.device import ElkDevice
from custom_components.elkbledomrite.exceptions import NotConnectedError

from .common import ADDRESS, NAME, ON, FakeStrip, advertise, build_model


@dataclass
class Radio:
    """The scripted radio below the real connector."""

    route: BLEDevice | None
    outcomes: list[BaseException | None] = field(default_factory=list)
    next_route: BLEDevice | None = None
    lookups: list[BLEDevice | None] = field(default_factory=list)
    connects: list[BLEDevice] = field(default_factory=list)
    writes: list[bytes] = field(default_factory=list)
    device: ElkDevice = field(init=False)
    client: Any = None


@pytest.fixture
async def radio(
    hass: HomeAssistant, enable_bluetooth: None, monkeypatch: pytest.MonkeyPatch
) -> AsyncGenerator[Radio]:
    """Replace the radio client but keep establish_connection and its retries.

    These tests must notice changes in the connector's internal transient
    counter and in the way it translates exceptions.
    """
    first = generate_ble_device(address=ADDRESS, name=NAME, details={"source": "first"})
    fake = Radio(first)
    services = FakeStrip().build_services()

    def lookup(_hass: HomeAssistant, _address: str, *, connectable: bool) -> BLEDevice | None:
        assert connectable is True
        fake.lookups.append(fake.route)
        return fake.route

    def client_init(client: Any, device: BLEDevice, **kwargs: Any) -> None:
        assert kwargs["_is_retry_client"] is True
        client.test_device = device
        client.test_connected = False
        fake.client = client

    async def client_connect(client: Any, **_kwargs: Any) -> None:
        fake.connects.append(client.test_device)
        outcome = fake.outcomes.pop(0) if fake.outcomes else None
        if outcome is not None:
            fake.route = fake.next_route or fake.route
            raise outcome
        client.test_connected = True

    async def client_disconnect(client: Any) -> None:
        client.test_connected = False

    async def client_write(_client: Any, _uuid: str, data: bytes, *, response: bool) -> None:
        fake.writes.append(bytes(data))

    monkeypatch.setattr(connector, "IS_LINUX", False)
    monkeypatch.setattr(connector, "wait_for_disconnect", AsyncMock())
    client_class = transport_module.BleakClientWithServiceCache
    monkeypatch.setattr(client_class, "__init__", client_init)
    monkeypatch.setattr(client_class, "connect", client_connect)
    monkeypatch.setattr(client_class, "disconnect", client_disconnect)
    monkeypatch.setattr(client_class, "write_gatt_char", client_write)
    monkeypatch.setattr(client_class, "start_notify", AsyncMock())
    monkeypatch.setattr(client_class, "stop_notify", AsyncMock())
    monkeypatch.setattr(
        client_class, "is_connected", property(lambda client: client.test_connected)
    )
    monkeypatch.setattr(client_class, "services", property(lambda _client: services))
    advertise(hass)
    monkeypatch.setattr(transport_module, "async_ble_device_from_address", lookup)

    fake.device = ElkDevice(hass, ADDRESS, build_model(), delay=0)
    fake.lookups.clear()
    yield fake
    await fake.device.stop()


@pytest.mark.parametrize(
    "message", ["ESP_GATT_CONN_FAIL_ESTABLISH", "connection slot", "ordinary connection failure"]
)
async def test_connection_failures_cannot_multiply_the_budget(radio: Radio, message: str) -> None:
    radio.outcomes = [BleakError(message) for _ in range(30)]

    with pytest.raises(NotConnectedError):
        await radio.device.turn_on()

    assert len(radio.connects) == 3
    assert radio.writes == []
    assert radio.device.state.is_on is None
    # Home Assistant still has a route, so only the error reports the failure.
    assert radio.device.available is True


async def test_a_timeout_is_retried_on_the_current_route(radio: Radio) -> None:
    second = generate_ble_device(address=ADDRESS, name=NAME, details={"source": "second"})
    first = radio.route
    radio.outcomes = [TimeoutError("transient ESPHome timeout"), None]
    radio.next_route = second

    await radio.device.turn_on()

    assert radio.lookups == [first, second]
    assert [device.details["source"] for device in radio.connects] == ["first", "second"]
    assert radio.device.state.is_on is True
    assert radio.writes == [ON]


async def test_repeated_timeouts_use_exactly_three_attempts(radio: Radio) -> None:
    radio.outcomes = [TimeoutError("ESPHome timeout") for _ in range(4)]

    with pytest.raises(NotConnectedError):
        await radio.device.turn_on()

    assert len(radio.connects) == 3
    # One lookup per connection, plus the availability check after the failure.
    assert len(radio.lookups) == 4


@pytest.mark.parametrize("failure", [TimeoutError, BleakError])
async def test_the_third_attempt_can_succeed(radio: Radio, failure: type[Exception]) -> None:
    radio.outcomes = [failure("ESP_GATT_CONN_FAIL_ESTABLISH") for _ in range(2)]

    await radio.device.turn_on()

    assert len(radio.connects) == 3
    assert radio.device.state.is_on is True


async def test_a_missing_device_is_not_retried(radio: Radio) -> None:
    radio.outcomes = [BleakError("org.freedesktop.DBus.Error.UnknownObject")]

    with pytest.raises(NotConnectedError):
        await radio.device.turn_on()

    assert len(radio.connects) == 1


async def test_without_a_route_there_is_no_radio_traffic(radio: Radio) -> None:
    radio.route = None

    with pytest.raises(NotConnectedError) as error:
        await radio.device.turn_on()

    assert error.value.translation_key == "no_connectable_path"
    assert radio.connects == []
    # The next advertisement is then always delivered and restores availability.
    assert radio.device.available is False


async def test_every_action_gets_a_new_budget(radio: Radio) -> None:
    radio.outcomes = [BleakError("ESP_GATT_CONN_FAIL_ESTABLISH") for _ in range(3)]
    with pytest.raises(NotConnectedError):
        await radio.device.turn_on()

    await radio.device.turn_on()

    assert len(radio.connects) == 4
    assert radio.device.state.is_on is True
    assert radio.device.available is True


async def test_a_cancelled_connection_releases_the_operation(radio: Radio) -> None:
    radio.outcomes = [asyncio.CancelledError()]

    with pytest.raises(asyncio.CancelledError):
        await radio.device.turn_on()
    assert len(radio.connects) == 1

    await asyncio.wait_for(radio.device.turn_on(), 1)
    assert len(radio.connects) == 2


async def test_the_intents_of_a_batch_share_one_budget(radio: Radio) -> None:
    radio.outcomes = [TimeoutError("first attempt"), None]
    async with radio.device.batch():
        await radio.device.turn_on()
        radio.client.test_connected = False
        radio.outcomes = [BleakError("ESP_GATT_CONN_FAIL_ESTABLISH") for _ in range(3)]

        with pytest.raises(NotConnectedError) as error:
            await radio.device.turn_off()

    assert error.value.translation_key == "connection_failed"
    assert len(radio.connects) == 3
    assert radio.writes == [ON]
    assert radio.device.state.is_on is True
