"""Base entity for the ElkBLEDOMRite integration."""

from typing import override

from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, MANUFACTURER
from .coordinator import ElkCoordinator


class ElkEntity(CoordinatorEntity[ElkCoordinator]):
    """Base class giving every entity of a strip the same device and availability."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: ElkCoordinator, key: str | None = None) -> None:
        """Initialize the entity; the main entity of the device has no key."""
        super().__init__(coordinator)
        device = coordinator.device
        self._device = device
        self._attr_unique_id = device.address if key is None else f"{device.address}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, device.address)},
            connections={(dr.CONNECTION_BLUETOOTH, device.address)},
            manufacturer=MANUFACTURER,
            model=device.model_name,
            name=coordinator.config_entry.title,
        )

    @property
    @override
    def available(self) -> bool:
        """Return whether the strip is reachable.

        The coordinator never polls, so the device decides: it follows the
        strip's advertisements and the result of recent commands.
        """
        return super().available and self._device.available
