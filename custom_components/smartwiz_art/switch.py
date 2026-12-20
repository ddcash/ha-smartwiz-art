"""Slideshow switch."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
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
    entities: list[SwitchEntity] = [AutoReloadSwitch(data.coordinator, data.manager)]
    if data.manager.immich:
        entities.append(SlideshowSwitch(data.coordinator, data.manager))
    async_add_entities(entities)


class SlideshowSwitch(FrameManagerEntity, SwitchEntity):
    _attr_translation_key = "slideshow"

    def __init__(self, coordinator, manager) -> None:
        super().__init__(coordinator, manager, "slideshow")

    @property
    def is_on(self) -> bool:
        return self.manager.slideshow

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.manager.async_set_slideshow(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.manager.async_set_slideshow(False)


class AutoReloadSwitch(FrameManagerEntity, SwitchEntity):
    """Re-render the current image whenever fit mode or mounting changes."""

    _attr_translation_key = "auto_reload"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator, manager) -> None:
        super().__init__(coordinator, manager, "auto_reload")

    @property
    def is_on(self) -> bool:
        return self.manager.auto_reload

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.manager.async_set_auto_reload(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.manager.async_set_auto_reload(False)
