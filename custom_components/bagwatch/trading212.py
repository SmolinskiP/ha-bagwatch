"""Trading 212 held-position quote matching.

Trading 212's public API does not expose a general market-data quote endpoint.
Live prices are only available for instruments the account currently holds
(via /equity/portfolio or /equity/positions). This module turns those
payloads into Bagwatch quotes and matches them to user-facing symbols.

No Home Assistant or network imports on purpose so the matching logic can
be unit-tested outside of HA.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from typing import Any

from .models import AssetConfig, MarketQuote, major_currency


T212_PROVIDER_PREFIXES = ("t212:", "trading212:")

# A reference previous close is trusted only within this range of the Trading
# 212 price. Outside it the two quotes are not the same listing or unit (pence
# against pounds, say), and a daily change worked out from them would be wrong.
_DAY_STATS_MIN_RATIO = Decimal("0.2")
_DAY_STATS_MAX_RATIO = Decimal("5")

# Bagwatch/Yahoo-style exchange suffix (AAPL.US, VOD.L, PKN.WA) -> fragments
# that appear in Trading 212 tickers such as AAPL_US_EQ or PKN_PL_EQ. A dotted
# suffix that is not listed here (BRK.B) is part of the symbol, not an exchange.
_SUFFIX_HINTS: dict[str, tuple[str, ...]] = {
    "US": ("_US_",),
    "UK": ("_LSE_", "_LON_"),
    "L": ("_LSE_", "_LON_"),
    "PL": ("_PL_", "_WAR_", "_WSE_", "_WA_"),
    "WA": ("_PL_", "_WAR_", "_WSE_", "_WA_"),
    "DE": ("_DE_", "_GER_", "_FRA_", "_XET_"),
    "NL": ("_NL_", "_AMS_", "_NA_"),
    "AS": ("_NL_", "_AMS_", "_NA_"),
    "FR": ("_FR_", "_PAR_", "_PA_"),
    "PA": ("_FR_", "_PAR_", "_PA_"),
}

# Yahoo Finance suffixes of other European exchanges. Trading 212's ticker
# format for them is not documented, so they only separate the exchange from
# the symbol (ENI.MI -> ENI) and cannot pick between two held listings.
# Prague (.PR) is left out because .PR also marks preferred shares.
_GERMAN_REGIONAL_SUFFIXES = frozenset({"F", "BE", "DU", "HM", "HA", "MU", "SG"})
_EUROPEAN_EXCHANGE_SUFFIXES = _GERMAN_REGIONAL_SUFFIXES | frozenset(
    {
        "BR", "LS", "IR", "MI", "MC", "VI",  # Brussels, Lisbon, Dublin, Milan, Madrid, Vienna
        "ST", "CO", "HE", "OL", "IC",  # Stockholm, Copenhagen, Helsinki, Oslo, Iceland
        "AT", "BD", "TL", "RG", "VS",  # Athens, Budapest, Tallinn, Riga, Vilnius
        "SW",  # SIX Swiss Exchange
    }
)
_EXCHANGE_SUFFIXES = frozenset(_SUFFIX_HINTS) | _EUROPEAN_EXCHANGE_SUFFIXES

# Trading 212 writes symbols in capitals and marks London listings with a
# lowercase "l" after the symbol (GSKl_EQ, VUSAl_EQ). That is the only
# exchange letter known for sure; other lowercase letters are still stripped
# from the symbol but do not identify an exchange.
_SUFFIX_EXCHANGE_LETTERS: dict[str, str] = {"UK": "l", "L": "l"}


@dataclass(slots=True, frozen=True)
class Trading212Position:
    """Normalized open position from Trading 212."""

    ticker: str
    current_price: Decimal
    currency: str | None
    name: str | None = None
    short_name: str | None = None
    isin: str | None = None
    instrument_type: str | None = None


def explicit_trading212_ticker(provider_symbol: str | None) -> str | None:
    """Extract an explicit Trading 212 ticker from provider_symbol."""
    if not provider_symbol:
        return None
    cleaned = provider_symbol.strip()
    lowered = cleaned.lower()
    for prefix in T212_PROVIDER_PREFIXES:
        if lowered.startswith(prefix):
            ticker = cleaned[len(prefix) :].strip()
            return ticker or None
    # A raw T212 ticker pasted as provider_symbol (AAPL_US_EQ, GSKl_EQ).
    if "_" in cleaned and cleaned.upper().endswith(("_EQ", "_ETF", "_CRYPTO")):
        return cleaned
    return None


def parse_instrument(raw: Any) -> dict[str, str] | None:
    """Normalize one instruments-metadata row."""
    if not isinstance(raw, dict):
        return None
    ticker = _text(raw.get("ticker"))
    if not ticker:
        return None
    return {
        "ticker": ticker,
        "name": _text(raw.get("name")) or "",
        "short_name": _text(raw.get("shortName") or raw.get("short_name")) or "",
        "isin": _text(raw.get("isin")) or "",
        "currency": _text(raw.get("currencyCode") or raw.get("currency")) or "",
        "type": _text(raw.get("type") or raw.get("instrumentType")) or "",
    }


def parse_position(
    raw: Any,
    instruments_by_ticker: dict[str, dict[str, str]] | None = None,
) -> Trading212Position | None:
    """Normalize a portfolio/positions payload item."""
    if not isinstance(raw, dict):
        return None

    nested = raw.get("instrument") if isinstance(raw.get("instrument"), dict) else {}
    ticker = _text(raw.get("ticker") or nested.get("ticker"))
    if not ticker:
        return None

    lookup = instruments_by_ticker or {}
    meta = lookup.get(ticker.upper(), {})
    current_price = _decimal(
        raw.get("currentPrice")
        or raw.get("current_price")
        or nested.get("currentPrice")
    )
    if current_price is None or current_price < 0:
        return None

    currency = (
        _text(nested.get("currency") or nested.get("currencyCode"))
        or _text(raw.get("currency") or raw.get("currencyCode"))
        or _text(meta.get("currency"))
    )
    name = _text(nested.get("name") or raw.get("name") or meta.get("name"))
    short_name = _text(
        nested.get("shortName")
        or nested.get("short_name")
        or raw.get("shortName")
        or meta.get("short_name")
    )
    isin = _text(nested.get("isin") or raw.get("isin") or meta.get("isin"))
    instrument_type = _text(
        nested.get("type") or raw.get("type") or meta.get("type")
    )

    return Trading212Position(
        ticker=ticker,
        current_price=current_price,
        currency=currency,
        name=name,
        short_name=short_name,
        isin=isin,
        instrument_type=instrument_type,
    )


def parse_positions(
    payload: Any,
    instruments: list[dict[str, str]] | None = None,
) -> list[Trading212Position]:
    """Parse a Trading 212 portfolio/positions response into positions."""
    rows = _as_list(payload)
    instruments_by_ticker = {
        item["ticker"].upper(): item for item in (instruments or []) if item.get("ticker")
    }
    positions: list[Trading212Position] = []
    seen: set[str] = set()
    for raw in rows:
        position = parse_position(raw, instruments_by_ticker)
        if position is None:
            continue
        key = position.ticker.upper()
        if key in seen:
            continue
        seen.add(key)
        positions.append(position)
    return positions


def remember_currencies(
    positions: list[Trading212Position],
    known: dict[str, str],
) -> list[Trading212Position]:
    """Fill a missing currency from the last confirmed value for that ticker.

    A currency that arrived on the position or from instrument metadata is
    remembered. Nothing is inferred from the ticker: a wrong currency would
    price the position in the wrong unit. Positions that still have no
    currency are left without one so the caller can use another provider.
    """
    resolved: list[Trading212Position] = []
    for position in positions:
        ticker = position.ticker.upper()
        if position.currency:
            known[ticker] = position.currency
            resolved.append(position)
            continue
        remembered = known.get(ticker)
        if remembered:
            resolved.append(replace(position, currency=remembered))
            continue
        resolved.append(position)
    return resolved


def match_position(
    asset: AssetConfig,
    positions: list[Trading212Position],
) -> Trading212Position | None:
    """Match a Bagwatch asset to a held Trading 212 position."""
    if not positions:
        return None

    by_ticker = {position.ticker.upper(): position for position in positions}

    explicit = explicit_trading212_ticker(asset.provider_symbol)
    if explicit:
        return by_ticker.get(explicit.upper())

    # A stock can share a ticker with a coin. Crypto is priced by Yahoo or
    # CoinGecko, not by whichever equity happens to have the same symbol.
    if asset.asset_type == "crypto":
        return None

    symbol = asset.symbol.strip()
    if not symbol:
        return None

    direct = by_ticker.get(symbol.upper())
    if direct is not None:
        return direct

    core, suffix = _split_symbol(symbol)
    candidates = [
        position
        for position in positions
        if _same_symbol(position, core)
    ]

    if not candidates:
        return None

    # An exchange suffix has to agree with the held listing even when it is
    # the only one. BP.L must not take the price of BP_US_EQ.
    if suffix and _suffix_is_verifiable(suffix):
        hinted = [
            position
            for position in candidates
            if _ticker_matches_suffix(position.ticker, suffix)
        ]
        return hinted[0] if len(hinted) == 1 else None

    # Other European suffixes cannot be confirmed on a ticker, but a listing
    # that carries another known exchange marker is certainly not it. ENI.MI
    # must not take the price of ENI_US_EQ, a US ADR in another unit.
    if suffix:
        candidates = [
            position
            for position in candidates
            if not _ticker_has_known_exchange(position.ticker)
            or (
                suffix in _GERMAN_REGIONAL_SUFFIXES
                and _ticker_matches_suffix(position.ticker, "DE")
            )
        ]

    if len(candidates) == 1:
        return candidates[0]

    return None


def position_to_quote(position: Trading212Position) -> MarketQuote | None:
    """Convert a held position into a Bagwatch market quote.

    Returns None when the currency was neither reported nor previously
    confirmed. Guessing one would label a price in the wrong unit.
    """
    if not position.currency:
        return None
    currency, minor_unit_scale = major_currency(position.currency)
    price = position.current_price
    if minor_unit_scale != 1:
        price = price / minor_unit_scale
    return MarketQuote(
        symbol=position.ticker,
        price=price,
        currency=currency,
        exchange="Trading 212",
        asset_type=position.instrument_type,
        as_of=None,
    )


def add_day_stats(quote: MarketQuote, reference: MarketQuote) -> MarketQuote | None:
    """Copy the previous close, day stats and market state from another quote.

    Trading 212 positions carry only the current price, so the daily change
    needs another provider's previous close. The price stays Trading 212's.
    Returns None when the reference quote is in another currency, or its
    previous close is implausibly far from the price: then it describes a
    different listing or unit and must not be mixed in.
    """
    if reference.currency.upper() != quote.currency.upper():
        return None
    previous_close = reference.previous_close
    if previous_close is not None:
        if previous_close <= 0:
            return None
        ratio = quote.price / previous_close
        if not _DAY_STATS_MIN_RATIO <= ratio <= _DAY_STATS_MAX_RATIO:
            return None
    return replace(
        quote,
        previous_close=previous_close,
        volume=reference.volume,
        market_cap=reference.market_cap,
        dividend_yield=reference.dividend_yield,
        market_state=reference.market_state,
    )


def yahoo_listing_matches(asset: AssetConfig, ticker: str) -> bool:
    """True when the Yahoo symbol is this Trading 212 listing.

    Only an exchange suffix that can be seen on the ticker counts. A bare
    symbol lets Yahoo pick its own primary listing, which can be a different
    exchange in the same currency (ASML in Amsterdam against a German
    holding). The previous close must not be copied in that case.
    """
    _, suffix = _split_symbol(_yahoo_query_symbol(asset))
    if suffix is None or not _suffix_is_verifiable(suffix):
        return False
    return _ticker_matches_suffix(ticker, suffix)


def quotes_for_assets(
    assets: list[AssetConfig],
    positions: list[Trading212Position],
) -> dict[str, MarketQuote]:
    """Return quotes for assets that match a currently held T212 position."""
    quotes: dict[str, MarketQuote] = {}
    for asset in assets:
        position = match_position(asset, positions)
        if position is None:
            continue
        quote = position_to_quote(position)
        if quote is None:
            continue
        quotes[asset.key] = quote
    return quotes


def _suffix_is_verifiable(suffix: str) -> bool:
    """True when the suffix can be recognised on a Trading 212 ticker."""
    return suffix.upper() in _SUFFIX_HINTS


def _yahoo_query_symbol(asset: AssetConfig) -> str:
    """Return the symbol Yahoo Finance is asked for.

    A ``t212:`` provider symbol is only a listing override for Trading 212.
    ``yf:`` and ``yahoo:`` symbols, and any other provider symbol, are what
    Yahoo quotes.
    """
    provider = (asset.provider_symbol or "").strip()
    lowered = provider.lower()
    if not provider or lowered.startswith(("t212:", "trading212:", "cg:", "coingecko:")):
        return asset.symbol.strip()
    for prefix in ("yahoo:", "yf:"):
        if lowered.startswith(prefix):
            explicit = provider[len(prefix) :].strip()
            return explicit or asset.symbol.strip()
    if explicit_trading212_ticker(provider):
        return asset.symbol.strip()
    return provider


def _split_symbol(symbol: str) -> tuple[str, str | None]:
    """Split AAPL.US / ENI.MI into (AAPL, US). Leave T212 tickers and BRK.B intact."""
    cleaned = symbol.strip()
    if "_" in cleaned:
        return cleaned, None
    if "." not in cleaned:
        return cleaned, None
    core, suffix = cleaned.rsplit(".", 1)
    core = core.strip()
    suffix = suffix.strip().upper()
    if not core or suffix not in _EXCHANGE_SUFFIXES:
        return cleaned, None
    return core, suffix


def _ticker_parts(ticker: str) -> tuple[str, str | None]:
    """Split a T212 ticker into its symbol and optional exchange letter.

    AAPL_US_EQ -> (AAPL, None) and GSKl_EQ -> (GSK, l). Symbols are written in
    capitals, so a trailing lowercase letter is an exchange code.
    """
    head = ticker.strip().split("_", 1)[0]
    if len(head) > 1 and head[-1].islower():
        return head[:-1], head[-1]
    return head, None


def _same_symbol(position: Trading212Position, symbol_core: str) -> bool:
    """True when a held instrument is the user's symbol, not just a prefix of it.

    Matches the instrument short name, or the symbol part of the ticker. A US
    ticker such as CL_US_EQ (Colgate) must never match the symbol C (Citi).
    Separators are ignored, so NOVO-B, NOVO B and NOVOB are the same symbol.
    """
    core = _symbol_key(symbol_core)
    if not core:
        return False
    if position.short_name and _symbol_key(position.short_name) == core:
        return True
    ticker_symbol, _ = _ticker_parts(position.ticker)
    return _symbol_key(ticker_symbol) == core


def _symbol_key(value: str) -> str:
    """Capital letters and digits only, for comparing symbols."""
    return "".join(char for char in value.upper() if char.isalnum())


def _ticker_matches_suffix(ticker: str, suffix: str) -> bool:
    """True when a T212 ticker looks like it belongs to the given exchange suffix."""
    upper = ticker.upper()
    suffix = suffix.upper()
    if any(fragment in upper for fragment in _SUFFIX_HINTS.get(suffix, ())):
        return True
    letter = _SUFFIX_EXCHANGE_LETTERS.get(suffix)
    return letter is not None and _ticker_parts(ticker)[1] == letter


def _ticker_has_known_exchange(ticker: str) -> bool:
    """True when a T212 ticker carries the marker of an exchange listed in _SUFFIX_HINTS."""
    return any(_ticker_matches_suffix(ticker, suffix) for suffix in _SUFFIX_HINTS)


def _as_list(payload: Any) -> list[Any]:
    """Unwrap list-or-object Trading 212 responses."""
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("items", "positions", "data", "results"):
            value = payload.get(key)
            if isinstance(value, list):
                return value
        if payload.get("ticker") or payload.get("instrument"):
            return [payload]
    return []


def _text(value: Any) -> str | None:
    """Normalize optional string fields."""
    if value is None:
        return None
    cleaned = str(value).strip()
    return cleaned or None


def _decimal(value: Any) -> Decimal | None:
    """Parse optional numerics; NaN and infinity count as missing."""
    if value in (None, ""):
        return None
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, TypeError):
        return None
    return parsed if parsed.is_finite() else None
