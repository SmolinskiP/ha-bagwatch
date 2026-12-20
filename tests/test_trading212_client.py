"""Tests for the Trading 212 HTTP client (rate limits, metadata cache)."""

from __future__ import annotations

import asyncio
from importlib import import_module
from pathlib import Path
import sys
import time
from types import ModuleType
from typing import Any

import pytest

PACKAGE = ModuleType("bagwatch_t212_client_tests")
PACKAGE.__path__ = [
    str(Path(__file__).resolve().parents[1] / "custom_components" / "bagwatch")
]
sys.modules[PACKAGE.__name__] = PACKAGE
provider = import_module(f"{PACKAGE.__name__}.provider")

# The fixture below patches asyncio.sleep, which is the module the client uses.
_REAL_SLEEP = asyncio.sleep

POSITIONS = [
    {"ticker": "SHELl_EQ", "currentPrice": 2700, "instrument": {"currency": "GBX"}},
]
INSTRUMENTS = [{"ticker": "SHELl_EQ", "shortName": "SHEL", "currencyCode": "GBX"}]


class FakeResponse:
    def __init__(
        self,
        status: int,
        payload: Any = None,
        headers: dict[str, str] | None = None,
        delay: float = 0.01,
        gate: asyncio.Event | None = None,
        signal: asyncio.Event | None = None,
        after_gate: float = 0.0,
    ):
        self.status = status
        self.delay = delay
        self.gate = gate
        self.signal = signal
        self.after_gate = after_gate
        self._payload = payload
        self.headers = headers or {}

    async def __aenter__(self) -> FakeResponse:
        return self

    async def __aexit__(self, *_: Any) -> None:
        return None

    def raise_for_status(self) -> None:
        if self.status >= 400:
            raise provider.ClientError(f"HTTP {self.status}")

    async def json(self) -> Any:
        return self._payload


class FakeSession:
    """Answers each endpoint from a queue of responses; the last one repeats."""

    def __init__(self, responses: dict[str, list[FakeResponse]]) -> None:
        self.responses = responses
        self.calls: list[str] = []
        self.in_flight = 0
        self.max_in_flight = 0

    def get(self, url: str, **_: Any) -> Any:
        endpoint = url.split("/api/v0/", 1)[1]
        self.calls.append(endpoint)
        queue = self.responses[endpoint]
        response = queue.pop(0) if len(queue) > 1 else queue[0]
        session = self

        class _Ctx:
            async def __aenter__(self) -> FakeResponse:
                session.in_flight += 1
                session.max_in_flight = max(session.max_in_flight, session.in_flight)
                await _REAL_SLEEP(response.delay)
                if response.gate is not None:
                    await response.gate.wait()
                    await _REAL_SLEEP(response.after_gate)
                if response.signal is not None:
                    response.signal.set()
                return response

            async def __aexit__(self, *_: Any) -> None:
                session.in_flight -= 1

        return _Ctx()


def _client(session: FakeSession) -> Any:
    return provider.Trading212Client(session, api_key="key", api_secret="secret")


def _asset(symbol: str) -> Any:
    return provider.AssetConfig(symbol=symbol, asset_type="stock", name=None, provider_symbol=None)


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    recorded: list[float] = []

    async def fake_sleep(delay: float) -> None:
        recorded.append(delay)
        await _REAL_SLEEP(0)

    monkeypatch.setattr(provider.asyncio, "sleep", fake_sleep)
    return recorded


def test_rate_limit_waits_until_the_reported_reset(sleeps: list[float]) -> None:
    reset = str(time.time() + 3)
    session = FakeSession(
        {
            "equity/positions": [
                FakeResponse(429, headers={"x-ratelimit-reset": reset}),
                FakeResponse(200, POSITIONS),
            ]
        }
    )

    asyncio.run(_client(session).async_validate())

    assert session.calls == ["equity/positions", "equity/positions"]
    assert len(sleeps) == 1 and 2.0 < sleeps[0] <= 3.0


def test_rate_limit_without_header_uses_the_default_pause(sleeps: list[float]) -> None:
    session = FakeSession({"equity/positions": [FakeResponse(429), FakeResponse(200, POSITIONS)]})

    asyncio.run(_client(session).async_validate())

    assert sleeps == [provider.Trading212Client._RATE_LIMIT_RETRY_SECONDS]


def test_rate_limit_far_in_the_future_is_not_waited_for(sleeps: list[float]) -> None:
    reset = str(time.time() + 60)
    session = FakeSession(
        {"equity/positions": [FakeResponse(429, headers={"x-ratelimit-reset": reset})]}
    )

    with pytest.raises(provider.Trading212RateLimitError) as err:
        asyncio.run(_client(session).async_validate())

    assert sleeps == []
    assert session.calls == ["equity/positions"]
    assert 55 < err.value.retry_after <= 60


@pytest.mark.parametrize("header", ["", "soon", "nan"])
def test_unusable_reset_header_is_ignored(header: str) -> None:
    assert provider._t212_retry_after(header) is None


def test_metadata_failure_keeps_the_last_metadata_and_backs_off(sleeps: list[float]) -> None:
    session = FakeSession(
        {
            "equity/metadata/instruments": [FakeResponse(200, INSTRUMENTS), FakeResponse(503)],
            "equity/positions": [FakeResponse(200, POSITIONS)],
        }
    )
    client = _client(session)

    async def run() -> tuple[Any, Any, Any]:
        first = await client._async_get_instruments()
        # Expire the hour-long cache so the next call asks again and fails.
        client._instruments_cache = (time.monotonic() - 7200, client._instruments_cache[1])
        second = await client._async_get_instruments()
        third = await client._async_get_instruments()
        return first, second, third

    first, second, third = asyncio.run(run())

    assert first == second == third and first
    # The failed request is not repeated inside the back-off window.
    assert session.calls.count("equity/metadata/instruments") == 2


def test_metadata_rate_limit_backs_off_until_the_reset() -> None:
    reset = str(time.time() + 120)
    session = FakeSession(
        {"equity/metadata/instruments": [FakeResponse(429, headers={"x-ratelimit-reset": reset})]}
    )
    client = _client(session)

    assert asyncio.run(client._async_get_instruments()) == []
    assert 115 < client._instruments_retry_at - time.monotonic() <= 120


def test_metadata_cooldown_starts_after_a_slow_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 15-second request must not bring the next attempt 15 seconds forward."""
    session = FakeSession({"equity/metadata/instruments": [FakeResponse(503)]})
    client = _client(session)
    clock = [1000.0]
    monkeypatch.setattr(provider.time, "monotonic", lambda: clock[0])

    async def slow_request(endpoint: str) -> Any:
        clock[0] += 15
        raise provider.MarketDataError("503")

    monkeypatch.setattr(client, "_async_request", slow_request)
    asyncio.run(client._async_get_instruments())

    assert client._instruments_retry_at == 1015 + client._INSTRUMENTS_RETRY_SECONDS


@pytest.mark.parametrize(
    "payload",
    [{"error": "temporarily unavailable"}, [], [{"name": "no ticker"}], [{"ticker": "SHELl_EQ"}]],
)
def test_unusable_metadata_does_not_replace_good_metadata(payload: Any) -> None:
    session = FakeSession(
        {
            "equity/metadata/instruments": [
                FakeResponse(200, INSTRUMENTS),
                FakeResponse(200, payload),
            ]
        }
    )
    client = _client(session)

    async def run() -> Any:
        await client._async_get_instruments()
        client._instruments_cache = (time.monotonic() - 7200, client._instruments_cache[1])
        return await client._async_get_instruments()

    assert asyncio.run(run())[0]["ticker"] == "SHELl_EQ"
    assert client._instruments_retry_at is not None


def test_positions_error_waits_for_the_metadata_request(sleeps: list[float]) -> None:
    """No metadata request is left running after a positions failure."""
    reset = str(time.time() + 60)

    async def run() -> tuple[int, bool]:
        positions_failed = asyncio.Event()
        session = FakeSession(
            {
                # Metadata answers only after positions has already failed.
                "equity/metadata/instruments": [
                    # It finishes well after the positions error is raised, so a
                    # fail-fast gather would leave it in flight.
                    FakeResponse(200, INSTRUMENTS, gate=positions_failed, after_gate=0.1)
                ],
                "equity/positions": [
                    FakeResponse(
                        429, headers={"x-ratelimit-reset": reset}, signal=positions_failed
                    )
                ],
            }
        )
        with pytest.raises(provider.Trading212RateLimitError):
            await _client(session).async_get_quotes([_asset("SHEL")])
        # Checked inside the running loop, as the error reaches the caller.
        return session.in_flight, positions_failed.is_set()

    in_flight, positions_failed = asyncio.run(run())

    assert positions_failed
    assert in_flight == 0


def test_metadata_and_positions_are_requested_together() -> None:
    session = FakeSession(
        {
            "equity/metadata/instruments": [FakeResponse(200, INSTRUMENTS)],
            "equity/positions": [FakeResponse(200, POSITIONS)],
        }
    )

    quotes = asyncio.run(_client(session).async_get_quotes([_asset("SHEL")]))

    assert set(quotes) == {"SHEL"}
    assert session.max_in_flight == 2


def test_trade_currencies_reach_the_matcher() -> None:
    session = FakeSession(
        {
            "equity/metadata/instruments": [FakeResponse(200, INSTRUMENTS)],
            "equity/positions": [FakeResponse(200, POSITIONS)],
        }
    )

    quotes = asyncio.run(
        _client(session).async_get_quotes([_asset("SHEL")], {"SHEL": frozenset({"USD"})})
    )

    assert quotes == {}
