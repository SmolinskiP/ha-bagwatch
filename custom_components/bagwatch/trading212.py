"""Trading 212 held-position quote matching.

Trading 212's public API does not expose a general market-data quote endpoint.
Live prices are only available for instruments the account currently holds
(via /equity/portfolio or /equity/positions). This module turns those
payloads into Bagwatch quotes and matches them to user-facing symbols.

No Home Assistant or network imports on purpose so the matching logic can
be unit-tested outside of HA.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
import re
from typing import Any

from .models import AssetConfig, MarketQuote, major_currency


T212_PROVIDER_PREFIXES = ("t212:", "trading212:")
_CURRENCY_CODE = re.compile(r"[A-Za-z]{3}")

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
_SUFFIXES_WITH_KNOWN_T212_FORMAT = frozenset({"US"}) | frozenset(_SUFFIX_EXCHANGE_LETTERS)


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
        "currency": _currency_code(raw.get("currencyCode"), raw.get("currency")),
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
        _currency_code(
            nested.get("currency"),
            nested.get("currencyCode"),
            raw.get("currency"),
            raw.get("currencyCode"),
            meta.get("currency"),
        )
        or None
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
    trade_currencies: frozenset[str] | None = None,
) -> Trading212Position | None:
    """Match a Bagwatch asset to a held Trading 212 position.

    ``trade_currencies`` are the major currencies of the asset's own trades.
    When they are known, a listing quoted in none of them is not the asset
    (SHEL bought in USD is the NYSE ADR, not SHELl_EQ in London). An explicit
    ``t212:`` ticker is the user's choice and skips that check.
    """
    match = _match(asset, positions, trade_currencies)
    return match[0] if match else None


def _match(
    asset: AssetConfig,
    positions: list[Trading212Position],
    trade_currencies: frozenset[str] | None,
) -> tuple[Trading212Position, bool] | None:
    """Return the matched position and whether the match is certain.

    A match is certain for an explicit ``t212:`` ticker, the exact T212
    ticker as the symbol, or an exchange suffix seen on the ticker. Anything
    else is inferred from the symbol alone.
    """
    if not positions:
        return None

    by_ticker = {position.ticker.upper(): position for position in positions}

    explicit = explicit_trading212_ticker(asset.provider_symbol)
    if explicit:
        position = by_ticker.get(explicit.upper())
        return (position, True) if position else None

    # A stock can share a ticker with a coin. Crypto is priced by Yahoo or
    # CoinGecko, not by whichever equity happens to have the same symbol.
    if asset.asset_type == "crypto":
        return None

    match = _match_listing(asset, positions, by_ticker, trade_currencies)
    if match is None or not _currency_agrees(match[0], trade_currencies):
        return None
    return match


def _match_listing(
    asset: AssetConfig,
    positions: list[Trading212Position],
    by_ticker: dict[str, Trading212Position],
    trade_currencies: frozenset[str] | None,
) -> tuple[Trading212Position, bool] | None:
    """Pick the held listing for a symbol, before the currency check."""
    symbol = asset.symbol.strip()
    if not symbol:
        return None

    direct = by_ticker.get(symbol.upper())
    if direct is not None:
        return direct, True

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
        if hinted:
            return (hinted[0], True) if len(hinted) == 1 else None
        # Trading 212 marks most European listings with an undocumented
        # lowercase letter (ASMLa_EQ, SAPd_EQ), so the suffix cannot be seen
        # on them. Such a listing is accepted only when it is the one listing
        # without another exchange's marker and it trades in a currency of
        # the asset's own trades.
        # US listings always carry _US_ and London ones the letter l, so for
        # those suffixes any other listing is certainly another exchange.
        if not trade_currencies or suffix in _SUFFIXES_WITH_KNOWN_T212_FORMAT:
            return None
        unmarked = [
            position
            for position in candidates
            if _ticker_parts(position.ticker)[1] is not None
            and not _ticker_has_known_exchange(position.ticker)
        ]
        return (unmarked[0], False) if len(unmarked) == 1 else None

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
        return candidates[0], False

    return None


def _currency_agrees(
    position: Trading212Position,
    trade_currencies: frozenset[str] | None,
) -> bool:
    """True unless the listing's currency is known and none of the asset's trades use it."""
    if not trade_currencies or not position.currency:
        return True
    return major_currency(position.currency)[0] in trade_currencies


def trade_currency_set(currencies: Iterable[str | None]) -> frozenset[str]:
    """Normalize trade currencies to major units (GBX and GBp count as GBP)."""
    return frozenset(
        major_currency(currency)[0] for currency in currencies if currency and currency.strip()
    )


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


def yahoo_listing_matches(
    asset: AssetConfig,
    ticker: str,
    quoted_symbol: str | None = None,
) -> bool:
    """True when the Yahoo symbol is this Trading 212 listing.

    Only an exchange suffix that can be seen on the ticker counts. Yahoo lists
    US stocks without a suffix, so a bare symbol is the US listing: AAPL is
    AAPL_US_EQ, and ASML is never a German or Amsterdam holding.

    ``quoted_symbol`` is the symbol Yahoo answered for. When Yahoo has no price
    for a bare symbol the client retries it as a coin (AAPL-USD), which is not
    this listing.
    """
    if quoted_symbol and quoted_symbol.upper().endswith("-USD"):
        return False
    symbol = _yahoo_query_symbol(asset)
    _, suffix = _split_symbol(symbol)
    if suffix is None and "." not in symbol:
        suffix = "US"
    if suffix is None or not _suffix_is_verifiable(suffix):
        return False
    return _ticker_matches_suffix(ticker, suffix)


def is_coin_fallback(asset: AssetConfig, quoted_symbol: str) -> bool:
    """True when Yahoo answered for SYMBOL-USD although the asset is not that coin."""
    return (
        asset.asset_type != "crypto"
        and quoted_symbol.upper().endswith("-USD")
        and not _yahoo_query_symbol(asset).upper().endswith("-USD")
    )


def quotes_for_assets(
    assets: list[AssetConfig],
    positions: list[Trading212Position],
    trade_currencies: Mapping[str, frozenset[str]] | None = None,
) -> dict[str, MarketQuote]:
    """Return quotes for assets that match a currently held T212 position."""
    currencies = trade_currencies or {}
    claims: dict[str, list[tuple[str, bool]]] = {}
    quotes: dict[str, MarketQuote] = {}
    for asset in assets:
        match = _match(asset, positions, currencies.get(asset.key))
        if match is None:
            continue
        position, certain = match
        quote = position_to_quote(position)
        if quote is None:
            continue
        claims.setdefault(position.ticker.upper(), []).append((asset.key, certain))
        quotes[asset.key] = quote
    # A held listing is one asset. A certain match (t212:, the exact ticker,
    # a suffix seen on it) keeps the listing and inferred matches give way.
    # When only inferred matches share it (ASML.AS and ASML.DE on ASMLa_EQ),
    # nothing tells which asset it is, so none takes the Trading 212 price.
    for asset_claims in claims.values():
        if len(asset_claims) < 2:
            continue
        any_certain = any(certain for _, certain in asset_claims)
        for key, certain in asset_claims:
            if not (any_certain and certain):
                del quotes[key]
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


def _currency_code(*values: Any) -> str:
    """The first value that is a three-letter currency code (GBX and GBp included), or ""."""
    for value in values:
        if isinstance(value, str) and _CURRENCY_CODE.fullmatch(value.strip()):
            return value.strip()
    return ""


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
