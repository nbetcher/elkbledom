"""Bluetooth address helpers."""

import re
from typing import Final

_HEX_MAC: Final = re.compile(r"[0-9a-fA-F]{12}")
_COLON_OR_DASH_MAC: Final = re.compile(r"[0-9a-fA-F]{2}(?:[:-][0-9a-fA-F]{2}){5}")
_DOTTED_MAC: Final = re.compile(r"[0-9a-fA-F]{4}(?:\.[0-9a-fA-F]{4}){2}")
# macOS hides the MAC address and reports a CoreBluetooth UUID instead.
_CORE_BLUETOOTH_UUID: Final = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")


def _is_mac(value: str) -> bool:
    """Return whether the value is a MAC address in any common notation."""
    return any(pattern.fullmatch(value) for pattern in (_COLON_OR_DASH_MAC, _DOTTED_MAC, _HEX_MAC))


def normalize_address(address: str) -> str:
    """Return the address in the form Home Assistant's Bluetooth stack uses.

    A MAC address in any notation becomes upper-case with colons. A CoreBluetooth
    UUID becomes upper-case, which is how macOS reports it. Anything else is
    returned stripped but otherwise unchanged.
    """
    value = address.strip()
    if _CORE_BLUETOOTH_UUID.fullmatch(value):
        return value.upper()
    if not _is_mac(value):
        return value
    compact = re.sub(r"[:.-]", "", value).upper()
    return ":".join(compact[index : index + 2] for index in range(0, 12, 2))


def is_valid_address(address: str) -> bool:
    """Return whether a typed address is a MAC address or a CoreBluetooth UUID."""
    value = address.strip()
    return _is_mac(value) or _CORE_BLUETOOTH_UUID.fullmatch(value) is not None


def addresses_equal(left: str, right: str) -> bool:
    """Return whether two addresses match, whatever their notation or case."""
    return normalize_address(left).casefold() == normalize_address(right).casefold()
