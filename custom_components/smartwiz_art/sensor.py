"""Sensors."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfElectricPotential
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from . import SmartWizArtConfigEntry
from .entity import FrameManagerEntity, FrameStatusEntity
from .manager import FrameManager


_LEVEL_KEYS = ("level", "percent", "percentage", "capacity", "soc", "battery_level", "remaining")


def _battery_level(d: dict[str, Any]) -> Any:
    """Battery %, tolerating the vendor's undocumented field names."""
    b = d.get("battery_status")
    if isinstance(b, dict):
        for key in _LEVEL_KEYS:
            if isinstance(b.get(key), (int, float)):
                return b[key]
    elif isinstance(b, (int, float)):
        return b
    for key in ("battery_level", "battery_percent", "battery"):
        if isinstance(d.get(key), (int, float)):
            return d[key]
    return None


def _ts(value: str | None) -> datetime | None:
    return dt_util.parse_datetime(value) if value else None


@dataclass(frozen=True, kw_only=True)
class StatusSensorDescription(SensorEntityDescription):
    value_fn: Callable[[dict[str, Any]], Any]


STATUS_SENSORS: tuple[StatusSensorDescription, ...] = (
    StatusSensorDescription(
        key="battery_level",
        translation_key="battery_level",
        device_class=SensorDeviceClass.BATTERY,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_battery_level,
    ),
    StatusSensorDescription(
        key="battery_voltage",
        translation_key="battery_voltage",
        device_class=SensorDeviceClass.VOLTAGE,
        native_unit_of_measurement=UnitOfElectricPotential.MILLIVOLT,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda d: (d.get("battery_status") or {}).get("voltage"),
    ),
    StatusSensorDescription(
        key="firmware",
        translation_key="firmware",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: d.get("firmware"),
    ),
    StatusSensorDescription(
        key="displayed_caption",
        translation_key="displayed_caption",
        value_fn=lambda d: d.get("displayed_image_caption") or None,
    ),
    StatusSensorDescription(
        key="displayed_by",
        translation_key="displayed_by",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: d.get("displayed_user_name") or None,
    ),
    StatusSensorDescription(
        key="displayed_comment",
        translation_key="displayed_comment",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda d: d.get("displayed_user_comment") or None,
    ),
    StatusSensorDescription(
        key="last_display_request",
        translation_key="last_display_request",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: _ts(d.get("accepted_request_utc")),
    ),
    StatusSensorDescription(
        key="orientation",
        translation_key="orientation",
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda d: {0: "horizontal", 90: "vertical"}.get(
            d.get("displayed_orientation"), None
        ),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SmartWizArtConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    data = entry.runtime_data
    entities: list[SensorEntity] = [
        StatusSensor(data.coordinator, data.manager, desc) for desc in STATUS_SENSORS
    ]
    entities.append(NowShowingSensor(data.coordinator, data.manager))
    if data.manager.immich:
        entities.append(AlbumCountSensor(data.coordinator, data.manager))
        entities.append(NextChangeSensor(data.coordinator, data.manager))
    async_add_entities(entities)


class StatusSensor(FrameStatusEntity, SensorEntity):
    entity_description: StatusSensorDescription

    def __init__(self, coordinator, manager: FrameManager, description) -> None:
        super().__init__(coordinator, manager, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> Any:
        return self.entity_description.value_fn(self.coordinator.data or {})

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if self.entity_description.key != "battery_level":
            return None
        data = self.coordinator.data or {}
        # raw values, so odd readings can be checked against what the frame really says
        return {"battery_status_raw": data.get("battery_status"), "status_keys": sorted(data)}


class NowShowingSensor(FrameManagerEntity, SensorEntity):
    """What this integration last sent (source + Immich asset details)."""

    _attr_translation_key = "now_showing"

    def __init__(self, coordinator, manager: FrameManager) -> None:
        super().__init__(coordinator, manager, "now_showing")

    @property
    def native_value(self) -> str | None:
        asset = self.manager.current_asset
        if asset:
            return asset.get("originalFileName") or asset.get("id")
        return self.manager.last_source

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        m = self.manager
        attrs: dict[str, Any] = {
            "source": m.last_source,
            "updated": m.preview_updated,
            "converting": m.converting,
            "last_error": m.last_error,
        }
        if m.current_asset:
            attrs["immich_asset_id"] = m.current_asset.get("id")
            attrs["taken"] = m.current_asset.get("fileCreatedAt")
        return attrs


class AlbumCountSensor(FrameManagerEntity, SensorEntity):
    _attr_translation_key = "album_photos"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator, manager: FrameManager) -> None:
        super().__init__(coordinator, manager, "album_photos")

    @property
    def native_value(self) -> int | None:
        return len(self.manager.assets) if self.manager.album_id else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"album": self.manager.albums.get(self.manager.album_id or "")}


class NextChangeSensor(FrameManagerEntity, SensorEntity):
    _attr_translation_key = "next_change"
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, coordinator, manager: FrameManager) -> None:
        super().__init__(coordinator, manager, "next_change")

    @property
    def native_value(self) -> datetime | None:
        return self.manager.next_change
