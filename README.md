# Trading System

One system for trading and analysis across Fyers, Zerodha, Kotak Neo and Delta Exchange.

**No real order has been sent with it yet.** It can trade real money at Fyers, Zerodha, Kotak Neo and Delta, but that has only been tested against simulated brokers, so start on paper and then with 1 lot. The [plan](docs/IMPLEMENTATION_PLAN.md) shows what is built, what is proven and what is missing. Built so far:

- **Foundation:** sign-in with two-factor authentication, the database, and a daily contract list checked across all four brokers.
- **Fyers market data:** live prices saved as 1- and 3-minute candles, option chains every 3 minutes, past candles, and daily backups. It is tested against a simulated Fyers feed, **not yet with a real Fyers login**.
- **Stock scanner:** technical filters over every NSE share, with alerts and a test on past prices.
- **Order engine:** paper trading at live prices and Delta's testnet, with multi-leg orders, a queue that survives crashes, risk limits and a kill switch. Paper trading is tested on Delta's live prices. **Real testnet orders and Indian prices are not tested yet**, because both need your logins.
- **Option backtesting:** a strategy builder, minute-by-minute replay with charges and slippage, and reports. BTC and ETH use Delta's real past prices. **Indian options are tested only against a simulated Fyers**, and need your login.
- **Option simulator:** go back to any past minute, build a position from the option chain, and move the clock to see what happens. Tested on Delta's real past prices. **Indian options are tested only on simulated recordings.**
- **Live strategy builder:** build a position from today's option chain with live bid and ask, see its payoff and Greeks move with the market, and trade it on paper or with real money. Tested on Delta's live prices. **Indian chains are tested only against a simulated Fyers.**
- **TradingView alerts:** an alert opens, turns or closes a share, future, option or saved option strategy on one or more accounts. Tested through the web address on Delta's live prices, and against a simulated Fyers. **No alert from TradingView itself has been received yet.**
- **Open interest:** charts for the five main indices, BTC and ETH, live and for past days, with a signal that can be tested, sent as an alert, and traded. Tested on Delta's real past figures. **Indian figures are tested only on invented chains.**
- **Strategy lab with AI:** describe a strategy or paste one you have, test it, find its best inputs, and trade it on paper or live. Tests and paper trading ran on Delta's real prices, and on NSE shares, Nifty and Bank Nifty with a simulated Fyers. **The AI has only been tested against a simulated service**, because it needs your key.
- **Risk reports:** what a market jump would cost now, Greeks, Value at Risk, how much of each limit is used, and a report for every day. Checked by calculating the same figures separately, on simulated NSE positions and on Delta's live prices. **No daily report has been compared with a real contract note yet.**
- **AI co-pilot:** ask about your accounts, risk, orders, tests and shares on any page, get a morning brief, and let it prepare orders and scans. It can read and draft, never trade. Used on a simulated NSE day with **a simulated AI service**, because it needs your key.
- **Real accounts:** Fyers, Zerodha, Kotak Neo and Delta. They start switched off, with at most 1 lot per order.
- **Strategies that run by themselves:** a tested strategy enters, stops, re-enters and exits by itself at live prices, and each day is compared with a backtest of the same day. It is tested on Delta's live prices, **not yet with real Fyers prices**.

## Start it

You need Docker 25 or newer, with Compose. Create the secrets file:

```bash
./deploy/init-env.sh
```

On Windows, in PowerShell:

```powershell
powershell -ExecutionPolicy Bypass -File deploy\init-env.ps1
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

If it says `service "migrate" didn't complete successfully`, the reason and the fix are here:

```bash
docker compose logs migrate
```

The first start can take a few minutes, because everything starts at once. If it says that a container is unhealthy, run `docker compose up -d` again. If that does not help, see what the container says, here `api`:

```bash
docker compose logs --tail 50 api
```

Keep a copy of `.env` somewhere safe. Without `TRADING_MASTER_KEY`, stored secrets cannot be recovered.

## Connect Fyers

1. Open **Market data** in the dashboard. It shows a redirect address.
2. Create an app at <https://myapi.fyers.in> with that redirect address. For prices and paper trading, allow historical data and quotes. For real orders, also allow orders and enter the fixed IP address of your server.
3. Enter the app ID and secret in the dashboard, and choose your plan.
4. Click **Connect Fyers** and log in. Fyers requires this once every day, so do it before 09:15.

If you log in late or lose the connection, the missed candles are downloaded afterwards. Option chains cannot be recovered.

| | Standard plan | Prime plan |
|---|---|---|
| Live prices | Main indices, open Indian trades and your watchlist, up to 100 | Every NSE share as well, up to 5,000 |
| Past 1-minute candles | About 1 year | 9 years or more |
| Option chains | Nifty, Bank Nifty, Fin Nifty, Midcap Nifty and Sensex, nearest 2 expiries | The same |

Each trading day after 16:05, live candles are compared with the Fyers record and corrected. The dashboard shows how many differed.

## Scan for shares

Open **Scanner**. Start from a ready-made scan or build your own from about 75 filters, such as RSI, volume, breakouts, return on capital, debt and profit growth. Rules can be grouped with all, any or none, and can mix timeframes from 3 minutes to a week.

- **Try it now** shows today's matches and the value behind each rule.
- **Test on the past** shows what happened 1, 5, 20 and 60 trading days after each signal in the last 2 years, next to the average share in the same list. Costs are not included.
- **Save** runs the scan again whenever new prices arrive. Turn on alerts to be told about new matches, on the dashboard or in Telegram.

### Company figures and scores

Filters on company figures need data that Fyers does not have. Add it under **Company figures** on the Scanner page, in either way or both:

- **Upstox, free with an account:** on Upstox's Developer Apps page, open the Analytics tab, press **Generate Token**, and save the token in the scanner. It can read but cannot trade, and lasts a year. The first download takes about 6 hours, and every company is read again each week.
- **A CSV file you exported,** such as a Screener.in result. It adds market value and pledged shares, which Upstox does not have. It needs a column called NSE Code, Symbol or ISIN.

Then each share gets scores from 0 to 100 for **quality, value, growth and momentum**, and one **overall**. They show its place among the shares that trade at least ₹1 crore a day. A scan can show the highest scores first. [How the scores work](docs/COMPETITOR_ANALYSIS.md#how-the-scores-work).

- **The scans are not proven.** They are starting points for your own reading, not advice to buy.
- **Tests on the past** use company figures only from the day they first arrived, and need 20 trading days of them. Using today's figures for last year would make any test look good. **Momentum leaders** uses prices alone, so you can test it at once.
- A figure that nobody confirmed for 100 days is no longer used.

### Prices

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
| Fyers, real money | Fyers | An app with order permission and this server's fixed IP address, and today's login |
| Zerodha, real money | Zerodha | A Kite Connect app on the ₹500 a month plan with this server's fixed IP address, and today's login |
| Kotak Neo, real money | Kotak Neo | A TradeAPI app with TOTP and this server's fixed IP address, and today's login |
| Delta, real money | Delta Exchange India | An API key with trading permission, without withdrawals, that allows this server's Indian IP address |

Then choose **New order**, add up to 8 contracts and press **Check order**. It shows every risk check and the most the trade can lose. Nothing is sent until you press **Place order**.

- **Limits:** by default 1% of capital at risk per trade, new trades stop after a 3% loss in a day, and options cannot be sold without cover. Change them per account.
- **Order of the legs:** what is bought is filled completely before anything is sold. When a trade is closed, sold legs are bought back first.
- **Stop loss:** it covers the whole trade, in money. It works only while this system is running, and the price can jump past it.
- **Stop-loss order at the broker:** see the next section.
- **Kill switch:** blocks new trades, also cancels entries in progress, or closes everything. In Telegram, send `/status`, `/stop`, `/cancel` or `/closeall yes`. Resume from the dashboard.
- **If the broker and this system disagree**, new trades on that account pause until they match, or until you accept the broker's record.

**Orders** shows each step of every order with its time.

### Intraday or delivery

For Indian accounts, **New order** asks how long to hold the trade. **Accounts and limits** sets what it starts with.

| | Delivery | Intraday |
|---|---|---|
| Sent as | Delivery (CNC), or carry-forward for futures and options (NRML, MARGIN) | Intraday (MIS, INTRADAY) |
| Ends | When you close it | On the same day, by itself |
| Margin for shares | The full value | From 20% of the value. The broker decides per share |
| Tax when shares are sold | 0.1%, and the same when buying | 0.025%, nothing when buying |

| | This system closes at | The broker closes at |
|---|---|---|
| Fyers | 15:15 | [15:20](https://fyers.in/whats-new/revised-intraday-square-off-timings) |
| Zerodha | 15:20 shares, 15:21 futures and options | [15:25 and 15:26](https://zerodha.com/z-connect/general/changes-to-closing-auction-session-cas) |
| Kotak Neo | 15:00 shares, 15:20 futures and options | [15:05 and 15:25](https://www.kotakneo.com/support/what-are-the-auto-square-off-timings-for-open-intraday-positions/) |
| Paper | 15:15 | |

- **The five minutes** save the fee of about ₹59 per order that Fyers and Zerodha charge for closing it themselves. Fast markets can move those times, and they are written down in `backend/trading/orders/intraday.py`.
- **From the broker's time on, nothing more is sent** for an intraday trade, even if you press **Close trade**. The broker has closed it, and a second sale would open a new position or sell your own shares. The broker's sale is recorded when it shows up.
- **If this system was off until the next day,** the trade is recorded as closed at the last price it saw, and you get an alert to compare it with the contract note.
- **Do not turn an intraday trade into a delivery in the broker's app.** This system then stops sending orders for it, withdraws its stop order, and you must close it at the broker.
- It applies to **New order** only. Strategies and TradingView alerts trade as delivery or carry-forward. A draft of the co-pilot opens in **New order**, where you choose.
- Shares still cannot be sold before they are bought.

### Stop-loss orders at the broker

Tick **Also place a stop-loss order at the broker** in **New order**, and give a percentage below the buying price or an exact price. To have it ticked for every order, set a percentage for the account under **Accounts and limits**.

- It is a separate order, sent once the buying is done. It waits at the broker, so it works while this system is off.
- **Closing the trade here** withdraws it first. Nothing is sold until the broker confirms that it is gone.
- **Closing the position in the broker's own app** is noticed within about 20 seconds, and the stop order is withdrawn. Closing here is safer, because the price could reach the stop order in that time.
- **Delivery:** Indian brokers end such orders at the close, so it is placed again each trading morning. For that, this system must be running and you must have logged in to the broker that day.
- **Selling delivery shares from the next day on** needs DDPI at your broker, or an authorisation with your TPIN on that day. Without it the broker refuses the order, and you get an alert.
- **If the broker refuses it,** or you cancel it there, this system watches the same price and sells by itself. **Place it again** under **Trading** tries once more.
- **If the price jumps past its limit,** this system withdraws it after 10 seconds and sells at the market price.
- **If it sells while this system is off** and you start the system on a later day, the broker no longer lists that sale. New trades then pause, and nothing is sent, until you press **Change our record to match the broker**.
- You can move it closer, switch it off, or add one to an open trade under **Trading**.
- It is only possible when every leg is bought. In a spread, selling the bought leg alone would leave the sold one without cover, so use the stop loss for the whole trade there.
- Strategies and TradingView alerts keep their own stops and do not use it.
- If you also hold your own shares of the same company and sell some in the broker's app, this system cannot tell whose were sold. Close its trade here instead.

## Create a strategy with AI

1. Open **Strategy lab → AI settings** and add a Claude API key from <https://platform.claude.com>. Its use is charged to your Anthropic account.
2. In **Strategy lab**, describe the strategy in your own words, or paste a script in Pine, Python, AFL or another language, and press **Write the strategy**.
3. Read **What it does**. It lists the rules, what was assumed, and what could not be kept. Ask for changes in words, or edit the Python code. Each change is a new version.
4. Choose a symbol, bars and a period, and press **Run the test**. Read **Can you trust it?** before the profit.
5. Change the inputs and test again, or tick **Find the best inputs**. It tries many values, and then checks its choice on the last 30% of the period, which it had not used.
6. Press **Paper trade**, on the strategy or on a test you like. This is the forward test: the same rules at live prices, with invented money. It needs no backtest.
7. When you are convinced, press **Go live** and choose the broker account and size. The page first lists what the backtest, its checks and the paper trades say.

You can skip steps 1 to 3 with an example or your own Python code.

| | Shares, indices and futures | Crypto |
|---|---|---|
| Prices | Fyers, with today's login | Delta, no login needed |
| Bars | 3 minutes to 1 day | 3 minutes to 1 day |

- **Shares are long only.** NSE shares are bought first and sold later. To trade the short side too, choose Futures. They need only a margin, so their size is set in lots: one Nifty lot is worth far more than ₹5 lakh.
- **An index has no volume.** Rules that use volume or VWAP need a share.
- **The first day of a test** already has its averages. Earlier prices are loaded for them, exactly as in live trading. A test stops trading when the account no longer has the money or margin.
- **Options:** ask for them in the same place. A strategy with fixed times, such as a 9:20 straddle, opens under **Backtests**. A signal can also start a saved option strategy when you go live.
- **Same rules live.** When a bar ends, the same code is asked what it wants, and the order goes out at once. Stops and targets are watched between bars.
- **When you switch it on,** it waits for the next new signal. It does not join a trade in the middle.
- **Late is not on time.** If the system was down when a signal came, it does not enter late. Exits are always carried out.
- **Real money** needs a finished test of exactly the same version, symbol and inputs.
- **Best inputs are often luck.** If a check fails, believe the check.
- **What the AI receives:** your words, scripts, strategy code and test summaries. It never receives keys, balances or orders, and it cannot trade.

### What happens on the NSE

- **Closing auction.** Since 7 December 2026, normal trading in shares ends at 15:30, and shares with futures have [a closing auction until 15:45](https://fyers.in/notice-board/revision-in-closing-auction-session-cas-timings-and-derivatives-trading-hours). This system does not trade shares in the auction. Futures and options trade until 15:45, and index contracts until 15:30 on their last day.
- **Moving to the next month.** On the last day of a future, from 14:45, a strategy or alert that holds it closes it and opens the next month's on the same side. If the new trade is not allowed at that moment, the old one is left to end.
- **Delivery.** Futures and options on shares end in shares, not in money. From 15:00 on their last day the system closes them and opens no new ones, and tells you.

## Build a strategy in the live market

Open **Strategy builder**. It looks like the simulator, but shows the market as it is now. BTC and ETH work without a login. Indian chains need today's Fyers login.

1. Press **B** or **S** beside an option, or add a ready-made strategy. A leg enters at the current ask or bid. Press the lit button again to cancel it, or the other one to switch sides.
2. Change lots, sides and entry prices, or switch legs off. Payoff, margin, Greeks and profit follow the market.
3. Press **Trade on paper** or **Trade with real money**. The order opens with your legs filled in, and nothing is sent until you have checked it and press **Place order**.

- **Turn into a strategy** writes the legs as rules, such as "two strikes out of the money", so that you can backtest them or let them trade every day. The simulator has the same button.
- **Your legs are kept** in this browser when you leave the page.
- **How often it updates:** about every 2 seconds for crypto. Indian chains update every 3 seconds with Fyers Prime and every 10 with Standard, to stay inside its limits.

## Trade with open interest

Open **Open interest** and choose an index. BTC and ETH work without a login. Indian indices need today's Fyers login, before the market opens, because the figures of a day cannot be recorded afterwards.

- **The price chart** has real candles of 1 minute to 1 hour on the same time axis as the open interest. Point at one for its open, high, low, close and change. Drag across the chart to measure a move in points, % and time. **Time** zooms into 3 hours or 1 hour. For Indian indices the live feed records these candles. If a day has none, the page shows a line and offers to get them from Fyers.
- **The signal** says Wait, or Setup to buy a call or a put. Each condition is listed with its figure. Move the time, or choose a past day, to see what it said then and what the option did next.
- **The trade** shows the option, stop, target and how many lots fit the loss you allow. **Paper order** opens the ticket filled in. Nothing is sent until you place it.
- **Tell me when it comes** sends an alert, also to Telegram if it is connected. At most one a day for each index, and it never places an order.
- **Test it, or let it trade by itself** opens the strategy. There are four: "OI wall break", the same as a spread, "OI flow", and "OI puts minus calls, with RSI". You can change them or add the signal to a strategy of your own.
- **Ask what speaks against it** sends that question to the co-pilot.
- **Your monthly goal** works out what a sum such as ₹20,000 a month would take, from your own test: the size, the capital and the bad months.

Test a strategy before you trade it. Past open interest of Indian options comes from days this system recorded, or from Fyers, in practice with Prime.

**Does it earn money?** Not shown yet for the first three. The test on real BTC and ETH data is still running. **"OI puts minus calls, with RSI" lost money** on BTC and ETH from August to December 2026: 209 trades, on average −8.8% of the premium. Do not trade it with real money. None has been tested on real Nifty data.

## Practise in the option simulator

Open **Simulator** and pick a day and time. BTC and ETH work without a login.

1. Press **B** or **S** beside an option, or add a ready-made strategy such as an iron condor. Press the lit button again to cancel it, or the other one to switch sides. A position from an earlier time is closed at the current price instead, so that its result still counts. **Undo** takes the last press back, and Shift + click adds more lots.
2. Move the clock with the buttons, or press **Play**. At the end of a day it goes on with the next one.
3. Close single positions, switch them on and off, change their lots, or add others at a later time.
4. Change a strike with **−** and **+** beside it, or pick one from the list. A position opened at the time shown is only corrected. An older one is **rolled**: it is closed at the current price, and the new strike is opened. Its result so far and the charges of both trades stay in the total.

- **Expiries** are those of the exchange: the next four weekly ones and the next two monthly ones. On the day a monthly one expires, it is shown as well. Each shows its weekday. One that was moved for a holiday says so, such as Monday 23 November 2026 in place of Tuesday the 24th.

- **Payoff:** profit at expiry and now, breakevens, chance of profit, estimated margin and the usual range (σ). Profits and losses are also shown as a share of the margin, and prices as a distance from the price of now. Move the date and volatility to see what they would do.
- **Also shown:** Greeks, profit over time, the straddle price, and open interest with max pain on recorded days.
- **No peeking.** Nothing from after the time shown is used.
- **Prices are downloaded once.** The first look at a BTC day takes about 5 seconds. Meanwhile the next two days are fetched in the background, so that they open at once. Moving the clock and changing positions downloads nothing.
- **Indian days** that this system recorded need no login and no download. Other days come from Fyers, with the same limits as [backtests](#backtest-an-option-strategy).
- **Save** keeps a setup under a name.

## Backtest an option strategy

Open **Backtests**, pick an example such as a short straddle or iron condor, change it, and press **Save and test**.

| | BTC and ETH | Nifty, Bank Nifty, Fin Nifty, Midcap Nifty, Sensex |
|---|---|---|
| Prices | Delta's own, every minute | Real trades, from Fyers |
| From | January 2024 (ETH: February) | October 2018 (Sensex: August 2023) |
| What you need | Nothing | A Fyers login. Its Standard plan allows only about 10 past option prices a day, so longer tests need Prime |

Prices are downloaded the first time and then kept in your own database, for every strategy and the simulator to share. They stay there until the database itself is deleted (`docker compose down -v` does that), and are part of the daily backup. The report says how often a test had to ask for missing data. A few are normal: new dates, strikes that were not read before, and a list of expiries that is refreshed while its year is not over. A year of a two-leg BTC strategy took 2 to 3 minutes the first time and 6 seconds after that, and uses about 40 MB.

- **Legs:** up to 8. Pick strikes by steps from the money, distance, premium or delta. Each leg can have a stop, target, trailing stop and re-entries.
- **Whole trade:** a stop and target after charges, in money or as a share of the premium.
- **Batman** (Indian indexes): on each side, buys one option at delta 0.20 and sells two at 0.16, 40 trading days before a monthly expiry. Stop and target are each 100% of the premium received, which is the profit of the flat middle of the payoff. After a stop or target it goes on with the next month, even if fewer than 40 days are left. After an expiry it takes the first month with at least 30 left. Every number can be changed, and **Once for each monthly expiry** works for any legs. It sells more options than it buys, so a price that runs away or jumps can lose more than the stop.
- **Report:** result after costs, deepest fall, results by month, weekday, days to expiry and way out, every trade, and a CSV file.
- **Skill or luck?** compares the first 70% of the period with the rest, and draws the trades again at random. **Test nearby settings** repeats the test with small changes.

Every order pays 1% slippage unless you change it. Indian tests use the lot sizes and taxes of each day. Days with missing prices are left out and listed.

## Let a strategy run by itself

1. Under **Backtests**, press **Paper trade** beside a strategy, or **Go live** for real money. The same buttons are on the strategy and on its tests.
2. If you have no paper account yet, press **Create a paper account**. If the strategy sells options without buying others as cover, the account must allow that first.
3. Choose the account and the most one trade may lose. **Check what it would do now** shows the options it would pick and every risk check.
4. Press **Start paper trading**, or tick the confirmation and press **Start with real money**.

It then trades every day at its entry time. Follow it under **Trading → Running strategies**, which lists these and the ones from the Strategy lab, split into real money and paper. **Go live** there takes a paper strategy on to a broker account.

- **Same rules as the backtest.** One piece of code decides strikes, stops, trailing, re-entries and exits for both. The live version looks about once a second, the backtest once a minute.
- **Late is not on time.** If the system is down, or prices are missing, for the 5 minutes after the entry time, that day is skipped and you are told why. A trade is never entered late.
- **After a restart** it carries on with the open trade. A stop that was passed while it was down is carried out at the price of that moment.
- **Your limits still apply.** Every entry passes the risk checks, and the kill switch stops these strategies too.
- **Stop** takes no new trades and lets the open one finish by its rules. **Stop and close the open trade** ends both.
- **Editing the strategy** does not change one that is running. Stop it and start it again.

After midnight India time, each day is backtested with the real prices of that day and shown beside the result.

## Trade TradingView alerts

1. Open **TradingView** in the dashboard and press **New signal**.
2. Choose what to trade when the chart is long and when it is short. For example, buy the nearest Nifty future, or start a saved option strategy.
3. Choose the accounts and a size for each. Start with a paper account.
4. On the signal's page, press **Check** under **Try an alert** to see what it would do, or **Send now** to do it.
5. Copy the address and the message into a TradingView alert. The page has both, and an example script.

TradingView only sends alerts to a public address with `https`, and only on paid plans with two-factor sign-in. On a server with a domain name, uncomment the last three lines in `.env`, put your domain in them, and start the system again. The certificate is made by itself. This also makes the dashboard's sign-in page public.

- **Long, short, flat.** When the chart turns, what is held is closed first. The new side opens once that is confirmed.
- **Missed, late or repeated alerts.** An alert is lost if your server is down when it is sent. The next alert puts the position right. An alert older than 60 seconds closes but never opens. The same alert twice does nothing.
- **After a stop loss,** it stays out until the chart changes side.
- **Every order passes the risk checks,** and the kill switch stops alerts too.
- **If every alert is refused with 403,** your server hides the sender's address, as Docker on Windows and Mac does. Allow alerts from any address in the signal's limits, and then keep its address secret.

## Watch the risk

**Risk** in the menu has three pages. They work for one account, or for all accounts in the same currency. Paper and real money are never added together.

- **Now** shows what everything held would gain or lose if the market moved by 1% to 10% and volatility changed too. Options are priced again for each case. It also shows Greeks in money, Value at Risk from the last 500 days, how much of each limit is used, and warnings in plain words.
- **Daily report** shows the result after charges, each strategy, orders that were refused and why, slippage, what was held overnight, and a CSV of every fill to compare with your broker's contract note.
- **Past results** shows the account value by day, the deepest fall, the Sharpe ratio and each strategy.

The main figures are saved every 3 minutes. After the close, a summary arrives as an alert, and on Telegram if it is connected: at 16:00 for India, and after midnight India time for crypto.

- **Trust the stress table more than Value at Risk.** Value at Risk uses past daily moves only. It leaves out changes in volatility, so it is too low for sold options.
- **Everything moves together** in the table for the whole account. One index can also move alone, so look at each one too.
- **New holdings** have no Value at Risk until their past prices are downloaded, usually within a minute.
- **It reports, it does not block.** Your limits under **Accounts and limits** are what stops new trades. A sudden gap can cost more than any of them.

## Ask the co-pilot

**Co-pilot** in the header opens a panel beside any page. Ask in your own words, such as "Why am I down today?", "How does SBIN look?" or "Draft a Nifty iron condor for the next expiry". **Explain** buttons ask about what is next to them: a refused order, a test, a risk report, a day or a share.

1. Add an AI key under **Strategy lab → AI settings**. It is the same key.
2. Open **Co-pilot → Settings**, read what is sent to the AI service, and switch it on.
3. Tick the morning brief if you want one at 08:40 on trading days. It is also sent as an alert, and to Telegram if that is connected.

- **It cannot trade.** It has no function that places, changes or cancels an order, or that changes a limit or the kill switch. Its look-ups use a read-only database connection.
- **A draft is a filled-in form.** Open it, press **Check order**, and place it yourself. The same risk checks run as for any other order.
- **Figures are checked.** Every figure in an answer is searched in the data that was looked up for it. What cannot be found is sent back once, and is then shown to you with a warning. This finds invented figures. It does not find a right figure used in a wrong sentence, so check before you act.
- **It does not know the news** and does not predict prices.
- **Cost:** Anthropic charges your key. There is a daily limit on tokens, 1,000,000 unless you change it. One question used 8,000 to 25,000 in our tests with a simulated AI. Real answers can use more.
- **What is sent:** your question and the balances, positions, orders, test results or prices that it needs. Keys, logins and e-mail addresses are never sent. Do not type secrets into a question.

## Trade real money

Do this only after the same thing has worked on paper for some weeks.

1. Run the system on a server in India with a fixed IP address. All four brokers refuse orders from an address that you have not registered with them.
2. Add a **real money** account under **Trading → Accounts and limits**, with the capital it may use.
3. Type its name to switch it on. It opens nothing until its positions have been compared with the broker's.
4. Place one small order by hand with **New order**, and compare it with the broker's own app.
5. Then add the account to a signal or a strategy. You are asked to confirm that it trades real money.

- **One lot at first.** Raise **Most lots per order** in the account's limits when you trust it.
- **Keep the server running.** The stop loss of a whole trade is watched by this system. Only a stop-loss order that you ticked in **New order** waits at the broker.
- **Fyers, Zerodha and Kotak need a login every trading day.** Without it, nothing can be opened or closed there. Zerodha and Kotak are under **Trading → Accounts and limits → Broker logins**.
- **Shares you already own** at a broker are left alone. Selling delivery shares may need your CDSL authorisation (DDPI or TPIN).
- **Positions you open in the broker's app** in futures or options pause the account until you accept them.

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

Check the walls around strategy code from the inside:

```bash
deploy/check-sandbox.sh
```

## Known limits

- Margin for futures and options in India is an estimate by the rules of NSE Clearing: price risk (SPAN) plus 2% of the contract value for every sold index option, even a covered one, and 2% more on its last day. For Nifty and Bank Nifty it was mostly within 5% of the exchange's own file for 9 and 24 December 2026. Share options use one cautious rate for all shares, Sensex uses Nifty's rates, and brokers can ask for more. Real accounts use the broker's own figure when it answers. Backtests from before this change keep their old, lower margin until you run them again.
- Margin for BTC and ETH is a rough figure. It assumes that a bought option limits the margin of a sold one, which depends on your settings at Delta.
- Paper trades on Indian options settle at the average of the index from 15:00 to 15:30, which can differ a little from the official price.
- Paper orders fill at the price on offer, but real orders also move the market and wait in line, so real results will be somewhat worse.
- Live and paper trades in shares are charged as delivery trades, even when sold the same day, unless you chose intraday. Tests in the strategy lab use the cheaper same-day charges for those.
- Shares cannot be sold short for a day. Use the future.
- Intraday trades have been tested against stand-ins that follow the brokers' documentation, not yet with real orders. Kotak's documentation does not say whether its positions show the intraday product. If they do not, turning such a trade into a delivery there is not noticed.
- Fyers does not report its charges per order, so they are calculated from its published rates.
- Zerodha and Kotak are used for orders only. Charts, backtests and signals use prices from Fyers or Delta.
- Entries of a lab strategy that wait at a price (`long_at`, `short_at`) are watched by this system every few seconds and then sent as an order. They do not wait at the exchange, so live fills can be worse than in a test, which fills them at their price, and a touch of a second or two can be missed. You get an alert when that happens.
- In the strategy lab, futures are tested on the price of their share or index, funding payments of crypto perpetuals are left out, and Zerodha's and Kotak's depository charge on selling shares is not counted.
- Stop losses of a whole trade, and those of strategies and alerts, are watched by this system. Stop-loss orders at the broker have been tested against stand-ins that follow the brokers' documentation, not yet with real orders.
- The simulator fills every trade at the last price, without slippage. It shows past days only, not today, and follows a position for up to 60 days. Open interest is known only for Indian days that this system recorded, which are those of the nearest two expiries.
- Stops on Indian trades are watched with the live feed, which costs no Fyers calls. If the feed stops, prices are asked for instead, and that uses up to 4,500 calls a day on the Standard plan. A long failure of the feed can use them all, and then stops cannot be watched. **Market data** shows how many were used. This is tested against a simulated Fyers feed only.
- Backtests are not yet compared with AlgoTest.
- Backtests cover options on indices, BTC and ETH only. There are no share options or futures legs. For entries based on indicators, use the strategy lab.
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
