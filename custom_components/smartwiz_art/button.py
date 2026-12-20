"""Buttons."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import SmartWizArtConfigEntry
from .entity import FrameManagerEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SmartWizArtConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    data = entry.runtime_data
    entities: list[ButtonEntity] = [
        RefreshStatusButton(data.coordinator, data.manager),
        ReloadImageButton(data.coordinator, data.manager),
        ClearPendingButton(data.coordinator, data.manager),
    ]
    if data.manager.immich:
        entities += [
            NextPhotoButton(data.coordinator, data.manager),
            RefreshAlbumButton(data.coordinator, data.manager),
        ]
    async_add_entities(entities)


class RefreshStatusButton(FrameManagerEntity, ButtonEntity):
    _attr_translation_key = "refresh_status"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator, manager) -> None:
        super().__init__(coordinator, manager, "refresh_status")
        self._coordinator = coordinator

    async def async_press(self) -> None:
        await self.manager.async_refresh_status()


class NextPhotoButton(FrameManagerEntity, ButtonEntity):
    _attr_translation_key = "next_photo"

    def __init__(self, coordinator, manager) -> None:
        super().__init__(coordinator, manager, "next_photo")

    async def async_press(self) -> None:
        await self.manager.async_next_photo()


class RefreshAlbumButton(FrameManagerEntity, ButtonEntity):
    _attr_translation_key = "refresh_album"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator, manager) -> None:
        super().__init__(coordinator, manager, "refresh_album")

    async def async_press(self) -> None:
        await self.manager.async_refresh_albums()
        if self.manager.album_id:
            await self.manager.async_refresh_album_assets()


class ReloadImageButton(FrameManagerEntity, ButtonEntity):
    """Re-render the image on screen (after changing fit / mounting)."""

    _attr_translation_key = "reload_image"

    def __init__(self, coordinator, manager) -> None:
        super().__init__(coordinator, manager, "reload_image")

    async def async_press(self) -> None:
        await self.manager.async_reload_current()


class ClearPendingButton(FrameManagerEntity, ButtonEntity):
    """Drop everything queued for the next time the frame wakes."""

    _attr_translation_key = "clear_pending"

    def __init__(self, coordinator, manager) -> None:
        super().__init__(coordinator, manager, "clear_pending")

    async def async_press(self) -> None:
        await self.manager.async_clear_pending()
