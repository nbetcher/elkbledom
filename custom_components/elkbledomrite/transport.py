"""Bluetooth connection, write path and availability of one strip."""

import asyncio
import contextlib
import logging
from collections.abc import AsyncGenerator, Callable, Coroutine, Sequence
from dataclasses import dataclass
from functools import wraps
from typing import TYPE_CHECKING, Any, Concatenate, Final, override

from bleak.backends.characteristic import BleakGATTCharacteristic
from bleak.backends.device import BLEDevice
from bleak.backends.service import BleakGATTServiceCollection
from bleak.exc import BleakDBusError, BleakError
from bleak_retry_connector import (
    BLEAK_RETRY_EXCEPTIONS,
    BleakClientWithServiceCache,
    BleakNotFoundError,
    establish_connection,
)
from homeassistant.components.bluetooth import (
    BluetoothChange,
    BluetoothServiceInfoBleak,
    async_ble_device_from_address,
    async_last_service_info,
)
from homeassistant.core import HomeAssistant, callback

from .address import addresses_equal
from .exceptions import (
    CharacteristicMissingError,
    ElkError,
    NotConnectedError,
    UnsupportedCommandError,
)

if TYPE_CHECKING:
    from .device import ElkDevice
    from .protocol import ElkProtocol

_LOGGER = logging.getLogger(__name__)

DEFAULT_ATTEMPTS: Final = 3
BLEAK_BACKOFF_TIME: Final = 0.25
# Minimum spacing between consecutive BLE writes to one strip. These controllers
# silently drop a frame that arrives too soon after the previous one; the vendor
# Android app paces its multi-frame sequences ~450ms apart. We keep a small gap
# on every write (collision avoidance, barely perceptible) and add a longer
# settle specifically after a mode switch (see MIC_EXIT_SETTLE). Enforced as a
# min-gap-since-last-write so a single command after idle pays nothing.
COMMAND_GAP: Final = 0.15
# Extra settle after the mic-power-off frame so the firmware finishes leaving
# music mode before the following color/effect frame lands. Used by ElkDevice.
MIC_EXIT_SETTLE: Final = 0.3
RETRY_EXCEPTIONS: Final = (BleakDBusError, *BLEAK_RETRY_EXCEPTIONS, TimeoutError)


def retry_bluetooth_connection_error[**P, R](
    func: Callable[Concatenate[ElkDevice, P], Coroutine[Any, Any, R]],
) -> Callable[Concatenate[ElkDevice, P], Coroutine[Any, Any, R]]:
    """Retry a whole device intent on a Bluetooth error.

    The strip may disconnect at any time, so the operation has to be repeated.
    """

    @wraps(func)
    async def _async_wrap(self: ElkDevice, /, *args: P.args, **kwargs: P.kwargs) -> R:
        # The retry boundary owns the complete intent, including multi-frame
        # sequences and cache publication. BLETransport.operation is reentrant
        # for this task, so nested write_frame calls cannot deadlock.
        async with self.transport.operation():
            for attempt in range(1, DEFAULT_ATTEMPTS + 1):
                try:
                    result = await func(self, *args, **kwargs)
                    self.transport.fire_callbacks()
                    return result
                except ElkError:
                    self.transport.note_command_failure()
                    raise
                except RETRY_EXCEPTIONS as err:
                    # The connector also uses BleakNotFoundError for an
                    # exhausted connect timeout. That does not prove the
                    # device is absent: retry with HA's current route.
                    missing_device = isinstance(err, BleakNotFoundError) and not isinstance(
                        err.__cause__, TimeoutError
                    )
                    _LOGGER.debug(
                        "%s: %s failed (%s/%s): %r",
                        self.name,
                        func.__name__,
                        attempt,
                        DEFAULT_ATTEMPTS,
                        err,
                    )
                    if missing_device or attempt >= DEFAULT_ATTEMPTS:
                        # Every attempt may have reused one link that still
                        # reports connected. Close it so the next command
                        # starts on a fresh connection.
                        await self.transport.recycle_failed_connection()
                        self.transport.note_command_failure()
                        raise NotConnectedError("communication_failed", name=self.name) from err
                    await asyncio.sleep(BLEAK_BACKOFF_TIME)

        raise RuntimeError("Bluetooth retry loop exhausted")

    return _async_wrap


@dataclass
class _ConnectionAttemptBudget:
    """Physical connection budget shared by one serialized operation."""

    name: str
    remaining: int = DEFAULT_ATTEMPTS
    last_error: Exception | None = None

    def consume(self) -> None:
        """Take one connection attempt, or fail when none are left."""
        if self.remaining <= 0:
            _LOGGER.debug("%s: Connection attempt limit (%s) reached", self.name, DEFAULT_ATTEMPTS)
            raise NotConnectedError("connection_failed", name=self.name) from self.last_error
        self.remaining -= 1


class _BudgetedBleakClient(BleakClientWithServiceCache):
    """Retain connector behavior while bounding its separate transient retries."""

    def __init__(
        self, *args: Any, connection_budget: _ConnectionAttemptBudget, **kwargs: Any
    ) -> None:
        """Initialize the client with the budget of the running operation."""
        self._connection_budget = connection_budget
        super().__init__(*args, **kwargs)

    @override
    async def connect(self, **kwargs: Any) -> None:
        """Connect, counting this attempt against the budget."""
        # max_attempts in bleak-retry-connector does not cap transient errors.
        # Count actual connect calls, including its internal retries. The
        # budget is passed per operation, never patched into dependency globals.
        self._connection_budget.consume()
        try:
            await super().connect(**kwargs)
        except RETRY_EXCEPTIONS as err:
            self._connection_budget.last_error = err
            raise


def _is_writable(char: BleakGATTCharacteristic) -> bool:
    """Return whether the characteristic accepts writes."""
    return "write" in char.properties or "write-without-response" in char.properties


def _requires_response(char: BleakGATTCharacteristic) -> bool:
    """Return whether the characteristic only accepts writes with a response."""
    return "write" in char.properties and "write-without-response" not in char.properties


class BLETransport:
    """Own the connection to one strip.

    This covers the connection lifecycle, the paced write path, availability
    and its callbacks, the MELK/MODELX login, characteristic resolution,
    notifications and the idle disconnect. Everything that depends on the model
    comes from the injected ElkProtocol.
    """

    def __init__(
        self, hass: HomeAssistant, address: str, delay: int, *, protocol: ElkProtocol
    ) -> None:
        """Initialize the transport.

        Raises NotConnectedError when Home Assistant has no connectable path.
        """
        self._hass = hass
        self._address = address
        self._delay = delay
        self._protocol = protocol
        self._connect_lock = asyncio.Lock()
        # Serializes whole write operations (connect + write) for THIS device so
        # concurrent commands can't interleave on the characteristic and the idle
        # disconnect can't tear down the client mid-write. It is per-instance, so
        # it never blocks commands to other devices.
        self._operation_lock = asyncio.Lock()
        self._operation_owner: asyncio.Task[Any] | None = None
        self._operation_depth = 0
        self._connection_budget: _ConnectionAttemptBudget | None = None
        self._batch_depth = 0
        self._client: BleakClientWithServiceCache | None = None
        self._stopped = False
        self._notifications_enabled = False
        # Loop time of the last GATT write, used to pace consecutive writes by
        # COMMAND_GAP. None until the first write.
        self._last_write_at: float | None = None
        self._disconnect_timer: asyncio.TimerHandle | None = None
        # Strong reference to the in-flight idle-disconnect task (asyncio only
        # keeps a weak ref, so without this it can be GC'd mid-await).
        self._disconnect_task: asyncio.Task[None] | None = None
        self._expected_disconnect = False
        self._read_uuid: str | None = None
        self._write_uuid: str | None = None
        self._write_requires_response = False
        self._callbacks: list[Callable[[], None]] = []
        # A state push was requested while a batch was open; sent when it closes.
        self._callbacks_pending = False
        # Optimistic until the strip is proven gone: it stops advertising while
        # not connected, or a command fails while HA has no connectable path left
        # (see note_command_failure).
        self._available = True
        self._advertisement_available = True
        self._rssi: int | None = None
        # Last real advertised name: never just the address.
        self._advertised_name: str | None = None

        # A connectable path is needed (a proxy or a local adapter), not just a
        # device that some scanner can hear.
        if (device := self._fresh_ble_device()) is None:
            raise NotConnectedError("no_connectable_path", address=address)
        self._device = device
        self._adopt_device(device)
        self.refresh_rssi()

    def _fresh_ble_device(self) -> BLEDevice | None:
        """Return the current best connectable local-adapter or proxy path."""
        return async_ble_device_from_address(self._hass, self._address, connectable=True)

    def _adopt_device(self, device: BLEDevice) -> None:
        """Use the device for future connects and keep the last real name.

        A scanner record can arrive without a local name (it often travels only
        in the scan response) or with just the address as its name. The model,
        the MELK/MODELX login and the notification policy are all decided from
        the name, so a nameless record must not erase what an earlier
        advertisement already proved.
        """
        self._device = device
        if device.name and not addresses_equal(device.name, device.address):
            self._advertised_name = device.name

    @contextlib.asynccontextmanager
    async def operation(self) -> AsyncGenerator[None]:
        """Serialize complete device operations with task-local reentrancy."""
        task = asyncio.current_task()
        if task is not None and self._operation_owner is task:
            self._operation_depth += 1
            try:
                yield
            finally:
                self._operation_depth -= 1
            return

        await self._operation_lock.acquire()
        self._operation_owner = task
        self._operation_depth = 1
        self._connection_budget = _ConnectionAttemptBudget(self.name)
        try:
            yield
        finally:
            self._connection_budget = None
            self._operation_depth = 0
            self._operation_owner = None
            self._operation_lock.release()

    @contextlib.asynccontextmanager
    async def batch(self) -> AsyncGenerator[None]:
        """Hold the device lock and connection for a multi-intent action."""
        async with self.operation():
            self._batch_depth += 1
            try:
                yield
            finally:
                self._batch_depth -= 1
                if self._batch_depth == 0:
                    self._reset_disconnect_timer()
                    if self._callbacks_pending:
                        # One push for the whole action, also when it failed
                        # part-way: the steps that did land must be published.
                        try:
                            self.fire_callbacks()
                        except Exception:
                            # Never let a state push mask the action's own outcome.
                            _LOGGER.exception("%s: State push after a batch failed", self.name)

    @property
    def advertised_name(self) -> str | None:
        """Return the last real advertised name, or None when there was none."""
        return self._advertised_name

    @property
    def name(self) -> str:
        """Return the best name available for the strip."""
        return self._advertised_name or self._device.name or self._device.address

    @property
    def address(self) -> str:
        """Return the address this transport was created for."""
        return self._address

    @property
    def bluetooth_address(self) -> str:
        """Return the exact address of the live device.

        Home Assistant's Bluetooth indexes are case-sensitive.
        """
        return self._device.address

    @property
    def rssi(self) -> int | None:
        """Return the latest known signal strength."""
        return self._rssi

    @property
    def available(self) -> bool:
        """Return whether the strip is advertising, connected, or was recently."""
        return self._available

    @property
    def is_connected(self) -> bool:
        """Return whether a Bluetooth link is open."""
        return self._client is not None and self._client.is_connected

    def register_callback(self, callback_fn: Callable[[], None]) -> Callable[[], None]:
        """Register a state-update callback and return its unregister function."""

        def unregister() -> None:
            if callback_fn in self._callbacks:
                self._callbacks.remove(callback_fn)

        self._callbacks.append(callback_fn)
        return unregister

    def fire_callbacks(self) -> None:
        """Notify every registered listener that the state changed.

        Inside ``batch()`` the push is held back until the batch closes, so one
        multi-step action publishes a single final state instead of every
        half-applied step (new colour with the old brightness, and so on).
        """
        if self._batch_depth > 0:
            self._callbacks_pending = True
            return
        self._callbacks_pending = False
        for callback_fn in list(self._callbacks):
            callback_fn()

    def set_available(self, available: bool) -> None:
        """Flip availability and push it only on a real change."""
        if available == self._available:
            return
        self._available = available
        if available:
            _LOGGER.info("%s is available again", self.name)
        else:
            _LOGGER.info("%s is unavailable", self.name)
        self.fire_callbacks()

    def note_command_failure(self) -> None:
        """Reflect a failed command in availability without latching it off.

        Home Assistant hands an advertisement to this integration only when its
        payload changed or the address had dropped out of the connectable
        history, and it skips unavailable entities in service calls. So if a
        failed command marked the strip unavailable while HA can still see it,
        nothing would ever mark it available again: the advertisements are
        identical and no command can reach the write path. Report unavailable
        only when HA itself has no connectable path left; the strip's next
        advertisement is then always delivered and restores availability. While
        a path exists the command just raises, and ``async_unavailable`` owns
        the "gone" signal.
        """
        if self._fresh_ble_device() is None:
            self.set_available(False)

    async def recycle_failed_connection(self) -> None:
        """Close a link that kept failing, so the next command gets a fresh one.

        A write can keep failing while the stack still reports the link as up
        (a proxy GATT timeout, a stale handle). The retries then reuse that same
        client, and with delay 0 nothing else would ever replace it.
        """
        if not self.is_connected:
            return
        try:
            await self._execute_disconnect()
        except Exception:  # noqa: BLE001 - the caller reports the command failure itself
            _LOGGER.debug("%s: Could not close the failed connection", self.name, exc_info=True)

    @callback
    def async_update_ble(
        self, service_info: BluetoothServiceInfoBleak, change: BluetoothChange
    ) -> None:
        """Refresh the connectable device and RSSI from a live advertisement.

        Reconnects then target the present best path, and a fresh advertisement
        is proof that the strip is reachable.
        """
        self._adopt_device(service_info.device)
        self._rssi = service_info.rssi
        self._advertisement_available = True
        self.set_available(True)

    @callback
    def async_unavailable(self, service_info: BluetoothServiceInfoBleak) -> None:
        """Mark unavailable when the strip stops advertising.

        Guarded by the live connection: a strip we hold a link to may stop
        advertising, so the "gone" signal is ignored while connected. When the
        link later drops unexpectedly, or a command fails with no connectable
        path left, availability flips through those paths instead (avoids
        flapping on a busy single radio).
        """
        self._advertisement_available = False
        if self.is_connected:
            return
        self.set_available(False)

    def refresh_rssi(self) -> None:
        """Take the signal strength from the latest connectable advertisement."""
        if service_info := async_last_service_info(self._hass, self._address, connectable=True):
            self._rssi = service_info.rssi

    async def connect(self) -> None:
        """Open the connection if it is not open yet."""
        # Serialize connect as a whole operation (same lock every write takes) so
        # the idle-disconnect can't tear down mid-connect and a concurrent write
        # can't interleave.
        async with self.operation():
            await self._ensure_connected()

    async def write_frame(self, data: Sequence[int] | None) -> None:
        """Send one command frame."""
        if not data:
            raise UnsupportedCommandError("command_not_supported", name=self.name)
        # Serialize the connect+write as one unit so overlapping commands to the
        # same device can't interleave, and the idle-disconnect can't run between
        # _ensure_connected() and the actual write (which would null out _client).
        async with self.operation():
            await self._ensure_connected()
            await self._write_while_connected(data)

    async def write_frames(self, *data_items: Sequence[int] | None) -> None:
        """Send several command frames as one unit, skipping empty ones.

        A paired sequence (e.g. color-temp + white) can then not be interleaved
        by a competing command on the same device.
        """
        items = [data for data in data_items if data]
        if not items:
            return
        async with self.operation():
            await self._ensure_connected()
            for data in items:
                await self._write_while_connected(data)

    async def _write_while_connected(self, data: Sequence[int]) -> None:
        """Pace and send one frame over the open link."""
        if self._client is None or not self._client.is_connected or not self._write_uuid:
            # Retryable on purpose (BleakError, not NotConnectedError): the link
            # can drop between _ensure_connected() and this write, for example
            # while notifications were being enabled. The intent's retry loop
            # reconnects inside its connection budget and still ends in
            # NotConnectedError once that budget is spent.
            raise BleakError(f"{self.name}: write attempted while disconnected")
        # Pace consecutive frames: these strips drop a write that arrives too
        # soon after the previous one. Only delays when commands are bunched
        # (a lone command after idle finds the gap already elapsed).
        if self._last_write_at is not None:
            gap = COMMAND_GAP - (self._hass.loop.time() - self._last_write_at)
            if gap > 0:
                await asyncio.sleep(gap)
        payload = bytes(data)
        _LOGGER.debug("%s: Sending BLE command: %s", self.name, payload.hex(" "))
        await self._client.write_gatt_char(
            self._write_uuid, payload, response=self._write_requires_response
        )
        self._last_write_at = self._hass.loop.time()
        self._reset_disconnect_timer()
        # A successful write proves the strip is reachable even when it isn't
        # advertising (e.g. while we hold the connection).
        self.set_available(True)

    async def _ensure_connected(self) -> None:
        """Ensure that a usable connection is open."""
        if self._stopped:
            raise NotConnectedError("integration_unloaded", name=self.name)
        if self._connect_lock.locked():
            _LOGGER.debug("%s: Waiting for the connection in progress", self.name)
        if self.is_connected:
            self._reset_disconnect_timer()
            return
        async with self._connect_lock:
            # Check again while holding the lock
            if self.is_connected:
                self._reset_disconnect_timer()
                return

            _LOGGER.debug("%s: Connecting; RSSI: %s", self.name, self.rssi)
            if (fresh_device := self._fresh_ble_device()) is None:
                raise NotConnectedError("no_connectable_path", address=self._address)
            self._adopt_device(fresh_device)
            client = await establish_connection(
                _BudgetedBleakClient,
                fresh_device,
                self.name,
                self._disconnected,
                # Non-transient failures return to the intent retry loop, which
                # looks up a fresh device first. The client also counts the
                # connector's internal transient retries against the SAME
                # operation-wide physical budget.
                max_attempts=1,
                connection_budget=self._connection_budget,
            )
            _LOGGER.debug("%s: Connected; RSSI: %s", self.name, self.rssi)

            self._client = client
            self._notifications_enabled = False
            # A new link: a drop from here on is unexpected until we close it
            # ourselves. (The idle timer cannot clear this inside a batch.)
            self._expected_disconnect = False
            try:
                await self._set_up_connection(client)
            except BaseException:
                # A config-flow timeout can cancel during login or notification
                # setup. Keep ownership of the connected client until it closes.
                try:
                    await self._execute_disconnect()
                except Exception:  # noqa: BLE001 - preserve the original setup failure
                    _LOGGER.debug(
                        "%s: Cleanup after a failed connection setup failed",
                        self.name,
                        exc_info=True,
                    )
                raise

    async def _set_up_connection(self, client: BleakClientWithServiceCache) -> None:
        """Log in, resolve the characteristics and enable notifications."""
        services = client.services

        # MELK/MODELX devices require their login frames before normal I/O.
        # Decided from the last real name: the live record may be nameless.
        if self._protocol.requires_login(self.name):
            await self._login(client, services)

        if not self._resolve_characteristics(services):
            # A cached service table without the characteristic would fail every
            # later connect the same way. Drop it so the next one rediscovers.
            await client.clear_cache()
            raise CharacteristicMissingError("characteristic_missing", name=self.name)

        self.set_available(True)
        self._reset_disconnect_timer()
        await self._enable_notifications(client)

    async def _login(
        self, client: BleakClientWithServiceCache, services: BleakGATTServiceCollection
    ) -> None:
        """Send the login frames.

        A link that drops meanwhile is an ordinary transient failure: the
        BleakError reaches the intent's retry loop, which reconnects and logs in
        again inside the same budget.
        """
        write_uuid = self._protocol.write_uuid()
        char = services.get_characteristic(write_uuid) if write_uuid else None
        if char is None:
            _LOGGER.debug("%s: Login characteristic %s not found", self.name, write_uuid)
            # As in _set_up_connection: do not keep an incomplete service table.
            await client.clear_cache()
            raise NotConnectedError("login_failed", name=self.name)
        if not _is_writable(char):
            _LOGGER.debug("%s: Login characteristic %s is not writable", self.name, write_uuid)
            raise NotConnectedError("login_failed", name=self.name)

        _LOGGER.debug("%s: Logging in through %s", self.name, char.uuid)
        for frame in self._protocol.login_frames():
            await client.write_gatt_char(char.uuid, frame, response=_requires_response(char))
            await asyncio.sleep(self._protocol.login_step_delay())
        _LOGGER.debug("%s: Login completed", self.name)

    async def _enable_notifications(self, client: BleakClientWithServiceCache) -> None:
        """Enable notifications when the strip has them; they are optional."""
        if not self._protocol.uses_notifications(self.name):
            return
        if self._read_uuid is None:
            _LOGGER.debug("%s: No notify characteristic, skipping notifications", self.name)
            return
        try:
            await client.start_notify(self._read_uuid, self._notification_handler)
        except RETRY_EXCEPTIONS as err:
            _LOGGER.debug("%s: Notifications could not be enabled: %r", self.name, err)
            return
        self._notifications_enabled = True
        _LOGGER.debug("%s: Notifications enabled", self.name)

    def _notification_handler(self, _sender: BleakGATTCharacteristic, data: bytearray) -> None:
        """Log a notification.

        These ELK-BLE* strips echo every command we write back on the notify
        characteristic; they do not emit reliable status frames. The echoed
        brightness/white command (7e 04 01 <i> ff 00 ff 00 ef) looks like a
        status reply that reports RGB magenta at 0% brightness. The command
        methods are the source of truth for power/colour/brightness, so never
        overwrite state from these echoes.
        """
        _LOGGER.debug("%s: Notification (command echo): %s", self.name, data.hex(" "))

    def _resolve_characteristics(self, services: BleakGATTServiceCollection) -> bool:
        """Resolve the characteristics and return whether the strip is writable."""
        for service in services:
            for char in service.characteristics:
                _LOGGER.debug(
                    "%s: Service %s has characteristic %s (properties: %s)",
                    self.name,
                    service.uuid,
                    char.uuid,
                    char.properties,
                )

        self._read_uuid = None
        self._write_uuid = None
        self._write_requires_response = False

        read_uuid = self._protocol.read_uuid()
        read_char = services.get_characteristic(read_uuid) if read_uuid else None
        if read_char is not None and (
            "notify" in read_char.properties or "indicate" in read_char.properties
        ):
            self._read_uuid = read_char.uuid
        else:
            _LOGGER.debug("%s: No usable notify characteristic %s", self.name, read_uuid)

        write_uuid = self._protocol.write_uuid()
        write_char = services.get_characteristic(write_uuid) if write_uuid else None
        if write_char is None or not _is_writable(write_char):
            _LOGGER.debug("%s: No usable write characteristic %s", self.name, write_uuid)
            return False
        self._write_uuid = write_char.uuid
        self._write_requires_response = _requires_response(write_char)
        self._protocol.refine_by_handle(write_char.handle)
        # Notifications contain command echoes only and are optional. A valid
        # write characteristic is sufficient for this optimistic integration.
        return True

    def _reset_disconnect_timer(self) -> None:
        """Restart the idle-disconnect timer."""
        if self._disconnect_timer:
            self._disconnect_timer.cancel()
            self._disconnect_timer = None
        if self._batch_depth > 0 or self._stopped or not self.is_connected:
            return
        self._expected_disconnect = False
        # A delay of 0 keeps the connection open.
        if self._delay:
            self._disconnect_timer = self._hass.loop.call_later(self._delay, self._disconnect)

    def _disconnected(self, client: BleakClientWithServiceCache) -> None:
        """Handle a closed link."""
        if self._expected_disconnect:
            # A disconnect we asked for (idle timeout, stop) says nothing about
            # reachability. A connected strip stops advertising, so applying the
            # remembered "no advertisements" signal here would mark a working
            # strip unavailable after every long-held link.
            _LOGGER.debug("%s: Disconnected; RSSI: %s", self.name, self.rssi)
            return
        _LOGGER.debug("%s: Unexpectedly disconnected; RSSI: %s", self.name, self.rssi)
        if not self._advertisement_available:
            self.set_available(False)

    def _disconnect(self) -> None:
        """Start the idle disconnect."""
        self._disconnect_timer = None
        # Keep a strong reference (asyncio holds only a weak one) so the task
        # can't be garbage-collected mid-await, which would leak the connection.
        self._disconnect_task = asyncio.create_task(self._execute_timed_disconnect())

    async def stop(self) -> None:
        """Close the connection and release the timer and task."""
        _LOGGER.debug("%s: Stop", self.name)
        self._stopped = True
        # Cancel the pending idle-disconnect timer so it can't fire after the
        # instance is torn down -- otherwise a live TimerHandle bound to
        # self._disconnect keeps the instance alive for up to `delay` seconds.
        if self._disconnect_timer is not None:
            self._disconnect_timer.cancel()
            self._disconnect_timer = None
        # If an idle-disconnect task is already in flight, AWAIT it rather than
        # cancelling it: it is running the same clean client.disconnect() we
        # want, and a cancellation inside that call would abort the teardown and
        # leave the link open. Never self-await.
        task = self._disconnect_task
        self._disconnect_task = None
        if task is not None and task is not asyncio.current_task() and not task.done():
            try:
                await task
            except Exception:  # noqa: BLE001 - stop must finish after idle-task failure
                _LOGGER.debug("%s: Idle disconnect failed during stop", self.name, exc_info=True)
        try:
            await self._execute_disconnect()
        except Exception:  # noqa: BLE001 - unload and setup cleanup must always finish
            # A Bluetooth error here would leave the config entry in a
            # failed-unload state until Home Assistant is restarted, or replace
            # the retryable setup error during setup.
            _LOGGER.warning(
                "%s: Could not close the connection while stopping", self.name, exc_info=True
            )

    async def _execute_timed_disconnect(self) -> None:
        """Disconnect after the idle delay."""
        _LOGGER.debug("%s: Disconnecting after %s seconds idle", self.name, self._delay)
        try:
            await self._execute_disconnect(timed=True)
        except Exception:  # noqa: BLE001 - retain ownership and retry idle cleanup
            _LOGGER.debug("%s: Idle disconnect failed; will retry", self.name, exc_info=True)
            self._reset_disconnect_timer()
        finally:
            if self._disconnect_task is asyncio.current_task():
                self._disconnect_task = None

    async def _execute_disconnect(self, timed: bool = False) -> None:
        """Close the link."""
        # Use the operation lock (not just the connect lock) so a disconnect can
        # never run between _ensure_connected() and the write inside write_frame().
        async with self.operation():
            # For idle (timed) disconnects: if a command refreshed the connection
            # while this was queued behind it on the lock, it re-armed the idle
            # timer -- skip the now-stale teardown so we don't kill a connection
            # that's actively in use (which would force an immediate reconnect).
            if timed and self._disconnect_timer is not None:
                _LOGGER.debug("%s: Skipping stale idle disconnect", self.name)
                return
            client = self._client
            self._expected_disconnect = True
            try:
                if client is not None and client.is_connected:
                    try:
                        if self._read_uuid and self._notifications_enabled:
                            try:
                                await client.stop_notify(self._read_uuid)
                            except Exception:  # noqa: BLE001 - still release the connection
                                _LOGGER.debug(
                                    "%s: Failed to stop notifications", self.name, exc_info=True
                                )
                    finally:
                        # Always release the proxy slot, even if stop_notify
                        # fails or is cancelled. Keep the client until closed.
                        await client.disconnect()
            finally:
                self._notifications_enabled = False
                if client is None or not client.is_connected:
                    self._client = None
                    self._write_uuid = None
                    self._write_requires_response = False
                    self._read_uuid = None
