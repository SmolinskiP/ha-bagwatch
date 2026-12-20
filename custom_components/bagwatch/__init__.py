"""Bagwatch integration for Home Assistant."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (
    CONF_API_KEY,
    CONF_COINGECKO_API_KEY,
    CONF_PORTFOLIO,
    CONF_T212_API_KEY,
    CONF_T212_API_SECRET,
    CONF_T212_ENVIRONMENT,
    DEFAULT_T212_ENVIRONMENT,
    DOMAIN,
    PLATFORMS,
)
from .coordinator import BagwatchCoordinator, position_subentries
from .entity import portfolio_device_info
from .models import PortfolioValidationError, parse_holdings_text
from .provider import (
    BankierFundClient,
    CoinGeckoClient,
    Trading212Client,
    TwelveDataClient,
    YahooFinanceClient,
)


@dataclass(slots=True)
class BagwatchData:
    """Per-entry coordinator and portfolio device ID."""

    coordinator: BagwatchCoordinator
    portfolio_device_id: str
    reload_scheduled: bool = False


async def _async_reload_updated_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the config entry after settings or positions change."""
    data: BagwatchData = entry.runtime_data
    if data.reload_scheduled:
        return
    data.reload_scheduled = True
    try:
        # HA can start listeners immediately during subentry removal.
        await asyncio.sleep(0)
    finally:
        data.reload_scheduled = False
    await hass.config_entries.async_reload(entry.entry_id)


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
    trading212_client = Trading212Client(
        session=session,
        api_key=str(
            entry.options.get(CONF_T212_API_KEY, entry.data.get(CONF_T212_API_KEY, ""))
        ),
        api_secret=str(
            entry.options.get(
                CONF_T212_API_SECRET, entry.data.get(CONF_T212_API_SECRET, "")
            )
        ),
        environment=str(
            entry.options.get(
                CONF_T212_ENVIRONMENT,
                entry.data.get(CONF_T212_ENVIRONMENT, DEFAULT_T212_ENVIRONMENT),
            )
        ),
    )
    bankier_fund_client = BankierFundClient(session=session)
    coordinator = BagwatchCoordinator(
        hass=hass,
        entry=entry,
        twelve_data_client=twelve_data_client,
        coingecko_client=coingecko_client,
        yahoo_finance_client=yahoo_finance_client,
        trading212_client=trading212_client,
        bankier_fund_client=bankier_fund_client,
    )

    await coordinator.async_config_entry_first_refresh()
    portfolio_device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        **portfolio_device_info(entry, coordinator),
    )
    entry.runtime_data = BagwatchData(coordinator, portfolio_device.id)
    entry.async_on_unload(entry.add_update_listener(_async_reload_updated_entry))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: ConfigEntry, device_entry: dr.DeviceEntry
) -> bool:
    """Allow manual removal of a position no longer in the stored portfolio."""
    prefix = f"{entry.entry_id}_"
    identifiers = {identifier for domain, identifier in device_entry.identifiers if domain == DOMAIN}
    if not identifiers or any(not identifier.startswith(prefix) for identifier in identifiers):
        return False

    configured_keys = {asset_key for asset_key, _ in position_subentries(entry)}
    legacy_portfolio = str(entry.data.get(CONF_PORTFOLIO, "")).strip()
    if legacy_portfolio:
        try:
            configured_keys.update(holding.key for holding in parse_holdings_text(legacy_portfolio))
        except PortfolioValidationError:
            return False

    return identifiers.isdisjoint(f"{prefix}{asset_key}" for asset_key in configured_keys)
