"""Status polling for the frame."""

from __future__ import annotations

from datetime import timedelta
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import SmartWizArtClient, SmartWizArtError
from .const import CONF_BATTERY_SAVER, CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL, DOMAIN

_LOGGER = logging.getLogger(__name__)


class SmartWizArtCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Polls get_device_status_request."""

    config_entry: ConfigEntry

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, client: SmartWizArtClient
    ) -> None:
        # Battery saver (default): never talk to the frame in the background.
        # Any request keeps a sleeping frame awake and drains its battery.
        self.battery_saver: bool = entry.options.get(CONF_BATTERY_SAVER, True)
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=None
            if self.battery_saver
            else timedelta(
                seconds=entry.options.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL)
            ),
        )
        self.client = client

    async def _async_update_data(self) -> dict[str, Any]:
        try:
            return await self.client.get_status(timeout=12)
        except SmartWizArtError as err:
            if self.battery_saver:
                # Asleep is normal: keep the last known status, stay available.
                _LOGGER.debug("Frame did not answer (asleep?): %s", err)
                return self.data or {}
            raise UpdateFailed(str(err)) from err
