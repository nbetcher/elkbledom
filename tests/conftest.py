"""Shared fixtures.

The integration is imported here, before Home Assistant's Bluetooth setup swaps
the bleak classes for its own, so that every test sees the same classes.
"""

from collections.abc import AsyncGenerator, Callable
from typing import Any

import pytest
from homeassistant.core import HomeAssistant

from custom_components.elkbledomrite import device as device_module
from custom_components.elkbledomrite import protocol as protocol_module
from custom_components.elkbledomrite import transport as transport_module
from custom_components.elkbledomrite.device import ElkDevice

from .common import ADDRESS, NAME, FakeStrip, advertise, build_model


@pytest.fixture(autouse=True)
def no_radio_delays(monkeypatch: pytest.MonkeyPatch) -> None:
    """Remove the waits that only a real radio needs."""
    monkeypatch.setattr(transport_module, "BLEAK_BACKOFF_TIME", 0)
    monkeypatch.setattr(transport_module, "COMMAND_GAP", 0)
    monkeypatch.setattr(device_module, "MIC_EXIT_SETTLE", 0)
    monkeypatch.setattr(device_module, "IDENTIFY_INTERVAL", 0)
    monkeypatch.setattr(protocol_module, "_LOGIN_STEP_DELAY", 0)


@pytest.fixture
def strip(enable_bluetooth: None, monkeypatch: pytest.MonkeyPatch) -> FakeStrip:
    """Return the strip that answers every connection attempt."""
    fake = FakeStrip()
    monkeypatch.setattr(transport_module, "establish_connection", fake.establish_connection)
    return fake


@pytest.fixture
async def make_device(
    hass: HomeAssistant, strip: FakeStrip
) -> AsyncGenerator[Callable[..., ElkDevice]]:
    """Return a factory for device objects without a config entry."""
    devices: list[ElkDevice] = []

    def factory(name: str = NAME, **kwargs: Any) -> ElkDevice:
        advertise(hass, name)
        model = kwargs.pop("model", None) or build_model()
        device = ElkDevice(hass, ADDRESS, model, **{"delay": 0, **kwargs})
        devices.append(device)
        return device

    yield factory
    for device in devices:
        await device.stop()
