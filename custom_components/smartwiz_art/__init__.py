"""SMARTWIZ+ art e-paper frame with Immich album support."""

from __future__ import annotations

import base64
from dataclasses import dataclass
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.typing import ConfigType

from .api import SmartWizArtClient
from .const import (
    CONF_DEVICE_ID,
    CONF_EPD_PUBLIC_KEY,
    CONF_HOST,
    CONF_IMMICH_API_KEY,
    CONF_IMMICH_URL,
    CONF_IMMICH_VERIFY_SSL,
    CONF_PANEL,
    CONF_PRIVATE_KEY,
    DOMAIN,
    PANELS,
)
from .coordinator import SmartWizArtCoordinator
from .immich import ImmichClient
from .manager import FrameManager
from .services import async_register_services

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.IMAGE,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
]


@dataclass
class SmartWizArtData:
    client: SmartWizArtClient
    coordinator: SmartWizArtCoordinator
    manager: FrameManager


SmartWizArtConfigEntry = ConfigEntry[SmartWizArtData]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register domain services once."""
    async_register_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: SmartWizArtConfigEntry) -> bool:
    session = async_get_clientsession(hass)

    client = await hass.async_add_executor_job(
        lambda: SmartWizArtClient(
            session,
            entry.data[CONF_HOST],
            base64.b64decode(entry.data[CONF_PRIVATE_KEY]),
            base64.b64decode(entry.data[CONF_EPD_PUBLIC_KEY]),
            entry.data[CONF_DEVICE_ID],
        )
    )

    immich: ImmichClient | None = None
    opts = entry.options
    if opts.get(CONF_IMMICH_URL) and opts.get(CONF_IMMICH_API_KEY):
        immich = ImmichClient(
            async_get_clientsession(hass),
            opts[CONF_IMMICH_URL],
            opts[CONF_IMMICH_API_KEY],
            opts.get(CONF_IMMICH_VERIFY_SSL, True),
        )

    coordinator = SmartWizArtCoordinator(hass, entry, client)
    # A battery powered frame sleeps for long stretches, so don't block setup
    # (or fail it) just because the first poll found it asleep.
    if coordinator.battery_saver:
        coordinator.async_set_updated_data({})  # no request: don't wake the frame
    else:
        await coordinator.async_refresh()

    manager = FrameManager(hass, entry, client, PANELS[entry.data[CONF_PANEL]], immich)
    manager.coordinator = coordinator
    await manager.async_load()

    entry.runtime_data = SmartWizArtData(client, coordinator, manager)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    return True


async def _async_options_updated(hass: HomeAssistant, entry: SmartWizArtConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: SmartWizArtConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.manager.async_stop()
    return unloaded
