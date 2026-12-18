"""Slideshow switch."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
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
    if data.manager.immich:
        async_add_entities([SlideshowSwitch(data.coordinator, data.manager)])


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
