"""Tests for Trading 212 held-position quote matching."""

from __future__ import annotations

from decimal import Decimal
import importlib.util
from pathlib import Path
import sys

MODELS_PATH = (
    Path(__file__).resolve().parent.parent
    / "custom_components"
    / "bagwatch"
    / "models.py"
)
T212_PATH = (
    Path(__file__).resolve().parent.parent
    / "custom_components"
    / "bagwatch"
    / "trading212.py"
)

MODELS_SPEC = importlib.util.spec_from_file_location("bagwatch_models", MODELS_PATH)
assert MODELS_SPEC is not None and MODELS_SPEC.loader is not None
MODELS = importlib.util.module_from_spec(MODELS_SPEC)
sys.modules[MODELS_SPEC.name] = MODELS
MODELS_SPEC.loader.exec_module(MODELS)

# trading212.py uses relative imports (from .models). Provide a fake package.
PACKAGE = type(sys)("bagwatch_t212_pkg")
PACKAGE.__path__ = [str(T212_PATH.parent)]
PACKAGE.models = MODELS
sys.modules["bagwatch_t212_pkg"] = PACKAGE
sys.modules["bagwatch_t212_pkg.models"] = MODELS

T212_SPEC = importlib.util.spec_from_file_location(
    "bagwatch_t212_pkg.trading212",
    T212_PATH,
)
assert T212_SPEC is not None and T212_SPEC.loader is not None
T212 = importlib.util.module_from_spec(T212_SPEC)
sys.modules[T212_SPEC.name] = T212
T212_SPEC.loader.exec_module(T212)

AssetConfig = MODELS.AssetConfig
add_day_stats = T212.add_day_stats
explicit_trading212_ticker = T212.explicit_trading212_ticker
is_coin_fallback = T212.is_coin_fallback
match_position = T212.match_position
parse_instrument = T212.parse_instrument
parse_positions = T212.parse_positions
position_to_quote = T212.position_to_quote
quotes_for_assets = T212.quotes_for_assets
remember_currencies = T212.remember_currencies
yahoo_listing_matches = T212.yahoo_listing_matches


def _asset(
    symbol: str,
    *,
    provider_symbol: str | None = None,
    asset_type: str = "stock",
) -> AssetConfig:
    return AssetConfig(
        symbol=symbol,
        asset_type=asset_type,
        name=None,
        provider_symbol=provider_symbol,
        exchange=None,
        country=None,
    )


def _legacy_portfolio() -> list[dict]:
    return [
        {
            "ticker": "AAPL_US_EQ",
            "quantity": 2,
            "averagePrice": 150,
            "currentPrice": 185.5,
        },
        {
            "ticker": "VUSA_LSE_EQ",
            "quantity": 10,
            "averagePrice": 80,
            "currentPrice": 92.4,
        },
        {
            "ticker": "GSKl_EQ",
            "quantity": 5,
            "averagePrice": 1400,
            "currentPrice": 1550,
        },
    ]


def _instruments() -> list[dict[str, str]]:
    parsed = [
        parse_instrument(
            {
                "ticker": "AAPL_US_EQ",
                "name": "Apple Inc",
                "shortName": "AAPL",
                "isin": "US0378331005",
                "currencyCode": "USD",
                "type": "STOCK",
            }
        ),
        parse_instrument(
            {
                "ticker": "VUSA_LSE_EQ",
                "name": "Vanguard S&P 500",
                "shortName": "VUSA",
                "isin": "IE00B3XXRP09",
                "currencyCode": "GBX",
                "type": "ETF",
            }
        ),
        parse_instrument(
            {
                "ticker": "GSKl_EQ",
                "name": "GSK",
                "shortName": "GSK",
                "isin": "GB00BN7SWP63",
                "currencyCode": "GBX",
                "type": "STOCK",
            }
        ),
        parse_instrument(
            {
                "ticker": "AAPL_DE_EQ",
                "name": "Apple Inc (Xetra)",
                "shortName": "AAPL",
                "isin": "US0378331005",
                "currencyCode": "EUR",
                "type": "STOCK",
            }
        ),
    ]
    return [item for item in parsed if item is not None]


def test_parse_legacy_portfolio_joins_instrument_currency() -> None:
    """Legacy /equity/portfolio rows should pick up currency from metadata."""
    positions = parse_positions(_legacy_portfolio(), _instruments())
    by_ticker = {item.ticker: item for item in positions}
    assert by_ticker["AAPL_US_EQ"].currency == "USD"
    assert by_ticker["AAPL_US_EQ"].short_name == "AAPL"
    assert by_ticker["VUSA_LSE_EQ"].current_price == Decimal("92.4")
    assert by_ticker["GSKl_EQ"].short_name == "GSK"


def test_parse_nested_positions_payload() -> None:
    """Newer /equity/positions rows nest instrument metadata."""
    payload = [
        {
            "instrument": {
                "ticker": "NVDA_US_EQ",
                "name": "NVIDIA",
                "isin": "US67066G1040",
                "currency": "USD",
            },
            "quantity": 1,
            "currentPrice": 120.25,
        }
    ]
    positions = parse_positions(payload)
    assert len(positions) == 1
    assert positions[0].ticker == "NVDA_US_EQ"
    assert positions[0].currency == "USD"
    assert positions[0].current_price == Decimal("120.25")


def test_match_unique_short_name() -> None:
    """AAPL.US should resolve to the held AAPL_US_EQ position."""
    positions = parse_positions(_legacy_portfolio(), _instruments())
    matched = match_position(_asset("AAPL.US"), positions)
    assert matched is not None
    assert matched.ticker == "AAPL_US_EQ"


def test_match_bare_symbol() -> None:
    """A unique short name without a suffix should still match."""
    positions = parse_positions(_legacy_portfolio(), _instruments())
    matched = match_position(_asset("VUSA"), positions)
    assert matched is not None
    assert matched.ticker == "VUSA_LSE_EQ"


def test_match_london_lowercase_l_ticker() -> None:
    """GSK.L should match T212's GSKl_EQ listing ticker."""
    positions = parse_positions(_legacy_portfolio(), _instruments())
    matched = match_position(_asset("GSK.L"), positions)
    assert matched is not None
    assert matched.ticker == "GSKl_EQ"


def test_match_explicit_provider_symbol() -> None:
    """t212: tickers win even when the user-facing symbol is ambiguous."""
    positions = parse_positions(_legacy_portfolio(), _instruments())
    matched = match_position(
        _asset("AAPL", provider_symbol="t212:AAPL_US_EQ"),
        positions,
    )
    assert matched is not None
    assert matched.ticker == "AAPL_US_EQ"


def test_unheld_symbol_does_not_match() -> None:
    """Symbols that are not in the T212 book must not invent a quote."""
    positions = parse_positions(_legacy_portfolio(), _instruments())
    assert match_position(_asset("MSFT.US"), positions) is None


def test_unknown_currency_is_not_guessed() -> None:
    """A portfolio row without a currency must not be labeled USD or GBX."""
    positions = parse_positions(
        [{"ticker": "VUSA_LSE_EQ", "quantity": 1, "currentPrice": 9240}]
    )
    assert positions[0].currency is None
    assert position_to_quote(positions[0]) is None
    assert quotes_for_assets([_asset("VUSA.L")], positions) == {}


def test_last_confirmed_currency_is_reused() -> None:
    """After metadata has confirmed DKK once, a later row without it keeps DKK."""
    known: dict[str, str] = {}
    confirmed = remember_currencies(
        parse_positions(
            [{"ticker": "NOVO_B_CO_EQ", "currentPrice": 350}],
            [parse_instrument({"ticker": "NOVO_B_CO_EQ", "currencyCode": "DKK"})],
        ),
        known,
    )
    assert confirmed[0].currency == "DKK"
    assert known["NOVO_B_CO_EQ"] == "DKK"

    again = remember_currencies(
        parse_positions([{"ticker": "NOVO_B_CO_EQ", "currentPrice": 360}]),
        known,
    )
    assert again[0].currency == "DKK"
    quote = position_to_quote(again[0])
    assert quote is not None
    assert quote.currency == "DKK"
    assert quote.price == Decimal("360")


def test_suffix_disambiguates_dual_listing() -> None:
    """AAPL.US vs AAPL.DE should pick the matching held listing."""
    instruments = _instruments()
    payload = _legacy_portfolio() + [
        {
            "ticker": "AAPL_DE_EQ",
            "quantity": 1,
            "currentPrice": 170,
        }
    ]
    positions = parse_positions(payload, instruments)
    us = match_position(_asset("AAPL.US"), positions)
    de = match_position(_asset("AAPL.DE"), positions)
    assert us is not None and us.ticker == "AAPL_US_EQ"
    assert de is not None and de.ticker == "AAPL_DE_EQ"


def test_gbx_quote_converts_to_pounds() -> None:
    """LSE pence quotes should become GBP pounds, matching Yahoo/Twelve Data."""
    positions = parse_positions(_legacy_portfolio(), _instruments())
    vusa = match_position(_asset("VUSA.L"), positions)
    assert vusa is not None
    quote = position_to_quote(vusa)
    assert quote.currency == "GBP"
    assert quote.price == Decimal("0.924")
    assert quote.exchange == "Trading 212"


def test_quotes_for_assets_skips_unheld() -> None:
    """Batch matching should only price currently held names."""
    positions = parse_positions(_legacy_portfolio(), _instruments())
    quotes = quotes_for_assets(
        [_asset("AAPL.US"), _asset("MSFT.US"), _asset("GSK.L")],
        positions,
    )
    assert set(quotes) == {"AAPL.US", "GSK.L"}
    assert quotes["AAPL.US"].price == Decimal("185.5")


def test_explicit_ticker_helper() -> None:
    """Provider-symbol prefixes and raw T212 tickers should parse."""
    assert explicit_trading212_ticker("t212:AAPL_US_EQ") == "AAPL_US_EQ"
    assert explicit_trading212_ticker("trading212:VUSA_LSE_EQ") == "VUSA_LSE_EQ"
    assert explicit_trading212_ticker("AAPL_US_EQ") == "AAPL_US_EQ"
    assert explicit_trading212_ticker("yf:AAPL") is None
    assert explicit_trading212_ticker("AAPL") is None


def _held(*tickers: str, short_names: bool = False, currency: str | None = "USD") -> list:
    """Positions for the given tickers, optionally with metadata short names."""
    payload = []
    for ticker in tickers:
        row: dict[str, object] = {"ticker": ticker, "quantity": 1, "currentPrice": 10}
        if currency is not None:
            row["currency"] = currency
        payload.append(row)
    instruments = None
    if short_names:
        instruments = [
            parse_instrument(
                {
                    "ticker": ticker,
                    "shortName": ticker.split("_", 1)[0],
                    **({"currencyCode": currency} if currency else {}),
                }
            )
            for ticker in tickers
        ]
    return parse_positions(payload, instruments)


def test_symbol_does_not_match_a_longer_us_ticker() -> None:
    """C (Citi) must not be priced from CL_US_EQ (Colgate), nor AA from AAL."""
    for short_names in (False, True):
        assert match_position(_asset("C"), _held("CL_US_EQ", short_names=short_names)) is None
        assert match_position(_asset("AA"), _held("AAL_US_EQ", short_names=short_names)) is None


def test_exact_ticker_wins_over_prefix_lookalike() -> None:
    """Holding both C and CL must still price C from C_US_EQ."""
    for short_names in (False, True):
        matched = match_position(_asset("C"), _held("C_US_EQ", "CL_US_EQ", short_names=short_names))
        assert matched is not None and matched.ticker == "C_US_EQ"


def test_share_class_dot_is_not_an_exchange_suffix() -> None:
    """BRK.B must not be priced from a held BRK.A listing."""
    assert match_position(_asset("BRK.B"), _held("BRK_A_US_EQ")) is None


def test_london_letter_is_lowercase_only() -> None:
    """BPl_EQ is BP on London; it is not a ticker for the symbol BPL."""
    positions = _held("BPl_EQ", currency=None)
    assert match_position(_asset("BPL"), positions) is None
    for symbol in ("BP", "BP.L", "BP.UK"):
        matched = match_position(_asset(symbol), positions)
        assert matched is not None and matched.ticker == "BPl_EQ"
    assert positions[0].currency is None


def test_london_suffix_picks_london_listing() -> None:
    """With US and London listings held, .L and .US pick the right one."""
    positions = _held("BP_US_EQ", "BPl_EQ")
    assert match_position(_asset("BP"), positions) is None
    assert match_position(_asset("BP.L"), positions).ticker == "BPl_EQ"
    assert match_position(_asset("BP.US"), positions).ticker == "BP_US_EQ"


def test_ambiguous_suffix_match_stays_unpriced() -> None:
    """Two listings that both fit the suffix must not be guessed between."""
    positions = _held("VUSAl_EQ", "VUSA_LSE_EQ")
    assert match_position(_asset("VUSA.L"), positions) is None


def test_documented_positions_payload_in_pence() -> None:
    """The documented /equity/positions shape, for a London ETF priced in pence."""
    payload = [
        {
            "instrument": {
                "ticker": "VUSAl_EQ",
                "name": "Vanguard S&P 500",
                "isin": "IE00B3XXRP09",
                "currency": "GBX",
            },
            "quantity": 3,
            "currentPrice": 9012.5,
            "averagePricePaid": 8000,
            "walletImpact": {"currency": "GBP", "currentValue": 270.375},
        }
    ]
    positions = parse_positions(payload)
    matched = match_position(_asset("VUSA.L"), positions)
    assert matched is not None
    quote = position_to_quote(matched)
    assert quote.currency == "GBP"
    assert quote.price == Decimal("90.125")


def test_non_finite_price_is_skipped() -> None:
    """NaN or infinite prices must drop the position, not crash the refresh."""
    payload = [
        {"ticker": "AAPL_US_EQ", "currentPrice": float("nan")},
        {"ticker": "MSFT_US_EQ", "currentPrice": float("inf")},
        {"ticker": "NVDA_US_EQ", "currentPrice": 120},
    ]
    assert [position.ticker for position in parse_positions(payload)] == ["NVDA_US_EQ"]


def _quote(price: str, currency: str = "USD", previous_close: str | None = None):
    return MODELS.MarketQuote(
        symbol="X",
        price=Decimal(price),
        currency=currency,
        exchange="Yahoo",
        previous_close=Decimal(previous_close) if previous_close is not None else None,
        volume=1000,
        market_cap=Decimal("5e9"),
        dividend_yield=Decimal("1.5"),
        market_state="POST",
    )


def test_day_stats_keep_trading212_price() -> None:
    """A matching reference adds the previous close and day stats only."""
    held = position_to_quote(_held("TSLA_US_EQ")[0])
    merged = add_day_stats(held, _quote("11", previous_close="9.5"))
    assert merged is not None
    assert merged.price == held.price and merged.exchange == "Trading 212"
    assert merged.previous_close == Decimal("9.5")
    assert merged.volume == 1000
    assert merged.market_cap == Decimal("5e9")
    assert merged.dividend_yield == Decimal("1.5")
    assert merged.market_state == "POST"


def test_day_stats_need_the_same_currency() -> None:
    """A reference in another currency is another listing (VOD ADR vs VODl)."""
    held = position_to_quote(_held("TSLA_US_EQ")[0])
    assert add_day_stats(held, _quote("10", "EUR", previous_close="10")) is None


def test_day_stats_reject_implausible_previous_close() -> None:
    """A close 100 times off (pence against pounds) must not become a daily change."""
    held = position_to_quote(_held("TSLA_US_EQ")[0])
    assert add_day_stats(held, _quote("1000", previous_close="1000")) is None
    assert add_day_stats(held, _quote("0.1", previous_close="0.1")) is None
    assert add_day_stats(held, _quote("10", previous_close="0")) is None


def test_day_stats_without_previous_close() -> None:
    """Missing previous close still copies the other day stats."""
    held = position_to_quote(_held("TSLA_US_EQ")[0])
    merged = add_day_stats(held, _quote("10"))
    assert merged is not None and merged.previous_close is None and merged.volume == 1000


def test_european_exchange_suffixes_are_split() -> None:
    """Yahoo suffixes of other European exchanges still find the held listing."""
    for symbol, ticker in (
        ("ENI.MI", "ENIm_EQ"),
        ("ITX.MC", "ITXe_EQ"),
        ("NESN.SW", "NESNs_EQ"),
        ("NOKIA.HE", "NOKIAh_EQ"),
    ):
        matched = match_position(_asset(symbol), _held(ticker))
        assert matched is not None and matched.ticker == ticker, symbol


def test_symbol_separators_are_ignored() -> None:
    """NOVO-B matches a ticker or short name written NOVOB or NOVO B."""
    assert match_position(_asset("NOVO-B.CO"), _held("NOVOBc_EQ")).ticker == "NOVOBc_EQ"
    positions = parse_positions(
        [{"ticker": "NOVO_B_CO_EQ", "currentPrice": 700}],
        [parse_instrument({"ticker": "NOVO_B_CO_EQ", "shortName": "NOVO B"})],
    )
    assert match_position(_asset("NOVO-B.CO"), positions).ticker == "NOVO_B_CO_EQ"


def test_european_suffix_cannot_pick_between_listings() -> None:
    """With undocumented exchange letters, two held listings stay ambiguous."""
    assert match_position(_asset("ENI.MI"), _held("ENIm_EQ", "ENIx_EQ")) is None
    # A listing on a known other exchange is ruled out, which leaves one.
    assert match_position(_asset("ENI.MI"), _held("ENIm_EQ", "ENI_US_EQ")).ticker == "ENIm_EQ"


def test_european_suffix_rejects_a_listing_on_another_known_exchange() -> None:
    """ENI.MI must not take the price of the only held listing when it is a US ADR."""
    assert match_position(_asset("ENI.MI"), _held("ENI_US_EQ")) is None
    assert match_position(_asset("NESN.SW"), _held("NESNl_EQ")) is None
    assert match_position(_asset("NOKIA.HE"), _held("NOKIA_US_EQ")) is None
    assert match_position(_asset("SAP.F"), _held("SAP_US_EQ")) is None
    # A German regional suffix still accepts a German listing.
    assert match_position(_asset("SAP.F"), _held("SAP_DE_EQ")).ticker == "SAP_DE_EQ"
    assert match_position(_asset("ENI"), _held("ENI_US_EQ")).ticker == "ENI_US_EQ"


def test_european_suffix_rejects_a_short_name_match_on_another_exchange() -> None:
    """A short-name match is still the wrong listing when the ticker is US."""
    positions = parse_positions(
        [{"ticker": "NVO_US_EQ", "currentPrice": 60, "currency": "USD"}],
        [parse_instrument({"ticker": "NVO_US_EQ", "shortName": "NOVO-B"})],
    )
    assert match_position(_asset("NOVO-B.CO"), positions) is None


def test_preferred_share_suffix_is_not_an_exchange() -> None:
    """BAC.PR is a preferred share, not the common stock on an exchange PR."""
    assert match_position(_asset("BAC.PR"), _held("BAC_US_EQ")) is None


def test_single_listing_must_match_the_exchange_suffix() -> None:
    """BP.L must not be priced from the only held listing when that listing is US."""
    positions = _held("BP_US_EQ")
    assert match_position(_asset("BP.L"), positions) is None
    assert match_position(_asset("BP.US"), positions).ticker == "BP_US_EQ"
    assert match_position(_asset("BP"), positions).ticker == "BP_US_EQ"


def test_crypto_is_not_matched_to_a_stock_ticker() -> None:
    """A coin is not priced from an equity that happens to share its symbol."""
    positions = _held("LINK_US_EQ")
    assert match_position(_asset("LINK", asset_type="crypto"), positions) is None
    explicit = match_position(
        _asset("LINK", asset_type="crypto", provider_symbol="t212:LINK_US_EQ"),
        positions,
    )
    assert explicit is not None and explicit.ticker == "LINK_US_EQ"


def test_day_stats_require_the_same_listing() -> None:
    """Same currency is not enough when Yahoo may be quoting another exchange."""
    german = _held("ASML_DE_EQ", currency="EUR")[0]
    assert yahoo_listing_matches(_asset("ASML.DE"), german.ticker)
    assert not yahoo_listing_matches(_asset("ASML"), german.ticker)
    assert not yahoo_listing_matches(_asset("ASML.AS"), german.ticker)
    assert yahoo_listing_matches(_asset("ASML", provider_symbol="yf:ASML.DE"), german.ticker)
    assert not yahoo_listing_matches(_asset("ENI.MI"), _held("ENIm_EQ")[0].ticker)


def test_bare_symbol_is_the_us_listing_on_yahoo() -> None:
    """Yahoo is asked for AAPL for both AAPL and AAPL.US, so both get day stats."""
    assert yahoo_listing_matches(_asset("AAPL"), "AAPL_US_EQ", "AAPL")
    assert yahoo_listing_matches(_asset("AAPL.US"), "AAPL_US_EQ", "AAPL")
    assert yahoo_listing_matches(_asset("AAPL", provider_symbol="t212:AAPL_US_EQ"), "AAPL_US_EQ", "AAPL")
    for ticker in ("ASMLa_EQ", "ASML_DE_EQ", "ASMLl_EQ"):
        assert not yahoo_listing_matches(_asset("ASML"), ticker, "ASML")
    assert not yahoo_listing_matches(_asset("BRK.B"), "BRK_B_US_EQ", "BRK.B")


def test_coin_fallback_quote_is_not_the_held_stock() -> None:
    """Yahoo retries a stock it cannot price as SYMBOL-USD, which is a coin."""
    for symbol in ("COMP", "COMP.US"):
        assert not yahoo_listing_matches(_asset(symbol), "COMP_US_EQ", "COMP-USD")


def test_coin_fallback_is_recognised_only_for_non_coin_assets() -> None:
    """A stock's last quote is kept over the coin; an asset that is the coin is not affected."""
    for symbol in ("COMP", "COMP.US"):
        assert is_coin_fallback(_asset(symbol), "COMP-USD")
        assert not is_coin_fallback(_asset(symbol), "COMP")
    assert is_coin_fallback(_asset("COMP", provider_symbol="t212:COMP_US_EQ"), "COMP-USD")
    assert not is_coin_fallback(_asset("COMP", asset_type="crypto"), "COMP-USD")
    assert not is_coin_fallback(_asset("BTC-USD"), "BTC-USD")
    assert not is_coin_fallback(_asset("BTC", provider_symbol="yf:BTC-USD"), "BTC-USD")


USD = frozenset({"USD"})
EUR = frozenset({"EUR"})
GBP = frozenset({"GBP"})


def test_bare_symbol_rejects_a_listing_in_another_trade_currency() -> None:
    """SHEL bought in USD is the NYSE ADR, not the only held London listing."""
    london = _held("SHELl_EQ", currency="GBX")
    assert match_position(_asset("SHEL"), london, USD) is None
    assert match_position(_asset("SHEL"), london, GBP).ticker == "SHELl_EQ"
    # Without trade currencies the old behaviour stays.
    assert match_position(_asset("SHEL"), london).ticker == "SHELl_EQ"


def test_explicit_ticker_skips_the_currency_check() -> None:
    london = _held("SHELl_EQ", currency="GBX")
    asset = _asset("SHEL", provider_symbol="t212:SHELl_EQ")
    assert match_position(asset, london, USD).ticker == "SHELl_EQ"


def test_verifiable_suffix_accepts_an_unknown_exchange_letter_in_the_trade_currency() -> None:
    """ASMLa_EQ carries no documented exchange marker, so the currency decides."""
    held = _held("ASMLa_EQ", currency="EUR")
    assert match_position(_asset("ASML.AS"), held, EUR).ticker == "ASMLa_EQ"
    assert match_position(_asset("SAP.DE"), _held("SAPd_EQ", currency="EUR"), EUR).ticker == "SAPd_EQ"
    # Unknown trade currencies or another currency: no match.
    assert match_position(_asset("ASML.AS"), held) is None
    assert match_position(_asset("ASML.AS"), held, USD) is None


def test_verifiable_suffix_never_takes_a_listing_on_another_known_exchange() -> None:
    assert match_position(_asset("ASML.AS"), _held("ASML_US_EQ", currency="EUR"), EUR) is None
    assert match_position(_asset("BP.L"), _held("BPd_EQ", "BP_US_EQ", currency="GBP"), GBP) is None
    assert match_position(_asset("ASML.AS"), _held("ASMLa_EQ", "ASMLd_EQ", currency="EUR"), EUR) is None


def test_unknown_exchange_letter_gets_no_day_stats() -> None:
    """The price may come from ASMLa_EQ, but Yahoo's close is not confirmed to be that listing."""
    assert not yahoo_listing_matches(_asset("ASML.AS"), "ASMLa_EQ")


def test_quotes_for_assets_uses_trade_currencies_by_asset_key() -> None:
    held = _held("SHELl_EQ", currency="GBX")
    assert quotes_for_assets([_asset("SHEL")], held, {"SHEL": USD}) == {}
    assert set(quotes_for_assets([_asset("SHEL")], held, {"SHEL": GBP})) == {"SHEL"}


def test_trade_currency_set_uses_major_units() -> None:
    assert T212.trade_currency_set(["GBX", "GBp", "usd", None, " "]) == frozenset({"GBP", "USD"})


def test_known_format_suffix_rejects_an_unknown_exchange_letter() -> None:
    """US tickers carry _US_ and London ones l, so another letter is another exchange."""
    assert match_position(_asset("BP.L"), _held("BPd_EQ", currency="GBP"), GBP) is None
    assert match_position(_asset("AAPL.US"), _held("AAPLd_EQ", currency="USD"), USD) is None


def test_one_held_listing_prices_at_most_one_asset() -> None:
    """ASML.AS and ASML.DE cannot both be the one held ASMLa_EQ."""
    held = _held("ASMLa_EQ", currency="EUR")
    assets = [_asset("ASML.AS"), _asset("ASML.DE")]
    assert quotes_for_assets(assets, held, {"ASML.AS": EUR, "ASML.DE": EUR}) == {}
    assert set(quotes_for_assets([_asset("ASML.AS")], held, {"ASML.AS": EUR})) == {"ASML.AS"}


def test_certain_match_keeps_the_listing_over_an_inferred_one() -> None:
    held = _held("AAPL_US_EQ")
    explicit = _asset("APPLE", provider_symbol="t212:AAPL_US_EQ")
    assert set(quotes_for_assets([_asset("AAPL"), explicit], held)) == {"APPLE"}
    assert set(quotes_for_assets([_asset("AAPL"), _asset("AAPL_US_EQ")], held)) == {"AAPL_US_EQ"}
    assert set(quotes_for_assets([_asset("AAPL"), _asset("AAPL.US")], held)) == {"AAPL.US"}


def test_malformed_currency_is_not_a_currency() -> None:
    positions = parse_positions(
        [{"ticker": "SHELl_EQ", "currentPrice": 2700, "currency": {"code": "GBX"}}],
        [parse_instrument({"ticker": "SHELl_EQ", "currencyCode": "GBX"})],
    )
    assert positions[0].currency == "GBX"
    assert parse_instrument({"ticker": "X_US_EQ", "currencyCode": {"a": 1}})["currency"] == ""
    assert parse_instrument({"ticker": "X_US_EQ", "currencyCode": "US Dollar"})["currency"] == ""
    # A malformed field does not hide a valid one next to it.
    both = {"ticker": "X_LSE_EQ", "currency": "British pence", "currencyCode": "GBX"}
    assert parse_instrument(both)["currency"] == "GBX"
    assert parse_positions([{**both, "currentPrice": 100}])[0].currency == "GBX"
