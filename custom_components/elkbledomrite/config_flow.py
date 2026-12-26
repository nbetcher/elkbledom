"""Config flow for the ElkBLEDOMRite integration."""

import asyncio
import logging
from collections.abc import Mapping
from typing import Any, Final, override

import probatio
from bleak.exc import BleakError
from bluetooth_data_tools import human_readable_name
from homeassistant.components.bluetooth import (
    BluetoothServiceInfoBleak,
    async_discovered_service_info,
    async_last_service_info,
)
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult, OptionsFlowWithReload
from homeassistant.const import CONF_ADDRESS, CONF_MODEL, CONF_NAME, UnitOfTime
from homeassistant.core import callback
from homeassistant.helpers import selector

from .address import is_valid_address, normalize_address
from .const import (
    CONF_DELAY,
    CONF_EFFECTS_CLASS,
    CONF_RESET,
    DEFAULT_DELAY,
    DEFAULT_RESET,
    DOMAIN,
    MAX_DELAY,
    MIN_DELAY,
)
from .coordinator import ElkConfigEntry
from .device import IDENTIFY_FLASHES, ElkDevice
from .exceptions import CharacteristicMissingError, ElkError
from .model import Model, async_get_models
from .original import async_original_entry

_LOGGER = logging.getLogger(__name__)

# Form choices that are not stored. The labels come from the translations.
AUTOMATIC: Final = "automatic"
MANUAL_ADDRESS: Final = "manual"

# Not stored: asks for the strip to flash once more before it is named.
CONF_FLASH_AGAIN: Final = "flash_again"

CONNECTION_TIMEOUT: Final = 20
# The flashes take a few seconds on top of the connection.
IDENTIFY_TIMEOUT: Final = 15
# Idle disconnect of the throwaway device, in seconds. It is stopped explicitly;
# this only limits how long a connection could linger if that fails.
VALIDATION_DELAY: Final = 2

# The selector rejects an out-of-range timeout in the form. Capping it instead
# would turn a negative number into 0, which means "never disconnect".
DELAY_VALIDATOR: Final = probatio.All(
    selector.NumberSelector(
        selector.NumberSelectorConfig(
            min=MIN_DELAY,
            max=MAX_DELAY,
            mode=selector.NumberSelectorMode.BOX,
            step=1,
            unit_of_measurement=UnitOfTime.SECONDS,
        )
    ),
    probatio.Coerce(int),
)

SETTINGS_SCHEMA: Final = probatio.Schema(
    {
        probatio.Required(CONF_NAME): selector.TextSelector(),
        probatio.Required(CONF_DELAY, default=DEFAULT_DELAY): DELAY_VALIDATOR,
        probatio.Required(CONF_FLASH_AGAIN, default=False): selector.BooleanSelector(),
    }
)


def _title(name: str | None, address: str) -> str:
    """Return how a strip is shown in the flow, and the name suggested for it."""
    # Home Assistant reports the address as the name of a nameless device.
    if not name or name == address:
        return address
    return human_readable_name(None, name, address)


def _override_field(
    key: str, labels: Mapping[str, str], stored: str | None
) -> dict[probatio.Marker, selector.SelectSelector]:
    """Return a required drop-down with "Automatic" as the first choice."""
    options = [selector.SelectOptionDict(value=AUTOMATIC, label=AUTOMATIC)]
    options.extend(
        selector.SelectOptionDict(value=value, label=label) for value, label in labels.items()
    )
    default = stored if stored in labels else AUTOMATIC
    return {
        probatio.Required(key, default=default): selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=options,
                mode=selector.SelectSelectorMode.DROPDOWN,
                translation_key=key,
            )
        )
    }


def _override_fields(
    model: Model, stored: Mapping[str, Any]
) -> dict[probatio.Marker, selector.SelectSelector]:
    """Return the fields that override the detected model and its effects."""
    return {
        **_override_field(CONF_MODEL, model.get_models_display_dict(), stored.get(CONF_MODEL)),
        **_override_field(
            CONF_EFFECTS_CLASS,
            {name: name for name in model.effect_classes()},
            stored.get(CONF_EFFECTS_CLASS),
        ),
    }


def _chosen_overrides(user_input: Mapping[str, Any]) -> dict[str, str]:
    """Return the overrides to store; "Automatic" is stored as a missing key."""
    return {
        key: user_input[key]
        for key in (CONF_MODEL, CONF_EFFECTS_CLASS)
        if user_input[key] != AUTOMATIC
    }


class ElkConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for one strip."""

    VERSION = 1
    MINOR_VERSION = 1

    def __init__(self) -> None:
        """Initialize the config flow."""
        self._address = ""
        self._title = ""
        self._overrides: dict[str, str] = {}
        self._discovered_devices: dict[str, BluetoothServiceInfoBleak] = {}

    @staticmethod
    @callback
    @override
    def async_get_options_flow(config_entry: ElkConfigEntry) -> ElkOptionsFlow:
        """Return the options flow."""
        return ElkOptionsFlow()

    @override
    async def async_step_bluetooth(
        self, discovery_info: BluetoothServiceInfoBleak
    ) -> ConfigFlowResult:
        """Handle a strip discovered by Home Assistant."""
        # An advertisement-only proxy can hear a strip but cannot control it.
        if not discovery_info.connectable:
            return self.async_abort(reason="not_connectable")

        # This check comes before the model check: besides aborting, it reloads
        # an entry that is waiting to retry setup, so a strip that was powered
        # off at startup comes back as soon as it is seen again.
        await self.async_set_unique_id(discovery_info.address)
        self._abort_if_unique_id_configured()

        # No card for a strip that the original integration already runs.
        if async_original_entry(self.hass, discovery_info.address) is not None:
            return self.async_abort(reason="configured_in_original")

        model = await async_get_models(self.hass)
        if not model.is_supported(discovery_info.name):
            _LOGGER.debug("Ignoring unsupported device %s", discovery_info.name)
            return self.async_abort(reason="not_supported")

        self._address = discovery_info.address
        self._title = _title(discovery_info.name, discovery_info.address)
        self.context["title_placeholders"] = {"name": self._title}
        return await self.async_step_bluetooth_confirm()

    async def async_step_bluetooth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm a discovered strip."""
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = await self._async_prove_connection()
            if not errors:
                return await self.async_step_settings()

        return self.async_show_form(
            step_id="bluetooth_confirm",
            description_placeholders={"name": self._title},
            errors=errors,
        )

    @override
    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Pick a discovered strip, or continue with a typed address."""
        errors: dict[str, str] = {}
        if user_input is not None:
            address: str = user_input[CONF_ADDRESS]
            if address == MANUAL_ADDRESS:
                return await self.async_step_manual()

            # A strip in range normally has a pending discovery card with the
            # same ID. It must not block a flow the user started; Home Assistant
            # closes the leftover card once the entry exists.
            await self.async_set_unique_id(address, raise_on_progress=False)
            self._abort_if_unique_id_configured()
            if async_original_entry(self.hass, address) is not None:
                return self.async_abort(reason="configured_in_original")
            self._address = address
            self._title = _title(self._discovered_devices[address].name, address)
            # Detection by name is provisional: the connection may refine it, so
            # it is never stored as the user's choice.
            self._overrides = {}
            errors = await self._async_prove_connection()
            if not errors:
                return await self.async_step_settings()

        model = await async_get_models(self.hass)
        # Ignored strips are listed: the user may still add them by hand.
        configured = self._async_current_ids(include_ignore=False)
        for discovery in async_discovered_service_info(self.hass, connectable=True):
            if (
                discovery.address not in configured
                and model.is_supported(discovery.name)
                and async_original_entry(self.hass, discovery.address) is None
            ):
                self._discovered_devices[discovery.address] = discovery

        if not self._discovered_devices:
            return await self.async_step_manual()

        options = [
            selector.SelectOptionDict(value=address, label=_title(discovery.name, address))
            for address, discovery in self._discovered_devices.items()
        ]
        options.append(selector.SelectOptionDict(value=MANUAL_ADDRESS, label=MANUAL_ADDRESS))
        schema = probatio.Schema(
            {
                probatio.Required(CONF_ADDRESS): selector.SelectSelector(
                    selector.SelectSelectorConfig(options=options, translation_key=CONF_ADDRESS)
                )
            }
        )
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(schema, user_input),
            errors=errors,
        )

    async def async_step_manual(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Enter an address by hand, optionally with a fixed model and effects."""
        errors: dict[str, str] = {}
        if user_input is not None:
            if is_valid_address(user_input[CONF_ADDRESS]):
                address = normalize_address(user_input[CONF_ADDRESS])
                # See async_step_user: a pending card must not block this either.
                await self.async_set_unique_id(address, raise_on_progress=False)
                self._abort_if_unique_id_configured()
                if async_original_entry(self.hass, address) is not None:
                    return self.async_abort(reason="configured_in_original")
                service_info = async_last_service_info(self.hass, address, connectable=True)
                self._address = address
                self._title = _title(service_info.name if service_info else None, address)
                self._overrides = _chosen_overrides(user_input)
                errors = await self._async_prove_connection()
                if not errors:
                    return await self.async_step_settings()
            else:
                errors[CONF_ADDRESS] = "invalid_address"

        model = await async_get_models(self.hass)
        schema = probatio.Schema(
            {
                probatio.Required(CONF_ADDRESS): selector.TextSelector(),
                **_override_fields(model, {}),
            }
        )
        return self.async_show_form(
            step_id="manual",
            data_schema=self.add_suggested_values_to_schema(schema, user_input),
            errors=errors,
        )

    async def async_step_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for a name and the connection settings, then create the entry.

        The strip has just flashed, so the user knows which one is being named:
        many strips advertise the very same Bluetooth name.
        """
        errors: dict[str, str] = {}
        if user_input is not None:
            name = user_input[CONF_NAME].strip()
            if user_input[CONF_FLASH_AGAIN]:
                errors = await self._async_prove_connection()
                user_input = {**user_input, CONF_FLASH_AGAIN: False}
            elif not name:
                errors[CONF_NAME] = "name_required"
            else:
                return self.async_create_entry(
                    title=name,
                    data={CONF_ADDRESS: self._address, **self._overrides},
                    options={CONF_DELAY: user_input[CONF_DELAY]},
                )

        return self.async_show_form(
            step_id="settings",
            data_schema=self.add_suggested_values_to_schema(
                SETTINGS_SCHEMA, user_input or {CONF_NAME: self._title}
            ),
            description_placeholders={"flashes": str(IDENTIFY_FLASHES)},
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the model and the effects of a configured strip."""
        entry = self._get_reconfigure_entry()
        if user_input is not None:
            # No connection check here: the loaded entry may hold the only
            # connection the strip accepts, and the reload proves the new one.
            return self.async_update_reload_and_abort(
                entry,
                data={CONF_ADDRESS: entry.data[CONF_ADDRESS], **_chosen_overrides(user_input)},
            )

        model = await async_get_models(self.hass)
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=probatio.Schema(_override_fields(model, entry.data)),
        )

    async def _async_prove_connection(self) -> dict[str, str]:
        """Connect once, flash the strip, and return the form errors."""
        try:
            await self._async_connect_once()
        except CharacteristicMissingError as err:
            # The strip answered, so this is not a range problem: the chosen or
            # detected model does not match what the strip offers.
            _LOGGER.debug("%s is not usable: %r", self._address, err)
            return {"base": "unsupported_device"}
        except (ElkError, BleakError, TimeoutError) as err:
            _LOGGER.debug("Could not connect to %s: %s", self._address, err)
            return {"base": "cannot_connect"}
        except Exception:
            _LOGGER.exception("Unexpected error while connecting to %s", self._address)
            return {"base": "unknown"}
        return {}

    async def _async_connect_once(self) -> None:
        """Flash the strip over a throwaway connection and always close it again."""
        device = ElkDevice(
            self.hass,
            self._address,
            await async_get_models(self.hass),
            delay=VALIDATION_DELAY,
            forced_model=self._overrides.get(CONF_MODEL),
        )
        try:
            async with asyncio.timeout(CONNECTION_TIMEOUT):
                await device.update()
            # Shows the user which strip this is before they name it. It ends
            # switched off, the state a newly added light starts with.
            async with asyncio.timeout(IDENTIFY_TIMEOUT):
                await device.identify()
        finally:
            # Also when the flow is cancelled: the strip accepts one connection.
            await device.stop()


class ElkOptionsFlow(OptionsFlowWithReload):
    """Handle the options; Home Assistant reloads the entry when they change."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Manage the options."""
        options = self.config_entry.options
        if user_input is not None:
            # Keep the options that are not in this form: the brightness mode
            # belongs to its select entity.
            return self.async_create_entry(data={**options, **user_input})

        return self.async_show_form(
            step_id="init",
            data_schema=probatio.Schema(
                {
                    probatio.Required(
                        CONF_RESET, default=options.get(CONF_RESET, DEFAULT_RESET)
                    ): selector.BooleanSelector(),
                    probatio.Required(
                        CONF_DELAY, default=options.get(CONF_DELAY, DEFAULT_DELAY)
                    ): DELAY_VALIDATOR,
                }
            ),
        )
