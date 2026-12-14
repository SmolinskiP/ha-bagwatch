"""Regression tests for Yahoo Finance quote fallbacks."""

from __future__ import annotations

import asyncio
from decimal import Decimal
from importlib import import_module
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace

import pytest

# Load the provider without starting the Home Assistant integration.
PACKAGE = ModuleType("bagwatch_provider_tests")
PACKAGE.__path__ = [
    str(Path(__file__).resolve().parents[1] / "custom_components" / "bagwatch")
]
sys.modules[PACKAGE.__name__] = PACKAGE
provider = import_module(f"{PACKAGE.__name__}.provider")


class FastInfoWithoutCurrency:
    """Model yfinance's lazy mapping when chart metadata lacks currency."""

    def keys(self) -> tuple[str, str]:
        return "currency", "lastPrice"

    def __getitem__(self, key: str) -> float:
        if key == "lastPrice":
            return 25.5
        raise KeyError(key)


@pytest.fixture
def ticker(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Supply Yahoo data without making network calls."""
    data = SimpleNamespace(
        fast_info=FastInfoWithoutCurrency(),
        info={},
        history=lambda **_: SimpleNamespace(empty=True),
        get_history_metadata=lambda: {},
    )
    monkeypatch.setattr(provider, "yf", SimpleNamespace(Ticker=lambda _: data))
    return data


def _quote(symbol: str):
    """Fetch a stock quote through the provider's public entry point."""
    asset = provider.AssetConfig(
        symbol=symbol, asset_type="stock", name=None, provider_symbol=None
    )
    return asyncio.run(provider.YahooFinanceClient().async_get_quote(asset))


def test_missing_fast_info_currency_uses_quote_info(ticker: SimpleNamespace) -> None:
    ticker.info = {"currency": "EUR", "regularMarketPrice": 25, "previousClose": 24}

    quote = _quote("ENGI.PA")

    assert quote.currency == "EUR"
    assert quote.price == Decimal("25.5")
    assert quote.previous_close == Decimal("24")


def test_missing_quote_currency_uses_chart_metadata(ticker: SimpleNamespace) -> None:
    ticker.info = {"previousClose": 24}
    ticker.get_history_metadata = lambda: {"currency": "GBp"}

    quote = _quote("TEST.L")

    assert quote.currency == "GBP"
    assert quote.price == Decimal("0.255")
    assert quote.previous_close == Decimal("0.24")


def test_missing_currency_in_all_sources_rejects_equity_quote(ticker: SimpleNamespace) -> None:
    with pytest.raises(provider.MarketDataError, match=r"No Yahoo Finance currency.*ENGI\.PA"):
        _quote("ENGI.PA")


def test_missing_fx_currency_uses_known_target_currency(ticker: SimpleNamespace) -> None:
    rate = asyncio.run(provider.YahooFinanceClient().async_get_exchange_rate("EUR", "PLN"))

    assert rate == Decimal("25.5")
