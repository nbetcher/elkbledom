"""One LED strip: high-level intents on top of the protocol and transport."""

import asyncio
import logging
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from typing import Final

from homeassistant.components.bluetooth import BluetoothChange, BluetoothServiceInfoBleak
from homeassistant.core import HomeAssistant, callback
from homeassistant.util import dt as dt_util

from .const import DEFAULT_BRIGHTNESS_MODE, DEFAULT_DELAY, BrightnessMode
from .exceptions import ElkError, UnsupportedCommandError
from .model import Model
from .protocol import ElkProtocol
from .state import ElkState
from .transport import (
    MIC_EXIT_SETTLE,
    RETRY_EXCEPTIONS,
    BLETransport,
    retry_bluetooth_connection_error,
)

_LOGGER = logging.getLogger(__name__)

# How the strip shows itself during setup: off/on cycles, and the time each
# half takes. Slow enough to be seen across a room on any model.
IDENTIFY_FLASHES: Final = 3
IDENTIFY_INTERVAL: Final = 0.5


class ElkDevice:
    """Turn intents into frames and keep the optimistic state.

    The retry decorator wraps whole intents, so leaving music mode and
    multi-frame writes are repeated as one unit.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        address: str,
        model: Model,
        *,
        delay: int = DEFAULT_DELAY,
        forced_model: str | None = None,
        brightness_mode: BrightnessMode = DEFAULT_BRIGHTNESS_MODE,
    ) -> None:
        """Initialize the device.

        Raises NotConnectedError when Home Assistant has no connectable path.
        """
        self.address: Final = address
        self.delay: Final = delay
        self.protocol: Final[ElkProtocol] = ElkProtocol(
            model, lambda: self.transport.advertised_name, forced_model
        )
        self.state: Final = ElkState()
        self.transport: Final[BLETransport] = BLETransport(
            hass, address, delay, protocol=self.protocol
        )
        # Select the model by name before any connection, because the entities
        # read its capabilities when they are created.
        self.protocol.detect_model()
        self._brightness_mode = brightness_mode
        self._effect_speed_restored_from_number = False
        _LOGGER.debug("%s: Using model %s; RSSI: %s", self.name, self.model_name, self.rssi)

    @property
    def bluetooth_address(self) -> str:
        """Return the exact address of the live Bluetooth device."""
        return self.transport.bluetooth_address

    @property
    def name(self) -> str:
        """Return the last real advertised name."""
        return self.transport.name

    @property
    def model(self) -> Model:
        """Return the shared model table."""
        return self.protocol.model

    @property
    def model_name(self) -> str:
        """Return the internal key of the selected model."""
        return self.protocol.model_name

    @property
    def forced_model(self) -> str | None:
        """Return the model chosen by the user, or None for automatic detection."""
        return self.protocol.forced_model

    @property
    def available(self) -> bool:
        """Return whether the strip is reachable."""
        return self.transport.available

    @property
    def rssi(self) -> int | None:
        """Return the latest known signal strength."""
        return self.transport.rssi

    @property
    def is_connected(self) -> bool:
        """Return whether a Bluetooth link is open."""
        return self.transport.is_connected

    @property
    def brightness_mode(self) -> BrightnessMode:
        """Return how brightness changes are sent."""
        return self._brightness_mode

    @property
    def min_color_temp_kelvin(self) -> int:
        """Return the warmest colour temperature."""
        return self.model.get_min_color_temp_kelvin(self.model_name)

    @property
    def max_color_temp_kelvin(self) -> int:
        """Return the coolest colour temperature."""
        return self.model.get_max_color_temp_kelvin(self.model_name)

    @property
    def mic_effect_extended(self) -> bool:
        """Return whether the strip has eight microphone effects instead of four."""
        return self.protocol.mic_effect_extended(self.name)

    def register_callback(self, cb: Callable[[], None]) -> Callable[[], None]:
        """Register a state-update callback and return its unregister function."""
        return self.transport.register_callback(cb)

    def batch(self) -> AbstractAsyncContextManager[None]:
        """Return a context that runs several intents as one action."""
        return self.transport.batch()

    def fire_callbacks(self) -> None:
        """Notify the registered callbacks that the state changed."""
        self.transport.fire_callbacks()

    @callback
    def async_update_ble(
        self, service_info: BluetoothServiceInfoBleak, change: BluetoothChange
    ) -> None:
        """Handle an advertisement from the strip."""
        self.transport.async_update_ble(service_info, change)

    @callback
    def async_unavailable(self, service_info: BluetoothServiceInfoBleak) -> None:
        """Handle that the strip stopped advertising."""
        self.transport.async_unavailable(service_info)

    async def stop(self) -> None:
        """Close the connection and stop all activity."""
        await self.transport.stop()

    async def apply_brightness_mode(self, mode: BrightnessMode) -> None:
        """Use another brightness mode from the next brightness change on."""
        if mode == self._brightness_mode:
            return
        self._brightness_mode = mode
        _LOGGER.debug("%s: Brightness mode changed to %s", self.name, mode)

    def get_color_base(self) -> tuple[int, int, int]:
        """Return the selected colour before brightness scaling."""
        return self.state.get_color_base()

    def restore_effect_speed(self, value: float | str, *, from_number: bool = False) -> None:
        """Restore without I/O; the number's own record wins over light attributes."""
        if self._effect_speed_restored_from_number and not from_number:
            return
        limits = self.model.get_effect_speed_limits(self.model_name)
        try:
            speed = limits.clamp(value)
        except TypeError, ValueError, OverflowError:
            return
        self.state.restore(effect_speed=speed, effect_speed_limits=limits)
        if from_number:
            self._effect_speed_restored_from_number = True

    async def _exit_mic_mode(self) -> bool:
        """Leave music/mic mode before issuing a normal display command.

        The strip stays in music mode -- ignoring color, brightness, effect and
        speed -- until it receives the mic-power-off frame. There is no dedicated
        "exit" opcode; the vendor app's mic toggle sends 7E 04 07 00 FF FF FF 00
        EF, and the strip then accepts the next normal frame. We only send it
        when we believe mic mode is active, so ordinary commands aren't doubled.
        A short settle lets the firmware finish switching modes before the
        caller's frame lands (sent too quickly, the strip drops it and stays
        stuck).

        Returns True when the mic-off frame was sent. The cached flag stays set
        until the caller's own frame is through (``_mic_exit_done``), so a retry
        of the intent, or the next command after a failure, sends mic-off again
        instead of talking to a strip that may still be in music mode because
        the first mic-off went down with a dying link.
        """
        if not self.state.mic_enabled:
            return False
        _LOGGER.debug("%s: Leaving music mode before a normal command", self.name)
        await self.transport.write_frame(ElkProtocol.mic_power(False))
        await asyncio.sleep(MIC_EXIT_SETTLE)
        return True

    def _mic_exit_done(self, left_mic: bool) -> None:
        """Record the mode change once the caller's frame has landed.

        The retry decorator publishes it with the rest of the intent's state.
        """
        if left_mic:
            self.state.mic_enabled = False

    @retry_bluetooth_connection_error
    async def set_color_temp(self, value: int) -> None:
        """Set the colour temperature as a warm percentage (0-100)."""
        warm = max(0, min(int(value), 100))
        await self.transport.write_frame(
            self.model.get_color_temp_cmd(self.model_name, warm, 100 - warm)
        )
        self.state.color_temp = warm
        self.state.effect = None

    @retry_bluetooth_connection_error
    async def set_color_temp_kelvin(self, value: int, brightness: int | None) -> None:
        """Set the colour temperature in Kelvin together with the brightness."""
        min_temp = self.min_color_temp_kelvin
        max_temp = self.max_color_temp_kelvin
        value = min(max(value, min_temp), max_temp)
        if brightness is None:
            brightness = self.state.brightness

        # 0 = warmest (min_temp), 1 = coolest (max_temp)
        t = (value - min_temp) / (max_temp - min_temp) if max_temp > min_temp else 1.0

        # Built once; doubles as the capability probe (empty -> RGB fallback below).
        cmd = self.model.get_color_temp_cmd(self.model_name, int((1.0 - t) * 100), int(t * 100))
        if cmd:
            # Set brightness with the model's companion frame (normally the white
            # channel; see Model.get_color_temp_brightness_cmd for the models
            # whose white command would overwrite the temperature). Send both as
            # one atomic operation so the pair can't be interleaved by another
            # command on the same device (an empty companion is skipped).
            level_cmd = self.model.get_color_temp_brightness_cmd(self.model_name, brightness)
            left_mic = await self._exit_mic_mode()
            await self.transport.write_frames(cmd, level_cmd)
            self._mic_exit_done(left_mic)
            # Cache only after the write succeeds, and brightness only if it was
            # actually transmitted (no companion frame -> nothing applied it).
            self.state.color_temp_kelvin = value
            self.state.effect = None
            if level_cmd:
                self.state.brightness = brightness
            else:
                _LOGGER.debug("%s: Model has no brightness frame for color temp", self.name)
            return

        # RGB emulation for models without a native color_temp command
        warm = (255, 138, 18)  # Warm white ~1800K
        cool = (180, 220, 255)  # Cool white ~7000K
        r = int(warm[0] + (cool[0] - warm[0]) * t)
        g = int(warm[1] + (cool[1] - warm[1]) * t)
        b = int(warm[2] + (cool[2] - warm[2]) * t)
        scale = brightness / 255.0
        scaled = (int(r * scale), int(g * scale), int(b * scale))

        # Write directly (not via the decorated set_color) so the retry of this
        # method doesn't nest with set_color's.
        color_cmd = self.model.get_color_cmd(self.model_name, *scaled)
        if not color_cmd:
            raise UnsupportedCommandError("color_temp_not_supported", name=self.name)
        left_mic = await self._exit_mic_mode()
        await self.transport.write_frame(color_cmd)
        self._mic_exit_done(left_mic)
        # The base stays unscaled so later brightness changes start from it.
        self.state.rgb_color = scaled
        self.state.rgb_color_base = (r, g, b)
        self.state.effect = None
        self.state.color_temp_kelvin = value
        self.state.brightness = brightness

    @retry_bluetooth_connection_error
    async def set_color(self, rgb: tuple[int, int, int], is_base_color: bool = False) -> None:
        """Set an RGB colour; a base colour is remembered for brightness scaling."""
        color_cmd = self.model.get_color_cmd(self.model_name, *rgb)
        if not color_cmd:
            # White/temp-only models have no color command; don't pollute the
            # cached RGB state with a write that never happened.
            raise UnsupportedCommandError("rgb_color_not_supported", name=self.name)
        left_mic = await self._exit_mic_mode()
        await self.transport.write_frame(color_cmd)
        self._mic_exit_done(left_mic)
        self.state.rgb_color = rgb
        self.state.effect = None
        if is_base_color:
            self.state.rgb_color_base = rgb

    @retry_bluetooth_connection_error
    async def set_white(self, intensity: int | None) -> None:
        """Show white at an intensity of 1-255 (None means full)."""
        intensity = 255 if intensity is None else max(1, min(int(intensity), 255))
        white_cmd = self.model.get_white_cmd(self.model_name, intensity)
        if not white_cmd:
            raise UnsupportedCommandError("white_not_supported", name=self.name)
        left_mic = await self._exit_mic_mode()
        await self.transport.write_frame(white_cmd)
        self._mic_exit_done(left_mic)
        self.state.brightness = intensity
        self.state.effect = None

    @retry_bluetooth_connection_error
    async def set_brightness(self, intensity: int) -> None:
        """Set the brightness (1-255) the way the brightness mode asks for."""
        value = max(1, min(int(intensity), 255))
        mode = self._brightness_mode
        native_cmd = self.model.get_brightness_cmd(self.model_name, value)
        has_rgb = bool(self.model.get_color_cmd(self.model_name, 255, 255, 255))
        # Auto is capability selection, not transport-error recovery. An RGB
        # fallback after a transient native failure would stop a running effect,
        # so the intent retries the same native command instead.
        use_native = mode == BrightnessMode.NATIVE or (
            mode != BrightnessMode.RGB and bool(native_cmd)
        )
        if not (native_cmd if use_native else has_rgb):
            raise UnsupportedCommandError("brightness_not_supported", name=self.name)

        left_mic = await self._exit_mic_mode()
        if use_native:
            await self.transport.write_frame(native_cmd)
        else:
            await self._write_scaled_rgb(value)
        self._mic_exit_done(left_mic)
        # Cache only after a successful write so a failed command never leaves
        # the reported brightness ahead of the device.
        self.state.brightness = value

    async def _write_scaled_rgb(self, brightness: int) -> None:
        """Dim by writing the base colour scaled to the brightness.

        Always scale from the base colour, not the already scaled one, to avoid
        cumulative scaling.
        """
        base = self.state.rgb_color_base
        scale = brightness / 255.0
        r, g, b = (int(channel * scale) for channel in base)
        if not (r or g or b) and any(base):
            # Truncation must not dim a lit colour to black while HA reports
            # the light on: keep its strongest channel(s) at the lowest step
            # (the same floor the model table applies to native brightness).
            peak = max(base)
            r, g, b = (1 if channel == peak else 0 for channel in base)
        await self.transport.write_frame(self.model.get_color_cmd(self.model_name, r, g, b))
        self.state.rgb_color = (r, g, b)
        self.state.effect = None

    @retry_bluetooth_connection_error
    async def set_effect_speed(self, value: float) -> None:
        """Set the speed of effects within the model's limits."""
        limits = self.model.get_effect_speed_limits(self.model_name)
        try:
            speed = limits.validate(value)
        except (TypeError, ValueError, OverflowError) as err:
            raise UnsupportedCommandError(
                "effect_speed_out_of_range",
                name=self.name,
                minimum=str(limits.minimum),
                maximum=str(limits.maximum),
            ) from err
        await self.transport.write_frame(self.model.get_effect_speed_cmd(self.model_name, speed))
        self.state.effect_speed = speed

    @retry_bluetooth_connection_error
    async def set_effect(self, value: int) -> None:
        """Start an effect by its value."""
        effect_cmd = self.model.get_effect_cmd(self.model_name, value)
        if not effect_cmd:
            raise UnsupportedCommandError(
                "effect_value_not_supported", name=self.name, value=str(value)
            )
        left_mic = await self._exit_mic_mode()
        await self.transport.write_frame(effect_cmd)
        self._mic_exit_done(left_mic)
        self.state.effect = value

    @retry_bluetooth_connection_error
    async def set_mic_effect(self, value: int) -> None:
        """Set the microphone (music mode) effect.

        ELK/DOM strips have 4 effects (0x80-0x83); only MELK/MODELX have 8
        (0x80-0x87). The vendor app clamps the value to the model's range, so we
        do the same instead of sending an out-of-range byte. Selecting an effect
        puts the strip in music mode, so we record that here; the next normal
        command then knows to send an explicit mic-off first.
        """
        frame = ElkProtocol.mic_eq(value, extended=self.mic_effect_extended)
        await self.transport.write_frame(frame)
        self.state.mic_effect = frame[3]
        self.state.mic_enabled = True

    @retry_bluetooth_connection_error
    async def set_mic_sensitivity(self, value: int) -> None:
        """Set the microphone sensitivity (0-100)."""
        if not 0 <= value <= 100:
            raise UnsupportedCommandError("mic_sensitivity_out_of_range", name=self.name)
        await self.transport.write_frame(ElkProtocol.mic_sensitivity(value))
        self.state.mic_sensitivity = value

    @retry_bluetooth_connection_error
    async def enable_mic(self) -> None:
        """Enter music mode."""
        await self.transport.write_frame(ElkProtocol.mic_power(True))
        self.state.mic_enabled = True

    @retry_bluetooth_connection_error
    async def disable_mic(self) -> None:
        """Leave music mode.

        Same frame as the automatic exit in _exit_mic_mode; the settle keeps a
        color/effect command issued right after the toggle from arriving before
        the strip has left music mode.
        """
        await self.transport.write_frame(ElkProtocol.mic_power(False))
        self.state.mic_enabled = False
        # Publish before the settle, so the switch does not lag behind.
        self.fire_callbacks()
        await asyncio.sleep(MIC_EXIT_SETTLE)

    @retry_bluetooth_connection_error
    async def turn_on(self) -> None:
        """Turn the strip on."""
        await self.transport.write_frame(self.model.get_turn_on_cmd(self.model_name))
        self.state.is_on = True

    @retry_bluetooth_connection_error
    async def turn_off(self) -> None:
        """Turn the strip off."""
        await self.transport.write_frame(self.model.get_turn_off_cmd(self.model_name))
        self.state.is_on = False

    async def identify(self) -> None:
        """Flash the strip so the user can see which one it is.

        It ends switched off, which is also the state Home Assistant assumes for
        a strip that was just added.
        """
        async with self.batch():
            for _ in range(IDENTIFY_FLASHES):
                await self.turn_on()
                await asyncio.sleep(IDENTIFY_INTERVAL)
                await self.turn_off()
                await asyncio.sleep(IDENTIFY_INTERVAL)

    @retry_bluetooth_connection_error
    async def set_scheduler_on(self, days: int, hours: int, minutes: int, enabled: bool) -> None:
        """Program the strip's on timer; days is a weekday bit mask."""
        await self.transport.write_frame(
            ElkProtocol.scheduler(days, hours, minutes, enabled, off=False)
        )

    @retry_bluetooth_connection_error
    async def set_scheduler_off(self, days: int, hours: int, minutes: int, enabled: bool) -> None:
        """Program the strip's off timer; days is a weekday bit mask."""
        await self.transport.write_frame(
            ElkProtocol.scheduler(days, hours, minutes, enabled, off=True)
        )

    @retry_bluetooth_connection_error
    async def sync_time(self) -> None:
        """Set the strip's clock to Home Assistant's local time."""
        now = dt_util.now()
        # The strip's weekday byte is Sunday-based (Sun=0 .. Sat=6).
        # isoweekday() is Mon=1..Sun=7, so mod 7 maps Sunday to 0.
        await self.transport.write_frame(
            self.model.get_sync_time_cmd(
                self.model_name, now.hour, now.minute, now.second, now.isoweekday() % 7
            )
        )

    @retry_bluetooth_connection_error
    async def custom_time(self, hour: int, minute: int, second: int, day_of_week: int) -> None:
        """Set the strip's clock to a chosen time (Sunday is day 0)."""
        await self.transport.write_frame(
            self.model.get_custom_time_cmd(self.model_name, hour, minute, second, day_of_week)
        )

    async def query_state(self) -> None:
        """Send the model's optional state query over an open connection."""
        # Not retried: the query is optional and must not open a connection.
        if not self.is_connected:
            return
        query_cmd = self.model.get_query_cmd(self.model_name)
        if not query_cmd:
            return
        try:
            await self.transport.write_frame(query_cmd)
        except (ElkError, *RETRY_EXCEPTIONS) as err:
            _LOGGER.debug("%s: Query command failed: %r", self.name, err)
            return
        await asyncio.sleep(0.2)

    @retry_bluetooth_connection_error
    async def update(self) -> None:
        """Prove that a usable connection exists.

        The strips have no reliable readback, but a refresh must still prove that
        a usable GATT connection and characteristics exist. Failures propagate
        to Home Assistant instead of being published as a successful refresh.
        """
        if self.state.is_on is None:
            self.state.is_on = False
            self.state.rgb_color = (0, 0, 0)
            self.state.color_temp_kelvin = 5000
            self.state.brightness = 255
        await self.transport.connect()
        self.transport.refresh_rssi()
