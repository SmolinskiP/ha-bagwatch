"""Tests for the bankier.pl fund provider."""
from __future__ import annotations

import asyncio
from decimal import Decimal
from importlib import import_module
from pathlib import Path
import sys
from types import ModuleType
from typing import Any

import pytest

# Load the provider without starting the Home Assistant integration.
PACKAGE = ModuleType("bagwatch_bankier_tests")
PACKAGE.__path__ = [
    str(Path(__file__).resolve().parents[1] / "custom_components" / "bagwatch")
]
sys.modules[PACKAGE.__name__] = PACKAGE
provider = import_module(f"{PACKAGE.__name__}.provider")

# Trimmed real response for range=1W (timestamps are local midnight in ms).
PAYLOAD: dict[str, Any] = {
    "parameters": {"symbol": "PIO52", "range": "1w"},
    "data": [
        {
            "data": [
                [1796857200000, 51.99],
                [1796943600000, 51.73],
                [1797202800000, 52.44],
                [1797289200000, 53.06],
            ],
            "benchmark": [],
            "assets": [],
            "profile_data": {
                "currency": "PLN",
                "last_value": 53.06,
                "last_value_date": 1797289200000,
            },
        }
    ],
}

EMPTY_PAYLOAD: dict[str, Any] = {
    "parameters": {"symbol": "XXXX99", "range": "1w"},
    "data": [{"data": [], "benchmark": [], "assets": [], "profile_data": {}}],
}


def _asset(provider_symbol: str | None) -> Any:
    return provider.AssetConfig(
        symbol="PIO52", asset_type="etf", name=None, provider_symbol=provider_symbol
    )


@pytest.mark.parametrize(
    ("provider_symbol", "expected"),
    [
        ("bankier:PIO52", "PIO52"),
        (" Bankier: pio52 ", "PIO52"),
        ("bankier:", None),
        ("yf:PKN.WA", None),
        ("PIO52", None),
        (None, None),
    ],
)
def test_bankier_fund_symbol(provider_symbol: str | None, expected: str | None) -> None:
    assert provider.bankier_fund_symbol(provider_symbol) == expected


def test_parse_payload_uses_latest_valuation_and_previous_nav() -> None:
    quote = provider.parse_bankier_fund_payload("PIO52", PAYLOAD)

    assert quote.symbol == "PIO52"
    assert quote.price == Decimal("53.06")
    assert quote.currency == "PLN"
    assert quote.previous_close == Decimal("52.44")
    assert quote.exchange == "bankier.pl"
    assert quote.as_of == "2026-12-14T23:00:00+00:00"


@pytest.mark.parametrize(
    ("provider_symbol", "expected"),
    [("bankier:PIO52", True), (" BANKIER: ", True), ("bankier:", True), ("yf:PKN.WA", False), (None, False)],
)
def test_has_bankier_prefix(provider_symbol: str | None, expected: bool) -> None:
    assert provider.has_bankier_prefix(provider_symbol) is expected


def test_parse_payload_falls_back_to_last_series_point() -> None:
    payload = {"data": [{"data": PAYLOAD["data"][0]["data"], "profile_data": {"currency": "PLN"}}]}

    quote = provider.parse_bankier_fund_payload("PIO52", payload)

    assert quote.price == Decimal("53.06")
    assert quote.previous_close == Decimal("52.44")
    assert quote.currency == "PLN"


def test_parse_payload_keeps_fund_currency() -> None:
    payload = {
        "data": [{"data": [[1, 10.5]], "profile_data": {"currency": "usd", "last_value": 10.5}}]
    }

    quote = provider.parse_bankier_fund_payload("PCS22", payload)

    assert quote.currency == "USD"
    assert quote.previous_close is None


@pytest.mark.parametrize(
    "profile", [{}, {"currency": " "}, {"currency": "N/A"}, {"currency": None}, {"currency": "ŁŁŁ"}, {"currency": "uſd"}]
)
def test_parse_payload_rejects_missing_currency(profile: dict[str, Any]) -> None:
    payload = {"data": [{"data": PAYLOAD["data"][0]["data"], "profile_data": profile}]}

    with pytest.raises(provider.MarketDataError, match="currency"):
        provider.parse_bankier_fund_payload("PIO52", payload)


def test_parse_payload_prefers_newer_series_point_over_stale_profile() -> None:
    profile = {"currency": "PLN", "last_value": 52.44, "last_value_date": 1797202800000}
    payload = {"data": [{"data": PAYLOAD["data"][0]["data"], "profile_data": profile}]}

    quote = provider.parse_bankier_fund_payload("PIO52", payload)

    assert quote.price == Decimal("53.06")
    assert quote.previous_close == Decimal("52.44")
    assert quote.as_of == "2026-12-14T23:00:00+00:00"


def test_parse_payload_profile_between_series_points_is_the_previous_close() -> None:
    points = [[1796943600000, 51.0], [1797289200000, 53.0]]
    profile = {"currency": "PLN", "last_value": 52.0, "last_value_date": 1797202800000}
    payload = {"data": [{"data": points, "profile_data": profile}]}

    quote = provider.parse_bankier_fund_payload("PIO52", payload)

    assert quote.price == Decimal("53.0")
    assert quote.previous_close == Decimal("52.0")


def test_parse_payload_dated_profile_newer_than_series() -> None:
    profile = {"currency": "PLN", "last_value": 54.0, "last_value_date": 1797375600000}
    payload = {"data": [{"data": PAYLOAD["data"][0]["data"], "profile_data": profile}]}

    quote = provider.parse_bankier_fund_payload("PIO52", payload)

    assert quote.price == Decimal("54.0")
    assert quote.previous_close == Decimal("53.06")


def test_parse_payload_prefers_dated_series_over_undated_profile() -> None:
    profile = {"currency": "PLN", "last_value": 54.0, "last_value_date": "soon"}
    payload = {"data": [{"data": PAYLOAD["data"][0]["data"], "profile_data": profile}]}

    quote = provider.parse_bankier_fund_payload("PIO52", payload)

    assert quote.price == Decimal("53.06")
    assert quote.previous_close == Decimal("52.44")


def test_parse_payload_undated_profile_has_no_previous_close() -> None:
    profile = {"currency": "PLN", "last_value": 54.0}
    payload = {"data": [{"data": [], "profile_data": profile}]}

    quote = provider.parse_bankier_fund_payload("PIO52", payload)

    assert quote.price == Decimal("54.0")
    assert quote.previous_close is None
    assert quote.as_of is None


def test_parse_payload_skips_invalid_points() -> None:
    points = [
        [1796943600000, 51.73],
        [float("nan"), 99.0],
        [1797202800000, -1],
        [1797289200000, "NaN"],
        [None, 60.0],
        [10**400, 61.0],
    ]
    payload = {"data": [{"data": points, "profile_data": {"currency": "PLN"}}]}

    quote = provider.parse_bankier_fund_payload("PIO52", payload)

    assert quote.price == Decimal("51.73")
    assert quote.previous_close is None


@pytest.mark.parametrize("payload", [EMPTY_PAYLOAD, {}, {"data": []}, None])
def test_parse_payload_rejects_unknown_symbol(payload: Any) -> None:
    with pytest.raises(provider.MarketDataError, match="XXXX99"):
        provider.parse_bankier_fund_payload("XXXX99", payload)


class FakeResponse:
    def __init__(self, payload: Any) -> None:
        self._payload = payload

    async def __aenter__(self) -> FakeResponse:
        return self

    async def __aexit__(self, *_: Any) -> None:
        return None

    def raise_for_status(self) -> None:
        return None

    async def json(self, content_type: str | None = None) -> Any:
        return self._payload


class FakeSession:
    def __init__(self, payload: Any) -> None:
        self.payload = payload
        self.calls: list[tuple[str, dict[str, str]]] = []

    def get(self, url: str, params: dict[str, str]) -> FakeResponse:
        self.calls.append((url, params))
        return FakeResponse(self.payload)


def test_client_requests_upper_case_symbol_and_caches() -> None:
    session = FakeSession(PAYLOAD)
    client = provider.BankierFundClient(session)

    async def run() -> tuple[Any, Any]:
        first = await client.async_get_quote(_asset("bankier:pio52"))
        second = await client.async_get_quote(_asset("bankier:PIO52"))
        return first, second

    first, second = asyncio.run(run())

    assert first == second
    assert first.price == Decimal("53.06")
    assert session.calls == [(provider.BankierFundClient._URL, {"symbol": "PIO52", "range": "1W"})]


def test_client_rejects_asset_without_bankier_symbol() -> None:
    client = provider.BankierFundClient(FakeSession(PAYLOAD))

    with pytest.raises(provider.MarketDataError, match="bankier:<SYMBOL>"):
        asyncio.run(client.async_get_quote(_asset("yf:PIO52")))


def test_yahoo_ignores_bankier_provider_symbol() -> None:
    client = provider.YahooFinanceClient()

    assert client._explicit_provider_symbol("bankier:PIO52") is None
