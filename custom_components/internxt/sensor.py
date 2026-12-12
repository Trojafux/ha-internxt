"""Storage sensors for Internxt."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta

from homeassistant.const import UnitOfTime
from homeassistant.core import callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfInformation
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import InternxtConfigEntry
from .const import DOMAIN
from .coordinator import InternxtStorageCoordinator, StorageInfo

PARALLEL_UPDATES = 0  # all sensors read from one coordinator


@dataclass(frozen=True, kw_only=True)
class InternxtSensorDescription(SensorEntityDescription):
    """Describes an Internxt storage sensor."""

    value_fn: Callable[[StorageInfo], float]


def _bytes_sensor(
    key: str,
    value_fn: Callable[[StorageInfo], float],
    entity_category: EntityCategory | None = None,
) -> InternxtSensorDescription:
    return InternxtSensorDescription(
        key=key,
        translation_key=key,
        device_class=SensorDeviceClass.DATA_SIZE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfInformation.BYTES,
        suggested_unit_of_measurement=UnitOfInformation.GIGABYTES,
        suggested_display_precision=1,
        entity_category=entity_category,
        value_fn=value_fn,
    )


SENSORS: tuple[InternxtSensorDescription, ...] = (
    _bytes_sensor("storage_used", lambda s: s.used),
    _bytes_sensor("storage_free", lambda s: s.free),
    _bytes_sensor("storage_total", lambda s: s.total, EntityCategory.DIAGNOSTIC),
    InternxtSensorDescription(
        key="storage_used_percent",
        translation_key="storage_used_percent",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        value_fn=lambda s: round(s.used / s.total * 100, 2) if s.total else 0.0,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: InternxtConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the storage sensors."""
    async_add_entities(InternxtHealthSensor(entry, key) for key in HEALTH_KEYS)
    coordinator = entry.runtime_data.coordinator
    async_add_entities(
        InternxtStorageSensor(coordinator, description) for description in SENSORS
    )


class InternxtStorageSensor(
    CoordinatorEntity[InternxtStorageCoordinator], SensorEntity
):
    """One storage value of the Internxt account."""

    _attr_has_entity_name = True
    entity_description: InternxtSensorDescription

    def __init__(
        self,
        coordinator: InternxtStorageCoordinator,
        description: InternxtSensorDescription,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        entry = coordinator.config_entry
        self._attr_unique_id = f"{entry.unique_id}_{description.key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, str(entry.unique_id))},
            name="Internxt",
            manufacturer="Internxt",
            model="Drive",
            entry_type=DeviceEntryType.SERVICE,
            configuration_url="https://drive.internxt.com",
        )

    @property
    def native_value(self) -> float | None:
        if self.coordinator.data is None:
            return None
        return self.entity_description.value_fn(self.coordinator.data)


HEALTH_KEYS = (
    "status", "last_upload", "last_access", "last_rotation", "token_expires",
    "token_remaining", "last_size", "backup_count", "verification", "orphans",
    "failures", "retries", "refresh_status", "retention_status", "last_error",
)


class InternxtHealthSensor(SensorEntity):
    """Report backup health even when the optional storage endpoint fails."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_should_poll = False

    def __init__(self, entry: InternxtConfigEntry, key: str) -> None:
        self.runtime = entry.runtime_data
        self.key = key
        self._attr_translation_key = key
        self._attr_unique_id = f"{entry.unique_id}_{key}"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, str(entry.unique_id))})
        if key in ("last_upload", "last_access", "last_rotation", "token_expires"):
            self._attr_device_class = SensorDeviceClass.TIMESTAMP
        elif key == "last_size":
            self._attr_device_class = SensorDeviceClass.DATA_SIZE
            self._attr_native_unit_of_measurement = UnitOfInformation.BYTES
        elif key == "token_remaining":
            self._attr_device_class = SensorDeviceClass.DURATION
            self._attr_native_unit_of_measurement = UnitOfTime.HOURS
        elif key in ENUMS:
            self._attr_device_class = SensorDeviceClass.ENUM
            self._attr_options = ENUMS[key]

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(async_dispatcher_connect(
            self.hass, self.runtime.health.signal, self.async_write_ha_state
        ))
        if self.key == "token_remaining":
            @callback
            def tick(now):
                self.async_write_ha_state()

            self.async_on_remove(async_track_time_interval(self.hass, tick, timedelta(minutes=5)))

    @property
    def native_value(self):
        if self.key == "token_expires":
            return self.runtime.client.token_expires_at
        if self.key == "token_remaining":
            expiry = self.runtime.client.token_expires_at
            if expiry is None:
                return None
            return round(max(0, (expiry - dt_util.utcnow()).total_seconds()) / 3600, 2)
        return getattr(self.runtime.health, self.key)


ENUMS = {
    "status": ["idle", "uploading", "verified", "failed"],
    "verification": ["unknown", "pending", "unconfirmed", "mismatch", "size_metadata", "sha256"],
    "refresh_status": ["unknown", "ok", "failed"],
    "retention_status": ["idle", "ok", "failed"],
}
