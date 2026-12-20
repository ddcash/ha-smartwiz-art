"""Binary sensors."""

from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from typing import Any

from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import (
    BluetoothChange,
    BluetoothScanningMode,
    BluetoothServiceInfoBleak,
)
from homeassistant.const import EntityCategory
from homeassistant.core import callback
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import SmartWizArtConfigEntry
from . import ble
from .const import CONF_BLE_ADDRESS
from .entity import FrameManagerEntity, FrameStatusEntity

DESCRIPTIONS = (
    BinarySensorEntityDescription(
        key="charging",
        translation_key="charging",
        device_class=BinarySensorDeviceClass.BATTERY_CHARGING,
    ),
    BinarySensorEntityDescription(
        key="ble_link",
        translation_key="ble_link",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    BinarySensorEntityDescription(
        key="wifi",
        translation_key="wifi",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SmartWizArtConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    data = entry.runtime_data
    entities: list[BinarySensorEntity] = [
        FrameBinarySensor(data.coordinator, data.manager, d) for d in DESCRIPTIONS
    ]
    entities.append(WaitingForFrame(data.coordinator, data.manager))
    if address := entry.options.get(CONF_BLE_ADDRESS):
        entities.append(BluetoothInRange(data.coordinator, data.manager, address))
    async_add_entities(entities)


class FrameBinarySensor(FrameStatusEntity, BinarySensorEntity):
    def __init__(self, coordinator, manager, description) -> None:
        super().__init__(coordinator, manager, description.key)
        self.entity_description = description

    @property
    def is_on(self) -> bool | None:
        data = self.coordinator.data or {}
        if self.entity_description.key == "charging":
            return (data.get("battery_status") or {}).get("charge")
        if self.entity_description.key == "ble_link":
            return (data.get("if_status") or {}).get("ble")
        return (data.get("if_status") or {}).get("wlan")


class BluetoothInRange(FrameManagerEntity, BinarySensorEntity):
    """Is the frame advertising within reach of an adapter / Bluetooth proxy?"""

    _attr_translation_key = "ble_in_range"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator, manager, address: str) -> None:
        super().__init__(coordinator, manager, "ble_in_range")
        self._address = address
        self._present = False
        self._rssi: int | None = None
        self._source: str | None = None

    @property
    def is_on(self) -> bool:
        return self._present

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"address": self._address, "rssi": self._rssi, "source": self._source}

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._present = ble.in_range(self.hass, self._address)
        if info := bluetooth.async_last_service_info(self.hass, self._address, connectable=True):
            self._rssi, self._source = info.rssi, info.source

        @callback
        def _seen(info: BluetoothServiceInfoBleak, _change: BluetoothChange) -> None:
            self._present, self._rssi, self._source = True, info.rssi, info.source
            self.async_write_ha_state()

        @callback
        def _gone(_info: BluetoothServiceInfoBleak) -> None:
            self._present = False
            self.async_write_ha_state()

        self.async_on_remove(
            bluetooth.async_register_callback(
                self.hass, _seen, {"address": self._address, "connectable": True},
                BluetoothScanningMode.ACTIVE,
            )
        )
        self.async_on_remove(
            bluetooth.async_track_unavailable(self.hass, _gone, self._address, connectable=True)
        )


class WaitingForFrame(FrameManagerEntity, BinarySensorEntity):
    """On while changes are queued for a sleeping frame."""

    _attr_translation_key = "waiting_for_frame"

    def __init__(self, coordinator, manager) -> None:
        super().__init__(coordinator, manager, "waiting_for_frame")

    @property
    def is_on(self) -> bool:
        return self.manager.waiting_for_wake

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"pending": self.manager.pending_labels}
