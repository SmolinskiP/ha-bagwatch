"""Tests for portfolio models."""

from __future__ import annotations

from decimal import Decimal
import importlib.util
from pathlib import Path
import sys

MODULE_PATH = Path(__file__).resolve().parent.parent / "custom_components" / "bagwatch" / "models.py"
SPEC = importlib.util.spec_from_file_location("bagwatch_models", MODULE_PATH)
assert SPEC is not None
assert SPEC.loader is not None
MODELS = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MODELS
SPEC.loader.exec_module(MODELS)

MarketQuote = MODELS.MarketQuote
PortfolioValidationError = MODELS.PortfolioValidationError
group_transactions = MODELS.group_transactions
major_currency = MODELS.major_currency
parse_holdings_text = MODELS.parse_holdings_text
parse_transactions_data = MODELS.parse_transactions_data
build_portfolio_snapshot = MODELS.build_portfolio_snapshot
build_portfolio_snapshot_from_transactions = MODELS.build_portfolio_snapshot_from_transactions


def test_parse_holdings_text_accepts_array() -> None:
    """A plain legacy JSON array should still parse correctly."""
    holdings = parse_holdings_text(
        """
        [
          {
            "symbol": "KO.US",
            "quantity": 10,
            "average_buy_price": 50,
            "buy_currency": "USD"
          }
        ]
        """
    )

    assert len(holdings) == 1
    assert holdings[0].symbol == "KO.US"
    assert holdings[0].quantity == Decimal("10")


def test_group_transactions_rejects_partial_sell_above_open_quantity() -> None:
    """Selling more than currently owned should fail validation."""
    transactions = parse_transactions_data(
        [
            {
                "symbol": "MSFT.US",
                "asset_type": "stock",
                "transaction_type": "buy",
                "quantity": "2",
                "unit_price": "390",
                "currency": "USD",
                "trade_date": "2026-01-10",
            },
            {
                "symbol": "MSFT.US",
                "asset_type": "stock",
                "transaction_type": "sell",
                "quantity": "3",
                "unit_price": "410",
                "currency": "USD",
                "trade_date": "2026-02-10",
            },
        ]
    )

    try:
        group_transactions(transactions)
    except PortfolioValidationError as err:
        assert "exceeds the available quantity" in str(err)
    else:
        raise AssertionError("Expected sell validation error")


def test_build_portfolio_snapshot_from_transactions_tracks_realized_and_unrealized_gain() -> None:
    """Average-cost transactions should produce open and realized P/L."""
    transactions = parse_transactions_data(
        [
            {
                "symbol": "MSFT.US",
                "name": "Microsoft",
                "asset_type": "stock",
                "transaction_type": "buy",
                "quantity": "2",
                "unit_price": "390",
                "currency": "USD",
                "trade_date": "2026-01-10",
                "_order_index": 0,
            },
            {
                "symbol": "MSFT.US",
                "asset_type": "stock",
                "transaction_type": "buy",
                "quantity": "1",
                "unit_price": "420",
                "currency": "USD",
                "trade_date": "2026-02-10",
                "_order_index": 1,
            },
            {
                "symbol": "MSFT.US",
                "asset_type": "stock",
                "transaction_type": "sell",
                "quantity": "1",
                "unit_price": "450",
                "currency": "USD",
                "trade_date": "2026-03-10",
                "_order_index": 2,
            },
        ]
    )

    bundles = group_transactions(transactions)
    quotes = {
        "MSFT.US": MarketQuote(symbol="MSFT", price=Decimal("500"), currency="USD")
    }
    fx_rates = {("USD", "USD"): Decimal("1")}

    snapshot = build_portfolio_snapshot_from_transactions(
        name="My Portfolio",
        base_currency="USD",
        bundles=bundles,
        quotes=quotes,
        fx_rates=fx_rates,
    )

    position = snapshot.positions[0]
    assert position.quantity == Decimal("2")
    assert position.average_cost_base == Decimal("400")
    assert position.cost_basis_base == Decimal("800")
    assert position.market_value_base == Decimal("1000")
    assert position.unrealized_gain_base == Decimal("200")
    assert position.realized_gain_base == Decimal("50")
    assert snapshot.realized_gain_base == Decimal("50")


def test_build_portfolio_snapshot_from_transactions_converts_fx() -> None:
    """Transaction-ledger values should be converted into the portfolio base currency."""
    transactions = parse_transactions_data(
        [
            {
                "symbol": "KO.US",
                "asset_type": "stock",
                "transaction_type": "buy",
                "quantity": "10",
                "unit_price": "50",
                "currency": "USD",
                "trade_date": "2026-01-10",
                "_order_index": 0,
            }
        ]
    )

    bundles = group_transactions(transactions)
    quotes = {
        "KO.US": MarketQuote(symbol="KO", price=Decimal("55"), currency="USD")
    }
    fx_rates = {
        ("USD", "PLN"): Decimal("4"),
        ("PLN", "PLN"): Decimal("1"),
    }

    snapshot = build_portfolio_snapshot_from_transactions(
        name="FX Portfolio",
        base_currency="PLN",
        bundles=bundles,
        quotes=quotes,
        fx_rates=fx_rates,
    )

    assert snapshot.market_value_base == Decimal("2200")
    assert snapshot.cost_basis_base == Decimal("2000")
    assert snapshot.unrealized_gain_base == Decimal("200")


def test_pinned_fx_rate_fixes_cost_basis_and_clears_estimate_flag() -> None:
    """A manual fx_rate pins the cost basis and marks the position as not estimated."""
    transactions = parse_transactions_data(
        [
            {
                "symbol": "KO.US",
                "asset_type": "stock",
                "transaction_type": "buy",
                "quantity": "10",
                "unit_price": "50",
                "currency": "USD",
                "trade_date": "2026-01-10",
                "fees_total": "20",
                "fx_rate": "3.5",
                "_order_index": 0,
            }
        ]
    )

    bundles = group_transactions(transactions)
    quotes = {"KO.US": MarketQuote(symbol="KO", price=Decimal("55"), currency="USD")}
    # Live rate (4) differs from the pinned trade rate (3.5).
    fx_rates = {("USD", "PLN"): Decimal("4"), ("PLN", "PLN"): Decimal("1")}

    snapshot = build_portfolio_snapshot_from_transactions(
        name="Pinned FX",
        base_currency="PLN",
        bundles=bundles,
        quotes=quotes,
        fx_rates=fx_rates,
    )

    position = snapshot.positions[0]
    # Cost basis uses the pinned 3.5 rate: 10 * 50 * 3.5 + 20 * 3.5 = 1820.
    assert position.cost_basis_base == Decimal("1820")
    assert position.total_fees_base == Decimal("70")
    # Market value still uses the live 4 rate: 10 * 55 * 4 = 2200.
    assert position.market_value_base == Decimal("2200")
    assert position.is_fx_estimate is False


def test_pinned_fx_rate_ignored_when_currency_matches_base() -> None:
    """A stray fx_rate on a base-currency trade must not scale the cost basis."""
    transactions = parse_transactions_data(
        [
            {
                "symbol": "PKN.PL",
                "asset_type": "stock",
                "transaction_type": "buy",
                "quantity": "10",
                "unit_price": "50",
                "currency": "PLN",
                "trade_date": "2026-01-10",
                "fx_rate": "3.5",
                "_order_index": 0,
            }
        ]
    )

    bundles = group_transactions(transactions)
    quotes = {"PKN.PL": MarketQuote(symbol="PKN", price=Decimal("55"), currency="PLN")}
    fx_rates = {("PLN", "PLN"): Decimal("1")}

    snapshot = build_portfolio_snapshot_from_transactions(
        name="Same Currency",
        base_currency="PLN",
        bundles=bundles,
        quotes=quotes,
        fx_rates=fx_rates,
    )

    position = snapshot.positions[0]
    assert position.cost_basis_base == Decimal("500")
    assert position.is_fx_estimate is False


def test_major_currency_resolves_pence_codes() -> None:
    """Pence codes should map to pounds with a 100x scale."""
    assert major_currency("GBp") == ("GBP", Decimal("100"))
    assert major_currency("GBX") == ("GBP", Decimal("100"))
    assert major_currency("gbx") == ("GBP", Decimal("100"))
    assert major_currency("GBP") == ("GBP", Decimal("1"))
    assert major_currency("gbp") == ("GBP", Decimal("1"))
    assert major_currency("usd") == ("USD", Decimal("1"))
    assert major_currency("ZAc") == ("ZAR", Decimal("100"))


def test_build_portfolio_snapshot_from_transactions_supports_pence_trades() -> None:
    """Trades entered in pence (GBX) should convert into the base currency."""
    transactions = parse_transactions_data(
        [
            {
                "symbol": "VOD.L",
                "asset_type": "stock",
                "transaction_type": "buy",
                "quantity": "100",
                "unit_price": "70",
                "currency": "GBX",
                "trade_date": "2026-01-10",
                "_order_index": 0,
            }
        ]
    )

    bundles = group_transactions(transactions)
    quotes = {
        "VOD.L": MarketQuote(symbol="VOD.L", price=Decimal("0.80"), currency="GBP")
    }
    fx_rates = {
        ("GBX", "GBP"): Decimal("0.01"),
        ("GBP", "GBP"): Decimal("1"),
    }

    snapshot = build_portfolio_snapshot_from_transactions(
        name="Pence Portfolio",
        base_currency="GBP",
        bundles=bundles,
        quotes=quotes,
        fx_rates=fx_rates,
    )

    assert snapshot.market_value_base == Decimal("80")
    assert snapshot.cost_basis_base == Decimal("70")
    assert snapshot.unrealized_gain_base == Decimal("10")


def test_build_portfolio_snapshot_legacy_holdings_still_work() -> None:
    """Legacy aggregated-holding snapshots should still calculate correctly."""
    holdings = parse_holdings_text(
        """
        [
          {
            "symbol": "PKN.PL",
            "quantity": 5,
            "average_buy_price": 60,
            "buy_currency": "PLN"
          }
        ]
        """
    )

    quotes = {
        holdings[0].key: MarketQuote(symbol="PKN", price=Decimal("70"), currency="PLN")
    }
    fx_rates = {("PLN", "PLN"): Decimal("1")}

    snapshot = build_portfolio_snapshot(
        name="Legacy",
        base_currency="PLN",
        holdings=holdings,
        quotes=quotes,
        fx_rates=fx_rates,
    )

    assert snapshot.market_value_base == Decimal("350")
    assert snapshot.cost_basis_base == Decimal("300")
    assert snapshot.unrealized_gain_base == Decimal("50")


def _daily_change_snapshot(closes: dict[str, str | None], sold: tuple[str, ...] = ()):
    """Build a EUR portfolio of USD positions with the given previous closes."""
    records = [
        {
            "symbol": symbol,
            "asset_type": "stock",
            "transaction_type": transaction_type,
            "quantity": "1000000",
            "unit_price": "1",
            "currency": "EUR",
            "trade_date": "2026-01-10",
        }
        for symbol in closes
        for transaction_type in ("buy", "sell")
        if transaction_type == "buy" or symbol in sold
    ]
    bundles = group_transactions(parse_transactions_data(records))
    return build_portfolio_snapshot_from_transactions(
        name="Test",
        base_currency="EUR",
        bundles=bundles,
        quotes={
            bundle.asset.key: MarketQuote(
                symbol=bundle.asset.symbol,
                price=Decimal("1.00000012"),
                currency="USD",
                previous_close=Decimal(close) if close is not None else None,
            )
            for bundle in bundles
            for close in [closes[bundle.asset.symbol]]
        },
        fx_rates={("EUR", "EUR"): Decimal("1"), ("USD", "EUR"): Decimal("0.5")},
    )


def test_daily_value_change_uses_unrounded_prices() -> None:
    """Sub-rounding price changes should survive multiplication by quantity."""
    snapshot = _daily_change_snapshot({"AAA": "1", "BBB": "1.00000032"})

    assert snapshot.positions[0].daily_change_base == Decimal("0.00000006")
    assert snapshot.positions[0].daily_change_pct == Decimal("0.000012")
    assert [position.daily_value_change_base for position in snapshot.positions] == [
        Decimal("0.06"),
        Decimal("-0.10"),
    ]
    assert snapshot.daily_value_change_base == Decimal("-0.04")


def test_portfolio_daily_value_change_skips_missing_previous_close() -> None:
    """Positions without a previous close should be left out of the total."""
    snapshot = _daily_change_snapshot({"AAA": "1", "BBB": None})

    assert snapshot.positions[1].daily_value_change_base is None
    assert snapshot.daily_value_change_base == Decimal("0.06")
    assert _daily_change_snapshot({"AAA": None}).daily_value_change_base is None


def test_zero_close_does_not_inflate_portfolio_daily_change() -> None:
    """A zero close should contribute to neither daily value nor daily percent."""
    snapshot = _daily_change_snapshot({"AAA": "0", "BBB": "1"})

    assert snapshot.positions[0].daily_value_change_base is None
    assert snapshot.daily_value_change_base == Decimal("0.06")
    assert snapshot.daily_change_pct == Decimal("0.000012")
    assert _daily_change_snapshot({"AAA": "0"}).daily_value_change_base is None


def test_portfolio_daily_value_change_ignores_closed_positions() -> None:
    """Closed positions should neither contribute nor hide missing data."""
    sold = ("AAA",)

    assert _daily_change_snapshot({"AAA": "1"}, sold).daily_value_change_base == 0
    assert _daily_change_snapshot({"AAA": "1", "BBB": None}, sold).daily_value_change_base is None


def test_portfolio_daily_change_pct_is_relative_to_previous_value() -> None:
    """The percentage should compare against the previous value of the same positions."""
    closes = {"AAA": "0.8", "BBB": "1.2", "CCC": None, "DDD": "5"}
    snapshot = _daily_change_snapshot(closes, sold=("DDD",))

    # (2 * 1.00000012 - 2) / 2, excluding CCC (no close) and DDD (sold).
    assert snapshot.daily_change_pct == Decimal("0.000012")


def test_portfolio_daily_change_pct_is_unknown_without_previous_value() -> None:
    """No usable previous value should yield None instead of dividing by zero."""
    assert _daily_change_snapshot({"AAA": None}).daily_change_pct is None
    zero_close = _daily_change_snapshot({"AAA": "0"})
    assert zero_close.daily_change_pct is None
    assert zero_close.positions[0].daily_change_pct is None
    assert _daily_change_snapshot({"AAA": "1"}, sold=("AAA",)).daily_change_pct is None


def test_daily_change_for_legacy_holdings() -> None:
    """Legacy holdings should calculate the same daily change values."""
    holdings = parse_holdings_text(
        """
        [
          {"symbol": "AAA", "quantity": 10, "average_buy_price": 50, "buy_currency": "USD"},
          {"symbol": "BBB", "quantity": 10, "average_buy_price": 50, "buy_currency": "USD"}
        ]
        """
    )

    def build(close: Decimal | None, other_close: Decimal | None = None):
        return build_portfolio_snapshot(
            name="Test",
            base_currency="EUR",
            holdings=holdings,
            quotes={
                holding.key: MarketQuote(
                    symbol=holding.symbol,
                    price=Decimal("110"),
                    currency="USD",
                previous_close=close if holding.symbol == "AAA" else other_close,
                )
                for holding in holdings
            },
            fx_rates={("EUR", "EUR"): Decimal("1"), ("USD", "EUR"): Decimal("0.5")},
        )

    snapshot = build(Decimal("100"))
    assert [position.daily_change_base for position in snapshot.positions] == [
        Decimal("5"),
        None,
    ]
    assert [position.daily_change_pct for position in snapshot.positions] == [
        Decimal("10"),
        None,
    ]
    assert [position.daily_value_change_base for position in snapshot.positions] == [
        Decimal("50"),
        None,
    ]
    assert snapshot.daily_value_change_base == Decimal("50")
    assert snapshot.daily_change_pct == Decimal("10")

    snapshot = build(None)
    assert snapshot.daily_value_change_base is None
    assert snapshot.daily_change_pct is None

    snapshot = build(Decimal("100"), Decimal("0"))
    assert snapshot.positions[1].daily_value_change_base is None
    assert snapshot.daily_value_change_base == Decimal("50")
    assert snapshot.daily_change_pct == Decimal("10")


def test_closed_position_keeps_realized_gain_without_a_quote() -> None:
    """A sold position stays in the totals when its current price is unknown."""
    transactions = parse_transactions_data(
        [
            {
                "symbol": "XYZ",
                "asset_type": "stock",
                "transaction_type": "buy",
                "quantity": "1",
                "unit_price": "100",
                "currency": "USD",
                "trade_date": "2026-01-10",
            },
            {
                "symbol": "XYZ",
                "asset_type": "stock",
                "transaction_type": "sell",
                "quantity": "1",
                "unit_price": "175",
                "currency": "USD",
                "trade_date": "2026-02-10",
            },
        ]
    )
    snapshot = build_portfolio_snapshot_from_transactions(
        name="Sold",
        base_currency="USD",
        bundles=group_transactions(transactions),
        quotes={},
        fx_rates={("USD", "USD"): Decimal("1")},
    )
    assert len(snapshot.positions) == 1
    position = snapshot.positions[0]
    assert position.quote is None
    assert position.is_closed
    assert position.quantity == 0
    assert position.market_value_base == 0
    assert position.realized_gain_base == Decimal("75")
    assert snapshot.realized_gain_base == Decimal("75")
    assert snapshot.market_value_base == 0
    assert snapshot.open_positions_count == 0
