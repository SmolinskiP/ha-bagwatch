"""Shared coordinator entities and device metadata for Bagwatch."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import BagwatchCoordinator
from .models import PositionSnapshot


def portfolio_device_info(entry: ConfigEntry, coordinator: BagwatchCoordinator) -> DeviceInfo:
    """Return registry metadata for the portfolio device."""
    return DeviceInfo(
        identifiers={(DOMAIN, entry.entry_id)},
        name=coordinator.data.name if coordinator.data else entry.title,
        manufacturer="Bagwatch",
        model="Portfolio",
    )


class BagwatchEntity(CoordinatorEntity[BagwatchCoordinator]):
    """Base entity shared by the sensor and button platforms."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: BagwatchCoordinator, entry: ConfigEntry) -> None:
        """Initialize the entity."""
        super().__init__(coordinator)
        self._entry = entry


class PositionEntity(BagwatchEntity):
    """Coordinator entity attached to a tracked asset."""

    def __init__(
        self,
        coordinator: BagwatchCoordinator,
        entry: ConfigEntry,
        asset_key: str,
    ) -> None:
        """Initialize the position entity."""
        super().__init__(coordinator, entry)
        self._asset_key = asset_key

    @property
    def _position(self) -> PositionSnapshot | None:
        """Return the current position snapshot."""
        if self.coordinator.data is None:
            return None

        for position in self.coordinator.data.positions:
            if position.asset.key == self._asset_key:
                return position
        return None

    @property
    def device_info(self) -> DeviceInfo:
        """Return device metadata for the position."""
        position = self._position
        info = DeviceInfo(
            identifiers={(DOMAIN, f"{self._entry.entry_id}_{self._asset_key}")},
            name=position.asset.display_name if position else self._asset_key,
            manufacturer="Bagwatch",
            model=position.asset.asset_type if position else "Position",
        )
        if "via_device_id" in DeviceInfo.__annotations__:
            info["via_device_id"] = self._entry.runtime_data.portfolio_device_id
        else:
            info["via_device"] = (DOMAIN, self._entry.entry_id)
        return info
