"""Manual Trading 212 tester for Bagwatch held-position quotes.

Prints each open position with the currency Trading 212 reports for it, plus
the price implied by `walletImpact` in your account currency. Use it to check
London listings: a price in pence must come with currency GBX. If a London
stock shows currency GBP but `price_ratio` is about 100 times the GBP to
account-currency rate (about 100 for a GBP account), Trading 212 is quoting
pence under a GBP label and Bagwatch would overvalue it 100 times.

Pass --metadata to also print the instruments-metadata currency for each held
ticker (this endpoint allows one call per 50 seconds).
"""

from __future__ import annotations

import argparse
import base64
import json
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from _env import get_env, require_env


def _auth_header(api_key: str, api_secret: str) -> str:
    token = base64.b64encode(f"{api_key}:{api_secret}".encode("utf-8")).decode("ascii")
    return f"Basic {token}"


class _NoRedirect(HTTPRedirectHandler):
    """Never follow a redirect, which would forward the Authorization header."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = build_opener(_NoRedirect)


def _get_json(url: str, api_key: str, api_secret: str, *, allow_404: bool = False):
    request = Request(url, headers={"Authorization": _auth_header(api_key, api_secret)})
    try:
        with _OPENER.open(request, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))
    except HTTPError as err:
        if allow_404 and err.code == 404:
            return None
        body = err.read().decode("utf-8", errors="replace")
        raise SystemExit(f"{err.code} {url}\n{body}") from err
    except URLError as err:
        raise SystemExit(f"Request failed: {err}") from err


def _number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _summarize(item: dict, metadata: dict[str, dict]) -> dict:
    instrument = item.get("instrument") or {}
    wallet = item.get("walletImpact") or {}
    ticker = item.get("ticker") or instrument.get("ticker")
    price = _number(item.get("currentPrice"))
    quantity = _number(item.get("quantity"))
    value = _number(wallet.get("currentValue"))
    account_price = value / quantity if value is not None and quantity else None
    row = {
        "ticker": ticker,
        "currency": instrument.get("currency") or item.get("currency"),
        "currentPrice": price,
        "quantity": quantity,
        "account_currency": wallet.get("currency"),
        "account_price_per_share": round(account_price, 6) if account_price else None,
        "price_ratio": round(price / account_price, 4) if price and account_price else None,
    }
    if metadata:
        row["metadata_currency"] = (metadata.get(str(ticker)) or {}).get("currencyCode")
    return row


def main() -> None:
    """Run the CLI."""
    parser = argparse.ArgumentParser(
        description="Fetch Trading 212 open positions used by Bagwatch"
    )
    parser.add_argument(
        "--env",
        default=get_env("T212_ENVIRONMENT", "live"),
        choices=("live", "demo"),
        help="Trading 212 environment",
    )
    parser.add_argument(
        "--metadata",
        action="store_true",
        help="also print the instruments-metadata currency for held tickers",
    )
    parser.add_argument(
        "--raw",
        action="store_true",
        help="print the raw positions payload instead of the summary",
    )
    args = parser.parse_args()
    api_key = require_env("T212_API_KEY")
    api_secret = require_env("T212_API_SECRET")
    host = "demo.trading212.com" if args.env == "demo" else "live.trading212.com"
    base = f"https://{host}/api/v0"

    # Same order as the integration: documented endpoint first, legacy on 404.
    endpoint = "equity/positions"
    payload = _get_json(f"{base}/{endpoint}", api_key, api_secret, allow_404=True)
    if payload is None:
        endpoint = "equity/portfolio"
        payload = _get_json(f"{base}/{endpoint}", api_key, api_secret)
    print(f"# endpoint: {endpoint}")

    if args.raw or not isinstance(payload, list):
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return

    metadata: dict[str, dict] = {}
    if args.metadata:
        rows = _get_json(f"{base}/equity/metadata/instruments", api_key, api_secret)
        metadata = {row["ticker"]: row for row in rows if isinstance(row, dict) and "ticker" in row}

    summary = [_summarize(item, metadata) for item in payload if isinstance(item, dict)]
    print(json.dumps(summary, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
