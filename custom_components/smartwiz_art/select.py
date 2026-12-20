"""Selects: Immich album, photo order, fit mode."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import SmartWizArtConfigEntry
from .const import FIT_MODES, MOUNT_MODES, ORDER_MODES
from .entity import FrameManagerEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SmartWizArtConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    data = entry.runtime_data
    entities: list[SelectEntity] = [
        FitSelect(data.coordinator, data.manager),
        MountSelect(data.coordinator, data.manager),
    ]
    if data.manager.immich:
        entities += [
            AlbumSelect(data.coordinator, data.manager),
            OrderSelect(data.coordinator, data.manager),
        ]
    async_add_entities(entities)


class AlbumSelect(FrameManagerEntity, SelectEntity):
    _attr_translation_key = "album"

    def __init__(self, coordinator, manager) -> None:
        super().__init__(coordinator, manager, "album")

    @property
    def options(self) -> list[str]:
        return self.manager.album_options

    @property
    def current_option(self) -> str:
        return self.manager.album_option

    async def async_select_option(self, option: str) -> None:
        await self.manager.async_select_album(option)


class OrderSelect(FrameManagerEntity, SelectEntity):
    _attr_translation_key = "order"
    _attr_options = ORDER_MODES
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator, manager) -> None:
        super().__init__(coordinator, manager, "order")

    @property
    def current_option(self) -> str:
        return self.manager.order

    async def async_select_option(self, option: str) -> None:
        await self.manager.async_set_order(option)


class FitSelect(FrameManagerEntity, SelectEntity):
    _attr_translation_key = "fit"
    _attr_options = FIT_MODES
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator, manager) -> None:
        super().__init__(coordinator, manager, "fit")

    @property
    def current_option(self) -> str:
        return self.manager.fit

    async def async_select_option(self, option: str) -> None:
        await self.manager.async_set_fit(option)


class MountSelect(FrameManagerEntity, SelectEntity):
    """How the frame hangs; every photo is rotated so it appears upright."""

    _attr_translation_key = "mount"
    _attr_options = MOUNT_MODES
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator, manager) -> None:
        super().__init__(coordinator, manager, "mount")

    @property
    def current_option(self) -> str:
        return self.manager.mount

    async def async_select_option(self, option: str) -> None:
        await self.manager.async_set_mount(option)
