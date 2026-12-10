"""Bagwatch integration for Home Assistant."""

from __future__ import annotations

import asyncio

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import CONF_API_KEY, CONF_COINGECKO_API_KEY, DOMAIN, PLATFORMS
from .coordinator import (
    LEGACY_SUBENTRY_TYPE_POSITION,
    SUBENTRY_TYPE_TRANSACTION,
    BagwatchCoordinator,
)
from .provider import CoinGeckoClient, TwelveDataClient, YahooFinanceClient


async def _async_reload_updated_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the config entry after settings or positions change."""
    coordinator: BagwatchCoordinator = entry.runtime_data
    if coordinator.reload_pending:
        return
    coordinator.reload_pending = True
    # Listeners start eagerly, so yield to let a batch of changes (such as deleting
    # all transactions of a position) finish and reload only once, with the final state.
    await asyncio.sleep(0)
    await hass.config_entries.async_reload(entry.entry_id)


@callback
def _async_remove_legacy_buttons(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove the Delete Position buttons registered by earlier versions."""
    registry = er.async_get(hass)
    for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
        if entity.domain == "button" and entity.unique_id.endswith("_delete_position"):
            registry.async_remove(entity.entity_id)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Bagwatch from a config entry."""
    session = async_get_clientsession(hass)
    api_key = entry.options.get(CONF_API_KEY, entry.data.get(CONF_API_KEY, ""))
    coingecko_api_key = entry.options.get(
        CONF_COINGECKO_API_KEY,
        entry.data.get(CONF_COINGECKO_API_KEY, ""),
    )
    twelve_data_client = TwelveDataClient(session=session, api_key=api_key)
    coingecko_client = CoinGeckoClient(session=session, api_key=coingecko_api_key)
    yahoo_finance_client = YahooFinanceClient()
    coordinator = BagwatchCoordinator(
        hass=hass,
        entry=entry,
        twelve_data_client=twelve_data_client,
        coingecko_client=coingecko_client,
        yahoo_finance_client=yahoo_finance_client,
    )

    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    _async_remove_legacy_buttons(hass, entry)
    entry.async_on_unload(entry.add_update_listener(_async_reload_updated_entry))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: ConfigEntry, device_entry: dr.DeviceEntry
) -> bool:
    """Delete a position, including all its transactions, along with its device."""

    def is_device_of(asset_key: str) -> bool:
        return (DOMAIN, f"{entry.entry_id}_{asset_key}") in device_entry.identifiers

    if (DOMAIN, entry.entry_id) in device_entry.identifiers:
        # The portfolio itself is removed by deleting the config entry.
        return False

    # Find and delete subentries that match this position.
    subentry_ids = [
        subentry.subentry_id
        for subentry in entry.subentries.values()
        if subentry.subentry_type
        in (SUBENTRY_TYPE_TRANSACTION, LEGACY_SUBENTRY_TYPE_POSITION)
        and is_device_of(str(subentry.data.get("symbol", "")).strip().upper())
    ]
    if subentry_ids:
        for subentry_id in subentry_ids:
            hass.config_entries.async_remove_subentry(entry, subentry_id)
        return True

    # No subentries were found. Allow deletion if this is a leftover device; the other
    # possibility is that it comes from a legacy JSON portfolio and shouldn't be removable.
    coordinator: BagwatchCoordinator = entry.runtime_data
    return not any(
        is_device_of(asset.key) for asset in coordinator.get_configured_assets()
    )
