"""Integration services."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.network import NoURLAvailableError, get_url

from . import ble, converter
from .paths import key_path_allowed
from .api import SmartWizArtError
from .blufi import SECURITY_MODES, BlufiError
from .const import (
    CONF_BLE_ADDRESS,
    CONF_EPD_PUBLIC_KEY,
    CONF_HOST,
    CONF_PRIVATE_KEY,
    DOMAIN,
    SERVICE_BLE_DISCONNECT_WIFI,
    SERVICE_BLE_GET_INFO,
    SERVICE_BLE_SCAN_WIFI,
    SERVICE_BLE_SET_WIFI,
    FIT_MODES,
    SERVICE_DISPLAY_CAMERA,
    SERVICE_DISPLAY_IMAGE,
    SERVICE_DISPLAY_IMMICH_ASSET,
    SERVICE_DISPLAY_TEXT,
    SERVICE_IMMICH_UPLOAD,
    SERVICE_NEXT_PHOTO,
    SERVICE_REFRESH_ALBUM,
    SERVICE_EXPORT_KEYS,
    SERVICE_SET_DEVICE_CONFIG,
)
from .immich import ImmichError

if TYPE_CHECKING:
    from .manager import FrameManager

_LOGGER = logging.getLogger(__name__)

_TARGET = {
    vol.Optional("device_id"): vol.All(cv.ensure_list, [cv.string]),
    vol.Optional("entity_id"): cv.entity_ids,
    vol.Optional("area_id"): vol.All(cv.ensure_list, [cv.string]),
}
_FIT = {vol.Optional("fit"): vol.In(FIT_MODES)}

_SOURCE = {
    vol.Optional("url"): cv.string,
    vol.Optional("path"): cv.string,
    vol.Optional("media_content_id"): cv.string,
}
def _exactly_one_source(data: dict[str, Any]) -> dict[str, Any]:
    if sum(k in data for k in ("url", "path", "media_content_id")) != 1:
        raise vol.Invalid("Give exactly one of url, path or media_content_id")
    return data


_ONE_SOURCE = _exactly_one_source

DISPLAY_IMAGE_SCHEMA = vol.All(
    vol.Schema(
        {**_TARGET, **_SOURCE, **_FIT, vol.Optional("caption", default=""): cv.string},
        extra=vol.ALLOW_EXTRA,
    ),
    _ONE_SOURCE,
)
MATTER_EVENTS = {
    "on": "matter_onoff_on",
    "off": "matter_onoff_off",
    "message_on": "matter_onoff_msg_on",
    "message_off": "matter_onoff_msg_off",
}
MATTER_IMAGE_SCHEMA = vol.All(
    vol.Schema(
        {
            **_TARGET, **_SOURCE, **_FIT,
            vol.Required("event"): vol.In(list(MATTER_EVENTS)),
        },
        extra=vol.ALLOW_EXTRA,
    ),
    _ONE_SOURCE,
)
DISPLAY_CAMERA_SCHEMA = vol.Schema(
    {
        **_TARGET,
        vol.Required("camera_entity_id"): cv.entity_id,
        **_FIT,
        vol.Optional("caption", default=""): cv.string,
    },
    extra=vol.ALLOW_EXTRA,
)
DISPLAY_TEXT_SCHEMA = vol.Schema(
    {
        **_TARGET,
        vol.Optional("title"): cv.string,
        vol.Required("message"): cv.string,
        vol.Optional("dark", default=False): cv.boolean,
    },
    extra=vol.ALLOW_EXTRA,
)
IMMICH_ASSET_SCHEMA = vol.Schema(
    {**_TARGET, vol.Required("asset_id"): cv.string}, extra=vol.ALLOW_EXTRA
)
TARGET_ONLY_SCHEMA = vol.Schema({**_TARGET}, extra=vol.ALLOW_EXTRA)
IMMICH_UPLOAD_SCHEMA = vol.All(
    vol.Schema(
        {
            **_TARGET,
            **_SOURCE,
            vol.Optional("camera_entity_id"): cv.entity_id,
            vol.Optional("album"): cv.string,
            vol.Optional("filename"): cv.string,
        },
        extra=vol.ALLOW_EXTRA,
    ),
    cv.has_at_least_one_key("url", "path", "media_content_id", "camera_entity_id"),
)
EXPORT_KEYS_SCHEMA = vol.Schema(
    {**_TARGET, vol.Optional("folder", default="smartwiz_art_keys"): cv.string},
    extra=vol.ALLOW_EXTRA,
)
DEVICE_CONFIG_SCHEMA = vol.Schema(
    {
        **_TARGET,
        vol.Optional("device_name"): vol.All(cv.string, vol.Length(min=1, max=32)),
        vol.Optional("utc_offset_min"): vol.All(
            vol.Coerce(int), vol.Range(min=-720, max=840)
        ),
        # Matter On/Off switch behaviour (values per the vendor API guide)
        vol.Optional("matter_on_event"): cv.boolean,
        vol.Optional("matter_off_event"): cv.boolean,
        vol.Optional("matter_on_action"): vol.In(["display-image", "display-message"]),
        vol.Optional("matter_off_action"): vol.In(["display-image", "display-message"]),
    },
    extra=vol.ALLOW_EXTRA,
)


_BLE = {
    **_TARGET,
    vol.Optional("address"): cv.string,
    vol.Optional("security", default="auto"): vol.In(["auto", *SECURITY_MODES]),
}
BLE_SCHEMA = vol.Schema({**_BLE}, extra=vol.ALLOW_EXTRA)
BLE_WIFI_SCHEMA = vol.Schema(
    {
        **_BLE,
        vol.Required("ssid"): cv.string,
        vol.Optional("password", default=""): cv.string,
    },
    extra=vol.ALLOW_EXTRA,
)


def _ble_address(hass: HomeAssistant, call: ServiceCall) -> str:
    """Explicit ``address`` wins; otherwise the targeted frame's saved one."""
    if address := call.data.get("address"):
        return address.upper()
    for manager in _managers(hass, call):
        if address := manager.entry.options.get(CONF_BLE_ADDRESS):
            return address
    raise HomeAssistantError(
        "No Bluetooth address: pass `address`, or set it in the integration options"
    )


def _canvas(manager):
    """Panel with swapped sides when the frame hangs in portrait (for text cards)."""
    from dataclasses import replace

    from .const import MOUNT_LANDSCAPE

    p = manager.panel
    if manager.mount == MOUNT_LANDSCAPE:
        return p
    return replace(p, width=p.height, height=p.width)


def _managers(hass: HomeAssistant, call: ServiceCall) -> list[FrameManager]:
    """Resolve the frames a call targets (all frames if just one exists)."""
    entry_ids: set[str] = set()
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)

    for device_id in call.data.get("device_id", []):
        if device := dev_reg.async_get(device_id):
            entry_ids.update(device.config_entries)
    for entity_id in call.data.get("entity_id", []):
        if (ent := ent_reg.async_get(entity_id)) and ent.config_entry_id:
            entry_ids.add(ent.config_entry_id)
    for area_id in call.data.get("area_id", []):
        for device in dr.async_entries_for_area(dev_reg, area_id):
            entry_ids.update(device.config_entries)

    entries = [
        e
        for e in hass.config_entries.async_entries(DOMAIN)
        if e.state is ConfigEntryState.LOADED and (not entry_ids or e.entry_id in entry_ids)
    ]
    if not entries:
        raise HomeAssistantError("No loaded SMARTWIZ+ art frame matches this call")
    if len(entries) > 1 and not entry_ids:
        raise HomeAssistantError("More than one frame is configured; choose a target device")
    return [e.runtime_data.manager for e in entries]


async def _fetch_url(hass: HomeAssistant, url: str) -> bytes:
    if url.startswith("/"):
        try:
            url = get_url(hass, prefer_external=False) + url
        except NoURLAvailableError as err:
            raise HomeAssistantError("Relative URL given but no HA URL is configured") from err
    session = async_get_clientsession(hass)
    try:
        async with session.get(url, timeout=60) as resp:
            if resp.status >= 400:
                raise HomeAssistantError(f"Fetching {url} returned HTTP {resp.status}")
            return await resp.read()
    except (OSError, asyncio.TimeoutError) as err:
        raise HomeAssistantError(f"Could not fetch {url}: {err}") from err


async def _read_path(hass: HomeAssistant, path: str) -> bytes:
    if not hass.config.is_allowed_path(path):
        raise HomeAssistantError(
            f"{path} is not in an allowed directory (see allowlist_external_dirs)"
        )
    try:
        return await hass.async_add_executor_job(Path(path).read_bytes)
    except OSError as err:
        raise HomeAssistantError(f"Cannot read {path}: {err}") from err


async def _load_source(hass: HomeAssistant, data: dict[str, Any]) -> tuple[bytes, str]:
    """Return (image bytes, label) from url / path / media_content_id / camera."""
    if data.get("camera_entity_id"):
        from homeassistant.components.camera import async_get_image

        image = await async_get_image(hass, data["camera_entity_id"])
        return image.content, data["camera_entity_id"]
    if url := data.get("url"):
        return await _fetch_url(hass, url), url
    if path := data.get("path"):
        return await _read_path(hass, path), Path(path).name
    if media_id := data.get("media_content_id"):
        from homeassistant.components.media_source import async_resolve_media

        play = await async_resolve_media(hass, media_id, None)
        local = getattr(play, "path", None)
        if local:
            return await _read_path(hass, str(local)), Path(local).name
        return await _fetch_url(hass, play.url), media_id
    raise HomeAssistantError("No image source given")


def async_register_services(hass: HomeAssistant) -> None:
    """Register services (idempotent)."""
    if hass.services.has_service(DOMAIN, SERVICE_DISPLAY_IMAGE):
        return

    async def display_image(call: ServiceCall) -> None:
        data, label = await _load_source(hass, call.data)
        for m in _managers(hass, call):
            await m.async_run_or_queue(
                "display", "Show an image",
                lambda m=m: m.async_display_bytes(
                    data,
                    source="service",
                    caption=call.data["caption"] or Path(label).stem,
                    comment=label,
                    fit=call.data.get("fit"),
                ),
                screen=True,
            )

    async def set_matter_image(call: ServiceCall) -> None:
        """Store the picture the frame shows when Matter turns it On / Off."""
        data, label = await _load_source(hass, call.data)
        for m in _managers(hass, call):
            event = call.data["event"]
            await m.async_run_or_queue(
                f"matter:{event}", f"Set the Matter '{event}' image",
                lambda m=m, event=event: m.async_display_bytes(
                    data,
                    source="matter",
                    comment=label,
                    fit=call.data.get("fit"),
                    event_type=MATTER_EVENTS[event],
                ),
            )

    async def display_camera(call: ServiceCall) -> None:
        data, label = await _load_source(
            hass, {"camera_entity_id": call.data["camera_entity_id"]}
        )
        for m in _managers(hass, call):
            await m.async_run_or_queue(
                "display", "Show a camera snapshot",
                lambda m=m: m.async_display_bytes(
                    data,
                    source="camera",
                    caption=call.data["caption"],
                    comment=label,
                    fit=call.data.get("fit"),
                ),
                screen=True,
            )

    async def display_text(call: ServiceCall) -> None:
        for m in _managers(hass, call):
            dark = call.data["dark"]
            png = await hass.async_add_executor_job(
                lambda m=m: converter.render_text_card(
                    _canvas(m),
                    call.data.get("title"),
                    call.data["message"],
                    background=(0, 0, 0) if dark else (255, 255, 255),
                    foreground=(255, 255, 255) if dark else (0, 0, 0),
                    accent=(255, 255, 0) if dark else (134, 0, 0),
                )
            )
            await m.async_run_or_queue(
                "display", "Show a text card",
                lambda m=m, png=png: m.async_display_bytes(
                    png,
                    source="text",
                    caption=call.data.get("title") or "",
                    comment="text card",
                ),
                screen=True,
            )

    async def display_immich_asset(call: ServiceCall) -> None:
        for m in _managers(hass, call):
            await m.async_run_or_queue(
                "display", "Show an Immich photo",
                lambda m=m: m.async_display_asset(
                    call.data["asset_id"], source="immich-asset"
                ),
                screen=True,
            )

    async def next_photo(call: ServiceCall) -> None:
        for m in _managers(hass, call):
            await m.async_next_photo()

    async def refresh_album(call: ServiceCall) -> None:
        for m in _managers(hass, call):
            await m.async_refresh_albums()
            if m.album_id:
                await m.async_refresh_album_assets()

    async def immich_upload(call: ServiceCall) -> None:
        manager = _managers(hass, call)[0]
        if not manager.immich:
            raise HomeAssistantError("Immich is not configured for this frame")
        data, label = await _load_source(hass, call.data)
        filename = call.data.get("filename") or Path(label).name
        if "." not in filename:
            filename += ".jpg"
        album_id = manager.album_id
        if name := call.data.get("album"):
            matches = [i for i, n in manager.albums.items() if n.lower() == name.lower()]
            if not matches:
                raise HomeAssistantError(f"No Immich album named {name!r}")
            album_id = matches[0]
        try:
            result = await manager.immich.upload_asset(data, filename)
            if album_id:
                await manager.immich.add_to_album(album_id, [result["id"]])
        except ImmichError as err:
            raise HomeAssistantError(f"Immich upload failed: {err}") from err
        if album_id and album_id == manager.album_id:
            await manager.async_refresh_album_assets()

    async def export_keys(call: ServiceCall) -> dict[str, Any]:
        """Write app_private.der + epd_public_key.der so another HA can import them."""
        import base64
        import os

        results = {}
        for m in _managers(hass, call):
            folder = hass.config.path(call.data["folder"], m.client.device_id or m.entry.entry_id)
            if not key_path_allowed(hass, folder):
                raise HomeAssistantError(
                    f"{folder} is outside the config folder and not in allowlist_external_dirs"
                )

            def _write() -> None:
                os.makedirs(folder, exist_ok=True)
                for name, key in (
                    ("app_private.der", CONF_PRIVATE_KEY),
                    ("epd_public_key.der", CONF_EPD_PUBLIC_KEY),
                ):
                    path = os.path.join(folder, name)
                    with open(path, "wb") as fh:
                        fh.write(base64.b64decode(m.entry.data[key]))
                    try:
                        os.chmod(path, 0o600)
                    except OSError:
                        pass

            await hass.async_add_executor_job(_write)
            results[m.entry.title] = {
                "private_key": os.path.join(folder, "app_private.der"),
                "frame_public_key": os.path.join(folder, "epd_public_key.der"),
            }
        return results

    async def clear_pending(call: ServiceCall) -> None:
        for m in _managers(hass, call):
            await m.async_clear_pending()

    async def reload_image(call: ServiceCall) -> None:
        for m in _managers(hass, call):
            await m.async_reload_current()

    async def set_device_config(call: ServiceCall) -> None:
        fields = {k: call.data[k] for k in ("device_name", "utc_offset_min") if k in call.data}
        for short, wire in (
            ("matter_on_event", "enable_matter_onoff_on_event"),
            ("matter_off_event", "enable_matter_onoff_off_event"),
            ("matter_on_action", "enable_matter_onoff_on_action"),
            ("matter_off_action", "enable_matter_onoff_off_action"),
        ):
            if short in call.data:
                fields[wire] = call.data[short]
        if not fields:
            raise HomeAssistantError("Nothing to change")
        for m in _managers(hass, call):
            await m.async_set_device_config(fields)
            if m.coordinator and not m.coordinator.battery_saver and not m.waiting_for_wake:
                await m.coordinator.async_request_refresh()

    async def _ble(call: ServiceCall, fn, *args):
        address = _ble_address(hass, call)
        try:
            return await fn(hass, address, *args, security=call.data["security"])
        except BlufiError as err:
            raise HomeAssistantError(f"Bluetooth: {err}") from err

    async def ble_get_info(call: ServiceCall) -> dict[str, Any]:
        return await _ble(call, ble.async_get_info)

    async def ble_scan_wifi(call: ServiceCall) -> dict[str, Any]:
        return {"ssids": await _ble(call, ble.async_scan_wifi)}

    async def ble_set_wifi(call: ServiceCall) -> dict[str, Any]:
        info = await _ble(call, ble.async_provision, call.data["ssid"], call.data["password"])
        ip = info.get("ipv4_addr")
        if ip and ip != "0.0.0.0":
            # keep the config entry pointed at the frame's (possibly new) address
            for m in _managers(hass, call) if not call.data.get("address") else []:
                if m.entry.data.get(CONF_HOST) != ip:
                    hass.config_entries.async_update_entry(
                        m.entry, data={**m.entry.data, CONF_HOST: ip}
                    )
                    m.client.host = ip
        return info

    async def ble_disconnect_wifi(call: ServiceCall) -> None:
        await _ble(call, ble.async_disconnect_wifi)

    for name, handler, schema in (
        (SERVICE_DISPLAY_IMAGE, display_image, DISPLAY_IMAGE_SCHEMA),
        ("set_matter_image", set_matter_image, MATTER_IMAGE_SCHEMA),
        ("reload_image", reload_image, TARGET_ONLY_SCHEMA),
        ("clear_pending", clear_pending, TARGET_ONLY_SCHEMA),
        (SERVICE_DISPLAY_CAMERA, display_camera, DISPLAY_CAMERA_SCHEMA),
        (SERVICE_DISPLAY_TEXT, display_text, DISPLAY_TEXT_SCHEMA),
        (SERVICE_DISPLAY_IMMICH_ASSET, display_immich_asset, IMMICH_ASSET_SCHEMA),
        (SERVICE_NEXT_PHOTO, next_photo, TARGET_ONLY_SCHEMA),
        (SERVICE_REFRESH_ALBUM, refresh_album, TARGET_ONLY_SCHEMA),
        (SERVICE_IMMICH_UPLOAD, immich_upload, IMMICH_UPLOAD_SCHEMA),
        (SERVICE_SET_DEVICE_CONFIG, set_device_config, DEVICE_CONFIG_SCHEMA),
    ):
        hass.services.async_register(DOMAIN, name, handler, schema=schema)

    hass.services.async_register(
        DOMAIN, SERVICE_EXPORT_KEYS, export_keys, schema=EXPORT_KEYS_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )

    for name, handler, schema, response in (
        (SERVICE_BLE_GET_INFO, ble_get_info, BLE_SCHEMA, SupportsResponse.ONLY),
        (SERVICE_BLE_SCAN_WIFI, ble_scan_wifi, BLE_SCHEMA, SupportsResponse.ONLY),
        (SERVICE_BLE_SET_WIFI, ble_set_wifi, BLE_WIFI_SCHEMA, SupportsResponse.OPTIONAL),
        (SERVICE_BLE_DISCONNECT_WIFI, ble_disconnect_wifi, BLE_SCHEMA, SupportsResponse.NONE),
    ):
        hass.services.async_register(
            DOMAIN, name, handler, schema=schema, supports_response=response
        )
