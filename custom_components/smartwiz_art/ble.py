"""Bluetooth access through Home Assistant's Bluetooth stack.

Works with local adapters and ESPHome Bluetooth proxies (the proxy must have
``bluetooth_proxy: active: true`` because BLUFI needs a GATT connection).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import logging
from typing import Any, TypeVar

from bleak.exc import BleakError
from bleak_retry_connector import BleakClientWithServiceCache, establish_connection

from homeassistant.components import bluetooth
from homeassistant.core import HomeAssistant

from .blufi import (
    SECURITY_CLASSIC,
    SECURITY_MODERN,
    UUID_NOTIFY,
    UUID_WRITE,
    BlufiConnectionError,
    BlufiError,
    BlufiSecurityError,
    BlufiSession,
)

_LOGGER = logging.getLogger(__name__)

NAME_PREFIX = "smartwiz"  # advertised as SMARTWizArt-<10 digit PID>
AUTO = "auto"
T = TypeVar("T")

# Remember which security flavour worked for a frame (per address).
_working_security: dict[str, str] = {}


def is_frame_name(name: str | None) -> bool:
    return bool(name) and name.lower().startswith(NAME_PREFIX)


def discovered_frames(hass: HomeAssistant) -> dict[str, str]:
    """address -> advertised name for every frame currently seen (connectable)."""
    found: dict[str, str] = {}
    for info in bluetooth.async_discovered_service_info(hass, connectable=True):
        if is_frame_name(info.name):
            found[info.address] = info.name
    return found


def in_range(hass: HomeAssistant, address: str) -> bool:
    return bluetooth.async_address_present(hass, address, connectable=True)


def _order(address: str, security: str) -> list[str]:
    if security in (SECURITY_CLASSIC, SECURITY_MODERN):
        return [security]
    first = _working_security.get(address, SECURITY_CLASSIC)
    return [first, SECURITY_MODERN if first == SECURITY_CLASSIC else SECURITY_CLASSIC]


async def async_run(
    hass: HomeAssistant,
    address: str,
    action: Callable[[BlufiSession, dict[str, Any]], Awaitable[T]],
    *,
    security: str = AUTO,
    timeout: float = 10.0,
) -> T:
    """Connect, negotiate security, run ``action(session, device_info)``, disconnect.

    ``device_info`` is the frame's ``get_device_info_request`` answer; fetching
    it doubles as the proof that the chosen crypto flavour is right. In AUTO
    mode the other flavour is tried if this check fails.
    """
    last: Exception | None = None
    for mode in _order(address, security):
        try:
            return await _run_once(hass, address, action, mode, timeout)
        except BlufiConnectionError:
            raise
        except BlufiError as err:
            if security != AUTO:
                raise
            _LOGGER.debug("BLUFI %s flavour failed for %s: %s", mode, address, err)
            last = err
    assert last is not None
    raise BlufiSecurityError(f"Neither BLUFI security flavour worked: {last}")


async def _run_once(
    hass: HomeAssistant,
    address: str,
    action: Callable[[BlufiSession, dict[str, Any]], Awaitable[T]],
    mode: str,
    timeout: float,
) -> T:
    device = bluetooth.async_ble_device_from_address(hass, address, connectable=True)
    if device is None:
        raise BlufiConnectionError(
            f"{address} is not in range of any connectable Bluetooth adapter or proxy"
        )
    try:
        client = await establish_connection(
            BleakClientWithServiceCache, device, device.name or address, max_attempts=3
        )
    except (BleakError, TimeoutError) as err:
        raise BlufiConnectionError(f"Could not connect to {address}: {err}") from err

    step = "setup"
    try:
        await _ensure_services(client)
        try:
            for svc in client.services:
                _LOGGER.debug(
                    "GATT %s: service %s: %s", address, svc.uuid,
                    [(c.uuid, list(c.properties)) for c in svc.characteristics],
                )
        except Exception:  # noqa: BLE001
            pass

        use_response = True

        async def _write(data: bytes) -> None:
            nonlocal use_response, step
            step = f"write {len(data)} bytes"
            try:
                await client.write_gatt_char(UUID_WRITE, data, response=use_response)
            except BleakError as err:
                if "Service Discovery" in str(err):
                    # proxy handed back an undiscovered client: discover, retry
                    await _ensure_services(client, force=True)
                    await client.write_gatt_char(UUID_WRITE, data, response=use_response)
                    return
                if not use_response:
                    raise
                _LOGGER.debug("Write with response failed (%s); retrying without", err)
                use_response = False
                await client.write_gatt_char(UUID_WRITE, data, response=False)

        session = BlufiSession(
            _write, mtu=getattr(client, "mtu_size", 23) or 23, security=mode, timeout=timeout
        )
        step = "subscribe to notifications"
        await client.start_notify(UUID_NOTIFY, lambda _c, data: session.feed(bytes(data)))
        step = "security negotiation"
        await session.negotiate()
        step = "device info"
        info = await session.get_device_info()
        _working_security[address] = mode
        step = "action"
        return await action(session, info)
    except BleakError as err:
        _LOGGER.warning("BLUFI %s mode failed at step '%s': %s", mode, step, err)
        raise BlufiConnectionError(f"Bluetooth error during {step}: {err}") from err
    finally:
        try:
            await client.disconnect()
        except Exception:  # noqa: BLE001
            pass


async def _ensure_services(client: Any, force: bool = False) -> None:
    """Make sure GATT services are resolved (ESPHome proxies can skip this)."""
    get_services = getattr(client, "get_services", None)
    if get_services is None:
        return
    try:
        have = bool(client.services) and bool(list(client.services))
    except Exception:  # noqa: BLE001  (bleak raises if discovery never ran)
        have = False
    if have and not force:
        return
    try:
        await get_services()
    except TypeError:
        await get_services(dangerous_use_bleak_cache=False)


# -------------------------------------------------------- high-level helpers


async def async_get_info(hass: HomeAssistant, address: str, **kw: Any) -> dict[str, Any]:
    async def action(_s: BlufiSession, info: dict[str, Any]) -> dict[str, Any]:
        return info

    return await async_run(hass, address, action, **kw)


async def async_scan_wifi(hass: HomeAssistant, address: str, **kw: Any) -> list[str]:
    async def action(s: BlufiSession, _i: dict[str, Any]) -> list[str]:
        try:
            return await s.get_ssid_list()
        except BlufiError:
            # fall back to the standard BLUFI scan
            return [n["ssid"] for n in await s.get_wifi_list()]

    return await async_run(hass, address, action, **kw)


async def async_provision(
    hass: HomeAssistant, address: str, ssid: str, password: str, **kw: Any
) -> dict[str, Any]:
    """Join Wi-Fi and return the frame's info once it has an IP address."""
    async def action(s: BlufiSession, _i: dict[str, Any]) -> dict[str, Any]:
        state = await s.provision_sta(ssid, password)
        if not state.get("sta_connected"):
            raise BlufiError(
                "The frame could not join that Wi-Fi network "
                "(wrong password, 5 GHz-only network, or out of range)"
            )
        info: dict[str, Any] = {}
        for _ in range(15):
            info = await s.get_device_info()
            ip = info.get("ipv4_addr")
            if info.get("wifi_connected") and ip and ip != "0.0.0.0":
                return info
            await asyncio.sleep(1)
        return info

    return await async_run(hass, address, action, timeout=15.0, **kw)


async def async_disconnect_wifi(hass: HomeAssistant, address: str, **kw: Any) -> None:
    async def action(s: BlufiSession, _i: dict[str, Any]) -> None:
        await s.disconnect_wifi()

    await async_run(hass, address, action, **kw)
