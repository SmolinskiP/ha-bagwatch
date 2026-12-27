"""Coordinator for Bagwatch."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
import dataclasses
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    CONF_BASE_CURRENCY,
    CONF_CRYPTO_PRICE_PROVIDER,
    CONF_PORTFOLIO,
    CONF_PORTFOLIO_NAME,
    CONF_PROVIDER,
    CONF_SCAN_INTERVAL,
    CONF_SYMBOL,
    CRYPTO_PROVIDER_COINGECKO_THEN_PRIMARY,
    DEFAULT_BASE_CURRENCY,
    DEFAULT_CRYPTO_PRICE_PROVIDER,
    DEFAULT_PORTFOLIO_NAME,
    DEFAULT_PROVIDER,
    DEFAULT_SCAN_INTERVAL,
    LEGACY_CRYPTO_PROVIDER_COINGECKO_THEN_TWELVE,
    LEGACY_CRYPTO_PROVIDER_TWELVE_ONLY,
    LEGACY_SUBENTRY_TYPE_POSITION,
    PROVIDER_TRADING212,
    PROVIDER_TWELVE_DATA,
    PROVIDER_YAHOO_FINANCE,
    SUBENTRY_TYPE_TRANSACTION,
)
from .models import (
    AssetConfig,
    HoldingConfig,
    MarketQuote,
    PortfolioSnapshot,
    PortfolioValidationError,
    TransactionBundle,
    TransactionConfig,
    build_portfolio_snapshot_from_holdings,
    build_portfolio_snapshot_from_transactions,
    group_transactions,
    major_currency,
    net_quantity,
    parse_holdings_data,
    parse_holdings_text,
    parse_transactions_data,
)
from .provider import (
    BankierFundClient,
    CoinGeckoClient,
    MarketDataError,
    Trading212Client,
    TwelveDataClient,
    YahooFinanceClient,
    has_bankier_prefix,
)
from .trading212 import (
    add_day_stats,
    explicit_trading212_ticker,
    is_coin_fallback,
    trade_currency_set,
    yahoo_listing_matches,
)

_LOGGER = logging.getLogger(__name__)


def position_subentries(entry: ConfigEntry) -> Iterator[tuple[str, str]]:
    """Yield the asset key and ID of each stored transaction or position."""
    for subentry in entry.subentries.values():
        if subentry.subentry_type in (SUBENTRY_TYPE_TRANSACTION, LEGACY_SUBENTRY_TYPE_POSITION):
            yield str(subentry.data.get(CONF_SYMBOL, "")).strip().upper(), subentry.subentry_id


def _subentry_sort_key(subentry: Any) -> tuple[str, str]:
    """Return a version-safe sorting key for config subentries."""
    created_at = getattr(subentry, "created_at", None)
    modified_at = getattr(subentry, "modified_at", None)
    timestamp = created_at or modified_at
    if isinstance(timestamp, datetime):
        return (timestamp.isoformat(), getattr(subentry, "subentry_id", ""))
    return ("", getattr(subentry, "subentry_id", ""))


def _is_rate_limit_error(err: MarketDataError) -> bool:
    """Return True when a provider rejected the call due to rate limiting."""
    message = str(err).lower()
    return "api credits" in message or "current minute" in message or "rate limit" in message


def _without_trading212_symbol(asset: AssetConfig) -> AssetConfig:
    """Drop a t212: provider symbol, which Yahoo Finance cannot resolve."""
    if explicit_trading212_ticker(asset.provider_symbol) is None:
        return asset
    return dataclasses.replace(asset, provider_symbol=None)


def _normalize_crypto_price_provider(value: str | None) -> str:
    """Normalize legacy crypto provider strategy values."""
    normalized = (value or DEFAULT_CRYPTO_PRICE_PROVIDER).strip().lower()
    if normalized == LEGACY_CRYPTO_PROVIDER_COINGECKO_THEN_TWELVE:
        return CRYPTO_PROVIDER_COINGECKO_THEN_PRIMARY
    if normalized == LEGACY_CRYPTO_PROVIDER_TWELVE_ONLY:
        return "primary_only"
    return normalized or DEFAULT_CRYPTO_PRICE_PROVIDER


class BagwatchCoordinator(DataUpdateCoordinator[PortfolioSnapshot]):
    """Coordinate market data updates and portfolio calculations."""

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        twelve_data_client: TwelveDataClient,
        coingecko_client: CoinGeckoClient,
        yahoo_finance_client: YahooFinanceClient,
        trading212_client: Trading212Client,
        bankier_fund_client: BankierFundClient,
    ) -> None:
        """Initialize the coordinator."""
        self.config_entry = entry
        self._twelve_data_client = twelve_data_client
        self._coingecko_client = coingecko_client
        self._yahoo_finance_client = yahoo_finance_client
        self._trading212_client = trading212_client
        # Major currencies of each asset's trades, by asset key, so Trading 212
        # does not take a listing in another currency for the asset.
        self._trade_currencies: dict[str, frozenset[str]] = {}
        # Fully sold assets need no Trading 212 price and must not compete with
        # an open asset for the same held listing.
        self._closed_asset_keys: frozenset[str] = frozenset()
        self._bankier_fund_client = bankier_fund_client
        self._portfolio_name = str(
            self._entry_value(CONF_PORTFOLIO_NAME, DEFAULT_PORTFOLIO_NAME)
        ).strip()
        self._provider = str(self._entry_value(CONF_PROVIDER, DEFAULT_PROVIDER)).strip()
        self._crypto_price_provider = _normalize_crypto_price_provider(
            str(
                self._entry_value(
                    CONF_CRYPTO_PRICE_PROVIDER,
                    DEFAULT_CRYPTO_PRICE_PROVIDER,
                )
            )
        )
        self._base_currency = str(
            self._entry_value(CONF_BASE_CURRENCY, DEFAULT_BASE_CURRENCY)
        ).strip().upper()
        self._scan_interval = max(
            60,
            int(self._entry_value(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)),
        )

        super().__init__(
            hass,
            _LOGGER,
            name="Bagwatch",
            update_interval=timedelta(seconds=self._scan_interval),
            always_update=False,
        )

    def _entry_value(self, key: str, default: str | int) -> str | int:
        """Read a config value from options or data."""
        return self.config_entry.options.get(key, self.config_entry.data.get(key, default))

    def _transaction_records_from_subentries(self) -> list[dict[str, object]]:
        """Return stored transaction records with deterministic ordering metadata."""
        transaction_subentries = sorted(
            (
                subentry
                for subentry in self.config_entry.subentries.values()
                if subentry.subentry_type == SUBENTRY_TYPE_TRANSACTION
            ),
            key=_subentry_sort_key,
        )
        return [
            dict(subentry.data) | {"_order_index": index}
            for index, subentry in enumerate(transaction_subentries)
        ]

    def _legacy_holdings_from_subentries(self) -> list[HoldingConfig]:
        """Return legacy position subentries, if any."""
        legacy_subentries: list[ConfigSubentry] = [
            subentry
            for subentry in self.config_entry.subentries.values()
            if subentry.subentry_type == LEGACY_SUBENTRY_TYPE_POSITION
        ]
        if not legacy_subentries:
            return []
        return parse_holdings_data([dict(subentry.data) for subentry in legacy_subentries])

    def _load_transactions(self) -> list[TransactionConfig]:
        """Load transactions from subentries."""
        records = self._transaction_records_from_subentries()
        if not records:
            return []
        return parse_transactions_data(records)

    def _load_legacy_holdings(self) -> list[HoldingConfig]:
        """Load holdings from subentries or legacy stored JSON."""
        legacy_holdings = self._legacy_holdings_from_subentries()
        if legacy_holdings:
            return legacy_holdings

        legacy_portfolio = str(self.config_entry.data.get(CONF_PORTFOLIO, "")).strip()
        if legacy_portfolio:
            return parse_holdings_text(legacy_portfolio)

        return []

    def _build_empty_snapshot(self, *, market_data_missing: bool = False) -> PortfolioSnapshot:
        """Build an empty portfolio snapshot when no data exists yet."""
        return PortfolioSnapshot(
            name=self._portfolio_name,
            base_currency=self._base_currency,
            updated_at=datetime.now(UTC),
            positions=[],
            market_value_base=Decimal("0"),
            cost_basis_base=Decimal("0"),
            unrealized_gain_base=Decimal("0"),
            unrealized_gain_pct=None,
            realized_gain_base=Decimal("0"),
            realized_gain_pct=None,
            daily_value_change_base=None if market_data_missing else Decimal("0"),
            daily_change_pct=None,
            open_positions_count=0,
            transaction_count=0,
        )

    @property
    def provider(self) -> str:
        """Return the configured primary market data provider."""
        return self._provider

    def get_configured_assets(self) -> list[AssetConfig]:
        """Return configured assets even when the latest snapshot could not price them."""
        try:
            transactions = self._load_transactions()
            if transactions:
                return [bundle.asset for bundle in group_transactions(transactions)]

            legacy_holdings = self._load_legacy_holdings()
            if legacy_holdings:
                return [holding.to_asset_config() for holding in legacy_holdings]
        except PortfolioValidationError as err:
            _LOGGER.warning("Failed to resolve configured assets for Bagwatch entities: %s", err)

        if self.data is not None:
            return [position.asset for position in self.data.positions]
        return []

    async def _async_update_data(self) -> PortfolioSnapshot:
        """Fetch the latest data and build a portfolio snapshot."""
        try:
            transactions = self._load_transactions()
            legacy_holdings = self._load_legacy_holdings()

            if transactions and legacy_holdings:
                raise PortfolioValidationError(
                    "Bagwatch cannot mix legacy positions with the new transaction ledger"
                )

            if transactions:
                bundles = group_transactions(transactions)
                self._trade_currencies = {
                    bundle.asset.key: trade_currency_set(
                        transaction.currency for transaction in bundle.transactions
                    )
                    for bundle in bundles
                }
                self._closed_asset_keys = frozenset(
                    bundle.asset.key
                    for bundle in bundles
                    if net_quantity(bundle.transactions) == 0
                )
                quotes = await self._async_fetch_quotes_for_assets(
                    [bundle.asset for bundle in bundles]
                )
                # A fully sold position has its gain in the ledger. Keep it
                # when the current price is unknown, including after a restart.
                bundles = [
                    bundle
                    for bundle in bundles
                    if bundle.asset.key in quotes or net_quantity(bundle.transactions) == 0
                ]
                if not bundles:
                    _LOGGER.warning(
                        "No valid asset quotes available for the current Bagwatch transaction ledger"
                    )
                    return self._build_empty_snapshot(market_data_missing=True)
                fx_rates = await self._async_fetch_fx_rates_for_transactions(
                    bundles,
                    quotes,
                )
                return build_portfolio_snapshot_from_transactions(
                    name=self._portfolio_name,
                    base_currency=self._base_currency,
                    bundles=bundles,
                    quotes=quotes,
                    fx_rates=fx_rates,
                )

            if legacy_holdings:
                # Only the buy currency describes the listing; a cost basis is
                # often recorded in the base currency.
                self._trade_currencies = {
                    holding.key: trade_currency_set((holding.buy_currency,))
                    for holding in legacy_holdings
                }
                self._closed_asset_keys = frozenset()
                quotes = await self._async_fetch_quotes_for_holdings(legacy_holdings)
                legacy_holdings = [
                    holding for holding in legacy_holdings if holding.key in quotes
                ]
                if not legacy_holdings:
                    _LOGGER.warning(
                        "No valid asset quotes available for the current Bagwatch legacy holdings"
                    )
                    return self._build_empty_snapshot(market_data_missing=True)
                fx_rates = await self._async_fetch_fx_rates_for_holdings(
                    legacy_holdings,
                    quotes,
                )
                return build_portfolio_snapshot_from_holdings(
                    name=self._portfolio_name,
                    base_currency=self._base_currency,
                    holdings=legacy_holdings,
                    quotes=quotes,
                    fx_rates=fx_rates,
                )

            return self._build_empty_snapshot()
        except PortfolioValidationError as err:
            raise UpdateFailed(str(err)) from err
        except MarketDataError as err:
            if _is_rate_limit_error(err) and self.data is not None:
                _LOGGER.warning(
                    "Market data rate limit hit; keeping the last successful Bagwatch snapshot: %s",
                    err,
                )
                return self.data
            raise UpdateFailed(str(err)) from err

    async def _async_fetch_quotes_for_assets(
        self,
        assets: list[AssetConfig],
    ) -> dict[str, MarketQuote]:
        """Fetch quotes with provider routing and crypto fallback."""
        # Assets with a bankier: provider symbol (Polish TFI funds) are always
        # priced by bankier.pl, regardless of the primary provider.
        bankier_assets: list[AssetConfig] = [
            asset for asset in assets if has_bankier_prefix(asset.provider_symbol)
        ]
        market_assets: list[AssetConfig] = [
            asset for asset in assets if not has_bankier_prefix(asset.provider_symbol)
        ]
        bankier_quotes, quotes = await asyncio.gather(
            self._async_fetch_bankier_quotes(bankier_assets),
            self._async_fetch_market_quotes(market_assets),
        )
        quotes.update(bankier_quotes)
        return quotes

    async def _async_fetch_bankier_quotes(
        self,
        assets: list[AssetConfig],
    ) -> dict[str, MarketQuote]:
        """Fetch bankier.pl fund valuations."""
        if not assets:
            return {}
        results = await asyncio.gather(
            *(self._bankier_fund_client.async_get_quote(asset) for asset in assets),
            return_exceptions=True,
        )
        return self._collect_quotes(assets, results)

    async def _async_fetch_market_quotes(
        self,
        assets: list[AssetConfig],
    ) -> dict[str, MarketQuote]:
        """Fetch exchange and crypto quotes from CoinGecko and the primary provider."""
        quotes: dict[str, MarketQuote] = {}
        primary_assets: list[AssetConfig] = [
            asset for asset in assets if asset.asset_type != "crypto"
        ]
        crypto_assets: list[AssetConfig] = [
            asset for asset in assets if asset.asset_type == "crypto"
        ]

        if (
            crypto_assets
            and self._crypto_price_provider == CRYPTO_PROVIDER_COINGECKO_THEN_PRIMARY
        ):
            try:
                coingecko_quotes, unresolved_assets = await self._coingecko_client.async_get_crypto_quotes(
                    crypto_assets,
                    quote_currency="usd",
                )
                quotes.update(coingecko_quotes)
                primary_assets.extend(unresolved_assets)
                if unresolved_assets:
                    _LOGGER.info(
                        "CoinGecko could not resolve %s crypto asset(s); falling back to the selected primary provider",
                        len(unresolved_assets),
                    )
            except MarketDataError as err:
                _LOGGER.warning(
                    "CoinGecko crypto fetch failed, falling back to the selected primary provider: %s",
                    err,
                )
                primary_assets.extend(crypto_assets)
        else:
            primary_assets.extend(crypto_assets)

        if primary_assets:
            quotes.update(await self._async_fetch_primary_quotes(primary_assets))

        return quotes

    def _previous_quotes(self) -> dict[str, MarketQuote]:
        """Return the last known-good quote per asset, keyed by asset key."""
        if self.data is None:
            return {}
        return {position.asset.key: position.quote for position in self.data.positions if position.quote is not None}

    async def _async_fetch_primary_quotes(
        self,
        assets: list[AssetConfig],
    ) -> dict[str, MarketQuote]:
        """Fetch quotes from the configured primary provider."""
        if not assets:
            return {}

        results: list[Any]
        if self._provider == PROVIDER_TWELVE_DATA:
            tasks = [
                self._twelve_data_client.async_get_quote(asset.to_provider_query())
                for asset in assets
            ]
            results = await asyncio.gather(*tasks, return_exceptions=True)
        elif self._provider == PROVIDER_YAHOO_FINANCE:
            tasks = [
                self._yahoo_finance_client.async_get_quote(asset)
                for asset in assets
            ]
            results = await asyncio.gather(*tasks, return_exceptions=True)
        elif self._provider == PROVIDER_TRADING212:
            results = await self._async_fetch_trading212_results(assets)
        else:
            raise MarketDataError(f"Unsupported provider configured: {self._provider}")

        return self._collect_quotes(assets, results)

    def _collect_quotes(
        self,
        assets: list[AssetConfig],
        results: list[MarketQuote | BaseException],
    ) -> dict[str, MarketQuote]:
        """Map quote results to assets, reusing the last known quote on failure."""
        previous_quotes = self._previous_quotes()
        quotes: dict[str, MarketQuote] = {}
        for asset, result in zip(assets, results, strict=True):
            stale_quote = previous_quotes.get(asset.key)
            if (
                isinstance(result, MarketQuote)
                and stale_quote is not None
                and is_coin_fallback(asset, result.symbol)
                and not is_coin_fallback(asset, stale_quote.symbol)
            ):
                result = MarketDataError(
                    f"Yahoo Finance only has a price for the coin {result.symbol}"
                )
            if isinstance(result, Exception):
                if stale_quote is not None:
                    _LOGGER.warning(
                        "Quote fetch failed for '%s', reusing the last known price so its "
                        "sensors and history don't jump to an incorrect value: %s",
                        asset.display_name,
                        result,
                    )
                    quotes[asset.key] = stale_quote
                else:
                    _LOGGER.warning(
                        "Skipping asset '%s' because quote fetch failed: %s",
                        asset.display_name,
                        result,
                    )
                continue
            quotes[asset.key] = result

        return quotes

    async def _async_fetch_trading212_results(
        self,
        assets: list[AssetConfig],
    ) -> list[MarketQuote | BaseException]:
        """Return one quote or error per asset, in asset order.

        Trading 212 only prices open positions. Assets it does not hold (fully
        sold, held at another broker, crypto) are priced from Yahoo Finance,
        which already supplies FX in this mode. Held assets keep the Trading
        212 price. Previous close and day stats are copied from Yahoo only
        when the Yahoo symbol is that same listing.

        A failed positions request does not stop the Yahoo refresh, including
        the first one. Assets that were already priced from Trading 212 keep
        that price unless Yahoo is quoting the same listing. Everything else
        uses the Yahoo quote, or the last known quote when Yahoo fails too.
        """
        # Yahoo runs alongside Trading 212, so a slow Trading 212 does not hold
        # back the quotes Yahoo would supply anyway.
        t212_result, yahoo_results = await asyncio.gather(
            self._trading212_client.async_get_quotes(
                [asset for asset in assets if asset.key not in self._closed_asset_keys],
                self._trade_currencies,
            ),
            asyncio.gather(
                *(
                    self._yahoo_finance_client.async_get_quote(_without_trading212_symbol(asset))
                    for asset in assets
                ),
                return_exceptions=True,
            ),
            return_exceptions=True,
        )
        if isinstance(yahoo_results, BaseException):
            raise yahoo_results
        # Per-asset Yahoo errors are expected and handled below; a cancellation
        # is not an error result and must stop the refresh.
        for yahoo_result in yahoo_results:
            if isinstance(yahoo_result, BaseException) and not isinstance(yahoo_result, Exception):
                raise yahoo_result

        t212_down = False
        if isinstance(t212_result, MarketDataError):
            _LOGGER.warning(
                "Trading 212 positions request failed; refreshing quotes from Yahoo Finance: %s",
                t212_result,
            )
            held_quotes: dict[str, MarketQuote] = {}
            t212_down = True
        elif isinstance(t212_result, BaseException):
            raise t212_result
        else:
            held_quotes = t212_result

        if not t212_down:
            unheld = [asset.display_name for asset in assets if asset.key not in held_quotes]
            if unheld:
                _LOGGER.debug(
                    "No open Trading 212 position for %s; using Yahoo Finance",
                    ", ".join(unheld),
                )

        results: list[MarketQuote | BaseException] = []
        for asset, yahoo_result in zip(assets, yahoo_results, strict=True):
            held_quote = held_quotes.get(asset.key)
            if held_quote is None:
                if t212_down and asset.key not in self._closed_asset_keys:
                    previous = self._previous_quotes().get(asset.key)
                    if (
                        previous is not None
                        and previous.exchange == "Trading 212"
                        and (
                            isinstance(yahoo_result, BaseException)
                            or not yahoo_listing_matches(asset, previous.symbol, yahoo_result.symbol)
                        )
                    ):
                        results.append(previous)
                        continue
                if isinstance(yahoo_result, Exception):
                    yahoo_result = MarketDataError(
                        f"no open Trading 212 position and Yahoo Finance failed: {yahoo_result}"
                    )
                results.append(yahoo_result)
                continue

            if isinstance(yahoo_result, BaseException):
                _LOGGER.debug(
                    "No Yahoo Finance day stats for '%s': %s",
                    asset.display_name,
                    yahoo_result,
                )
                results.append(held_quote)
                continue

            if not yahoo_listing_matches(asset, held_quote.symbol, yahoo_result.symbol):
                _LOGGER.debug(
                    "Yahoo Finance quote for '%s' is not confirmed to be Trading 212 "
                    "listing %s; daily change left empty",
                    asset.display_name,
                    held_quote.symbol,
                )
                results.append(held_quote)
                continue

            enriched = add_day_stats(held_quote, yahoo_result)
            if enriched is None:
                _LOGGER.debug(
                    "Yahoo Finance quote for '%s' (%s %s, previous close %s) does not match "
                    "the Trading 212 listing (%s %s); daily change unavailable",
                    asset.display_name,
                    yahoo_result.price,
                    yahoo_result.currency,
                    yahoo_result.previous_close,
                    held_quote.price,
                    held_quote.currency,
                )
                enriched = held_quote
            results.append(enriched)

        return results

    async def _async_fetch_quotes_for_holdings(
        self,
        holdings: list[HoldingConfig],
    ) -> dict[str, MarketQuote]:
        """Fetch quotes for legacy holdings."""
        assets = [holding.to_asset_config() for holding in holdings]
        return await self._async_fetch_quotes_for_assets(assets)

    async def _async_fetch_fx_rates_for_transactions(
        self,
        bundles: list[TransactionBundle],
        quotes: dict[str, MarketQuote],
    ) -> dict[tuple[str, str], Decimal]:
        """Fetch FX rates needed for transaction-ledger calculations."""
        fx_rates: dict[tuple[str, str], Decimal] = {
            (self._base_currency, self._base_currency): Decimal("1")
        }
        pairs_to_fetch: set[tuple[str, str]] = set()

        for bundle in bundles:
            quote = quotes.get(bundle.asset.key)
            if quote is not None and quote.currency.upper() != self._base_currency:
                pairs_to_fetch.add((quote.currency.upper(), self._base_currency))

            for transaction in bundle.transactions:
                if transaction.currency != self._base_currency:
                    pairs_to_fetch.add((transaction.currency, self._base_currency))

        if not pairs_to_fetch:
            return fx_rates

        tasks = [
            self._async_get_exchange_rate(source, target)
            for source, target in pairs_to_fetch
        ]
        results = await asyncio.gather(*tasks)
        for pair, rate in zip(pairs_to_fetch, results, strict=True):
            fx_rates[pair] = rate

        return fx_rates

    async def _async_fetch_fx_rates_for_holdings(
        self,
        holdings: list[HoldingConfig],
        quotes: dict[str, MarketQuote],
    ) -> dict[tuple[str, str], Decimal]:
        """Fetch FX rates needed for legacy holding calculations."""
        fx_rates: dict[tuple[str, str], Decimal] = {
            (self._base_currency, self._base_currency): Decimal("1")
        }
        pairs_to_fetch: set[tuple[str, str]] = set()

        for holding in holdings:
            quote_currency = quotes[holding.key].currency.upper()
            if quote_currency != self._base_currency:
                pairs_to_fetch.add((quote_currency, self._base_currency))

            if holding.cost_basis_base is not None:
                continue

            cost_currency = holding.cost_currency or holding.buy_currency or quote_currency
            if cost_currency != self._base_currency:
                pairs_to_fetch.add((cost_currency, self._base_currency))

        if not pairs_to_fetch:
            return fx_rates

        tasks = [
            self._async_get_exchange_rate(source, target)
            for source, target in pairs_to_fetch
        ]
        results = await asyncio.gather(*tasks)
        for pair, rate in zip(pairs_to_fetch, results, strict=True):
            fx_rates[pair] = rate

        return fx_rates

    async def _async_get_exchange_rate(
        self,
        source_currency: str,
        target_currency: str,
    ) -> Decimal:
        """Fetch FX using the selected primary provider."""
        # Providers only quote major currencies, so minor-unit codes such as
        # GBX (pence) are converted through their major unit, e.g.
        # GBX -> USD = (GBP -> USD) / 100.
        source_major, source_scale = major_currency(source_currency)
        target_major, target_scale = major_currency(target_currency)
        major_rate = await self._async_get_major_exchange_rate(
            source_major,
            target_major,
        )
        return major_rate * target_scale / source_scale

    async def _async_get_major_exchange_rate(
        self,
        source_currency: str,
        target_currency: str,
    ) -> Decimal:
        """Fetch an FX rate for a major-currency pair."""
        if source_currency == target_currency:
            return Decimal("1")
        if self._provider == PROVIDER_TWELVE_DATA:
            return await self._twelve_data_client.async_get_exchange_rate(
                source_currency,
                target_currency,
            )
        if self._provider in (PROVIDER_YAHOO_FINANCE, PROVIDER_TRADING212):
            return await self._yahoo_finance_client.async_get_exchange_rate(
                source_currency,
                target_currency,
            )
        raise MarketDataError(f"Unsupported provider configured: {self._provider}")
