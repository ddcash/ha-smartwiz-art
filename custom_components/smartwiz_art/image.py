"""Image entity showing what the e-paper is displaying (dithered preview)."""

from __future__ import annotations

from datetime import datetime

from homeassistant.components.image import ImageEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import SmartWizArtConfigEntry
from .const import CONF_DEVICE_ID
from .entity import _device_info


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SmartWizArtConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    data = entry.runtime_data
    async_add_entities([FramePreviewImage(hass, data.coordinator, data.manager)])


class FramePreviewImage(ImageEntity):
    """The last image we sent, rendered with the panel's real ink colours."""

    _attr_has_entity_name = True
    _attr_translation_key = "preview"
    _attr_content_type = "image/png"
    _attr_should_poll = False

    def __init__(self, hass: HomeAssistant, coordinator, manager) -> None:
        super().__init__(hass)
        self.manager = manager
        self._attr_unique_id = f"{manager.entry.data[CONF_DEVICE_ID]}_preview"
        self._attr_device_info = _device_info(coordinator, manager)
        self._attr_image_last_updated: datetime | None = manager.preview_updated

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self.manager.async_add_listener(self._on_update))

    def _on_update(self) -> None:
        self._attr_image_last_updated = self.manager.preview_updated
        self.async_write_ha_state()

    async def async_image(self) -> bytes | None:
        return self.manager.preview_png
