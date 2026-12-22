# Trading System: Implementation Plan

Brokers: Fyers, Zerodha, Kotak Neo, Delta Exchange India.
Stack: Python, React, Postgres, Docker.
External facts were checked on 22 December 2026. Items marked **[verify]** could not be confirmed and are Phase 0 tasks.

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
  AI[copilot] --> API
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
  RC[reconciler] <--> BR
  RC --> PG
  RD --> RK[risk-monitor]
  RK -->|kill switch| Q
```

**Everything passes through the same risk gate**: dashboard clicks, strategies, TradingView alerts and AI drafts. There is no second path to a broker.

### Containers

| Container | Job |
|---|---|
| `caddy` | HTTPS and routing. The only one open to the internet. |
| `web` | React dashboard |
| `api` | REST and WebSocket for the dashboard |
| `webhook` | Receives TradingView alerts. Separate, so restarting `api` never loses one. |
| `market-data` | Broker feeds, candles, option-chain snapshots |
| `strategy-runner` | Runs live and paper strategies |
| `order-worker-*` | One per broker, so a Kotak outage cannot delay Zerodha |
| `reconciler` | Compares our records with each broker's |
| `risk-monitor` | Live P&L, Greeks, limits, kill switch |
| `backtest-worker` | Backtests, with CPU and memory caps |
| `scheduler` | Instrument download, reports, backups |
| `copilot` | AI assistant; holds no broker credentials |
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
                             UNKNOWN -> resolved by reconciler
```

### The rules

1. **Save before acting.** The order is in Postgres before anything is sent.
2. **Deduplicate at entry.** A unique key per signal means the same alert received twice creates one order.
3. **One active worker per broker account**, enforced by a database lock. This keeps orders in sequence and rate limits accurate.
4. **Mark `SUBMITTING` before calling the broker**, with our reference in the tag.
5. **On timeout or crash, never resend blindly.** The order becomes `UNKNOWN`. The reconciler searches the broker's order book for our reference, then either links it or, once absence is confirmed, allows a retry. If it stays unclear, trading on that account pauses and you are alerted.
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

### TradingView alerts

- A per-strategy secret token in the URL that you can revoke, plus an allowlist of TradingView's four published IPs. Broker credentials never go in an alert.
- Save raw alert, reply, then process.
- **Alerts state the target position, not just "buy".** With "be long 2 lots", the next alert corrects a missed one. With "buy 2 lots", a missed alert leaves you wrong indefinitely.
- An alert can name a multi-leg template, for example "open iron condor, Nifty, weekly".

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

I recommend keeping 1-minute candles as well as 3-minute. You can build 3, 5 or 15 minutes from 1, but never the reverse, and backtests need the detail. At 2,000 instruments this is about 750,000 rows per trading day, comfortable for TimescaleDB with compression.

- **Gap repair:** missing minutes after a disconnect are backfilled from the broker, and candles record whether they were live or repaired.
- **Stale-price guard:** if prices stop updating, new entries on that symbol are blocked.
- **Start recording early.** Data you did not record may be impossible to get later.

### Main tables

| Group | Tables |
|---|---|
| Accounts | `users`, `broker_accounts`, `broker_sessions` |
| Instruments | `instruments`, `broker_symbols`, `contract_specs`, `trading_calendar` |
| Market data | `candles_1m`, `candles_3m`, `option_chain_snapshots` |
| Strategies | `strategies`, `strategy_versions`, `strategy_runs`, `signals` |
| Orders | `order_groups`, `orders`, `order_events`, `fills`, `positions` |
| Risk | `risk_limits`, `risk_checks`, `risk_snapshots`, `kill_switch_events` |
| Backtests | `backtest_runs`, `backtest_trades`, `backtest_metrics` |
| Other | `webhook_events`, `charge_rates`, `copilot_actions`, `audit_log` |

Two details prevent expensive bugs:

- **One internal instrument ID** maps to all four brokers' symbols, refreshed daily. If a mapping is missing or ambiguous, trading in that instrument is blocked.
- **Lot sizes, expiry days and charges carry start and end dates.** Nifty's lot size went from 75 to 65 in January 2026. A backtest of 2025 must use 75.

---

## 5. Strategies and backtesting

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

### Report

- **Returns:** net P&L, CAGR, return on margin, monthly heatmap
- **Risk:** maximum drawdown and recovery time, Sharpe, Sortino, Calmar, worst day
- **Trades:** win rate, expectancy, profit factor, P&L by weekday, days to expiry and volatility
- **Costs:** gross versus net, and P&L if slippage doubles
- **Trustworthiness:** unseen-data results, walk-forward, parameter sensitivity, Monte Carlo range, and number of variations tried

The last group matters most. Try 500 combinations and one will look brilliant by luck.

### Path to real money

`Backtest -> Paper -> Live at minimum size -> Scaled up`

The system enforces each step. After going live, a daily report compares actual fills with what the backtest predicts for the same day.

---

## 6. Money and risk management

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

### Live risk screen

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

Available per strategy, per account and globally, from the dashboard and by Telegram.

### If the server itself fails

Stops held only in our memory die with the server. So Indian positions also get stop-loss orders at the broker where supported, and Delta uses its heartbeat feature, which can cancel open orders if we go silent. An outside monitor alerts you, and you keep the brokers' mobile apps ready.

---

## 7. AI co-pilot

**The AI may read, explain and draft. It may not trade.**

| Where | What it does |
|---|---|
| Dashboard | Morning brief; "why am I down today?" |
| Strategy builder | Turns plain English into a strategy definition you review |
| Backtests | Explains results, flags overfitting, suggests the next test |
| Risk | Explains your largest exposure and drafts a hedge |
| Orders | Explains rejections; turns "sell a 1% wide Nifty condor" into a draft |
| Stock analysis | Summarises technicals, OI and news for a symbol |
| Journal | Finds patterns in your past trades |

**Guardrails**

- It works through a fixed list of functions, not raw database access.
- Figures come from our calculations, never from the model's own arithmetic.
- Drafts need your click, then pass the normal risk gate.
- It cannot change risk limits or turn off the kill switch.
- News text is treated as untrusted, since it could contain hidden instructions.
- If the AI service is down, trading is unaffected.

---

## 8. Dashboard

| Page | Contents |
|---|---|
| Overview | Total P&L, margin, broker status, alerts, kill switch |
| Connect | Morning login for each broker |
| Trade | Option chain, multi-leg builder, payoff chart, multi-account order |
| Positions and orders | All brokers together, with a full timeline per order |
| Strategies | Start, stop, mode, allocation, live versus expected |
| Backtests | Run, compare, reports |
| Risk | Everything in section 6 |
| Analysis | Screener, charts, OI build-up, volatility rank |
| Webhooks | Each alert and what happened to it |
| Settings and health | Limits, accounts, data gaps, system status |

Fundamental data (earnings, ratios) is not part of the broker features reviewed here, so it would need a separate provider. Analysis starts with price, volume, OI and volatility.

---

## 9. Security and operations

- Broker keys encrypted in the database, with the master key held outside it. Never in git or logs.
- Dashboard login with 2FA, ideally reachable only over a VPN. Only the webhook address needs to be public.
- Withdrawal permission never enabled on a Delta key.
- Append-only audit log of who or what did each action.
- Continuous database backup to separate storage, with a **monthly restore test**.
- No deployments between 09:00 and 15:45 IST. Crypto runs 24/7, so workers must restart cleanly at any time.
- Starting server: 4 vCPU, 16 GB RAM, 200 GB SSD, reserved IP, Mumbai. Run heavy backtests after hours or on a second machine.

### Tests that matter most

- Kill a worker mid-order: no duplicate, no loss
- Broker times out after accepting the order
- Same alert sent 10 times: one order
- Leg 3 of 4 rejected
- Price feed freezes with positions open
- Database restarts in market hours

---

## 10. Build order

Each phase ends with something usable and a test it must pass. The dashboard grows with every phase.

| # | Phase | Delivers | Done when |
|---|---|---|---|
| 0 | **Accounts and checks** | Server, static IP whitelisted, API apps created, every **[verify]** item tested with small scripts | Each broker logs in from the server |
| 1 | **Foundation** | Docker setup, database, login, instrument master, CI | One command starts everything; one symbol maps to all brokers |
| 2 | **Market data** | Live feed, 1- and 3-minute candles, option-chain snapshots, history import | 5 trading days with no unexplained gaps |
| 3 | **Order engine** | Order states, queue, risk gate, kill switch, paper broker, Delta testnet | All failure tests in section 9 pass |
| 4 | **Backtesting** | Option builder, engine, charges, reports | Hand-checked trades match; paper and backtest agree for the same day |
| 5 | **First live broker** | Fyers live at 1 lot, reconciliation, live risk screen | 20 trading days with zero unexplained differences |
| 6 | **TradingView and multi-broker** | Webhooks, Zerodha, Kotak, Delta live, order fan-out | One alert places correctly in all accounts |
| 7 | **Risk and analysis** | Stress grid, daily reports, screener | Daily report matches broker statements |
| 8 | **AI co-pilot** | Section 7 | Cannot place an order in any test |
| 9 | **Hardening** | Disaster recovery, monitoring, scaling size up | Full restore on a new server succeeds |

**Why this order:** data recording starts early because lost days may not come back. The order engine is proven on paper and testnet before real money. AI comes late because it needs real data and working functions to be useful.

### Proposed folders

```
backend/
  core/         shared types, config, database
  brokers/      base.py, fyers.py, zerodha.py, kotak.py, delta.py, paper.py
  instruments/  market_data/  orders/  risk/
  strategies/   backtest/     copilot/
  services/     one entry point per container
  tests/
frontend/
deploy/         docker-compose.yml, caddy, grafana
docs/
```

---

## 11. Decisions needed from you

1. **Who will use it?** Only you, immediate family, or others? The plan assumes the first two.
2. **Capital and limits.** Confirm or change the table in section 6.
3. **Fyers Prime.** Willing to subscribe? Without it, option backtesting needs another paid data source.
4. **First strategy.** One real strategy you know well, to use as the test case in Phases 3 to 5.

## 12. Main risks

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
