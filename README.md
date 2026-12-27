# Bagwatch for Home Assistant

<img width="1904" height="1066" alt="Showcase" src="https://github.com/user-attachments/assets/f5155644-fabd-4e70-97ae-408cf509ed14" />

Bagwatch is a Home Assistant integration for tracking stocks, ETFs, and crypto without turning your setup into a spreadsheet graveyard.

It gives you portfolio stats, per-asset entities, transaction-based tracking, and clean data you can drop straight into dashboards, cards, automations, and statistics views.

If you already live inside Home Assistant, Bagwatch lets your portfolio live there too.

<!-- Suggested screenshot: hero dashboard with portfolio summary and a few asset cards -->

## Key Features

- **Transaction-based tracking** - Add buy and sell transactions instead of manually recalculating positions
- **Portfolio-level statistics** - Current value, open cost basis, unrealized P/L, realized P/L, open positions count, transaction count
- **Per-asset entities** - Each tracked asset gets its own device and sensors inside Home Assistant
- **Stocks, ETFs, and crypto** - One integration for the assets most people actually care about
- **Delete Position action** - Remove a tracked asset cleanly from the device view
- **Base currency support** - Keep portfolio stats in the currency you actually want to see
- **Multi-provider setup** - Use Yahoo Finance, Twelve Data, or Trading 212 as the primary market data provider
- **Pre- and post-market Yahoo quotes** - When Yahoo Finance is the provider, stock prices keep updating in extended hours, not only during the cash session
- **Optional CoinGecko crypto routing** - Keep crypto on the primary provider or use CoinGecko first with fallback to the selected primary provider
- **Dashboard-ready sensors** - Built to work nicely with cards, charts, statistics, and automations
- **Home Assistant-native setup** - Config flow, options flow, devices, entities, and HACS-friendly structure

## Why Bagwatch

Most portfolio tools are built as separate apps.

Bagwatch is built for people who want portfolio tracking inside Home Assistant, alongside everything else they already monitor.

Use it to:

- track total portfolio value
- monitor open cost basis
- see unrealized and realized gain / loss
- follow each asset separately
- build custom dashboards with native Home Assistant entities
- manage buys and sells without recalculating average cost by hand

## What You Get

After setup, Bagwatch creates portfolio-level entities such as:

- current portfolio value
- open cost basis
- unrealized gain / loss
- unrealized gain percentage
- realized gain / loss
- realized gain percentage
- daily value change
- daily change percentage
- open positions count
- transactions count

Each tracked asset also gets its own entities, including:

- current price
- quantity
- average cost
- current value
- open cost basis
- unrealized gain / loss
- realized gain / loss
- daily change (per unit)
- daily value change (whole position)
- daily change percentage
- transactions count
- market state (Yahoo Finance: pre-market, regular, after-hours, closed; also with Trading 212, read from Yahoo)
- delete position action

This makes it easy to build anything from a simple summary card to a full-screen finance dashboard.

<!-- Suggested screenshot: asset device page with sensors like current price, quantity, unrealized P/L -->

## How It Works

Bagwatch uses a transaction-based model.

You add buy and sell transactions, and Bagwatch calculates the rest from that history:

- open quantity
- average cost
- open cost basis
- unrealized profit / loss
- realized profit / loss

That means the portfolio behaves like something you actually manage, not just a static list of manually edited positions.

## Requirements

Before you start, you need:

- a working Home Assistant instance
- access to HACS or your Home Assistant `config` directory
- optionally, a Twelve Data API key
- optionally, a Trading 212 API key **and** secret (Settings → API (Beta) in the T212 app). Give it the read-only **Portfolio** permission, which reads open positions, and the **Metadata** permission, which reads instrument names and currencies used for symbol matching
- optionally, a CoinGecko API key for crypto

By default, Bagwatch starts with:

- **Yahoo Finance** as the primary provider
- **primary_only** as the default crypto strategy

That means you can install it and start testing without entering API keys immediately.

Bagwatch currently supports three primary provider modes:

- **Yahoo Finance (experimental)** for stocks, ETFs, crypto, and FX without a Twelve Data key
- **Twelve Data** for stocks, ETFs, crypto, and FX with an API key
- **Trading 212** for live prices of stocks and ETFs you currently hold in that account. FX comes from Yahoo Finance. Previous close and daily change come from Yahoo only when its symbol is that same listing

Trading 212 cannot quote a ticker you do not hold, and it is not used for crypto. Any other asset is priced from Yahoo Finance, including when Trading 212 itself is unreachable; `bankier:` funds still come from bankier.pl. A fully sold position keeps its realized gain even if no current price is available. A `t212:` provider symbol only picks which held listing to use; it is ignored for the Yahoo Finance fallback.

For crypto, you can either:

- keep using the selected primary provider
- or use **CoinGecko first** and fall back to the selected primary provider

Get your keys here:

- https://twelvedata.com/
- https://www.coingecko.com/en/api
- https://helpcentre.trading212.com/hc/en-us/articles/14584770928157-Trading-212-API-key

## Installation

### Option 1: HACS

1. Open HACS in Home Assistant.
2. Open `Custom repositories`.
3. Add this repository URL.
4. Select repository type `Integration`.
5. Install `Bagwatch`.
6. Restart Home Assistant.

After the restart, go to `Settings > Devices & services` and add the integration.

<!-- Suggested screenshot: HACS custom repository dialog and Bagwatch install page -->

### Option 2: Manual installation

1. Download this repository.
2. Copy `custom_components/bagwatch` into your Home Assistant `config/custom_components` directory.
3. Restart Home Assistant.
4. Go to `Settings > Devices & services`.
5. Add `Bagwatch`.

Expected structure:

```text
config/
  custom_components/
    bagwatch/
      __init__.py
      manifest.json
      ...
```

## Configuration

1. Add the `Bagwatch` integration from `Settings > Devices & services`.
2. Choose the primary market data provider.
3. Leave the Twelve Data API key empty if you keep the default Yahoo Finance setup, or enter it if you switch to Twelve Data.
4. If you select Trading 212, enter the API key, API secret, and live vs practice environment. Bagwatch checks the key pair when you save, and again only when the provider, environment, key or secret changes, so other options can be edited while Trading 212 is unreachable. Leave the secret blank when editing options to keep the stored secret.
5. Choose the crypto price strategy.
6. Optionally enter your CoinGecko API key.
7. Choose the base currency for the portfolio.
8. Set the refresh interval.
9. Finish the integration setup.
10. Open the integration and add transactions one by one.

Each transaction includes:

- symbol
- asset type
- transaction type
- quantity
- unit price
- trade currency
- trade date
- optional fees
- optional display name
- optional provider symbol

Provider symbol tips:

- use `cg:bitcoin` for an exact CoinGecko crypto id
- use `yf:PKN.WA` or `yahoo:BTC-USD` for an exact Yahoo Finance symbol
- use `t212:AAPL_US_EQ` for an exact Trading 212 listing when you hold the same symbol on more than one exchange
- with Trading 212, write the listing with the exchange suffix (`BP.L`, `SAP.DE`, `ASML.AS`). The suffix has to be the held listing, even when the account holds that symbol on only one exchange; `BP.L` is not priced from `BP_US_EQ`. A suffix Bagwatch can see on the Trading 212 ticker also lets Yahoo supply the previous close, and so does a bare symbol for a US holding (`AAPL`), because Yahoo lists US stocks without a suffix. A suffix it cannot check (`ENI.MI`), or a bare symbol for a holding outside the US, can still use the Trading 212 price when only one listing is held and that listing is not on another known exchange (`ENI.MI` is not priced from `ENI_US_EQ`), but the daily change stays empty
- Trading 212 marks most European listings with an undocumented lowercase letter (`ASMLa_EQ`). For `.AS`, `.DE`, `.PA` and `.WA` symbols such a listing is used only when it is the one held listing of that symbol without another exchange's marker, and it trades in a currency of your trades for that asset. Its daily change stays empty. `.US` and `.L` symbols never take such a listing, because Trading 212's US and London tickers are known
- a held listing is not used when it trades in none of the currencies of your trades for that asset: `SHEL` bought in USD is the NYSE ADR, not `SHELl_EQ` in London. If you record trades in another currency than the listing's (for example the price your broker charged in your base currency), that asset is priced from Yahoo Finance instead; a `t212:` provider symbol overrides the check
- use `bankier:PIO52` for a Polish investment fund (TFI) priced by bankier.pl; the symbol is the one in the fund's bankier.pl URL, e.g. `bankier.pl/fundusze/notowania/PIO52`. Such assets are always priced by bankier.pl, whichever primary provider is selected
- use an exact provider symbol when the user-facing symbol is ambiguous

Pence and other minor units:

- London-listed stocks are quoted in pence (`GBp`) by the market data providers; Bagwatch converts those quotes to pounds (`GBP`) automatically
- enter `GBX` as the trade currency when your broker statement shows prices in pence, and the amounts are converted to pounds for all calculations
- `GBX` also works as the portfolio base currency if you prefer portfolio values in pence

Once transactions are added, Bagwatch builds the current portfolio state automatically.

<!-- Suggested screenshot: add transaction flow -->

## Supported Assets

Bagwatch currently supports:

- stocks
- ETFs
- crypto

## Built for Dashboards

Bagwatch is useful on its own, but it gets much better once you put it on a dashboard.

Good dashboard ideas:

- portfolio summary cards
- current allocation by asset
- winners and losers
- asset detail cards
- long-term charts using Home Assistant statistics

See [card_examples.md](./card_examples.md) for concrete Lovelace card examples and a suggested screenshot plan.

It is meant to give you solid raw entities first, so your dashboard can look exactly how you want instead of how some external app decided it should.

<!-- Suggested screenshot: polished dashboard with stats and charts -->

## Local Provider Testing

If you want to debug provider behavior outside of Home Assistant, Bagwatch also includes local test scripts under `scripts/`.

You can fill in your local `.env` and test providers directly:

```powershell
python scripts\test_twelve_data.py quote
python scripts\test_twelve_data.py fx
python scripts\test_coingecko.py price
python scripts\test_coingecko.py coins --match bitcoin
python scripts\test_bankier.py PIO52
python scripts\test_yahoo_finance.py quote
python scripts\test_yahoo_finance.py fx
python scripts\test_all_providers.py
python scripts\test_trading212.py
```

This is useful when you want to confirm symbol formats, API keys, or provider responses before blaming the integration.

## Notes

- Bagwatch is focused on practical portfolio tracking inside Home Assistant.
- A tracked asset can be removed using the `Delete Position` action on the asset device.
- Yahoo Finance support is experimental and unofficial, so it may break if Yahoo changes its endpoints.
- When Yahoo Finance is the primary provider, stock quotes use pre-market and after-hours prices whenever Yahoo reports the session as anything other than closed. Daily change is measured against the previous regular close.
- Daily portfolio change uses open positions with a positive previous close and applies the same current exchange rate to both prices. CoinGecko quotes do not include a previous close.
- Trading 212 prices come from open stock and ETF positions only. Crypto is not matched to a Trading 212 ticker. The public API cannot quote a ticker you do not hold, and a positions request that fails does not stop Yahoo Finance from pricing the other assets.
- An exchange suffix is checked even when the account holds only one listing of that symbol. A different listing is left to Yahoo Finance.
- Trading 212 positions carry only the current price, and only when the currency is reported or was confirmed for that ticker on an earlier refresh. Otherwise the price comes from Yahoo Finance. Previous close, volume, market cap, dividend yield and market state are copied from Yahoo only when the Yahoo symbol is the same listing. A matching currency is not enough.
- A fully sold position keeps its realized gain when neither Trading 212 nor Yahoo Finance can price it.
- Trading 212 rate limits are per account. On a limit Bagwatch waits until `x-ratelimit-reset` when that is a few seconds away, and otherwise uses Yahoo Finance for that refresh. Instrument metadata (one request per 50 seconds) is kept from the last successful load when a later request fails. Yahoo Finance is queried at the same time as Trading 212, so a slow Trading 212 does not delay the other quotes.
- bankier.pl fund valuations (`bankier:` provider symbols) are published once per business day; the previous close is the prior valuation, and responses are cached for 15 minutes. The data comes from an unofficial public endpoint that bankier.pl can change or block at any time; a response without a fund currency is rejected rather than assumed to be PLN.
- The current accounting model is intentionally simple and useful: transaction-based, without turning the integration into accounting software.

## Star History

[![Star History Chart](https://api.star-history.com/svg?repos=SmolinskiP/ha-bagwatch&type=Date)](https://star-history.com/#SmolinskiP/ha-bagwatch&Date)

## 📄 License

MIT License. Do whatever you want, just don't blame me when something doesn't work.

## ☕ Support

If the app helped you and you want to buy me a coffee:
[☕ Buy me a coffee](https://buymeacoffee.com/smolinskip)

