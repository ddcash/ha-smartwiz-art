"""Shared entity bases."""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONF_DEVICE_ID, CONF_HOST, DOMAIN, PANELS, CONF_PANEL
from .coordinator import SmartWizArtCoordinator
from .manager import FrameManager


def _device_info(coordinator: SmartWizArtCoordinator, manager: FrameManager) -> DeviceInfo:
    entry = manager.entry
    data = coordinator.data or {}
    return DeviceInfo(
        identifiers={(DOMAIN, entry.data[CONF_DEVICE_ID])},
        name=data.get("device_name") or entry.title,
        manufacturer="Disign",
        model=data.get("model") or f"SMARTWIZ+ art {PANELS[entry.data[CONF_PANEL]].name}",
        sw_version=data.get("firmware"),
        configuration_url=f"http://{entry.data[CONF_HOST]}",
    )


class FrameStatusEntity(CoordinatorEntity[SmartWizArtCoordinator]):
    """Entity backed by the polled device status (unavailable when asleep)."""

    _attr_has_entity_name = True

    def __init__(
        self, coordinator: SmartWizArtCoordinator, manager: FrameManager, key: str
    ) -> None:
        super().__init__(coordinator)
        self.manager = manager
        self._attr_unique_id = f"{manager.entry.data[CONF_DEVICE_ID]}_{key}"
        self._attr_device_info = _device_info(coordinator, manager)


class FrameManagerEntity(Entity):
    """Entity backed by the FrameManager (always available)."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self, coordinator: SmartWizArtCoordinator, manager: FrameManager, key: str
    ) -> None:
        self.manager = manager
        self._attr_unique_id = f"{manager.entry.data[CONF_DEVICE_ID]}_{key}"
        self._attr_device_info = _device_info(coordinator, manager)

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self.manager.async_add_listener(self.async_write_ha_state))
