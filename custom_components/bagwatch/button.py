"""Button platform for Bagwatch."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import BagwatchCoordinator, position_subentries
from .entity import PositionEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up button entities for a config entry."""
    coordinator: BagwatchCoordinator = entry.runtime_data.coordinator
    entities = [
        DeletePositionButton(coordinator, entry, asset.key)
        for asset in coordinator.get_configured_assets()
    ]

    async_add_entities(entities)


class DeletePositionButton(PositionEntity, ButtonEntity):
    """Button that removes all transactions for one tracked asset."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:trash-can-outline"
    _attr_name = "Delete Position"

    def __init__(
        self,
        coordinator: BagwatchCoordinator,
        entry: ConfigEntry,
        asset_key: str,
    ) -> None:
        """Initialize the delete button."""
        super().__init__(coordinator, entry, asset_key)
        self._attr_unique_id = f"{entry.entry_id}_{asset_key}_delete_position"

    @property
    def available(self) -> bool:
        """Return availability."""
        return super().available and any(
            asset_key == self._asset_key for asset_key, _ in position_subentries(self._entry)
        )

    async def async_press(self) -> None:
        """Delete all stored config subentries for this asset."""
        subentry_ids = [
            subentry_id
            for asset_key, subentry_id in position_subentries(self._entry)
            if asset_key == self._asset_key
        ]

        for subentry_id in subentry_ids:
            self.hass.config_entries.async_remove_subentry(self._entry, subentry_id)
