"""Market data provider clients."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
import logging
import math
import re
import time
from typing import Any

from aiohttp import BasicAuth, ClientError, ClientSession

from .models import AssetConfig, MarketQuote, ProviderQuery, major_currency
from .trading212 import parse_instrument, parse_positions, quotes_for_assets, remember_currencies
from .yahoo_session import select_yahoo_session_quote, unix_timestamp_to_iso

try:
    import yfinance as yf
except ImportError:  # pragma: no cover - runtime dependency in Home Assistant
    yf = None

_LOGGER = logging.getLogger(__name__)


def _finite_decimal(value: Any) -> Decimal | None:
    """Parse a provider-supplied value into a finite Decimal, or None.

    Providers occasionally hand back NaN or +/-Infinity instead of omitting a
    field - yfinance's `fast_info`, for example, falls back to NaN for values
    it can't resolve rather than leaving the key out. `Decimal(str(...))`
    happily parses those into a non-finite Decimal, which then silently
    poisons every downstream calculation it touches (price * rate, portfolio
    sums) and ends up as a non-finite Home Assistant sensor state, which
    corrupts state/trace JSON. Treat non-finite results the same as "no data".
    """
    if value in (None, ""):
        return None
    try:
        decimal_value = Decimal(str(value))
    except (InvalidOperation, TypeError):
        return None
    return decimal_value if decimal_value.is_finite() else None


class MarketDataError(RuntimeError):
    """Raised when a market data provider call fails."""


class TwelveDataClient:
    """Minimal Twelve Data client for quotes and FX."""

    _BASE_URL = "https://api.twelvedata.com"
    _CACHE_TTL_SECONDS = 65.0

    def __init__(self, session: ClientSession, api_key: str) -> None:
        """Initialize the client."""
        self._session = session
        self._api_key = api_key
        self._response_cache: dict[
            tuple[str, tuple[tuple[str, str], ...]],
            tuple[float, dict[str, Any]],
        ] = {}

    async def async_get_quote(self, query: ProviderQuery) -> MarketQuote:
        """Fetch the latest quote for a symbol."""
        payload = await self._async_request(
            "quote",
            {
                "symbol": query.symbol,
                "exchange": query.exchange,
                "country": query.country,
                "type": query.asset_type_hint,
            },
        )

        raw_price = payload.get("price") or payload.get("close")
        if raw_price is None:
            raise MarketDataError(f"No price returned for symbol '{query.symbol}'")

        price = _finite_decimal(raw_price)
        if price is None:
            raise MarketDataError(
                f"Invalid price returned for symbol '{query.symbol}': {raw_price!r}"
            )

        currency, minor_unit_scale = major_currency(
            str(payload.get("currency") or "USD")
        )
        previous_close = self._optional_decimal(
            payload.get("previous_close") or payload.get("previousClose")
        )
        if minor_unit_scale != 1:
            price /= minor_unit_scale
            if previous_close is not None:
                previous_close /= minor_unit_scale

        return MarketQuote(
            symbol=query.symbol,
            price=price,
            currency=currency,
            exchange=payload.get("exchange"),
            asset_type=payload.get("type"),
            as_of=payload.get("datetime"),
            previous_close=previous_close,
            volume=self._optional_int(payload.get("volume")),
            market_cap=self._optional_decimal(
                payload.get("market_cap") or payload.get("marketCap")
            ),
            dividend_yield=self._optional_percentage(
                payload.get("dividend_yield") or payload.get("dividendYield")
            ),
        )

    async def async_get_exchange_rate(
        self,
        source_currency: str,
        target_currency: str,
    ) -> Decimal:
        """Fetch an FX rate for a currency pair."""
        if source_currency == target_currency:
            return Decimal("1")

        payload = await self._async_request(
            "exchange_rate",
            {"symbol": f"{source_currency}/{target_currency}"},
        )

        raw_rate = payload.get("rate") or payload.get("exchange_rate")
        if raw_rate is None:
            raise MarketDataError(
                f"No FX rate returned for pair '{source_currency}/{target_currency}'"
            )

        rate = _finite_decimal(raw_rate)
        if rate is None:
            raise MarketDataError(
                f"Invalid FX rate returned for pair '{source_currency}/{target_currency}'"
            )
        return rate

    async def _async_request(
        self,
        endpoint: str,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        """Perform a GET request against Twelve Data."""
        clean_params = {
            key: value
            for key, value in params.items()
            if value not in (None, "")
        }
        clean_params["apikey"] = self._api_key
        cache_key = (
            endpoint,
            tuple(
                sorted(
                    (key, str(value))
                    for key, value in clean_params.items()
                    if key != "apikey"
                )
            ),
        )
        now = time.monotonic()
        cached = self._response_cache.get(cache_key)
        if cached is not None and now - cached[0] < self._CACHE_TTL_SECONDS:
            return dict(cached[1])

        try:
            async with asyncio.timeout(20):
                async with self._session.get(
                    f"{self._BASE_URL}/{endpoint}",
                    params=clean_params,
                ) as response:
                    response.raise_for_status()
                    payload = await response.json()
        except (TimeoutError, ClientError, ValueError) as err:
            raise MarketDataError(
                f"Request to Twelve Data endpoint '{endpoint}' failed"
            ) from err

        if payload.get("status") == "error":
            raise MarketDataError(
                payload.get("message")
                or payload.get("code")
                or f"Twelve Data returned an error for '{endpoint}'"
            )

        self._response_cache[cache_key] = (now, dict(payload))
        return payload

    def _optional_decimal(self, value: Any) -> Decimal | None:
        """Convert an optional numeric provider field into Decimal."""
        return _finite_decimal(value)

    def _optional_int(self, value: Any) -> int | None:
        """Convert an optional numeric provider field into int."""
        if value in (None, ""):
            return None
        try:
            return int(float(value))
        except (TypeError, ValueError, OverflowError):
            return None

    def _optional_percentage(self, value: Any) -> Decimal | None:
        """Normalize optional percentage-like fields into percent units."""
        numeric = self._optional_decimal(value)
        if numeric is None:
            return None
        return numeric * Decimal("100") if Decimal("0") < numeric <= Decimal("1") else numeric


class CoinGeckoClient:
    """Minimal CoinGecko client for crypto quotes."""

    _BASE_URL = "https://api.coingecko.com/api/v3"
    _PRICE_CACHE_TTL_SECONDS = 65.0
    _COINS_LIST_CACHE_TTL_SECONDS = 3600.0

    def __init__(self, session: ClientSession, api_key: str | None = None) -> None:
        """Initialize the client."""
        self._session = session
        self._api_key = api_key.strip() if api_key else None
        self._response_cache: dict[
            tuple[str, tuple[tuple[str, str], ...]],
            tuple[float, Any],
        ] = {}

    async def async_get_crypto_quotes(
        self,
        assets: list[AssetConfig],
        *,
        quote_currency: str = "usd",
    ) -> tuple[dict[str, MarketQuote], list[AssetConfig]]:
        """Fetch crypto quotes for assets resolvable by CoinGecko."""
        asset_by_key = {asset.key: asset for asset in assets}
        ids_by_key: dict[str, str] = {}
        unresolved: list[AssetConfig] = []

        for asset in assets:
            coin_id = await self._async_resolve_coin_id(asset)
            if coin_id is None:
                unresolved.append(asset)
                continue
            ids_by_key[asset.key] = coin_id

        if not ids_by_key:
            return {}, unresolved

        requested_ids = sorted(set(ids_by_key.values()))
        payload = await self._async_request(
            "simple/price",
            {
                "ids": ",".join(requested_ids),
                "vs_currencies": quote_currency.lower(),
                "include_last_updated_at": "true",
                "include_market_cap": "true",
            },
            ttl_seconds=self._PRICE_CACHE_TTL_SECONDS,
        )

        quotes: dict[str, MarketQuote] = {}
        for asset_key, coin_id in ids_by_key.items():
            coin_payload = payload.get(coin_id)
            if not isinstance(coin_payload, dict):
                unresolved.append(asset_by_key[asset_key])
                continue

            raw_price = coin_payload.get(quote_currency.lower())
            if raw_price is None:
                unresolved.append(asset_by_key[asset_key])
                continue

            price = _finite_decimal(raw_price)
            if price is None:
                unresolved.append(asset_by_key[asset_key])
                continue

            last_updated_at = coin_payload.get("last_updated_at")
            as_of = None
            if last_updated_at is not None:
                try:
                    as_of = datetime.fromtimestamp(
                        float(last_updated_at), tz=UTC
                    ).isoformat()
                except (TypeError, ValueError, OSError):
                    as_of = None

            quotes[asset_key] = MarketQuote(
                symbol=coin_id,
                price=price,
                currency=quote_currency.upper(),
                exchange="CoinGecko",
                asset_type="Digital Currency",
                as_of=as_of,
                market_cap=self._optional_decimal(
                    coin_payload.get(f"{quote_currency.lower()}_market_cap")
                ),
            )

        return quotes, unresolved

    async def _async_resolve_coin_id(self, asset: AssetConfig) -> str | None:
        """Resolve a CoinGecko coin id for a crypto asset."""
        lookup = await self._async_get_coin_lookup()

        explicit_id = self._explicit_coin_id(asset)
        if explicit_id and explicit_id in lookup["id_map"]:
            return explicit_id

        symbol_core = asset.symbol.split(".", 1)[0].split("/", 1)[0].strip().lower()
        if symbol_core in lookup["id_map"]:
            return symbol_core

        if symbol_core in lookup["symbol_map"] and len(lookup["symbol_map"][symbol_core]) == 1:
            return lookup["symbol_map"][symbol_core][0]

        if asset.name:
            name_key = asset.name.strip().lower()
            if name_key in lookup["name_map"] and len(lookup["name_map"][name_key]) == 1:
                return lookup["name_map"][name_key][0]

        return None

    def _explicit_coin_id(self, asset: AssetConfig) -> str | None:
        """Extract an explicit CoinGecko id hint from provider_symbol."""
        if not asset.provider_symbol:
            return None
        provider_symbol = asset.provider_symbol.strip().lower()
        for prefix in ("coingecko:", "cg:"):
            if provider_symbol.startswith(prefix):
                coin_id = provider_symbol.removeprefix(prefix).strip()
                return coin_id or None
        return None

    async def _async_get_coin_lookup(self) -> dict[str, Any]:
        """Return cached CoinGecko coin lookup maps."""
        payload = await self._async_request(
            "coins/list",
            {},
            ttl_seconds=self._COINS_LIST_CACHE_TTL_SECONDS,
        )
        if not isinstance(payload, list):
            raise MarketDataError("CoinGecko coins list returned an invalid payload")

        id_map: dict[str, dict[str, str]] = {}
        symbol_map: dict[str, list[str]] = defaultdict(list)
        name_map: dict[str, list[str]] = defaultdict(list)

        for item in payload:
            if not isinstance(item, dict):
                continue
            coin_id = str(item.get("id", "")).strip().lower()
            symbol = str(item.get("symbol", "")).strip().lower()
            name = str(item.get("name", "")).strip().lower()
            if not coin_id:
                continue
            id_map[coin_id] = item
            if symbol:
                symbol_map[symbol].append(coin_id)
            if name:
                name_map[name].append(coin_id)

        return {
            "id_map": id_map,
            "symbol_map": symbol_map,
            "name_map": name_map,
        }

    async def _async_request(
        self,
        endpoint: str,
        params: dict[str, Any],
        *,
        ttl_seconds: float,
    ) -> Any:
        """Perform a GET request against CoinGecko."""
        clean_params = {
            key: value
            for key, value in params.items()
            if value not in (None, "")
        }
        if self._api_key:
            clean_params["x_cg_demo_api_key"] = self._api_key

        cache_key = (
            endpoint,
            tuple(
                sorted(
                    (key, str(value))
                    for key, value in clean_params.items()
                    if key != "x_cg_demo_api_key"
                )
            ),
        )
        now = time.monotonic()
        cached = self._response_cache.get(cache_key)
        if cached is not None and now - cached[0] < ttl_seconds:
            cached_payload = cached[1]
            if isinstance(cached_payload, dict):
                return dict(cached_payload)
            if isinstance(cached_payload, list):
                return list(cached_payload)
            return cached_payload

        try:
            async with asyncio.timeout(20):
                async with self._session.get(
                    f"{self._BASE_URL}/{endpoint}",
                    params=clean_params,
                ) as response:
                    response.raise_for_status()
                    payload = await response.json()
        except (TimeoutError, ClientError, ValueError) as err:
            raise MarketDataError(
                f"Request to CoinGecko endpoint '{endpoint}' failed"
            ) from err

        self._response_cache[cache_key] = (now, payload)
        if isinstance(payload, dict):
            return dict(payload)
        if isinstance(payload, list):
            return list(payload)
        return payload

    def _optional_decimal(self, value: Any) -> Decimal | None:
        """Convert an optional numeric provider field into Decimal."""
        return _finite_decimal(value)


BANKIER_PROVIDER_PREFIX = "bankier:"
_CURRENCY_CODE = re.compile(r"[A-Za-z]{3}")


def has_bankier_prefix(provider_symbol: str | None) -> bool:
    """True when the provider symbol is routed to bankier.pl, even with no symbol."""
    return bool(provider_symbol) and provider_symbol.strip().lower().startswith(
        BANKIER_PROVIDER_PREFIX
    )


def bankier_fund_symbol(provider_symbol: str | None) -> str | None:
    """Return the bankier.pl fund symbol from a ``bankier:<SYMBOL>`` provider symbol."""
    if not has_bankier_prefix(provider_symbol):
        return None
    # bankier.pl symbols are upper-case and the API is case-sensitive.
    symbol = provider_symbol.strip()[len(BANKIER_PROVIDER_PREFIX):].strip().upper()
    return symbol or None


def _bankier_timestamp(value: Any) -> float | None:
    """Return a bankier.pl millisecond timestamp, or None when it is not usable."""
    if value in (None, "") or isinstance(value, bool):
        return None
    try:
        timestamp = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(timestamp) or timestamp <= 0:
        return None
    try:
        datetime.fromtimestamp(timestamp / 1000, tz=UTC)
    except (ValueError, OverflowError, OSError):
        return None
    return timestamp


def _bankier_timestamp_to_iso(timestamp: float | None) -> str | None:
    """Convert a validated bankier.pl millisecond timestamp to ISO 8601."""
    if timestamp is None:
        return None
    return datetime.fromtimestamp(timestamp / 1000, tz=UTC).isoformat()


def parse_bankier_fund_payload(symbol: str, payload: Any) -> MarketQuote:
    """Build a quote from a bankier.pl fund chart-data payload.

    The payload holds the daily NAV series as ``[timestamp_ms, value]`` pairs
    plus a ``profile_data`` block with the latest valuation. Unknown symbols
    still return HTTP 200, just with empty data, so that case is an error here.

    The newest dated valuation wins, whether it comes from the profile or the
    series. The previous close is the latest NAV dated before it; when the
    valuation has no usable date the previous close is left empty rather than
    guessed. The currency is never assumed.
    """
    try:
        series = payload["data"][0]
        profile = series.get("profile_data") or {}
        raw_points = series.get("data") or []
    except (KeyError, IndexError, TypeError, AttributeError) as err:
        raise MarketDataError(f"bankier.pl returned an invalid payload for '{symbol}'") from err
    if not isinstance(profile, dict) or not isinstance(raw_points, list):
        raise MarketDataError(f"bankier.pl returned an invalid payload for '{symbol}'")

    valuations: dict[float, Decimal] = {}
    for point in raw_points:
        if not isinstance(point, (list, tuple)) or len(point) < 2:
            continue
        timestamp = _bankier_timestamp(point[0])
        value = _finite_decimal(point[1])
        if timestamp is None or value is None or value <= 0:
            continue
        valuations[timestamp] = value

    profile_price = _finite_decimal(profile.get("last_value"))
    if profile_price is not None and profile_price <= 0:
        profile_price = None
    profile_timestamp = _bankier_timestamp(profile.get("last_value_date"))
    if profile_price is not None and profile_timestamp is not None:
        # The profile is a dated valuation like any series point, and wins a tie.
        valuations[profile_timestamp] = profile_price

    ordered = sorted(valuations.items())
    price_timestamp: float | None = None
    previous_close: Decimal | None = None
    if ordered:
        price_timestamp, price = ordered[-1]
        previous_close = ordered[-2][1] if len(ordered) >= 2 else None
    elif profile_price is not None:
        price = profile_price
    else:
        raise MarketDataError(f"No bankier.pl fund valuation returned for '{symbol}'")

    currency = str(profile.get("currency") or "").strip()
    if not _CURRENCY_CODE.fullmatch(currency):
        raise MarketDataError(f"bankier.pl returned no fund currency for '{symbol}'")
    currency = currency.upper()

    return MarketQuote(
        symbol=symbol,
        price=price,
        currency=currency,
        exchange="bankier.pl",
        asset_type="Mutual Fund",
        as_of=_bankier_timestamp_to_iso(price_timestamp),
        previous_close=previous_close,
    )


class BankierFundClient:
    """Client for Polish investment fund (TFI) valuations published by bankier.pl.

    Used for assets whose provider symbol is ``bankier:<SYMBOL>``, e.g.
    ``bankier:PIO52``. Fund NAVs are published once per business day, so
    responses are cached for longer than exchange quotes.
    """

    _URL = "https://api.bankier.pl/quotes/public/bankier-tfi/bankier-fund-chart-data"
    _CACHE_TTL_SECONDS = 900.0

    def __init__(self, session: ClientSession) -> None:
        """Initialize the client."""
        self._session = session
        self._response_cache: dict[str, tuple[float, MarketQuote]] = {}

    async def async_get_quote(self, asset: AssetConfig) -> MarketQuote:
        """Fetch the latest fund valuation for an asset."""
        symbol = bankier_fund_symbol(asset.provider_symbol)
        if symbol is None:
            raise MarketDataError(
                f"Asset '{asset.symbol}' has no bankier.pl fund symbol (expected 'bankier:<SYMBOL>')"
            )
        now = time.monotonic()
        cached = self._response_cache.get(symbol)
        if cached is not None and now - cached[0] < self._CACHE_TTL_SECONDS:
            return cached[1]
        try:
            async with asyncio.timeout(20):
                async with self._session.get(
                    self._URL,
                    # 1W is the smallest range that still includes the previous NAV.
                    params={"symbol": symbol, "range": "1W"},
                ) as response:
                    response.raise_for_status()
                    payload = await response.json(content_type=None)
        except (TimeoutError, ClientError, ValueError) as err:
            raise MarketDataError(f"Request to bankier.pl for fund '{symbol}' failed") from err
        quote = parse_bankier_fund_payload(symbol, payload)
        self._response_cache[symbol] = (now, quote)
        return quote


class YahooFinanceClient:
    """Experimental Yahoo Finance client powered by yfinance."""

    _CACHE_TTL_SECONDS = 65.0
    _SUFFIX_MAP = {
        "US": "",
        "PL": ".WA",
        "UK": ".L",
        "NL": ".AS",
        "FR": ".PA",
        "DE": ".DE",
    }

    def __init__(self) -> None:
        """Initialize the client."""
        self._response_cache: dict[tuple[str, str], tuple[float, Any]] = {}

    async def async_get_quote(self, asset: AssetConfig) -> MarketQuote:
        """Fetch the latest quote for an asset via Yahoo Finance."""
        yahoo_symbol = self._resolve_symbol(asset)
        cache_key = ("quote", yahoo_symbol)
        cached = self._get_cached(cache_key)
        if cached is not None:
            return cached

        try:
            payload = await asyncio.to_thread(self._sync_get_quote_payload, asset, yahoo_symbol)
        except MarketDataError as err:
            fallback_symbol = self._crypto_fallback_symbol(asset, yahoo_symbol)
            if fallback_symbol is None or "No Yahoo Finance price returned" not in str(err):
                raise

            _LOGGER.info(
                "Yahoo Finance quote for '%s' failed; retrying with crypto fallback symbol '%s'",
                yahoo_symbol,
                fallback_symbol,
            )
            payload = await asyncio.to_thread(self._sync_get_quote_payload, asset, fallback_symbol)
            cache_key = ("quote", fallback_symbol)

        self._response_cache[cache_key] = (time.monotonic(), payload)
        return payload

    async def async_get_exchange_rate(
        self,
        source_currency: str,
        target_currency: str,
    ) -> Decimal:
        """Fetch an FX rate via Yahoo Finance."""
        if source_currency == target_currency:
            return Decimal("1")

        yahoo_symbol = f"{source_currency.upper()}{target_currency.upper()}=X"
        cache_key = ("fx", yahoo_symbol)
        cached = self._get_cached(cache_key)
        if cached is not None:
            return cached

        rate = await asyncio.to_thread(
            self._sync_get_exchange_rate,
            yahoo_symbol,
            source_currency.upper(),
            target_currency.upper(),
        )
        self._response_cache[cache_key] = (time.monotonic(), rate)
        return rate

    def _get_cached(self, cache_key: tuple[str, str]) -> Any | None:
        """Return a cached response when it is still fresh."""
        cached = self._response_cache.get(cache_key)
        if cached is None:
            return None
        if time.monotonic() - cached[0] >= self._CACHE_TTL_SECONDS:
            return None
        return cached[1]

    def _sync_get_quote_payload(
        self,
        asset: AssetConfig,
        yahoo_symbol: str,
        *,
        fallback_currency: str | None = None,
    ) -> MarketQuote:
        """Resolve a Yahoo quote synchronously inside the executor."""
        ticker = self._ticker(yahoo_symbol)
        raw_price: Any = None
        currency: str | None = None
        exchange: str | None = None
        asset_type: str | None = None
        as_of: str | None = None

        fast_info = self._safe_mapping(getattr(ticker, "fast_info", None))
        info = self._safe_mapping(getattr(ticker, "info", None))

        session_price, session_as_of, market_state = select_yahoo_session_quote(
            info, fast_info
        )
        if _finite_decimal(session_price) is None:
            session_price = session_as_of = None
        as_of = session_as_of
        if session_price is not None:
            _LOGGER.debug(
                "Yahoo Finance '%s' using %s session price %s",
                yahoo_symbol,
                market_state,
                session_price,
            )

        currency = self._normalize_text(fast_info.get("currency"))
        exchange = self._normalize_text(fast_info.get("exchange"))
        raw_price = self._first_value(
            session_price,
            fast_info.get("lastPrice"),
            fast_info.get("regularMarketPrice"),
            fast_info.get("previousClose"),
            info.get("regularMarketPrice"),
            info.get("currentPrice"),
            info.get("previousClose"),
            info.get("navPrice"),
        )
        if info:
            currency = currency or self._normalize_text(info.get("currency"))
            exchange = exchange or self._normalize_text(
                info.get("fullExchangeName") or info.get("exchange")
            )
            asset_type = self._normalize_text(info.get("quoteType"))

        if as_of is None:
            as_of = unix_timestamp_to_iso(
                info.get("regularMarketTime") or fast_info.get("regularMarketTime")
            )

        history = ticker.history(period="5d", interval="1d", auto_adjust=False, actions=False)
        if hasattr(history, "empty") and not history.empty:
            latest_row = history.iloc[-1]
            raw_price = self._first_value(raw_price, latest_row.get("Close"))
            if as_of is None:
                latest_index = history.index[-1]
                if hasattr(latest_index, "to_pydatetime"):
                    latest_dt = latest_index.to_pydatetime()
                    if latest_dt.tzinfo is None:
                        latest_dt = latest_dt.replace(tzinfo=UTC)
                    as_of = latest_dt.isoformat()

        if raw_price is None:
            raise MarketDataError(f"No Yahoo Finance price returned for symbol '{yahoo_symbol}'")

        price = _finite_decimal(raw_price)
        if price is None:
            raise MarketDataError(
                f"Invalid Yahoo Finance price returned for symbol '{yahoo_symbol}': {raw_price!r}"
            )

        if currency is None:
            try:
                metadata = self._safe_mapping(ticker.get_history_metadata())
            except (AttributeError, LookupError, TypeError, ValueError) as err:
                _LOGGER.debug("Could not read Yahoo Finance metadata for '%s': %s", yahoo_symbol, err)
                metadata = {}
            currency = self._normalize_text(metadata.get("currency")) or fallback_currency
        if currency is None:
            raise MarketDataError(f"No Yahoo Finance currency returned for symbol '{yahoo_symbol}'")

        previous_close = self._first_decimal(
            fast_info.get("regularMarketPreviousClose"),
            fast_info.get("previousClose"),
            info.get("previousClose"),
            history.iloc[-2].get("Close")
            if hasattr(history, "empty") and getattr(history, "shape", (0, 0))[0] >= 2
            else None,
        )
        volume = self._first_int(
            history.iloc[-1].get("Volume")
            if hasattr(history, "empty") and not history.empty
            else None,
            fast_info.get("lastVolume"),
            info.get("volume"),
        )
        market_cap = self._first_decimal(
            fast_info.get("marketCap"),
            info.get("marketCap"),
        )
        dividend_yield = self._normalize_dividend_yield(
            info.get("dividendYield"),
            info.get("trailingAnnualDividendYield"),
        )

        currency, minor_unit_scale = major_currency(currency)
        if minor_unit_scale != 1:
            price /= minor_unit_scale
            if previous_close is not None:
                previous_close /= minor_unit_scale

        return MarketQuote(
            symbol=yahoo_symbol,
            price=price,
            currency=currency,
            exchange=exchange or "Yahoo Finance",
            asset_type=asset_type,
            as_of=as_of,
            previous_close=previous_close,
            volume=volume,
            market_cap=market_cap,
            dividend_yield=dividend_yield,
            market_state=market_state,
        )

    def _sync_get_exchange_rate(
        self,
        yahoo_symbol: str,
        source_currency: str,
        target_currency: str,
    ) -> Decimal:
        """Resolve a Yahoo FX rate synchronously inside the executor."""
        quote = self._sync_get_quote_payload(
            AssetConfig(
                symbol=f"{source_currency}/{target_currency}",
                asset_type="forex",
                name=None,
                provider_symbol=yahoo_symbol,
                exchange=None,
                country=None,
            ),
            yahoo_symbol,
            fallback_currency=target_currency,
        )
        return quote.price

    def _ticker(self, symbol: str):
        """Return a yfinance ticker instance or raise a clear error."""
        if yf is None:
            raise MarketDataError(
                "Yahoo Finance support requires the optional 'yfinance' package"
            )
        try:
            return yf.Ticker(symbol)
        except Exception as err:  # pragma: no cover - library-specific failures
            raise MarketDataError(
                f"Failed to initialize Yahoo Finance ticker '{symbol}'"
            ) from err

    def _resolve_symbol(self, asset: AssetConfig) -> str:
        """Resolve the symbol format expected by Yahoo Finance."""
        explicit = self._explicit_provider_symbol(asset.provider_symbol)
        if explicit:
            return explicit

        if asset.asset_type == "crypto":
            symbol_core = asset.symbol.split(".", 1)[0].split("/", 1)[0].split("-", 1)[0]
            return f"{symbol_core.strip().upper()}-USD"

        symbol = asset.symbol.strip().upper()
        if " " in symbol:
            raise MarketDataError(
                f"Asset '{asset.symbol}' requires a Yahoo-specific provider symbol"
            )

        if "." in symbol:
            ticker, suffix = symbol.rsplit(".", 1)
            mapped_suffix = self._SUFFIX_MAP.get(suffix.upper())
            if mapped_suffix is not None:
                return f"{ticker.upper()}{mapped_suffix}"

        return symbol

    def _explicit_provider_symbol(self, provider_symbol: str | None) -> str | None:
        """Extract a Yahoo-specific provider symbol hint when present."""
        if not provider_symbol:
            return None
        cleaned = provider_symbol.strip()
        lowered = cleaned.lower()
        if lowered.startswith(("cg:", "coingecko:", BANKIER_PROVIDER_PREFIX)):
            return None
        for prefix in ("yahoo:", "yf:"):
            if lowered.startswith(prefix):
                explicit = cleaned[len(prefix):].strip()
                return explicit or None
        return cleaned or None

    def _crypto_fallback_symbol(
        self,
        asset: AssetConfig,
        yahoo_symbol: str,
    ) -> str | None:
        """Return a best-effort Yahoo crypto symbol fallback when the base lookup fails."""
        if asset.provider_symbol:
            return None
        if asset.asset_type == "crypto":
            return None
        if " " in yahoo_symbol or "." in yahoo_symbol or "/" in yahoo_symbol or "=" in yahoo_symbol:
            return None
        if yahoo_symbol.endswith("-USD"):
            return None
        return f"{yahoo_symbol}-USD"

    def _safe_mapping(self, payload: Any) -> dict[str, Any]:
        """Read Yahoo's lazy mapping one field at a time."""
        if isinstance(payload, dict):
            return payload

        keys = getattr(payload, "keys", None)
        if keys is None:
            return {}

        values = {}
        for key in keys():
            try:
                values[key] = payload[key]
            except (LookupError, TypeError, ValueError) as err:
                _LOGGER.debug("Could not read Yahoo Finance field '%s': %s", key, err)
        return values

    def _first_value(self, *values: Any) -> Any:
        """Return the first usable numeric candidate from a list of values.

        yfinance's `fast_info` returns NaN (not None) for fields it can't
        resolve, so a NaN candidate here must be skipped rather than accepted,
        or it would shadow a genuinely usable value later in the list.
        """
        for value in values:
            if value in (None, ""):
                continue
            if _finite_decimal(value) is None:
                continue
            return value
        return None

    def _normalize_text(self, value: Any) -> str | None:
        """Normalize optional textual payload values."""
        if value is None:
            return None
        cleaned = str(value).strip()
        return cleaned or None

    def _first_decimal(self, *values: Any) -> Decimal | None:
        """Return the first value that can be parsed as Decimal."""
        for value in values:
            decimal_value = self._to_decimal(value)
            if decimal_value is not None:
                return decimal_value
        return None

    def _first_int(self, *values: Any) -> int | None:
        """Return the first value that can be parsed as int."""
        for value in values:
            int_value = self._to_int(value)
            if int_value is not None:
                return int_value
        return None

    def _to_decimal(self, value: Any) -> Decimal | None:
        """Parse optional numerics into Decimal, ignoring invalid payloads."""
        return _finite_decimal(value)

    def _to_int(self, value: Any) -> int | None:
        """Parse optional numerics into int, ignoring invalid payloads."""
        if value in (None, ""):
            return None
        try:
            return int(float(value))
        except (TypeError, ValueError, OverflowError):
            return None

    def _normalize_dividend_yield(
        self,
        dividend_yield: Any,
        trailing_dividend_yield: Any,
    ) -> Decimal | None:
        """Normalize Yahoo dividend yield values into percent units."""
        primary = self._to_decimal(dividend_yield)
        if primary is not None:
            return primary

        trailing = self._to_decimal(trailing_dividend_yield)
        if trailing is None:
            return None
        return trailing * Decimal("100") if Decimal("0") < trailing <= Decimal("1") else trailing

    def _optional_decimal(self, value: Any) -> Decimal | None:
        """Alias for optional decimal parsing."""
        return self._to_decimal(value)


class Trading212AuthError(MarketDataError):
    """Trading 212 rejected the key pair, or the key lacks a permission."""


class Trading212RateLimitError(MarketDataError):
    """Trading 212 answered 429 for the account's per-endpoint rate limit."""

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        """Keep the seconds left until the limit resets, when Trading 212 said."""
        super().__init__(message)
        self.retry_after = retry_after


def _t212_retry_after(reset_header: str | None) -> float | None:
    """Seconds until ``x-ratelimit-reset``, a Unix timestamp, or None when absent."""
    if not reset_header:
        return None
    try:
        reset_at = float(reset_header)
    except ValueError:
        return None
    if not math.isfinite(reset_at):
        return None
    return max(0.0, reset_at - time.time())


class Trading212Client:
    """Held-position quotes from the Trading 212 public API.

    Trading 212 does not offer a general ticker quote endpoint. This client
    loads the account's open positions once per refresh and matches them to
    Bagwatch symbols. Unheld symbols get no quote here; the coordinator prices
    them from Yahoo Finance instead.
    """

    _LIVE_BASE_URL = "https://live.trading212.com/api/v0"
    _DEMO_BASE_URL = "https://demo.trading212.com/api/v0"
    _INSTRUMENTS_TTL_SECONDS = 3600.0
    # /equity/metadata/instruments allows 1 request per 50 seconds. After a
    # failure the last good metadata is kept and the endpoint is left alone
    # for at least this long.
    _INSTRUMENTS_RETRY_SECONDS = 60.0
    _POSITIONS_TTL_SECONDS = 2.0
    # /equity/positions allows 1 request per second per account. One retry
    # covers a refresh that lands right after another call, such as the
    # credential check made when the settings are saved. It waits until
    # x-ratelimit-reset, or this long when the header is missing, and gives
    # up at once when the reset is further away than the longest wait.
    _RATE_LIMIT_RETRY_SECONDS = 1.5
    _RATE_LIMIT_MAX_WAIT_SECONDS = 5.0
    # Documented positions endpoint first; /equity/portfolio is the older,
    # undocumented one, kept as a fallback for accounts where it still answers.
    _POSITIONS_ENDPOINTS = ("equity/positions", "equity/portfolio")

    def __init__(
        self,
        session: ClientSession,
        api_key: str,
        api_secret: str,
        environment: str = "live",
    ) -> None:
        """Initialize the client."""
        self._session = session
        self._api_key = api_key.strip()
        self._api_secret = api_secret.strip()
        env = (environment or "live").strip().lower()
        self._base_url = (
            self._DEMO_BASE_URL if env == "demo" else self._LIVE_BASE_URL
        )
        self._instruments_cache: tuple[float, list[dict[str, str]]] | None = None
        self._instruments_retry_at: float | None = None
        self._positions_cache: tuple[float, Any] | None = None
        self._known_currencies: dict[str, str] = {}

    async def async_get_quotes(
        self,
        assets: list[AssetConfig],
        trade_currencies: Mapping[str, frozenset[str]] | None = None,
    ) -> dict[str, MarketQuote]:
        """Return quotes for assets that are currently held on Trading 212.

        ``trade_currencies`` maps asset keys to the currencies of their trades,
        so a listing in another currency is not taken for the asset.
        """
        if not assets:
            return {}
        # Metadata failures are handled inside and never raise. Both requests
        # are awaited before a positions error is raised, so none is left
        # running against the account's rate limit after the refresh ends.
        instruments, payload = await asyncio.gather(
            self._async_get_instruments(),
            self._async_get_positions_payload(),
            return_exceptions=True,
        )
        for result in (instruments, payload):
            if isinstance(result, BaseException):
                raise result
        positions = remember_currencies(
            parse_positions(payload, instruments),
            self._known_currencies,
        )
        for position in positions:
            if position.currency is None:
                _LOGGER.info(
                    "Trading 212 position %s has no confirmed currency; "
                    "its price will come from Yahoo Finance",
                    position.ticker,
                )
        return quotes_for_assets(assets, positions, trade_currencies)

    async def async_validate(self) -> None:
        """Fail fast when the key pair is rejected or cannot read positions."""
        await self._async_get_positions_payload()

    async def _async_get_instruments(self) -> list[dict[str, str]]:
        """Return cached instrument metadata used for ticker/currency matching."""
        now = time.monotonic()
        if (
            self._instruments_cache is not None
            and now - self._instruments_cache[0] < self._INSTRUMENTS_TTL_SECONDS
        ):
            return list(self._instruments_cache[1])
        if self._instruments_retry_at is not None and now < self._instruments_retry_at:
            return self._last_instruments()

        try:
            payload = await self._async_request("equity/metadata/instruments")
        except Trading212AuthError as err:
            # Usually the key lacks the "metadata" permission. That will not fix
            # itself, so remember it for the cache period instead of asking again
            # (and logging again) on every refresh.
            _LOGGER.warning(
                "Trading 212 instrument metadata unavailable, so matching uses "
                "tickers only. Give the API key the metadata permission: %s",
                err,
            )
            self._instruments_cache = (now, [])
            return []
        except MarketDataError as err:
            retry_after = err.retry_after if isinstance(err, Trading212RateLimitError) else None
            return self._instruments_failed(err, retry_after)

        rows: list[Any]
        if isinstance(payload, list):
            rows = payload
        elif isinstance(payload, dict):
            maybe_rows = payload.get("items") or payload.get("instruments")
            rows = maybe_rows if isinstance(maybe_rows, list) else []
        else:
            rows = []

        instruments: list[dict[str, str]] = []
        for raw in rows:
            parsed = parse_instrument(raw)
            if parsed is not None:
                instruments.append(parsed)
        if not any(instrument["currency"] for instrument in instruments):
            # An account always has tradable instruments with currencies; an
            # empty or unrecognised answer must not replace good metadata.
            return self._instruments_failed(
                MarketDataError("Trading 212 returned no instrument metadata"), None
            )
        self._instruments_cache = (time.monotonic(), instruments)
        self._instruments_retry_at = None
        return list(instruments)

    def _instruments_failed(
        self,
        err: MarketDataError,
        retry_after: float | None,
    ) -> list[dict[str, str]]:
        """Back off from the metadata endpoint and fall back to the last metadata."""
        # Measured from now, after the failed request, so a slow answer does
        # not bring the next attempt forward.
        self._instruments_retry_at = time.monotonic() + max(
            self._INSTRUMENTS_RETRY_SECONDS, retry_after or 0.0
        )
        stale = self._last_instruments()
        _LOGGER.warning(
            "Trading 212 instrument metadata unavailable; %s: %s",
            "keeping the last metadata" if stale else "matching will use position payloads only",
            err,
        )
        return stale

    def _last_instruments(self) -> list[dict[str, str]]:
        """Return the last instrument metadata that loaded, however old."""
        return list(self._instruments_cache[1]) if self._instruments_cache else []

    async def _async_get_positions_payload(self) -> Any:
        """Return the raw open-positions payload."""
        now = time.monotonic()
        if (
            self._positions_cache is not None
            and now - self._positions_cache[0] < self._POSITIONS_TTL_SECONDS
        ):
            return self._positions_cache[1]

        try:
            payload = await self._async_request_positions()
        except Trading212RateLimitError as err:
            wait = (
                self._RATE_LIMIT_RETRY_SECONDS if err.retry_after is None else err.retry_after
            )
            if wait > self._RATE_LIMIT_MAX_WAIT_SECONDS:
                raise
            await asyncio.sleep(wait)
            payload = await self._async_request_positions()

        self._positions_cache = (time.monotonic(), payload)
        return payload

    async def _async_request_positions(self) -> Any:
        """GET the first positions endpoint that exists on this account."""
        last_endpoint = self._POSITIONS_ENDPOINTS[-1]
        for endpoint in self._POSITIONS_ENDPOINTS:
            try:
                return await self._async_request(endpoint)
            except MarketDataError as err:
                if endpoint == last_endpoint or "404" not in str(err):
                    raise
        raise MarketDataError("No Trading 212 positions endpoint answered")

    async def _async_request(self, endpoint: str) -> Any:
        """GET a Trading 212 REST endpoint with the configured key pair."""
        if not self._api_key or not self._api_secret:
            raise Trading212AuthError("Trading 212 API key and secret are required")

        try:
            async with asyncio.timeout(20):
                async with self._session.get(
                    f"{self._base_url}/{endpoint}",
                    auth=BasicAuth(self._api_key, self._api_secret),
                    allow_redirects=False,
                ) as response:
                    if 300 <= response.status < 400:
                        raise MarketDataError(
                            f"Trading 212 endpoint '{endpoint}' answered with a redirect "
                            f"(HTTP {response.status}), which is not followed"
                        )
                    if response.status == 429:
                        raise Trading212RateLimitError(
                            f"Trading 212 rate limit on endpoint '{endpoint}'",
                            retry_after=_t212_retry_after(
                                response.headers.get("x-ratelimit-reset")
                            ),
                        )
                    if response.status == 401:
                        raise Trading212AuthError(
                            "Trading 212 rejected the API key and secret"
                        )
                    if response.status == 403:
                        raise Trading212AuthError(
                            f"Trading 212 API key lacks a permission for '{endpoint}' (HTTP 403)"
                        )
                    if response.status == 404:
                        raise MarketDataError(
                            f"Trading 212 endpoint '{endpoint}' returned 404"
                        )
                    response.raise_for_status()
                    return await response.json()
        except MarketDataError:
            raise
        except (TimeoutError, ClientError, ValueError) as err:
            raise MarketDataError(
                f"Request to Trading 212 endpoint '{endpoint}' failed"
            ) from err
