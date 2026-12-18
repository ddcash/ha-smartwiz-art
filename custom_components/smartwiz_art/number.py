"""Slideshow interval."""

from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.const import EntityCategory, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import SmartWizArtConfigEntry
from .const import MIN_SLIDESHOW_MINUTES
from .entity import FrameManagerEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SmartWizArtConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    data = entry.runtime_data
    if data.manager.immich:
        async_add_entities([IntervalNumber(data.coordinator, data.manager)])


class IntervalNumber(FrameManagerEntity, NumberEntity):
    _attr_translation_key = "slideshow_interval"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES
    _attr_native_min_value = MIN_SLIDESHOW_MINUTES
    _attr_native_max_value = 10080  # one week
    _attr_native_step = 5
    _attr_mode = NumberMode.BOX

    def __init__(self, coordinator, manager) -> None:
        super().__init__(coordinator, manager, "slideshow_interval")

    @property
    def native_value(self) -> float:
        return self.manager.interval_minutes

    async def async_set_native_value(self, value: float) -> None:
        await self.manager.async_set_interval(int(value))
