"""Shared constants, a fake LED strip and setup helpers."""

import asyncio
import json
import time
from collections.abc import Iterable, Sequence
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
from typing import Any

from bleak.backends.characteristic import BleakGATTCharacteristic
from bleak.backends.device import BLEDevice
from bleak.backends.service import BleakGATTService, BleakGATTServiceCollection
from bleak.exc import BleakError
from homeassistant.components.bluetooth import (
    FALLBACK_MAXIMUM_STALE_ADVERTISEMENT_SECONDS,
    BluetoothServiceInfoBleak,
)
from homeassistant.components.bluetooth.const import UNAVAILABLE_TRACK_SECONDS
from homeassistant.const import CONF_ADDRESS, CONF_MODEL
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant.components.bluetooth import (
    generate_advertisement_data,
    generate_ble_device,
    inject_bluetooth_service_info_bleak,
    patch_all_discovered_devices,
    patch_bluetooth_time,
)

from custom_components.elkbledomrite.const import CONF_DELAY, DOMAIN
from custom_components.elkbledomrite.device import ElkDevice
from custom_components.elkbledomrite.model import Model

ROOT = Path(__file__).parents[1]
COMPONENT = ROOT / "custom_components" / DOMAIN

ADDRESS = "AA:BB:CC:DD:EE:01"
NAME = "ELK-BLEDOM"
TITLE = "Kitchen"

LIGHT = "light.kitchen"
EFFECT_SPEED = "number.kitchen_effect_speed"
MIC_SENSITIVITY = "number.kitchen_microphone_sensitivity"
BRIGHTNESS_MODE = "select.kitchen_brightness_mode"
MIC_EFFECT = "select.kitchen_microphone_effect"
MICROPHONE = "switch.kitchen_microphone"

MODEL_ROWS: list[dict[str, Any]] = json.loads(
    (COMPONENT / "models.json").read_text(encoding="utf-8")
)
DEFINITIONS: dict[str, Any] = json.loads(
    (COMPONENT / "definitions.json").read_text(encoding="utf-8")
)
WRITE_UUID = "0000fff3-0000-1000-8000-00805f9b34fb"
READ_UUID = "0000fff4-0000-1000-8000-00805f9b34fb"

# Capability combinations that no shipped model has.
_SYNTHETIC_COMMANDS: dict[str, dict[str, list[int | str]]] = {
    "RGB-WHITE": {"white": [1, "i"], "color": [2, "r", "g", "b"], "effect": [3, "v"]},
    "WHITE-ONLY": {"white": [1, "i"]},
    "POWER-ONLY": {},
}
SYNTHETIC_ROWS: list[dict[str, Any]] = [
    {
        "name": name,
        "write_uuid": WRITE_UUID,
        "read_uuid": READ_UUID,
        "commands": {"turn_on": [9, 1], "turn_off": [9, 0], **commands},
    }
    for name, commands in _SYNTHETIC_COMMANDS.items()
]

# Frames of the generic ELK-BLEDOM model, written out so that a change of the
# model table cannot silently change the expectation too.
ON = bytes.fromhex("7e0004f00001ff00ef")
OFF = bytes.fromhex("7e0004000000ff00ef")
MIC_ON = bytes.fromhex("7e040701ffffff00ef")
MIC_OFF = bytes.fromhex("7e040700ffffff00ef")
LOGIN = [bytes.fromhex("7e0783"), bytes.fromhex("7e0404")]


def color_frame(red: int, green: int, blue: int) -> bytes:
    """Return the ELK-BLEDOM colour frame."""
    return bytes([0x7E, 0x00, 0x05, 0x03, red, green, blue, 0x00, 0xEF])


def brightness_frame(percent: int) -> bytes:
    """Return the ELK-BLEDOM native brightness frame."""
    return bytes([0x7E, 0x00, 0x01, percent, 0xFF, 0x00, 0xFF, 0x00, 0xEF])


def white_frame(percent: int) -> bytes:
    """Return the ELK-BLEDOM white channel frame."""
    return bytes([0x7E, 0x00, 0x01, percent, 0x00, 0x00, 0x00, 0x00, 0xEF])


def color_temp_frame(warm: int, cold: int) -> bytes:
    """Return the ELK-BLEDOM colour temperature frame."""
    return bytes([0x7E, 0x00, 0x05, 0x02, warm, cold, 0x00, 0x00, 0xEF])


def effect_frame(value: int) -> bytes:
    """Return the ELK-BLEDOM effect frame."""
    return bytes([0x7E, 0x05, 0x03, value, 0x03, 0xFF, 0xFF, 0x00, 0xEF])


def speed_frame(value: int) -> bytes:
    """Return the ELK-BLEDOM effect speed frame."""
    return bytes([0x7E, 0x04, 0x02, value, 0xFF, 0xFF, 0xFF, 0x00, 0xEF])


def model_key(row: dict[str, Any]) -> str:
    """Return the internal key of a models.json row."""
    return f"{row['name']}#{row['handle']}" if "handle" in row else row["name"]


MODEL_KEYS = [model_key(row) for row in MODEL_ROWS]
ROWS_BY_KEY = dict(zip(MODEL_KEYS, MODEL_ROWS, strict=True))


def build_model(changes: dict[str, dict[str, Any]] | None = None) -> Model:
    """Return the shipped tables plus the synthetic rows, optionally changed."""
    rows = deepcopy([*MODEL_ROWS, *SYNTHETIC_ROWS])
    for row in rows:
        row.update((changes or {}).get(model_key(row), {}))
    return Model(rows, deepcopy(DEFINITIONS))


class FakeBleClient:
    """One Bluetooth link to a fake strip."""

    def __init__(self, strip: FakeStrip, disconnected_callback: Any) -> None:
        """Open the link."""
        self.is_connected = True
        self.services = strip.build_services()
        self.cache_cleared = False
        self.notify_callback: Any = None
        self.stop_notify_calls = 0
        self._strip = strip
        self._disconnected_callback = disconnected_callback

    async def write_gatt_char(self, uuid: str, data: bytes, *, response: bool) -> None:
        """Record a frame, or fail the way the strip was told to."""
        strip = self._strip
        strip.active_writes += 1
        strip.max_active_writes = max(strip.max_active_writes, strip.active_writes)
        strip.write_times.append(asyncio.get_running_loop().time())
        strip.attempts.append(bytes(data))
        try:
            await asyncio.sleep(0)
            if strip.write_gate is not None:
                await strip.write_gate.wait()
            if not self.is_connected:
                raise BleakError("Not connected")
            if strip.write_errors and (error := strip.write_errors.pop(0)) is not None:
                raise error
            strip.writes.append(bytes(data))
            strip.responses.append(response)
            strip.write_uuids.append(uuid)
        finally:
            strip.active_writes -= 1

    async def start_notify(self, _uuid: str, callback: Any) -> None:
        """Enable notifications."""
        if self._strip.notify_error is not None:
            raise self._strip.notify_error
        self.notify_callback = callback
        if self._strip.drops_after_notify:
            self._strip.drops_after_notify -= 1
            self.close()

    async def stop_notify(self, _uuid: str) -> None:
        """Disable notifications."""
        self.stop_notify_calls += 1
        if self._strip.stop_notify_error is not None:
            raise self._strip.stop_notify_error

    async def clear_cache(self) -> bool:
        """Record that the cached services were dropped."""
        self.cache_cleared = True
        return True

    async def disconnect(self) -> None:
        """Close the link on request."""
        self._strip.disconnect_calls += 1
        if self._strip.disconnect_gate is not None:
            await self._strip.disconnect_gate.wait()
        if self._strip.disconnect_error is not None:
            raise self._strip.disconnect_error
        self.close()

    def close(self) -> None:
        """Close the link and tell its owner, whoever asked for it."""
        if self.is_connected:
            self.is_connected = False
            self._disconnected_callback(self)


class FakeStrip:
    """A strip that accepts connections and records every written frame."""

    def __init__(self) -> None:
        """Initialize a healthy generic ELK-BLEDOM strip."""
        self.write_uuid: str | None = WRITE_UUID
        self.read_uuid: str | None = READ_UUID
        self.write_properties = ["read", "write", "write-without-response"]
        self.handle = 9
        # Consumed one per attempt; None means that the attempt succeeds.
        self.connect_errors: list[BaseException | None] = []
        self.write_errors: list[BaseException | None] = []
        self.notify_error: Exception | None = None
        self.stop_notify_error: Exception | None = None
        self.disconnect_error: Exception | None = None
        self.write_gate: asyncio.Event | None = None
        self.disconnect_gate: asyncio.Event | None = None
        self.drops_after_notify = 0
        self.connects: list[BLEDevice] = []
        self.connect_kwargs: dict[str, Any] = {}
        self.clients: list[FakeBleClient] = []
        self.attempts: list[bytes] = []
        self.writes: list[bytes] = []
        self.responses: list[bool] = []
        self.write_uuids: list[str] = []
        self.write_times: list[float] = []
        self.active_writes = 0
        self.max_active_writes = 0
        self.disconnect_calls = 0

    @property
    def open_clients(self) -> list[FakeBleClient]:
        """Return the links that are still open."""
        return [client for client in self.clients if client.is_connected]

    @property
    def client(self) -> FakeBleClient:
        """Return the newest link."""
        return self.clients[-1]

    def clear(self) -> None:
        """Forget the recorded writes."""
        self.attempts.clear()
        self.writes.clear()
        self.responses.clear()
        self.write_uuids.clear()
        self.write_times.clear()

    def build_services(self) -> BleakGATTServiceCollection:
        """Return a GATT table like the one of a real strip."""
        services = BleakGATTServiceCollection()
        service = BleakGATTService(None, 1, "0000fff0-0000-1000-8000-00805f9b34fb")
        services.add_service(service)
        characteristics: list[tuple[int, str | None, Sequence[str]]] = [
            (self.handle, self.write_uuid, self.write_properties),
        ]
        if self.read_uuid != self.write_uuid:
            characteristics.append((self.handle + 3, self.read_uuid, ["read", "notify"]))
        for handle, uuid, properties in characteristics:
            if uuid is not None:
                services.add_characteristic(
                    BleakGATTCharacteristic(
                        None, handle, uuid, list(properties), lambda: 20, service
                    )
                )
        return services

    async def establish_connection(
        self,
        _client_class: type,
        device: BLEDevice,
        _name: str,
        disconnected_callback: Any,
        **kwargs: Any,
    ) -> FakeBleClient:
        """Stand in for the retry connector: one attempt per call."""
        kwargs["connection_budget"].consume()
        self.connects.append(device)
        self.connect_kwargs = kwargs
        if self.connect_errors and (error := self.connect_errors.pop(0)) is not None:
            raise error
        client = FakeBleClient(self, disconnected_callback)
        self.clients.append(client)
        return client


def service_info(
    name: str = NAME,
    address: str = ADDRESS,
    *,
    connectable: bool = True,
    rssi: int = -60,
    manufacturer_data: dict[int, bytes] | None = None,
) -> BluetoothServiceInfoBleak:
    """Return the advertisement of a strip."""
    return BluetoothServiceInfoBleak(
        name=name,
        address=address,
        rssi=rssi,
        manufacturer_data=manufacturer_data or {},
        service_data={},
        service_uuids=[],
        source="local",
        device=generate_ble_device(address=address, name=name, details={}),
        advertisement=generate_advertisement_data(local_name=name),
        connectable=connectable,
        time=time.monotonic(),
        tx_power=-127,
    )


def advertise(hass: HomeAssistant, name: str = NAME, address: str = ADDRESS, **kwargs: Any) -> None:
    """Let Home Assistant hear a strip."""
    inject_bluetooth_service_info_bleak(hass, service_info(name, address, **kwargs))


async def settle(hass: HomeAssistant) -> None:
    """Wait for all work, including discovery flows, which run in the background."""
    await hass.async_block_till_done(wait_background_tasks=True)


async def pass_time(hass: HomeAssistant, seconds: float) -> None:
    """Run the timers that are due within the given time."""
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
    await hass.async_block_till_done()
    # The idle disconnect is a plain asyncio task that Home Assistant does not track.
    for _ in range(10):
        await asyncio.sleep(0)


async def lose_advertisements(hass: HomeAssistant) -> None:
    """Let Home Assistant notice that no strip advertises any more."""
    later = time.monotonic() + FALLBACK_MAXIMUM_STALE_ADVERTISEMENT_SECONDS + 1
    with patch_bluetooth_time(later), patch_all_discovered_devices([]):
        await pass_time(hass, UNAVAILABLE_TRACK_SECONDS)


def mock_entry(
    *,
    model: str | None = None,
    data: dict[str, Any] | None = None,
    options: dict[str, Any] | None = None,
    address: str = ADDRESS,
    title: str = TITLE,
) -> MockConfigEntry:
    """Return a config entry; delay 0 keeps the link open without a timer."""
    return MockConfigEntry(
        domain=DOMAIN,
        title=title,
        unique_id=address,
        data={
            CONF_ADDRESS: address,
            **({CONF_MODEL: model} if model else {}),
            **(data or {}),
        },
        options={CONF_DELAY: 0, **(options or {})},
    )


async def setup_entry(
    hass: HomeAssistant, name: str = NAME, *, address: str = ADDRESS, **kwargs: Any
) -> MockConfigEntry:
    """Set up a strip that advertises the given name."""
    entry = mock_entry(address=address, **kwargs)
    entry.add_to_hass(hass)
    advertise(hass, name, address)
    await settle(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def device_of(entry: MockConfigEntry) -> ElkDevice:
    """Return the device object of a loaded entry."""
    device: ElkDevice = entry.runtime_data.device
    return device


async def call(
    hass: HomeAssistant, action: str, entity_id: str | Iterable[str], **data: Any
) -> None:
    """Call an action on entities and wait for it."""
    domain, service = action.split(".")
    await hass.services.async_call(
        domain, service, data, blocking=True, target={"entity_id": entity_id}
    )
    await hass.async_block_till_done()
