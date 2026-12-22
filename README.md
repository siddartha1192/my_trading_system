# Trading System

One system for trading and analysis across Fyers, Zerodha, Kotak Neo and Delta Exchange.

**It cannot trade real money yet.** Six parts of the [plan](docs/IMPLEMENTATION_PLAN.md) are built:

- **Foundation:** sign-in with two-factor authentication, the database, and a daily contract list checked across all four brokers.
- **Fyers market data:** live prices saved as 1- and 3-minute candles, option chains every 3 minutes, past candles, and daily backups. It is tested against a simulated Fyers feed, **not yet with a real Fyers login**.
- **Stock scanner:** technical filters over every NSE share, with alerts and a test on past prices.
- **Order engine:** paper trading at live prices and Delta's testnet, with multi-leg orders, a queue that survives crashes, risk limits and a kill switch. Paper trading is tested on Delta's live prices. **Real testnet orders and Indian prices are not tested yet**, because both need your logins.
- **Option backtesting:** a strategy builder, minute-by-minute replay with charges and slippage, and reports. BTC and ETH use Delta's real past prices. **Indian options are tested only against a simulated Fyers**, and need your login.
- **Running strategies on paper:** a tested strategy enters, stops, re-enters and exits by itself at live prices, and each day is compared with a backtest of the same day. It is tested on Delta's live prices, **not yet with real Fyers prices**.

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

## Backtest an option strategy

Open **Backtests**, pick an example such as a short straddle or iron condor, change it, and press **Save and test**.

| | BTC and ETH | Nifty, Bank Nifty, Fin Nifty, Midcap Nifty, Sensex |
|---|---|---|
| Prices | Delta's own, every minute | Real trades, from Fyers |
| From | January 2024 (ETH: February) | October 2018 (Sensex: August 2023) |
| What you need | Nothing | A Fyers login. Its Standard plan allows only about 10 past option prices a day, so longer tests need Prime |

Prices are downloaded the first time and then kept. A year of a two-leg BTC strategy took 2 to 3 minutes the first time and 6 seconds after that, and uses about 40 MB.

- **Legs:** up to 8. Pick strikes by steps from the money, distance, premium or delta. Each leg can have a stop, target, trailing stop and re-entries.
- **Whole trade:** a stop and target after charges, in money or as a share of the premium.
- **Report:** result after costs, deepest fall, results by month, weekday, days to expiry and way out, every trade, and a CSV file.
- **Skill or luck?** compares the first 70% of the period with the rest, and draws the trades again at random. **Test nearby settings** repeats the test with small changes.

Every order pays 1% slippage unless you change it. Indian tests use the lot sizes and taxes of each day. Days with missing prices are left out and listed.

## Let a strategy run on paper

1. Add a paper account under **Trading → Accounts and limits**. If the strategy sells options without buying others as cover, allow that in the account's limits.
2. Open the saved strategy under **Backtests** and press **Run it on paper**.
3. Choose the account and the most one trade may lose. **Check what it would do now** shows the options it would pick and every risk check.
4. Press **Start**.

It then trades every day at its entry time. Follow it under **Trading → Running strategies**.

- **Same rules as the backtest.** One piece of code decides strikes, stops, trailing, re-entries and exits for both. The live version looks about once a second, the backtest once a minute.
- **Late is not on time.** If the system is down, or prices are missing, for the 5 minutes after the entry time, that day is skipped and you are told why. A trade is never entered late.
- **After a restart** it carries on with the open trade. A stop that was passed while it was down is carried out at the price of that moment.
- **Your limits still apply.** Every entry passes the risk checks, and the kill switch stops these strategies too.
- **Stop** takes no new trades and lets the open one finish by its rules. **Stop and close the open trade** ends both.
- **Editing the strategy** does not change one that is running. Stop it and start it again.

After midnight India time, each day is backtested with the real prices of that day and shown beside the paper result.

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
- Backtests are not yet compared with AlgoTest.
- Strategies run by themselves on paper accounts only.
- Backtests cover options on indices, BTC and ETH only. There are no share options, futures legs or entries based on indicators.
- BTC and ETH backtests use Delta's calculated mark price, not trades. Its exact fee at expiry could not be confirmed, so the usual fee is charged.
- Lot sizes of Fin Nifty, Midcap Nifty and Sensex in their first months could not be confirmed. The report says so when a test uses Nifty, Bank Nifty or Fin Nifty before March 2021, Midcap Nifty before April 2023, or Sensex before October 2024.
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
