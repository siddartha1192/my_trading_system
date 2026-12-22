# Trading System

One system for trading and analysis across Fyers, Zerodha, Kotak Neo and Delta Exchange.

**It cannot trade real money yet.** Four parts of the [plan](docs/IMPLEMENTATION_PLAN.md) are built:

- **Foundation:** sign-in with two-factor authentication, the database, and a daily contract list checked across all four brokers.
- **Fyers market data:** live prices saved as 1- and 3-minute candles, option chains every 3 minutes, past candles, and daily backups. It is tested against a simulated Fyers feed, **not yet with a real Fyers login**.
- **Stock scanner:** technical filters over every NSE share, with alerts and a test on past prices.
- **Order engine:** paper trading at live prices and Delta's testnet, with multi-leg orders, a queue that survives crashes, risk limits and a kill switch. Paper trading is tested on Delta's live prices. **Real testnet orders and Indian prices are not tested yet**, because both need your logins.

## Start it

You need Docker 25 or newer, with Compose. Create the secrets file:

```bash
./deploy/init-env.sh
```

Build and start everything:

```bash
docker compose up -d --build
```

Create your login. This prints a setup key for your authenticator app **once**:

```bash
docker compose run --rm api trading create-user you@example.com
```

Open <http://localhost:8080>. The first contract download starts on its own and takes about a minute.

Keep a copy of `.env` somewhere safe. Without `TRADING_MASTER_KEY`, stored secrets cannot be recovered.

## Connect Fyers

1. Open **Market data** in the dashboard. It shows a redirect address.
2. Create an app at <https://myapi.fyers.in> with that redirect address. Allow historical data and quotes only; it does not need order permissions yet.
3. Enter the app ID and secret in the dashboard, and choose your plan.
4. Click **Connect Fyers** and log in. Fyers requires this once every day, so do it before 09:15.

If you log in late or lose the connection, the missed candles are downloaded afterwards. Option chains cannot be recovered.

| | Standard plan | Prime plan |
|---|---|---|
| Live prices | Main indices and your watchlist, up to 100 | Every NSE share as well, up to 5,000 |
| Past 1-minute candles | About 1 year | 9 years or more |
| Option chains | Nifty, Bank Nifty, Fin Nifty, Midcap Nifty and Sensex, nearest 2 expiries | The same |

Each trading day after 16:05, live candles are compared with the Fyers record and corrected. The dashboard shows how many differed.

## Scan for shares

Open **Scanner**. Start from a ready-made scan or build your own from about 40 filters, such as RSI, Supertrend, volume and breakouts. Rules can be grouped with all, any or none, and can mix timeframes from 3 minutes to a week.

- **Try it now** shows today's matches and the value behind each rule.
- **Test on the past** shows what happened 1, 5 and 20 trading days after each signal in the last 2 years, next to the average share in the same list. Costs are not included.
- **Save** runs the scan again whenever new prices arrive. Turn on alerts to be told about new matches, on the dashboard or in Telegram.

Daily prices come from Fyers and work on both plans:

| | Standard plan | Prime plan |
|---|---|---|
| First download of past days | About 2 trading days for the latest year, about a week for all 3 | Under an hour |
| Today's prices for every share | Every 30 minutes, and after the close | Every 3 minutes, and after the close |
| Scans on 3-minute to 1-hour bars | Only your watchlist | Every NSE share |

By default, a scan uses completed bars only, so a daily scan changes once a day, shortly after 16:00.

## Trade on paper

Open **Trading**, then **Accounts and limits**, and add an account:

| Type | Prices | What you need |
|---|---|---|
| Paper, crypto | Delta's live order book | Nothing |
| Paper, India | Fyers' live order book | Today's Fyers login |
| Delta testnet | Delta's own test exchange | A demo API key that allows this server's Indian IP address |

Then choose **New order**, add up to 8 contracts and press **Check order**. It shows every risk check and the most the trade can lose. Nothing is sent until you press **Place order**.

- **Limits:** by default 1% of capital at risk per trade, new trades stop after a 3% loss in a day, and options cannot be sold without cover. Change them per account.
- **Stop loss:** it covers the whole trade, in money. It works only while this system is running, and the price can jump past it.
- **Kill switch:** blocks new trades, also cancels entries in progress, or closes everything. In Telegram, send `/status`, `/stop`, `/cancel` or `/closeall yes`. Resume from the dashboard.
- **If the broker and this system disagree**, new trades on that account pause until they match, or until you accept the broker's record.

**Orders** shows each step of every order with its time.

## Backups

The database is backed up into `backups/` each day at 17:30 IST, and the last 14 are kept. Every Sunday's backup is also restored into a temporary database to prove it works. **Copy this folder to another machine**, and keep `.env` separately: a backup is not enough without its `TRADING_MASTER_KEY`.

Test the newest backup now:

```bash
docker compose run --rm backup test
```

To restore on a new server, put the old `.env` and the backup file in place, then start only the database:

```bash
docker compose up -d --wait postgres
```

Restore the file, using its real name:

```bash
docker compose run --rm --no-deps backup restore trading-2026-12-22.dump
```

Then start everything as usual.

## How contracts are checked

Each broker names the same contract differently. Every day at 08:15 IST the system downloads all four contract files and matches Indian contracts by the exchange's own number. Type, expiry, strike, lot size and tick size must then all agree. If anything differs, that contract is blocked at that broker. If a file is missing or damaged, the previous data stays, and becomes blocked after 36 hours.

Run it now instead of waiting:

```bash
docker compose exec scheduler trading sync-instruments
```

## Develop

Tests need a throwaway database:

```bash
docker run -d --name trading-test -e POSTGRES_PASSWORD=test -e POSTGRES_DB=trading_test -p 127.0.0.1:55432:5432 timescale/timescaledb:2.32.3-pg17
```

Then, in `backend/`:

```bash
uv run pytest
```

## Known limits

- Margin for Indian trades is an estimate, and paper trades on Indian options settle at an estimated price on expiry day.
- Paper orders fill at the price on offer, but real orders also move the market and wait in line, so real results will be somewhat worse.
- Shares are charged as delivery trades, even when sold the same day.
- Orders above an exchange's freeze quantity are not split for Indian contracts yet.
- Stop losses are watched by this system, not placed at the broker.

- Past prices of expired options are not downloaded yet. They come with backtesting, and need Fyers Prime or another source.
- Scans cannot filter on open interest or implied volatility yet, or on index membership such as Nifty 500. Paste a list of symbols instead.
- The scan test on past prices misses shares that left the exchange before you started collecting data, so its results look better than they really were.
- Scan values are checked against TA-Lib, but not yet against TradingView with real prices.
- Option chains cover the nearest 50 strikes on each side, which is the most Fyers sends.
- MCX, currency and BSE equities are not included.
- The holiday list in `backend/trading/market_data/calendar.py` covers 2027. It came from Zerodha's website and still needs checking against the NSE circular. It must be extended each year.
- Muhurat trading in the evening of Diwali is not recorded.

## Documents

- [Implementation plan](docs/IMPLEMENTATION_PLAN.md)
- [Competitor analysis](docs/COMPETITOR_ANALYSIS.md)
