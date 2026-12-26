"""The ElkBLEDOMRite integration."""

from bleak.exc import BleakError
from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import (
    BluetoothCallbackMatcher,
    BluetoothReachabilityIntent,
    BluetoothScanningMode,
)
from homeassistant.config_entries import (
    SIGNAL_CONFIG_ENTRY_CHANGED,
    ConfigEntry,
    ConfigEntryChange,
    ConfigEntryState,
)
from homeassistant.const import CONF_ADDRESS, CONF_MODEL, EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryError, ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.typing import ConfigType

from .const import (
    CONF_BRIGHTNESS_MODE,
    CONF_DELAY,
    DEFAULT_BRIGHTNESS_MODE,
    DEFAULT_DELAY,
    DOMAIN,
    BrightnessMode,
)
from .coordinator import ElkConfigEntry, ElkCoordinator
from .device import ElkDevice
from .exceptions import CharacteristicMissingError, ElkError
from .model import async_get_models
from .original import ORIGINAL_DOMAIN, async_original_entry
from .services import async_setup_services

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

ISSUE_ORIGINAL_CONFLICT = "original_conflict"

PLATFORMS: list[Platform] = [
    Platform.LIGHT,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SWITCH,
]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the integration-wide actions and the guard against the original."""
    async_setup_services(hass)

    @callback
    def _async_original_changed(change: ConfigEntryChange, changed: ConfigEntry) -> None:
        """Reload a strip when the original integration takes or releases it."""
        if changed.domain != ORIGINAL_DOMAIN:
            return
        for entry in hass.config_entries.async_entries(
            DOMAIN, include_ignore=False, include_disabled=False
        ):
            conflict = async_original_entry(hass, entry.data[CONF_ADDRESS]) is not None
            blocked = entry.state is ConfigEntryState.SETUP_ERROR
            if conflict != blocked and entry.state in (
                ConfigEntryState.LOADED,
                ConfigEntryState.SETUP_ERROR,
                ConfigEntryState.SETUP_RETRY,
            ):
                # The setup that follows either refuses to share the strip, or
                # starts it again now that it is free.
                hass.config_entries.async_schedule_reload(entry.entry_id)

    # For the lifetime of Home Assistant: an entry that refused to start must
    # still notice when the strip is removed from the original integration.
    async_dispatcher_connect(hass, SIGNAL_CONFIG_ENTRY_CHANGED, _async_original_changed)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ElkConfigEntry) -> None:
    """Set up one strip from a config entry."""
    address: str = entry.data[CONF_ADDRESS]

    # A strip accepts one connection. If the original integration runs it too,
    # the two keep taking the connection from each other, so refuse to start
    # and tell the user which one to remove.
    issue_id = f"{ISSUE_ORIGINAL_CONFLICT}_{entry.entry_id}"
    if async_original_entry(hass, address) is not None:
        ir.async_create_issue(
            hass,
            DOMAIN,
            issue_id,
            config_entry_id=entry.entry_id,
            is_fixable=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key=ISSUE_ORIGINAL_CONFLICT,
            translation_placeholders={"name": entry.title},
        )
        raise ConfigEntryError(
            translation_domain=DOMAIN,
            translation_key="original_conflict",
            translation_placeholders={"name": entry.title},
        )
    ir.async_delete_issue(hass, DOMAIN, issue_id)

    model = await async_get_models(hass)

    try:
        device = ElkDevice(
            hass,
            address,
            model,
            delay=entry.options.get(CONF_DELAY, DEFAULT_DELAY),
            forced_model=entry.data.get(CONF_MODEL),
            brightness_mode=BrightnessMode(
                entry.options.get(CONF_BRIGHTNESS_MODE, DEFAULT_BRIGHTNESS_MODE)
            ),
        )
    except ElkError as err:
        raise _not_ready(hass, address, address) from err

    coordinator = ElkCoordinator(hass, entry, device)
    try:
        # Prove the GATT connection and the characteristics before any entity
        # exists. This also shows that a Bluetooth proxy has a free connection
        # slot, not merely that it hears the strip.
        try:
            await device.update()
        except CharacteristicMissingError as err:
            # The strip was reached but cannot be used, typically because the
            # chosen model does not match it. Say so instead of blaming the range.
            raise ConfigEntryNotReady(
                translation_domain=err.translation_domain,
                translation_key=err.translation_key,
                translation_placeholders=err.translation_placeholders,
            ) from err
        except (ElkError, BleakError, TimeoutError) as err:
            raise _not_ready(hass, address, device.bluetooth_address) from err

        await coordinator.async_config_entry_first_refresh()
        entry.runtime_data = coordinator

        entry.async_on_unload(
            bluetooth.async_register_callback(
                hass,
                device.async_update_ble,
                BluetoothCallbackMatcher(address=device.bluetooth_address, connectable=True),
                BluetoothScanningMode.ACTIVE,
            )
        )
        entry.async_on_unload(
            bluetooth.async_track_unavailable(
                hass,
                device.async_unavailable,
                device.bluetooth_address,
                connectable=True,
            )
        )

        async def _async_stop(event: Event) -> None:
            """Close the connection when Home Assistant stops."""
            await device.stop()

        entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _async_stop))

        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except BaseException:
        # Also on cancellation: a strip accepts one connection, so a leaked one
        # would block every later attempt.
        await coordinator.async_shutdown()
        raise


async def async_unload_entry(hass: HomeAssistant, entry: ElkConfigEntry) -> None:
    """Unload a config entry."""
    await hass.config_entries.async_unload_platforms_or_raise(entry, PLATFORMS)
    # Wait for the disconnect here: a reload connects again right away, and the
    # strip accepts only one connection. Home Assistant shuts the coordinator
    # down as well, which gives a failed disconnect a second attempt.
    await entry.runtime_data.async_shutdown()


async def async_remove_entry(hass: HomeAssistant, entry: ElkConfigEntry) -> None:
    """Make a removed strip discoverable again without a restart."""
    bluetooth.async_rediscover_address(hass, entry.data[CONF_ADDRESS])


@callback
def _not_ready(hass: HomeAssistant, address: str, bluetooth_address: str) -> ConfigEntryNotReady:
    """Return the retryable setup error, explaining why the strip is unreachable."""
    return ConfigEntryNotReady(
        translation_domain=DOMAIN,
        translation_key="device_unreachable",
        translation_placeholders={
            "address": address,
            "reason": bluetooth.async_address_reachability_diagnostics(
                hass, bluetooth_address, BluetoothReachabilityIntent.CONNECTION
            ),
        },
    )
