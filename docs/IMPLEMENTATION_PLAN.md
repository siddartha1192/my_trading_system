# Trading System: Implementation Plan

Brokers: Fyers, Zerodha, Kotak Neo, Delta Exchange India.
Stack: Python, React, Postgres, Docker.
External facts were checked on 22 December 2026. Items marked **[verify]** could not be confirmed and are Phase 0 tasks.

**Status:** see the table below. **No part has run with a real Fyers login, and no real order has ever been sent.** See the [README](../README.md) to run it, and the
[competitor analysis](COMPETITOR_ANALYSIS.md) for why we build rather than buy.

| Phase | Built | Proven so far | Missing |
|---|---|---|---|
| 0 Accounts and checks | – | – | Yours to do: Indian server with a fixed IP address, domain, broker apps with order permission, Delta key, Claude API key |
| 1 Foundation | Yes | Automatic tests, clean install on GitHub | – |
| 2 Market data | Yes | Simulated Fyers | 5 trading days with your Fyers login |
| 2b Stock scanner | Yes | 3,600 simulated shares; formulas against TA-Lib | 20 shares compared with TradingView |
| 3 Order engine | Yes | Delta's live prices on paper, with processes killed; simulated Fyers | Orders on Delta's testnet |
| 4 Backtesting and automatic runs | Yes | Delta's real past prices; live paper trades compared with backtests; simulated Fyers | 10 strategies compared with AlgoTest, which needs Fyers Prime |
| 4b Strategy lab with AI | Yes | Delta's real past and live prices; live decisions equal to a test, bar by bar; simulated Fyers; **a simulated AI service** | A real AI key; Fyers' real prices |
| 5 First live broker | Code only | Simulated Fyers and Delta | Everything real: start with 1 lot |
| 6 TradingView and other brokers | Yes | TradingView: Delta's live prices on paper, with processes killed. Zerodha and Kotak: simulated brokers | An alert from TradingView itself; a login and a 1-lot order at Zerodha and Kotak |
| 7 Risk and analysis | Mostly | Limits, kill switch and scanner. Risk reports: every figure recalculated separately on simulated NSE positions and Delta's live prices. Open interest: Delta's real past figures, and invented NSE chains | A daily report compared with a real contract note; open interest signals tested on real Nifty data; volatility analysis |
| 8 AI co-pilot | Yes | Questions, drafts and the morning brief on a simulated NSE day, with **a simulated AI service**; it cannot place an order in any test | The quality of answers with a real AI key; a news source |
| 9 Hardening | Partly | Daily backup, restored every week as a test | Backup to another machine, monitoring, full recovery on a new server |

**Assumption:** this system trades only your own accounts (and possibly immediate family). Offering it to other people is a different regulatory category; see section 1.

---

## 1. Outside rules that shape the design

| Rule | What it means for us |
|---|---|
| Fyers, Zerodha and Kotak accept API orders only from a whitelisted static IP. Zerodha and Kotak allow two IPs, changeable about once a week. | One cloud server with a reserved IP. All orders leave from it. Orders cannot be sent from a laptop on home broadband. |
| Delta requires a whitelisted IP for trading keys, and only accepts **IPs located in India**. | The server must be in an Indian region, such as AWS Mumbai. |
| Up to 10 orders per second needs no exchange registration. Above that, the algo must be registered. | We cap ourselves at 8 per second per broker account. Slices and rejected orders count too. |
| Plain market orders are not available. Zerodha rejects them without market protection; Fyers and Kotak convert them to price-protected orders. | Our engine sends limit orders with a price buffer and re-prices them if unfilled. |
| Fyers needs 2FA every trading day and does not support continuous refresh tokens. Zerodha tokens expire every morning. | A morning "connect brokers" screen. No Indian broker trades until its login is green. |
| Fyers blocks a user for the **rest of the day** after breaching the per-minute limit more than 3 times. | Rate limiting is a safety feature. Order updates come from WebSockets, not polling. |
| A third-party platform must be empanelled and hosted on broker infrastructure (Fyers' summary of the rules). Zerodha allows IP sharing only with a spouse, dependent children and dependent parents. | Do not let friends or customers trade through this system without legal advice. |
| Trading hours differ by contract. In the 22 December 2026 files most F&O runs 09:15–15:45, options expiring that day stop at 15:30, and 224 cash-market symbols run to 15:40. | Hours are read from the daily file for each contract. A fixed 15:30 close would be a bug. The file's 15:40 for shares includes the closing auction, which has other order rules, so shares stop at 15:30. |
| TradingView cancels a webhook that takes over 3 seconds, uses only ports 80 and 443, needs 2FA, and documents no retry. | Save the alert first, reply at once, process afterwards. Design for alerts that never arrive. |

### Broker comparison

| | Fyers | Zerodha | Kotak Neo | Delta India |
|---|---|---|---|---|
| Order limits | 10/s, 200/min (Standard) or 500/min (Prime) | 10/s, 400/min, 5,000/day | 10/s, 10,000/day | 20,000 points per 5 min; an order costs 5 |
| Live symbols | 100 (Standard), 5,000 (Prime) | 3,000 × 3 connections | **[verify]** | **[verify]** |
| Expired option history | **Yes**, NSE from Oct 2018, with OI | No | No, active contracts only | **[verify]** |
| Our order reference | Order tag **[verify]** | `tag`, 20 characters | `tag`, undocumented **[verify]** | `client_order_id`, 32 characters |
| Practice environment | **[verify]** | None | **[verify]** | **Yes**, testnet |
| API cost | Standard free; Prime paid **[verify price]** | ₹500/month per key | Free at present | **[verify]** |

**What follows from this table**

- **Fyers Prime is the main data source.** It is the only one of your four brokers confirmed to provide expired option history, which option backtesting depends on. Users report missing days, so every import is checked for gaps.
- **Zerodha is the backup live feed.**
- **Delta is the first real integration**, because its testnet lets us prove the order engine without real money.

---

## 2. Architecture

One Python codebase, run as several small processes. This gives isolation where it matters (a crashed backtest cannot stop order placement) without the overhead of true microservices.

```mermaid
flowchart LR
  TV[TradingView] --> WH[webhook]
  UI[React dashboard] <--> API[api]
  AI[copilot] -->|reads| PG
  FEED[Broker feeds] --> MD[market-data]
  MD --> RD[(Redis: live prices)]
  MD --> PG[(Postgres + TimescaleDB)]
  RD --> ST[strategy-runner]
  WH --> PG
  ST --> RG
  API --> RG{Risk gate}
  PG --> RG
  RG --> Q[(Order queue in Postgres)]
  Q --> W1[worker: Fyers]
  Q --> W2[worker: Zerodha]
  Q --> W3[worker: Kotak]
  Q --> W4[worker: Delta]
  W1 & W2 & W3 & W4 <--> BR[Brokers]
  RD --> RK[risk-monitor]
  RK -->|kill switch| Q
```

**Everything passes through the same risk gate**: dashboard clicks, strategies, TradingView alerts and AI drafts. There is no second path to a broker.

### Containers

Built so far: `postgres`, `api`, `scheduler`, `scanner`, `backtester`, `simulator`, `strategy-runner`, `webhook`, `signal-worker`, `order-worker-paper`, `order-worker-delta`, `order-worker-fyers-live`, `order-worker-delta-live`, `risk-monitor`, `oi-watcher`, `web`, `backup`, `fundamentals`, and a one-time `migrate` step. Fyers market data is split into `feed` for live prices and `collector` for option chains and past candles, so a slow download can never delay live prices. The dashboard and HTTPS server share one container, `web`. The others are added in the phase that needs them.

| Container | Job |
|---|---|
| `web` | React dashboard, HTTPS and routing. The only one open to the internet. |
| `api` | REST and WebSocket for the dashboard |
| `webhook` | Saves TradingView alerts and answers. Separate, so restarting `api` never loses one. |
| `signal-worker` | Turns saved alerts into trades |
| `market-data` | Broker feeds, candles, option-chain snapshots |
| `strategy-runner` | Runs live and paper strategies |
| `order-worker-*` | One per broker, so a Kotak outage cannot delay Zerodha |
| `risk-monitor` | Live P&L, Greeks, limits, kill switch |
| `backtest-worker` | Backtests, with CPU and memory caps |
| `simulator` | Downloads past prices that the option simulator needs, once |
| `oi-watcher` | Tells you when an open interest signal comes. Never orders |
| `fundamentals` | Downloads company figures from Upstox, slowly and each week |
| `scheduler` | Instrument download, reports, backups |
| `copilot` | Answers questions and writes drafts. Looks things up through a read-only database connection |
| `postgres`, `redis` | Storage, live cache |
| `prometheus`, `grafana` | Monitoring and alerts |

All Python containers share one image with different start commands. Docker Compose on one server is enough. Kubernetes would add work without solving a problem you have.

### Technology

| Area | Choice | Why |
|---|---|---|
| API | FastAPI, Pydantic, SQLAlchemy, Alembic | Async, typed, standard |
| Database | Postgres with TimescaleDB, pinned version | Still Postgres, but handles time-series volume |
| Order queue | **Postgres itself** | Order and queue entry are saved in one transaction, so neither exists without the other. Our volume is tiny for Postgres. |
| Live prices | Redis | Fast, and safe to lose |
| Analytics | Polars, NumPy | Fast on large candle sets |
| Frontend | React, TypeScript, Vite, TanStack Query, Lightweight Charts | |
| Money values | `Decimal` / `NUMERIC` only | Floating point causes rounding errors in money |

---

## 3. Placing orders without a miss

No system can guarantee exactly-once delivery to a broker: a request can time out *after* the broker accepted it. The achievable guarantee is: **no order is lost silently, none is duplicated by a blind retry, and any uncertainty is detected and resolved.**

### Order states

```
CREATED -> RISK_APPROVED -> SUBMITTING -> OPEN -> PARTIAL -> FILLED
        -> RISK_REJECTED        |           |-> CANCELLED / REJECTED
        -> EXPIRED              v
                             UNKNOWN -> resolved by the worker
```

### The rules

1. **Save before acting.** The order is in Postgres before anything is sent.
2. **Deduplicate at entry.** A unique key per signal means the same alert received twice creates one order.
3. **One active worker per broker account**, enforced by a database lock. This keeps orders in sequence and rate limits accurate.
4. **Mark `SUBMITTING` before calling the broker**, with our reference in the tag.
5. **On timeout or crash, never resend blindly.** The order becomes `UNKNOWN`. The worker searches the broker's order book for our reference, then either links it or, once absence is confirmed, allows a retry. If it stays unclear, trading on that account pauses and you are alerted.
6. **Every signal has an expiry.** An entry delayed by two minutes may be a bad trade. Expired entries are dropped and reported. Exits do not expire; they escalate.
7. **Reconcile constantly**: every 30–60 seconds in market hours, on every worker start, and at end of day. The broker's record always wins.

### Multi-leg option orders

- **Entry:** buy hedge legs first, then sell. You are never briefly naked short, and margin is lower.
- **Exit:** the reverse; close shorts first.
- **Unfilled leg:** re-price a set number of times, up to a maximum slippage.
- **Still incomplete:** follow the strategy's chosen policy, either *complete at any price within limit* or *unwind everything*. Never leave a broken spread unattended.
- **Large orders** are split below the exchange freeze quantity.

### Multiple brokers

One signal becomes one independent order group per account, sized by fixed lots, by capital share or by risk percentage. One broker failing does not block the others; the dashboard shows the mismatch and offers to fix it.

### What was built, and what was not

- **The queue is a Postgres table**, not Redis. Saving the order and queueing it are then one step, so neither can happen without the other.
- **Reconciling is done by each account's own worker**, not by a separate container. The worker holds the account's lock, so nothing else can change the account while it compares. A lost order is looked up for 30 seconds before it counts as never having arrived.
- **A difference must be seen twice** before it pauses an account, because brokers can take seconds to show a new position. You then choose when to take over the broker's record.
- **Market orders are sent as limit orders** that cancel at once if not filled. They start at the current price and move up to the slippage limit, over at most 5 tries. Exits never give up: they widen, and warn you after 60 seconds.
- **Each position belongs to a trade**, so two strategies can hold opposite sides of one contract.
- **Accounts for real money** start switched off, with at most 1 lot per order, and need their name typed to switch on. They open nothing until their positions have been compared with the broker's.
- **Paper trading fills at the live order book**, only up to the size on offer, and charges real fees and taxes. Indian margin is an estimate, and so is Indian expiry settlement.
- **Checked by killing it:** on Delta's live prices, two rounds of 25 paper trades each, with the worker killed three times and the database restarted once per round. Every order was filled exactly once.
- **Still open:** orders on Delta's real testnet, which needs your demo API key and an Indian IP address. NSE's largest order sizes come from Kotak's contract file, and larger orders are split.

### TradingView alerts

Built. How it compares with other products is in the [competitor analysis](COMPETITOR_ANALYSIS.md#tradingview-alerts-in-detail).

- **Each signal has a secret address** that you can replace, and by default only TradingView's four published IP addresses may use it. Broker logins never go in an alert.
- **Save, answer, then act.** `webhook` only saves, so it answers in time and nothing is lost while other parts restart. Two copies run, so one can fail. While the database is away, alerts are held for up to 2 minutes and saved when it is back.
- **Checked by killing it** on Delta's live prices: 16 alerts turned a paper account long, short and flat while processes and the database were killed 12 times, and each was carried out exactly once. In a second test each receiver and the database were killed while 42 alerts arrived, and all 42 were saved.
- **What is left:** if the whole server or its internet connection is down, an alert is lost, because TradingView does not document sending it again. The next alert puts the side right, and your stops and daily closing time limit the damage.
- **An alert states the side of the chart**, long, short or flat. The next alert corrects a missed one. Alerts can also name contracts to buy and sell.
- **Each side trades what you choose:** a share, the nearest future, an option, or a saved option strategy, which then runs by the same rules as in its backtest.
- **One alert, several accounts,** each sized by lots, by share of capital or by risk. One account failing does not hold up the others.
- **Close first, then open.** The new side is opened only once the old one is confirmed closed.
- **Repeated, late and swapped alerts** are recognised. An old alert may close but never open.
- **The same queue, risk checks and kill switch** as every other order.

---

## 4. Market data and the 3-minute cycle

**Process live, save on a schedule.** Stops and risk checks react to each tick. Waiting three minutes to notice a stop was hit would be dangerous.

| Data | Processed | Saved |
|---|---|---|
| Ticks | Instantly, in memory | Not by default; optional for a short symbol list |
| 1-minute candles | As they close | Every minute |
| **3-minute candles** | Built from 1-minute | **Every 3 minutes** |
| **Option chain: price, OI, IV, Greeks** | Live | **Every 3 minutes** |
| **Positions, P&L, margin, risk** | Live | **Every 3 minutes** |
| Orders and fills | Instantly | Instantly |

I recommend keeping 1-minute candles as well as 3-minute. You can build 3, 5 or 15 minutes from 1, but never the reverse, and backtests need the detail. At 2,000 instruments this is roughly 750,000–800,000 rows per trading day, comfortable for TimescaleDB with compression.

- **Gap repair:** missing minutes after a disconnect are backfilled from the broker, and candles record whether they were live or repaired.
- **Stale-price guard:** if prices stop updating, new entries on that symbol are blocked.
- **Start recording early.** Data you did not record may be impossible to get later.

### Main tables

| Group | Tables |
|---|---|
| Accounts | `users`, `broker_accounts`, `broker_sessions` |
| Instruments | `instruments`, `broker_symbols`, `contract_specs`, `trading_calendar` |
| Market data | `candles_1m`, `candles_3m`, `option_snapshots`, `live_quotes` |
| Strategies | `strategies`, `strategy_versions`, `strategy_runs`, `signals` |
| Orders | `order_groups`, `orders`, `order_events`, `fills`, `positions` |
| Risk | `risk_limits`, `risk_snapshots`, `halts` (kill switch); check results are saved with each order |
| Backtests | `backtest_runs`, `backtest_trades`, `backtest_metrics` |
| Simulator | `simulator_loads`, `simulations` |
| Open interest | `oi_watches`; the signal behind a trade is saved with its day |
| Company figures | `company_facts` (a new row for each change, so the past stays as it was known), `company_checks`, `company_link` |
| Other | `webhook_events`, `charge_rates`, `copilot_chats`, `copilot_questions`, `copilot_drafts`, `audit_log` |

Two details prevent expensive bugs:

- **One internal instrument ID** maps to all four brokers' symbols, refreshed daily. If a mapping is missing or ambiguous, trading in that instrument is blocked.
- **Lot sizes, expiry days and charges carry start and end dates.** Nifty's lot size went from 75 to 65 in January 2026. A backtest of 2025 must use 75.

---

## 5. Stock scanner

Finds the stocks that match your technical rules, across the whole market, after every 3-minute save.

### Filters

| Group | Examples |
|---|---|
| Price | Change %, gap up/down, near 52-week high/low, above/below previous day high/low |
| Trend | SMA/EMA position and crossover, Supertrend, ADX, Ichimoku |
| Momentum | RSI, MACD, Stochastic, rate of change, strength versus Nifty |
| Volatility | ATR, Bollinger squeeze and breakout, narrow range (NR4, NR7) |
| Volume | Volume versus its average, VWAP position and cross, volume spike |
| Intraday | Opening-range breakout, first-candle rules, day range position |
| Patterns | Engulfing, hammer, doji, inside bar |
| F&O | OI build-up (long, short, covering, unwinding), put/call ratio, IV rank |

Filters combine with AND, OR and NOT, and can **mix timeframes**: "daily close above the 200-day average AND 15-minute RSI crosses above 60 AND volume above twice its 20-day average".

### How it works

- **Lists to scan:** Nifty 50, Nifty 500, F&O stocks, all NSE, a sector, or your own watchlist.
- **Closed candles only** by default. A forming candle can show a signal and then lose it; you can turn on early signals, clearly labelled.
- **Shows why:** each result lists the actual value for every rule.
- **Alerts** on the dashboard and Telegram, only when a stock *newly* matches.
- **Scan to trade:** a scan can feed a strategy. Orders still go through the risk gate.
- **Scan history test:** "over the last 2 years, what happened 1, 5 and 20 days after this scan matched?" Few retail scanners answer this, and it separates useful scans from good-looking ones.
- **AI help:** type the idea in plain English and get filters you can check and edit.

### What must be right

- **Splits and bonuses** must be adjusted in historical prices. Otherwise a 1:5 split looks like an 80% crash and triggers false signals.
- **Delisted stocks** stay in the history test. Leaving them out makes results look better than they were.
- **Enough history** before an indicator is used. A 200-day average needs 200 days; until then the stock shows "not enough data", not a wrong value.
- **One indicator library** is shared by scanner, strategies, backtests and charts, so RSI has the same value everywhere.
- **Speed target:** all NSE equities scanned within 10 seconds of each candle closing.

Scanning every NSE stock on intraday bars needs a feed for about 3,600 equities. That fits Fyers Prime (5,000 symbols) or Zerodha (3 connections of 3,000), not Fyers Standard (100). Daily and weekly scans work on either plan, because quotes for the whole market take only about 75 requests.

### What was built, and what was not

- **Source of daily prices:** Fyers quotes and history. NSE publishes better daily files, but its website terms prohibit automated downloads, so the system does not use them.
- **Left for later:** the F&O filters, sector and index lists, scan to trade (Phase 3 onwards) and AI help (Phase 8).
- **Delisted stocks:** shares are kept from the day you start collecting. Earlier ones are missing, and the dashboard says so next to every past result.
- **Speed:** on 3,600 simulated shares, a daily scan took about 1 second. A scan over five timeframes took 2 seconds once past prices were loaded, which happens before the market opens.
- **Company figures and scores:** added in December 2026, after a [comparison of stock scanners](COMPETITOR_ANALYSIS.md#stock-scanners-in-detail). 25 figures and four scores can be mixed with price rules. On 2,200 simulated shares with two years of figures, the slowest ready-made scan took about 6 seconds.
- **Not tried with a real Upstox token.** The download follows the documented replies. Without a valid token, only the refusal could be checked against the real service.
- **Still open:** comparing values with TradingView for 20 stocks, which needs a real Fyers login.

---

## 6. Strategies and backtesting

**The same strategy code runs in backtest, paper and live.** Only the data source and the broker connection change. Separate code for each is a common reason live results differ from backtests.

Two ways to define a strategy:

1. **Option builder (no code):** legs by strike rule (ATM ± n, delta, premium), expiry rule, entry and exit times, per-leg and overall stops, trailing, re-entry. Covers straddles, strangles, spreads, condors, butterflies and calendars.
2. **Python class** for anything else.

### Backtest realism

- Slippage scales with premium and liquidity. No fill if the contract did not trade.
- Full charges: brokerage, STT, exchange fees, GST, stamp duty, at the rates valid on that date.
- Signals act on the *next* candle, never the one that created them.
- Estimated margin is tracked, so results show return on capital actually needed.
- Days with missing data are reported and excluded, not silently filled.
- Lot sizes before December 2026 must be imported. The instrument master records changes only from its first run.

### Report

- **Returns:** net P&L, CAGR, return on margin, monthly heatmap
- **Risk:** maximum drawdown and recovery time, Sharpe, Sortino, Calmar, worst day
- **Trades:** win rate, expectancy, profit factor, P&L by weekday, days to expiry and volatility
- **Costs:** gross versus net, and P&L if slippage doubles
- **Trustworthiness:** unseen-data results, walk-forward, parameter sensitivity, Monte Carlo range, and number of variations tried

The last group matters most. Try 500 combinations and one will look brilliant by luck.

### Built in Phase 4

All of the above, except the Python class, results by volatility and the steps in "Path to real money".

- **Crypto works without a login.** Delta gives minute prices of every expired BTC and ETH option since early 2024. India uses Fyers' expired contract data.
- **Prices:** Delta's mark price, because many of its options rarely trade. On the live order books of 22 December 2026, it was within 0.1% of the middle between buyers and sellers, and the usual gap was 0.3% to 0.8% on each side. Slippage of 1% covers that.
- **Dated terms:** lot sizes, transaction tax and exchange charges change on the days the exchanges announced. The sources are in `backend/trading/backtest/terms.py`.
- **Checked** against results worked out by hand, and against a separate short calculation of 31 real days of a BTC short straddle, which gave the same result every day.
- **Returns do not compound,** because the number of lots is fixed. The report shows a yearly rate instead of CAGR.
- **One trade for each monthly expiry** (`MonthlyCycle`), added later for the Batman. The backtest and live trading share the rule that picks the month. These options trade rarely, so a strike whose delta is more than 0.03 off is refused. A day without a trade keeps the last price, and the report counts such days: leaving the trade out would use knowledge of the future.
- **Still to do:** the AlgoTest comparison, the Python class, indicator entries and share options.

### Built after Phase 4: the option simulator

A past option chain with a clock, for practising by hand. The code is in `backend/trading/simulator`.

- **The page never causes a download by itself.** The `api` answers only from saved prices. If some are missing, it queues one download for the `simulator` container, and the page asks again only until that is done. The same request is never queued twice, and a failed one waits for you.
- **The time of day is not part of what is downloaded.** So moving the clock within a day needs nothing new.
- **Recorded chains come first.** They have open interest and need no login. A day that was recorded only in part is used only if the whole day cannot be downloaded.
- **Replaced expiries are left out.** When NSE moved from Thursday to Tuesday in September 2025, contracts that were already listed moved too, and a broker's list can hold both days. Nifty's 31 December 2026 then hid the real 29 December, in the simulator and in backtests of the monthly expiry. `backtest/expiries.py` drops a day only if the one that took its place is also listed, so holidays and later rule changes are safe. Before September 2025 only Nifty is checked, because the other indices changed their day several times.
- **No look-ahead:** a minute counts only once it is over, and the choice of strikes shown does not tell which way the price will go.
- **One set of sums.** Charges, settlement and margin are those of the backtest and the order engine. Indian margins follow the scenarios of NSE Clearing (`orders/margin.py`) and are tested against its file. Strategies and alerts still choose their size with the older, higher rates. Greeks are checked against how the price really changes, and the chance of profit against 400,000 random outcomes.

Fixed with it: tests on past prices asked the broker again on every run for days without trading and for lists of contracts that had not expired. These answers are now kept for 6 hours, and for good once they are final. Running strategies shared no price calls, so each one added about 20 a minute. They now share them.

### Watching open trades with the live feed

Asking Fyers for the prices of open trades every few seconds could use up the Standard plan's calls before the day was over, and then stops were not watched. Now the risk monitor, running strategies and the strategy lab name what they watch in `live_quotes`, `feed` streams it and writes its price there twice a second, and nobody has to ask.

A price from the feed is used only when it is sure:

- **The feed is alive.** It must have received something in the last 5 seconds. The indices trade every second.
- **The contract is alive.** If the feed has not mentioned it for a minute, one ordinary call checks it. If the two differ, the feed's price is not used until it moves again.
- **It is from this connection.** After a break, a price counts only once the feed has sent it again.

In every other case Fyers is asked, as before. Open trades take up to half of the plan's symbols, before the watchlist. The last 500 calls of a day on the Standard plan (10,000 on Prime) are kept for open trades and orders, so option chains and market scans stop first.

### Built after Phase 4: running on paper

`strategy-runner` trades saved strategies by themselves on paper accounts.

- **One set of rules.** Strikes, expiries, stops, trailing, re-entries and exits are decided by `backend/trading/backtest/rules.py` for the backtest and the live version alike.
- **Nothing is remembered outside Postgres.** Each decision and its order request are saved together, and a day can only be entered once per strategy, so a crash at any point neither loses nor repeats an order.
- **Orders go through the normal queue** and its risk checks. One leg can be closed or opened again without touching the others.
- **The next day** the backtest is run for the same day and stored beside the paper result.
- **Real accounts** need a clear yes when a strategy is started. Follow "Path to real money".

### Built after Phase 4: open interest

One rule reads open interest, in `backend/trading/oi/signal.py`. The page, the alert, the backtest, paper and live trading, and the co-pilot all call it, so they cannot disagree.

| Step | How it works |
|---|---|
| Data | Every 3 minutes: Nifty, Bank Nifty, Fin Nifty, Midcap Nifty and Sensex from the chains that `collector` records, or from Fyers for other days. BTC and ETH from Delta, for any day since December 2024 |
| Score, −100 to 100 | New open interest of the last 15 minutes (35), of the day (20), a broken wall (20), and the price (25). Puts written faster than calls count up |
| Conditions | Score reached, writers agree, price agrees, the premium is not melting, and room before the next wall. "OI wall break" also needs the wall to break now, with its writers leaving |
| Trade | At most one a day, between 09:45 and 14:00, closed by 15:15 |
| Risk | Stop at 25% of the premium, trailing, and target at 60%. The size comes from your limit for one trade |
| Strategies | "OI wall break", "OI wall break, spread" and "OI flow", under **Backtests** |

A fourth, "OI puts minus calls, with RSI", has conditions of its own, in `backend/trading/oi/gap.py`. It buys a call when puts minus calls within 5 strikes of the money grew by 2% of their open interest in 15 minutes, is up since the open, and RSI(14) on 3-minute prices has just crossed above 55 but not 75. A put is the mirror image. Every value can be changed in the strategy editor. The stop is 25% and the target 60%, without a trail.

**It lost money on real data.** BTC and ETH, 23 August to 20 December 2026, with the usual values, fees and 1% slippage on each order: 209 trades, 25% won, on average −8.8% of the premium (standard error 3.5%). Both halves and both coins lost. The price went the right way after 44% to 54% of the signals, so it did not foresee the direction. Eight small changes of the values lost too, in the version that is run from the command line. Prices were looked at every 3 minutes, while the app's own backtest uses every minute. It has not been tested on Indian indices.

- **No looking ahead.** Each moment is worked out from what was known then. A test changes later figures and checks that no earlier signal moves.
- **Candles come from real minutes only** (`oi/candles.py`): `candles_1m` and downloaded history for India, and Delta for crypto. The recorded chains hold one price every three minutes, so they give a line and never candles. Delta also answers for minutes that are still to come, and those are left out. The signal does not use the candles.
- **Missing figures mean no trade.** Old open interest stops the signal instead of being used again.
- **Put-call ratio, max pain and gamma exposure are shown and not used,** because nothing we found shows that they help.

**Tested on real data:** still running on BTC and ETH for 2026.

**Next steps, in this order:**

1. Log in to Fyers every trading day before 09:15. The chains are then recorded, which cannot be done afterwards.
2. With Fyers Prime, backtest the three strategies on Nifty over at least two years. Look at the last 30% first, and at the result after costs.
3. If one is still positive there, run it on paper for two months or 30 trades, whichever is later.
4. If paper agrees with the test, trade 1 lot. Raise the size only as far as **Your monthly goal** allows for the falls it shows.
5. If none is positive, do not trade them. Change one idea at a time in the strategy editor and test it on days it has not seen.

Not built: shares, volume beside open interest, and open interest of futures.

### Path to real money

`Backtest -> Paper -> Live at minimum size -> Scaled up`

Each step is your decision: the system asks before real money is used, but does not check that you have been through the earlier steps. The day after each trade, it is compared with a backtest of the same day.

---

## 7. Money and risk management

### Before each order

Kill switch off, broker logged in, price fresh, within price band, lot size valid, margin available, position and exposure within limits, order rate within limits, not a duplicate.

Orders that reduce risk skip the exposure and loss limits, so a limit can never trap you in a position.

### Starting limits (you set the final numbers)

| Limit | Suggested start |
|---|---|
| Risk per trade | 1% of capital |
| Daily loss per strategy | 2% |
| Daily loss for the account | 3%: stop new entries |
| Drawdown from peak | 10%: halve sizes; 15%: stop and review |
| Margin used | 60% maximum |
| Naked short options | Off by default |
| Crypto | Its own capital pool and limits |

**Built in Phase 3:** all of these, plus a limit on new trades per minute. A trade whose loss has no limit is refused unless it has a stop loss. The risk monitor enforces the stop for the whole trade, and a stop can only be moved closer.

### Live risk screen

**Built:** everything below, under **Risk** in the menu, with the main figures saved every 3 minutes. The code is in `backend/trading/risk`.

- P&L by account, strategy and underlying, after charges
- Net delta, gamma, theta and vega
- **Stress grid:** P&L if the market moves ±1, 2, 3, 5% and volatility rises or falls
- Margin used and buffer, by broker
- Value at Risk, shown beside the stress grid because VaR understates losses for short options
- Concentration by symbol, expiry and broker

### Kill switch

1. Stop new entries
2. Cancel open entry orders
3. Close all positions, hedges last

The dashboard can stop one account or all of them, and Telegram stops all of them. The daily loss limit stops one strategy by itself. Trading can only be resumed from the dashboard, and a daily loss stop only ends at midnight.

### If the server itself fails

Stops held only in our memory die with the server. So Indian positions also get stop-loss orders at the broker where supported, and Delta uses its heartbeat feature, which can cancel open orders if we go silent. An outside monitor alerts you, and you keep the brokers' mobile apps ready.

**Built:** a stop-loss order at the broker for trades placed by hand in which every leg is bought (`orders/stops.py`). Delta's heartbeat is switched off while one waits, because it would cancel that order too when the server dies. Spreads, strategies and alerts still rely on the stop that this system watches.

**Built:** intraday trades (`orders/intraday.py`). The choice belongs to the trade, so its entry, exit and stop order all use the same product. They are closed five minutes before the broker does it, and nothing is sent for them after the broker's time or once the broker no longer shows them as intraday.

---

## 8. AI co-pilot

**The AI may read, explain and draft. It may not trade.**

| Where | What it does |
|---|---|
| Dashboard | Morning brief; "why am I down today?" |
| Strategy builder | Turns plain English into a strategy definition you review |
| Backtests | Explains results, flags overfitting, suggests the next test |
| Risk | Explains your largest exposure and drafts a hedge |
| Orders | Explains rejections; turns "sell a 1% wide Nifty condor" into a draft |
| Stock analysis | Summarises the technical picture and option open interest. News is not built: it needs a source |
| Journal | Finds patterns in your past trades |

**Built first: the strategy lab.** You describe a strategy or paste a script. The AI writes Python, which runs in a sealed container, is checked and corrected, and is then shown with its rules in plain words. You test it, change its inputs, let the system look for better ones, and put it to work yourself.

```mermaid
flowchart LR
  You -->|words or a script| Writer[ai-writer]
  Writer <-->|text only| AI[Claude API]
  Writer -->|code| Box[sandbox: no network, no keys]
  Lab[lab: tests and searches] -->|prices| Box
  Box -->|wanted position| Lab
  Runner[lab-runner] -->|finished bars| Live[sandbox-live]
  Live -->|wanted position| Runner
  Runner -->|the same queue as TradingView alerts| Risk[risk checks, orders]
```

- The code only says what it wants to hold. Fills, costs, stops, sizes and limits are decided outside it.
- In the lab, the AI sees your words, the code and test summaries. It never sees keys, balances or orders.
- Real money needs a finished test of exactly the same version, symbol and inputs, and a strategy that uses later prices is refused.

**Built second: the co-pilot.** A panel on every page answers questions and prepares drafts. It only starts after you agree to what is sent.

```mermaid
flowchart LR
  You -->|question| Queue[(copilot_questions)] --> Copilot[copilot]
  Copilot <-->|question, results| AI[Claude API]
  Copilot -->|19 fixed functions, read-only| DB[(Postgres)]
  Copilot -->|answer, with its figures checked| You
  Copilot -->|draft| Form[order form or scanner]
  Form -->|your click| Risk[risk checks, orders]
```

- Questions wait in Postgres, so a restart answers them again. A question can be stopped.
- Between questions only the text of earlier answers is sent. Figures are looked up again, so an old price is never reused.
- Input, output and cached tokens all count towards a daily limit.

**Guardrails**

- It works through a fixed list of functions, not raw database access, and Postgres refuses any change on that connection.
- Figures come from our calculations, never from the model's own arithmetic. Each figure in an answer is searched in the looked-up data, sent back once if it is missing, and then marked for you.
- Drafts need your click, then pass the normal risk gate. The order remembers which draft it came from.
- It cannot change risk limits or turn off the kill switch.
- Names, broker messages and alert texts are treated as untrusted, since they could contain hidden instructions. Even an AI that follows them has nothing to trade with.
- If the AI service is down, trading is unaffected.

---

## 9. Dashboard

| Page | Contents |
|---|---|
| Overview | Total P&L, margin, broker status, alerts, kill switch |
| Connect | Morning login for each broker |
| Trade | Option chain, multi-leg builder, payoff chart, multi-account order |
| Positions and orders | All brokers together, with a full timeline per order |
| Strategies | Start, stop, mode, allocation, live versus expected |
| Backtests | Run, compare, reports |
| Simulator | Past option chains minute by minute, positions, payoff, Greeks (section 6) |
| Scanner | Build, save and run scans; live matches; history test (section 5) |
| Risk | Everything in section 7 |
| Analysis | Charts, OI build-up, volatility rank |
| Webhooks | Each alert and what happened to it |
| Settings and health | Limits, accounts, data gaps, system status |

Fundamental data (earnings, ratios) comes from Upstox or a file and is used by the scanner. See section 5.

---

## 10. Security and operations

- Broker keys encrypted in the database, with the master key held outside it. Never in git or logs.
- Dashboard login with 2FA, ideally reachable only over a VPN. Only the webhook address needs to be public.
- Withdrawal permission never enabled on a Delta key.
- Append-only audit log of who or what did each action.
- Continuous database backup to separate storage, with a **monthly restore test**.
- No deployments between 09:00 and 16:00 IST. Crypto runs 24/7, so workers must restart cleanly at any time.
- Starting server: 4 vCPU, 16 GB RAM, 200 GB SSD, reserved IP, Mumbai. Run heavy backtests after hours or on a second machine.

### Tests that matter most

- Kill a worker mid-order: no duplicate, no loss
- Broker times out after accepting the order
- Same alert sent 10 times: one order
- Leg 3 of 4 rejected
- Price feed freezes with positions open
- Database restarts in market hours

---

## 11. Build order

Each phase ends with something usable and a test it must pass. The dashboard grows with every phase.

| # | Phase | Delivers | Done when |
|---|---|---|---|
| 0 | **Accounts and checks** | Server, static IP whitelisted, API apps created, every **[verify]** item tested with small scripts | Each broker logs in from the server |
| 1 | **Foundation (built)** | Docker setup, database, login, instrument master, CI | One command starts everything; one symbol maps to all brokers |
| 2 | **Market data (Fyers built, live test pending)** | Live feed, 1- and 3-minute candles, option-chain snapshots, history import, **daily database backup** | 5 trading days with no unexplained gaps; a backup restores |
| 2b | **Stock scanner (built, TradingView check pending)** | Section 5, with the shared indicator library | Values match TradingView for 20 stocks; full scan within 10 seconds |
| 3 | **Order engine (built, real testnet orders pending)** | Order states, queue, risk gate, kill switch, paper broker, Delta testnet | All failure tests in section 10 pass |
| 4 | **Backtesting and automatic runs (built, comparisons pending)** | Expired option history, option builder, engine, charges, reports | 10 strategies agree with AlgoTest, with every difference explained; paper and backtest agree for the same day |
| 5 | **First live broker (code built, nothing real tested)** | Fyers live at 1 lot, reconciliation, live risk screen | 20 trading days with zero unexplained differences |
| 6 | **TradingView and multi-broker (built, nothing real tested)** | Webhooks, Zerodha, Kotak, Delta live, order fan-out | One alert places correctly in all accounts |
| 7 | **Risk and analysis (risk reports and open interest built)** | Stress grid, daily reports, OI and volatility analysis | Daily report matches broker statements |
| 8 | **AI co-pilot (built)** | Section 8 | Cannot place an order in any test |
| 9 | **Hardening** | Disaster recovery, monitoring, scaling size up | Full restore on a new server succeeds |

**Why this order:** data recording starts early because lost days may not come back, and backups start with it. The scanner comes next because it needs only market data and is useful before any order is placed. The order engine is proven on paper and testnet before real money. AI comes late because it needs real data and working functions to be useful.

### Folders

```
compose.yaml      every container
backend/
  trading/        built: core, auth, instruments, api, scheduler, cli
                  market_data, fyers, indicators, scanner, orders, backtest,
                  simulator, autorun, signals, brokers, lab, sandbox, copilot, oi
                  next:  monitoring, volatility analysis
  migrations/     database changes
  tests/
frontend/         React dashboard and web server
deploy/           setup scripts
docs/
```

---

## 12. Decisions needed from you

1. **Who will use it?** Only you, immediate family, or others? The plan assumes the first two.
2. **Capital and limits.** Confirm or change the table in section 7.
3. **Fyers Prime.** Willing to subscribe? Without it, option backtesting needs another paid data source.
4. **First strategy.** One real strategy you know well, to use as the test case in Phases 3 to 5.

## 13. Main risks

| Risk | Response |
|---|---|
| The strategy has no real edge | Unseen-data testing, paper stage, minimum size first. Good software cannot fix this. |
| Historical option data has holes | Gap report on import; exclude bad days; second provider if needed |
| Broker changes its API or limits | Each broker isolated behind one interface; daily self-test before open |
| Rules change again | Limits are settings, not code; review exchange circulars monthly |
| Building everything at once | Follow the phases; do not start one before the previous passes |

---

## Sources

- [Fyers: SEBI retail algo rules](https://support.fyers.in/portal/en/kb/articles/what-are-the-new-sebi-rules-for-retail-algo-trading-from-april-01-2026)
- [Fyers: plans and limits](https://fyers.in/api-docs/v3/getting-started/plans-and-limits/)
- [Fyers: expired F&O data](https://fyers.in/api-docs/v3/api/market-data/expired-fo-data/get-expired-fo-data/)
- [Fyers community: missing days in expired data](https://fyers.in/community/t/expired-f-o-data-api-nifty-history-missing-before-expiry-date-changes-whole-days-missing-prime/25531)
- [Zerodha: Kite Connect FAQ](https://support.zerodha.com/category/trading-and-markets/general-kite/kite-api/articles/kite-connect-api-faqs)
- [Zerodha: rate limits](https://kite.trade/docs/connect/v3/exceptions/), [orders](https://kite.trade/docs/connect/v3/orders/), [WebSocket](https://kite.trade/docs/connect/v3/websocket/)
- [Zerodha: no expired option history](https://kite.trade/forum/discussion/14374/how-to-fetch-candlestick-data-for-expired-options)
- [Zerodha: overview of the NSE retail algo circular](https://zerodha.com/z-connect/general/a-comprehensive-overview-of-nses-circular-on-the-new-retail-algo-trading-framework)
- [Kotak Neo API docs](https://github.com/Kotak-Neo/Kotak-Neo) and [product page](https://www.kotakneo.com/platform/kotak-neo-trade-api/)
- [Delta Exchange India API docs](https://docs.delta.exchange/)
- [TradingView: about webhooks](https://www.tradingview.com/support/solutions/43000529348-about-webhooks/)
- [Nifty lot size history](https://navia.co.in/blog/option-lot-size-by-index-nifty-65-bank-nifty-30-sensex-20-to-25/)
- [TimescaleDB releases](https://github.com/timescale/timescaledb/releases)
