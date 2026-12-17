"""Manual bankier.pl fund endpoint tester for Bagwatch."""
from __future__ import annotations

import argparse
import json
from urllib.parse import urlencode
from urllib.request import urlopen

URL = "https://api.bankier.pl/quotes/public/bankier-tfi/bankier-fund-chart-data"


def main() -> None:
    """Run the CLI."""
    parser = argparse.ArgumentParser(description="Test the bankier.pl fund endpoint used by Bagwatch")
    parser.add_argument("symbol", help="bankier.pl fund symbol, e.g. PIO52")
    parser.add_argument("--range", dest="range_", default="1W", help="Chart range, e.g. 1W, 1M, 1Y")
    args = parser.parse_args()

    query = urlencode({"symbol": args.symbol.strip().upper(), "range": args.range_})
    with urlopen(f"{URL}?{query}") as response:
        payload = json.loads(response.read().decode("utf-8"))
    print(json.dumps(payload, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
