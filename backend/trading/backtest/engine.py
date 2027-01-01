"""Replays a strategy minute by minute.

What keeps it honest:

- A decision at 09:20 uses prices up to 09:19 and fills at the first price of 09:20.
- If a minute reached both the stop and the target, the stop counts.
- A price that jumps past a stop fills where it landed, not at the stop.
- Every order pays slippage and charges. Lot sizes and taxes are those of the day.
- A day with missing prices is left out and reported, never filled in.
- An open interest signal is worked out for each moment in turn, from what was known then.
"""

from bisect import bisect_right
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, time, timedelta
from decimal import Decimal

from trading.backtest import pricing, rules, terms
from trading.backtest.definition import Leg, Period, Strategy, Underlying
from trading.backtest.history import (
    Candle,
    DayPrices,
    History,
    HistoryError,
    Option,
    Stopped,
    clock,
    day_of,
    from_minute,
    midnight,
)
from trading.backtest.rules import FILL_WITHIN, FURTHEST, LegLimits, Missing, TradeLimits
from trading.instruments.models import Kind, Market
from trading.market_data.calendar import is_trading_day
from trading.oi.book import PastBook
from trading.oi.signal import Reading, first_signal, read
from trading.orders import payoff
from trading.orders.contracts import Contract
from trading.orders.margin import estimate_margin
from trading.simulator.tape import Recordings

STILL_OPEN = "It would still be open today"


class StillOpen(Missing):
    """The trade would end on a day that is not over."""


_FRESH = 5  # minutes. Older prices do not count as the price now.
_FEWEST_MINUTES = 300  # fewer in a day means that index prices are missing
_INDIA_TICK = 0.05
_CRYPTO_FLOOR = 0.00007  # of the underlying: the usual cost of trading a cheap Delta option


@dataclass(slots=True)
class LegResult:
    """One option, from opening to closing."""

    leg: int
    symbol: str
    strike: float
    kind: str
    expiry: date
    side: str
    lots: int
    units: float
    opened_at: int
    opened_price: float  # after slippage, like closed_price
    closed_at: int = 0
    closed_price: float = 0
    reason: str = ""
    slippage: float = 0
    fees: float = 0

    @property
    def sign(self) -> int:
        return 1 if self.side == "buy" else -1

    @property
    def net(self) -> float:
        return self.sign * self.units * (self.closed_price - self.opened_price) - self.fees


@dataclass(slots=True)
class Trade:
    day: date
    expiry: date
    days_to_expiry: int
    entered_at: int
    exited_at: int
    reason: str
    worst: float
    margin: float
    spot: float
    legs: list[LegResult]
    untraded: int = 0  # days on which an option it held did not trade

    @property
    def net(self) -> float:
        return sum(leg.net for leg in self.legs)

    @property
    def fees(self) -> float:
        return sum(leg.fees for leg in self.legs)

    @property
    def slippage(self) -> float:
        return sum(leg.slippage for leg in self.legs)

    @property
    def gross(self) -> float:
        return self.net + self.fees + self.slippage


@dataclass(slots=True)
class Skipped:
    day: date
    reason: str


@dataclass(slots=True)
class Outcome:
    trades: list[Trade] = field(default_factory=list)
    skipped: list[Skipped] = field(default_factory=list)
    days: int = 0  # on which it could have traded
    calendar: list[date] = field(default_factory=list)  # every day the market was open
    unconfirmed_lots: int = 0
    quiet: int = 0  # days on which its open interest signal did not come
    requests: int = 0  # for prices or lists that were not saved yet


type Progress = Callable[[float, str], None]


def _nothing(_: float, __: str) -> None:
    pass


@dataclass(frozen=True, slots=True)
class Entry:
    """When a day's trade begins, and its legs for the direction it takes."""

    start: int  # minutes since the epoch
    strategy: Strategy
    signal: Reading | None = None
    expiry: date | None = None  # given by a monthly cycle, or else each leg finds its own


class Backtest:
    """Finds the days to trade, and the contracts and costs of each."""

    def __init__(
        self,
        strategy: Strategy,
        period: Period,
        history: History,
        *,
        after: date | None = None,
        ended: str | None = None,
    ) -> None:
        """For a monthly cycle that had begun before this test, `after` is the last expiry
        that it is done with, and `ended` is why that trade was closed."""
        self._ended = ended
        self._asked_before = history.downloads  # tests of nearby settings share one history
        self.strategy = strategy
        self._after = after
        self.is_india = strategy.underlying.market == Market.INDIA
        self._period = period
        self._history = history
        self._underlying = strategy.underlying
        self._spots: dict[date, DayPrices] = {}
        self._days: list[date] = []  # on which the underlying traded
        self._book = PastBook(history, Recordings(history.engine))
        self._entries: dict[date, Entry | None] = {}  # None: no signal came

    def run(self, progress: Progress = _nothing) -> Outcome:
        outcome = Outcome()
        entries = self._load_days(progress, outcome)
        self._download(entries, progress)
        busy_until, after, ended = 0, date.min, self._ended
        if self.strategy.cycle and entries:
            after = self._after or self._cycle_start(entries[0])
        for done, day in enumerate(entries):
            if self._history.stopped.is_set():
                raise Stopped
            expiry: date | None = None
            if self.strategy.cycle:
                if self._start(day) < busy_until:
                    continue
                if (expiry := self._cycle_expiry(day, after, ended)) is None:
                    continue
                progress(0.9 + 0.1 * done / len(entries), f"Testing the trade of {day:%d %b %Y}")
            try:
                if not self._wants(day):
                    continue
                entry = self.entry(day, expiry)
                if entry is None:
                    outcome.quiet += 1
                    continue
                if entry.start < busy_until:
                    continue  # the last trade is still open
                trade = Replay(self, day, entry).run()
            except Missing as exc:
                outcome.skipped.append(Skipped(day, str(exc)))
                if expiry is not None and isinstance(exc, StillOpen):
                    after = expiry  # the same on every other day before it
                continue
            outcome.trades.append(trade)
            after, ended = trade.expiry, trade.reason
            busy_until = trade.exited_at
            if not terms.lot_is_confirmed(self._underlying, trade.expiry):
                outcome.unconfirmed_lots += 1
        outcome.skipped.sort(key=lambda item: item.day)
        outcome.requests = self._history.downloads - self._asked_before
        return outcome

    # Preparing

    def _load_days(self, progress: Progress, outcome: Outcome) -> list[date]:
        """Read the underlying's prices, and list the days on which to enter."""
        earliest = self._history.source.first_day(self._underlying)
        first = max(self._period.first_day, earliest)
        last = min(self._period.last_day, self._history.last_day)
        if last < first:
            raise HistoryError(f"Prices are available from {earliest} to {self._history.last_day}")
        # Trades that begin near the end still need prices until they finish.
        until = min(last + timedelta(days=self._longest_trade()), self._history.last_day)
        progress(0, f"Reading {self._underlying} prices")
        blocks = []
        day = first
        while day <= until:
            blocks.append((day, min(day + timedelta(days=29), until)))
            day += timedelta(days=30)
        with ThreadPoolExecutor(self._history.source.threads) as pool:
            loaded = pool.map(
                lambda block: self._history.underlying(self._underlying, *block), blocks
            )
            for done, days in enumerate(loaded, 1):
                self._spots |= days
                progress(0.2 * done / len(blocks), f"Reading {self._underlying} prices")
        self._days = [day for day, prices in self._spots.items() if len(prices)]
        outcome.calendar = [day for day in self._days if day <= last]
        entries = []
        for day, prices in self._spots.items():
            if day > last or day.weekday() not in self.strategy.weekdays:
                continue
            if self.is_india and not len(prices):
                if is_trading_day(day):
                    outcome.skipped.append(Skipped(day, "Holiday, or no index prices"))
                continue
            outcome.days += 1
            if len(prices) >= _FEWEST_MINUTES:
                entries.append(day)
            else:
                outcome.skipped.append(Skipped(day, f"{self._underlying} prices are incomplete"))
        return entries

    def _longest_trade(self) -> int:
        """Calendar days, on the safe side."""
        if (cycle := self.strategy.cycle) is not None:
            # Also how far ahead trading days are counted, so it reaches the expiry.
            return cycle.days_before * 7 // 5 + 14
        if not self.strategy.hold_to_expiry:
            return self.strategy.exit_after_days * 2 + 7 if self.strategy.exit_after_days else 0
        longest = {"nearest": 40, "next": 70, "weekly": 40, "monthly": 40}
        if not self.is_india:
            longest = {"nearest": 1, "next": 2, "weekly": 7, "monthly": 40}
        return max(longest[leg.expiry] for leg in self.strategy.legs)

    def _download(self, entries: list[date], progress: Progress) -> None:
        """Fetch what the trades will need, several at once. The test itself then runs in
        order from what is saved."""

        def prepare(day: date) -> None:
            if self._history.stopped.is_set():
                return
            expiry = None
            if (cycle := self.strategy.cycle) is not None:
                # Later entries depend on how the trade before went, so they are read as needed.
                expiry = self._cycle_expiry(day, date.min, None)
                if expiry is None or self.days_to_expiry(day, expiry) != cycle.days_before:
                    return
            try:
                if self._wants(day) and (entry := self.entry(day, expiry)) is not None:
                    for leg in entry.strategy.legs:
                        option = self.choose(leg, day, entry.start, expiry)
                        self.candles(option, day, self.exit_minute(option, day))
            except Missing:
                pass  # reported when the day is tested

        with ThreadPoolExecutor(self._history.source.threads) as pool:
            for done, _ in enumerate(pool.map(prepare, entries), 1):
                asked = self._history.downloads - self._asked_before
                how = f"{asked:,} requests for new data so far" if asked else "all saved already"
                doing = f"Reading option prices, {entries[done - 1]:%d %b %Y} ({how})"
                progress(0.2 + 0.7 * done / len(entries), doing)

    # Time

    def _start(self, day: date) -> int:
        return _at(day, self.strategy.enter_at)

    def _upcoming(self, day: date) -> list[date]:
        first = rules.first_india_expiry(day, self._start(day) - midnight(day))
        return self._history.upcoming(self._underlying, first)

    def _cycle_expiry(self, day: date, after: date, ended: str | None) -> date | None:
        """The expiry to open a trade for on this day, if it is time to."""
        assert self.strategy.cycle is not None
        return rules.cycle_expiry(
            self.strategy.cycle,
            self._upcoming(day),
            lambda expiry: self.days_to_expiry(day, expiry),
            after,
            ended,
        )

    def _cycle_start(self, day: date) -> date:
        assert self.strategy.cycle is not None
        return rules.cycle_start(
            self.strategy.cycle,
            self._upcoming(day),
            lambda expiry: self.days_to_expiry(day, expiry),
        )

    def entry(self, day: date, expiry: date | None = None) -> Entry | None:
        """None if the strategy waits for a signal that did not come."""
        rule = self.strategy.signal
        if rule is None:
            return Entry(self._start(day), self.strategy, expiry=expiry)
        if day not in self._entries:
            expiry = self._expiry(self.strategy.legs[0], day, self._start(day))
            flow = self._book.flow(
                self._underlying, day, expiry, self._spots[day], around=rule.strikes
            )
            if flow is None or all(read(flow, row, rule) is None for row in range(len(flow))):
                raise Missing(f"No open interest for the {expiry:%d %b %Y} options")
            begins = midnight(day)
            until = _at(day, rule.until) - begins
            found = first_signal(flow, rule, self._start(day) - begins, until)
            self._entries[day] = (
                Entry(begins + found.minute, self.strategy.pointing(found.direction == "up"), found)
                if found
                else None
            )
        return self._entries[day]

    def _wants(self, day: date) -> bool:
        allowed = self.strategy.days_to_expiry
        return not allowed or self.days_to_expiry(day) in allowed

    def days_to_expiry(self, day: date, expiry: date | None = None) -> int:
        """Until the first leg expires. In India only trading days count."""
        expiry = expiry or self._expiry(self.strategy.legs[0], day, self._start(day))
        if not self.is_india:
            return (expiry - day).days
        known = sum(day < item <= expiry for item in self._days)
        return known + rules.trading_days_until(max(day, self._days[-1]), expiry)

    def exit_minute(self, option: Option, day: date) -> int:
        """When a contract opened by the trade of this day is closed at the latest."""
        after = self.strategy.exit_after_days
        end_day: date | None = day + timedelta(days=after)
        if self.strategy.hold_to_expiry:
            end = option.expires_at
        else:
            if self.is_india:
                index = bisect_right(self._days, day) - 1 + after
                end_day = self._days[index] if index < len(self._days) else None
            if end_day is None:
                raise StillOpen(STILL_OPEN)
            end = min(_at(end_day, self.strategy.exit_at), option.expires_at)
        if day_of(end) > self._history.last_day:
            raise StillOpen(STILL_OPEN)
        return end

    def minutes(self, start: int, end: int) -> list[int]:
        """Every minute of trading from `start` until just before `end`."""
        if not self.is_india:
            return list(range(start, end))
        minutes: list[int] = []
        for day in self._days[bisect_right(self._days, day_of(start)) - 1 :]:
            opens = midnight(day) + 9 * 60 + 15
            if opens >= end:
                break
            minutes.extend(range(max(opens, start), min(opens + 390, end)))  # until 15:45
        return minutes

    # Choosing contracts

    def spot(self, minute: int) -> float:
        """The underlying's price just before a minute begins."""
        prices = self._spots.get(day := day_of(minute))
        price = prices.last_close(minute - 1 - midnight(day), _FRESH) if prices else None
        if price is None:
            raise Missing(f"No {self._underlying} price at {clock(minute)}")
        return price

    def last_spot(self, minute: int) -> float:
        """The same, but however old within the day. Good enough to work out charges."""
        prices = self._spots[day := day_of(minute)]
        price = prices.last_close(minute - 1 - midnight(day), 24 * 60)
        return price if price is not None else float(prices.open[0])

    def _expiry(self, leg: Leg, day: date, minute: int) -> date:
        since = minute - midnight(day)
        if not self.is_india:
            return rules.crypto_expiry(leg, day, since)
        first = rules.first_india_expiry(day, since)
        return rules.india_expiry(leg, self._history.upcoming(self._underlying, first))

    def choose(self, leg: Leg, day: date, minute: int, expiry: date | None = None) -> Option:
        """Pick a contract with what was known just before `minute`, for the trade of `day`."""
        spot = self.spot(minute)
        expiry = expiry or self._expiry(leg, day_of(minute), minute)
        options = sorted(
            (
                option
                for option in self._history.contracts(self._underlying, expiry)
                if option.kind == leg.option
                and (option.listed_at is None or option.listed_at < minute)
                and abs(option.strike / spot - 1) <= FURTHEST
            ),
            key=lambda option: option.strike,
        )
        if not options:
            raise Missing(f"No {leg.option} contracts were found for {expiry:%d %b %Y}")
        if leg.strike.by in ("premium", "delta"):
            return self._by_price(leg, options, day, minute, spot)
        return options[rules.pick_strike(leg, [option.strike for option in options], spot)]

    def _by_price(
        self, leg: Leg, options: list[Option], day: date, minute: int, spot: float
    ) -> Option:
        """Find the strike whose premium or delta is closest, reading as few as possible.

        Both rise steadily with the strike for puts and fall for calls, so halving works.
        """
        today, wanted = day_of(minute), leg.strike.value
        end = day_of(self.exit_minute(options[0], day))

        def measure(option: Option) -> float | None:
            prices = self._history.option(option, today, end)[today]
            price = prices.last_close(minute - 1 - midnight(today), _FRESH)
            if price is None or leg.strike.by == "premium":
                return price
            left = option.expires_at - minute
            return pricing.delta(price, spot, option.strike, left, call=leg.option == "CE")

        money = bisect_right([option.strike for option in options], spot)
        found: dict[int, float] = {}
        low, high = 0, len(options) - 1
        while low <= high:
            middle = (low + high) // 2
            # Some strikes did not trade, so look at their neighbours too.
            for at in (middle, middle + 1, middle - 1, middle + 2, middle - 2):
                if low <= at <= high and (value := measure(options[at])) is not None:
                    found[at] = value
                    if (value > wanted) == (leg.option == "CE"):
                        low = at + 1
                    else:
                        high = at - 1
                    break
            else:  # nothing trades here, so move towards the money
                low, high = (middle + 3, high) if middle < money else (low, middle - 3)
        if not found:
            raise Missing(f"No {leg.option} price was found at {clock(minute)}")
        best = min(found, key=lambda at: abs(found[at] - wanted))
        if rules.is_other_delta(self.strategy, leg, found[best]):
            raise Missing(f"No {leg.option} with a delta near {wanted:g} traded at the entry")
        return options[best]

    def untraded(self, leg: LegResult, traded: set[date]) -> int:
        """Days on which an option was held without a single trade in it."""
        first, last = day_of(leg.opened_at), day_of(leg.closed_at)
        return sum(first < day <= last and day not in traded for day in self._days)

    def candles(self, option: Option, day: date, end: int) -> dict[int, Candle]:
        """Every minute of a contract from a day until the end of the trade.

        Options that are weeks from expiry have days without a trade. That cannot be known when
        a trade is opened, so leaving such trades out would be peeking. Their last price stays,
        and the report says how often that was.
        """
        candles: dict[int, Candle] = {}
        for each, prices in self._history.option(option, day, day_of(end)).items():
            may_be_empty = self.strategy.cycle is not None and each > day
            if not len(prices) and len(self._spots.get(each, ())) and not may_be_empty:
                raise Missing(f"No prices for {_name(option)} on {each:%d %b %Y}")
            candles |= prices.candles(midnight(each))
        return candles

    # Costs

    def slip(self, price: float, side: str, minute: int) -> tuple[float, float]:
        """Return the price an order really gets, and what that cost for one unit."""
        share = self._period.slippage_pct
        if not share:
            return price, 0.0
        floor = _INDIA_TICK if self.is_india else self.last_spot(minute) * _CRYPTO_FLOOR
        lost = max(price * share / 100, floor)
        worse = price + lost if side == "buy" else max(price - lost, 0.0)
        return worse, abs(worse - price)

    def fee(self, option: Option, side: str, units: float, price: float, minute: int) -> float:
        if self.is_india:
            value = units * price
            return terms.india_option_charges(self._underlying, side, value, day_of(minute))
        spot = self.last_spot(minute)
        return terms.delta_option_charges(units, price, spot, option.fee_rate, option.fee_cap)

    def settle(self, option: Option) -> tuple[float, float]:
        """Return an option's value at expiry, and the underlying's price it is based on."""
        return settle(option, self._spots[option.expiry])


@dataclass(slots=True)
class _Open:
    """A leg that is open now."""

    result: LegResult
    option: Option
    candles: dict[int, Candle]
    ends_at: int
    checks_from: int  # stops count from this minute
    reentries: int
    limits: LegLimits
    last: float  # the latest price


class Replay:
    """One trade, from its entry until everything is closed."""

    def __init__(self, test: Backtest, day: date, entry: Entry) -> None:
        self._test = test
        self._strategy = entry.strategy
        self._day = day
        self._start = entry.start
        self._expiry = entry.expiry
        self._traded: dict[str, set[date]] = {}  # the days on which each option traded
        self._open: list[_Open] = []
        self._waiting: list[_Open] = []  # stopped, and to be opened again
        self._closed: list[LegResult] = []

    def run(self) -> Trade:
        test, strategy = self._test, self._strategy
        for index, leg in enumerate(strategy.legs):
            option = test.choose(leg, self._day, self._start, self._expiry)
            if self._strategy.cycle is not None and any(
                each.option.symbol == option.symbol and each.result.side != leg.side
                for each in self._open
            ):
                raise Missing(f"Two legs would buy and sell the same option, {_name(option)}")
            end = test.exit_minute(option, self._day)
            candles = test.candles(option, self._day, end)
            soon = range(self._start, min(self._start + FILL_WITHIN, end))
            minute = next((each for each in soon if each in candles), None)
            if minute is None:
                raise Missing(f"{_name(option)} did not trade at {clock(self._start)}")
            self._enter(index, option, candles, end, minute, candles[minute][0], leg.reentries)
        entered = max(leg.result.opened_at for leg in self._open)
        expiry = self._open[0].option.expiry
        legs = [_as_payoff(leg) for leg in self._open]
        spot = test.spot(self._start)
        margin = estimate_margin(
            legs,
            payoff.worst_loss(legs),
            from_minute(self._start),
            {legs[0].contract.underlying: spot},
        )
        premium = sum(leg.sign * leg.units * leg.opened_price for leg in self._results())
        limits = TradeLimits.at_entry(strategy, premium)

        leaving = ""
        last = max(leg.ends_at for leg in self._open)
        for minute in [*test.minutes(self._start, last), last]:
            self._finish_due(minute)
            if leaving:
                self._leave(minute, leaving)
            self._reopen(minute)
            if not self._open and not self._waiting:
                break
            self._check_legs(minute)
            if minute < entered:
                continue
            leaving = limits.check(self._result()) or leaving

        closed = sorted(self._closed, key=lambda leg: (leg.opened_at, leg.leg))
        final = max(closed, key=lambda leg: leg.closed_at)
        return Trade(
            day=self._day,
            expiry=expiry,
            days_to_expiry=test.days_to_expiry(self._day, self._expiry),
            entered_at=entered,
            exited_at=final.closed_at,
            reason=final.reason,
            worst=min(limits.worst, sum(leg.net for leg in closed)),
            margin=float(margin.total),
            spot=spot,
            legs=closed,
            untraded=sum(test.untraded(leg, self._traded[leg.symbol]) for leg in closed),
        )

    def _results(self) -> list[LegResult]:
        return [leg.result for leg in self._open]

    def _enter(
        self,
        index: int,
        option: Option,
        candles: dict[int, Candle],
        ends_at: int,
        minute: int,
        price: float,
        reentries: int,
        *,
        midway: bool = False,
    ) -> None:
        leg = self._strategy.legs[index]
        self._traded.setdefault(option.symbol, set()).update(map(day_of, candles))
        paid, lost = self._test.slip(price, leg.side, minute)
        units = leg.lots * option.size
        result = LegResult(
            leg=index,
            symbol=option.symbol,
            strike=option.strike,
            kind=option.kind,
            expiry=option.expiry,
            side=leg.side,
            lots=leg.lots,
            units=units,
            opened_at=minute,
            opened_price=paid,
            slippage=lost * units,
            fees=self._test.fee(option, leg.side, units, paid, minute),
        )
        self._open.append(
            _Open(
                result=result,
                option=option,
                candles=candles,
                ends_at=ends_at,
                checks_from=minute + midway,
                reentries=reentries,
                limits=LegLimits.at_entry(leg, paid),
                last=price,
            )
        )

    def _exit(self, leg: _Open, minute: int, price: float, reason: str) -> None:
        result = leg.result
        side = "sell" if result.side == "buy" else "buy"
        got, lost = self._test.slip(price, side, minute)
        result.closed_at, result.closed_price, result.reason = minute, got, reason
        result.slippage += lost * result.units
        result.fees += self._test.fee(leg.option, side, result.units, got, minute)
        self._open.remove(leg)
        self._closed.append(result)

    def _exit_at_market(self, leg: _Open, minute: int, reason: str) -> None:
        """Take the first price from now on, or the last one if none follows soon."""
        soon = range(minute, minute + FILL_WITHIN)
        price = next((leg.candles[each][0] for each in soon if each in leg.candles), leg.last)
        self._exit(leg, minute, price, reason)

    def _leave(self, minute: int, reason: str) -> None:
        self._waiting.clear()
        for leg in list(self._open):
            self._exit_at_market(leg, minute, reason)

    def _finish_due(self, minute: int) -> None:
        """Close legs whose time has come. Those held to expiry are settled."""
        for leg in list(self._open):
            if minute >= leg.option.expires_at:
                self._settle(leg)
            elif minute >= leg.ends_at:
                self._exit_at_market(leg, minute, "time")
        self._waiting = [leg for leg in self._waiting if minute < leg.ends_at]

    def _settle(self, leg: _Open) -> None:
        option, result = leg.option, leg.result
        value, spot = self._test.settle(option)
        result.closed_at, result.closed_price, result.reason = option.expires_at, value, "expiry"
        if self._test.is_india:
            if result.side == "buy":
                result.fees += terms.india_exercise_tax(value * result.units, option.expiry)
        else:
            result.fees += terms.delta_option_charges(
                result.units, value, spot, option.fee_rate, option.fee_cap
            )
        self._open.remove(leg)
        self._closed.append(result)

    def _check_legs(self, minute: int) -> None:
        stopped = False
        for leg in list(self._open):
            candle = leg.candles.get(minute)
            if candle is None or minute < leg.result.opened_at:
                continue
            opened, high, low, leg.last = candle
            if minute < leg.checks_from:
                continue
            if (found := leg.limits.check(opened, high, low)) is None:
                continue
            reason, price = found
            self._exit(leg, minute, price, reason)
            if reason == "stop":
                stopped = True
                if leg.reentries:
                    self._waiting.append(leg)
        if stopped and self._strategy.move_to_cost:
            for leg in self._open:
                leg.limits.move_to_cost()

    def _reopen(self, minute: int) -> None:
        for old in list(self._waiting):
            index = old.result.leg
            rule = self._strategy.legs[index]
            option, candles, ends_at = old.option, old.candles, old.ends_at
            if rule.reenter == "now":
                try:
                    option = self._test.choose(rule, self._day, minute, self._expiry)
                    ends_at = min(self._test.exit_minute(option, self._day), old.ends_at)
                    candles = self._test.candles(option, day_of(minute), ends_at)
                except Missing:
                    self._waiting.remove(old)  # it can no longer be opened, so it stays closed
                    continue
            if (candle := candles.get(minute)) is None or minute >= ends_at:
                continue
            price, high, low, _ = candle
            if rule.reenter == "at_cost":
                cost = old.result.opened_price
                if not rules.is_back_at_cost(rule, cost, high, low):
                    continue
                price = min(price, cost) if rule.side == "sell" else max(price, cost)
            self._waiting.remove(old)
            midway = rule.reenter == "at_cost"
            self._enter(
                index, option, candles, ends_at, minute, price, old.reentries - 1, midway=midway
            )

    def _result(self) -> float:
        """Profit or loss now, after the charges so far."""
        return sum(leg.net for leg in self._closed) + sum(
            leg.result.sign * leg.result.units * (leg.last - leg.result.opened_price)
            - leg.result.fees
            for leg in self._open
        )


def settle(option: Option, spots: DayPrices) -> tuple[float, float]:
    """Return an option's value at expiry, and the underlying's price it is based on.

    `spots` are the underlying's prices on its last day.
    """
    # Both exchanges use the average of the last 30 minutes.
    end = option.expires_at - midnight(option.expiry)
    last = spots.close[(spots.minutes >= end - 30) & (spots.minutes < end)]
    if not len(last):
        raise Missing(f"No {option.underlying} prices at expiry")
    spot = float(last.mean())
    if option.settlement is not None:
        return option.settlement, spot
    gain = spot - option.strike if option.kind == "CE" else option.strike - spot
    return max(gain, 0.0), spot


def _at(day: date, moment: time) -> int:
    return midnight(day) + moment.hour * 60 + moment.minute


def _name(option: Option) -> str:
    return f"{option.underlying} {option.strike:g} {option.kind} {option.expiry:%d %b %Y}"


def _as_payoff(leg: _Open) -> payoff.Leg:
    result = leg.result
    return as_payoff(leg.option, result.sign * result.units, result.opened_price)


def as_payoff(option: Option, units: float, price: float) -> payoff.Leg:
    """Describe a holding to the code that works out margins. `units` is negative if sold."""
    underlying: Underlying = option.underlying
    contract = Contract(
        id=0,
        key=option.symbol,
        market=underlying.market,
        exchange="",
        kind=Kind.OPTION,
        underlying=underlying,
        expiry=option.expiry,
        expires_at=from_minute(option.expires_at),
        strike=Decimal(str(option.strike)),
        option_type=option.kind,
        symbol=option.symbol,
        lot=Decimal(1),
        tick=Decimal(1),
        multiplier=Decimal(1),
        trading_session=None,
        blocked=None,
    )
    return payoff.Leg(contract, Decimal(str(units)), Decimal(str(price)))
