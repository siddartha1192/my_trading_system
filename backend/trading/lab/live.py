"""Trades strategies written in code.

When a bar ends, the strategy is asked what it wants, on the same kind of bars as in its test.
A change becomes an alert to its signal, exactly like one from TradingView, so it passes the
same queue, risk checks, limits and kill switch as every other order.

It follows the rules of the simulation: it acts at the start of the next bar, watches the stops
and targets that the strategy gave, and after one of those waits until the strategy changes its
mind. An entry that waits at a price lasts for one bar. It is watched here like a stop, not left
with the broker, and is sent once the price is seen to have reached it.

When it is switched on it waits for the next new signal instead of joining a trade that its test
would have entered at another price.
"""

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import httpx
from sqlalchemy import Engine, exists, select
from sqlalchemy.orm import Session

from trading.alerts.service import raise_alert
from trading.backtest.history import HistoryError
from trading.backtest.sources import FyersSource
from trading.core.config import IST
from trading.core.service import heartbeat, run_until_stopped
from trading.lab.bars import INDIA_CLOSES, INDIA_OPENS, Bars
from trading.lab.engine import reached_orders
from trading.lab.market import Instruments, look_up
from trading.lab.models import LabLive, LabVersion
from trading.lab.prices import BarStore
from trading.lab.settings import Market as MarketSettings
from trading.lab.settings import fit_values
from trading.market_data import live_quotes
from trading.market_data.calendar import is_trading_day, last_trading_day
from trading.orders.venues import DELTA_LIVE
from trading.sandbox.client import Prices, Sandbox, SandboxDown, StrategyFailed
from trading.signals.models import FLAT, LONG, SHORT, Signal, SignalAccount, SignalTrade
from trading.signals.receiver import add_event

log = logging.getLogger(__name__)

NAME = "lab-runner"
SETTLE = timedelta(seconds=2)  # for the last trades of a bar to arrive
_WAIT_FOR_BAR = timedelta(seconds=20)
LATE = timedelta(seconds=90)
_RETRY = timedelta(seconds=15)
_CLOSED_ELSEWHERE = timedelta(seconds=60)
_LEVELS = ("stop", "target", "stop_distance", "target_distance", "trail_distance")

type LastPrices = Callable[[list[Instruments]], dict[str, float]]


@dataclass(frozen=True)
class Due:
    """The last bar that has ended, and since when it can be acted on."""

    end: datetime
    since: datetime


def last_bar(now: datetime, minutes: int, *, is_india: bool) -> Due | None:
    """None while the market is closed. What the last bar of a day said waits for the next
    opening, as an order would."""
    if not is_india:
        stamp = int(now.timestamp()) // 60 // minutes * minutes * 60
        end = datetime.fromtimestamp(stamp, UTC)
        return Due(end, end)
    local = now.astimezone(IST)
    clock = local.hour * 60 + local.minute
    if not is_trading_day(local.date()) or not INDIA_OPENS <= clock < INDIA_CLOSES:
        return None

    def at(day: date, minute: int) -> datetime:
        return datetime.combine(day, time(minute // 60, minute % 60), IST).astimezone(UTC)

    ended = (clock - INDIA_OPENS) // minutes if minutes < 1440 else 0
    if ended:
        end = at(local.date(), INDIA_OPENS + ended * minutes)
        return Due(end, end)
    return Due(at(last_trading_day(local.date()), INDIA_CLOSES), at(local.date(), INDIA_OPENS))


def next_step(
    row: LabLive,
    wants: int,
    again: bool,
    levels: dict[str, float],
    price: float,
    *,
    may_enter: bool,
    now: datetime,
    ordered: int = 0,
) -> str | None:
    """Update what it holds after a bar. Returns the side to ask for, or None for no change.

    `ordered` is the side that a waiting order entered during the bar. The strategy then wants
    that side from here on, which is not a new signal."""
    before, row.wants = row.wants, wants
    held = row.held
    if held is not None and wants == held["side"]:
        row.held = {**held, "stop": levels.get("stop"), "target": levels.get("target")}
        return None
    leaves = held is not None
    row.held = None
    is_new = wants not in (before, ordered) or again
    if not (wants != 0 and before is not None and is_new and may_enter):
        return FLAT if leaves else None
    return _enter(row, wants, levels, price, now)


def _enter(row: LabLive, side: int, levels: dict[str, float], price: float, now: datetime) -> str:
    row.held = {
        "side": side,
        "price": price,
        "best": price,
        "since": now.isoformat(),
        **{name: levels.get(name) for name in _LEVELS},
    }
    return LONG if side > 0 else SHORT


def arrived(waiting: dict[str, Any], price: float) -> int:
    """The side of the waiting entry that the price has reached, or 0."""
    if waiting.get("long_at") is not None and price >= waiting["long_at"]:
        return 1
    if waiting.get("short_at") is not None and price <= waiting["short_at"]:
        return -1
    return 0


def _last(columns: Prices) -> dict[str, float]:
    """The last value of each, if it has one."""
    return {name: float(v[-1]) for name, v in columns.items() if v[-1] == v[-1]}


def reached(held: dict[str, Any], price: float) -> str | None:
    """Which level the price has reached, if any. Keeps the best price for a trailing stop."""
    side = held["side"]
    stops = []
    if held["stop"] is not None:
        stops.append((held["stop"], "stop"))
    if held["stop_distance"] is not None:
        stops.append((held["price"] - side * held["stop_distance"], "stop"))
    if held["trail_distance"] is not None:
        stops.append((held["best"] - side * held["trail_distance"], "trailing stop"))
    targets = []
    if held["target"] is not None:
        targets.append(held["target"])
    if held["target_distance"] is not None:
        targets.append(held["price"] + side * held["target_distance"])
    for level, name in stops:
        if (price - level) * side <= 0:
            return f"The price reached its {name} at {level:,.2f}"
    for level in targets:
        if (price - level) * side >= 0:
            return f"The price reached its target at {level:,.2f}"
    held["best"] = max(held["best"], price) if side > 0 else min(held["best"], price)
    return None


class Runner:
    def __init__(
        self,
        engine: Engine,
        store: BarStore,
        last_prices: LastPrices,
        make_box: Callable[[], Sandbox] = Sandbox,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._engine = engine
        self._store = store
        self._last_prices = last_prices
        self._make_box = make_box
        self._clock = clock
        self._retry_at: dict[int, datetime] = {}
        self._watched_at = datetime.min.replace(tzinfo=UTC)

    def step(self) -> None:
        with Session(self._engine) as session:
            ids = session.scalars(
                select(LabLive.signal_id)
                .join(Signal, Signal.id == LabLive.signal_id)
                .where(Signal.removed_at.is_(None))
                .order_by(LabLive.signal_id)
            ).all()
        failed: Exception | None = None
        for signal_id in ids:
            heartbeat(NAME)
            now = self._clock()
            if self._retry_at.get(signal_id, now) > now:
                continue
            try:
                self._look(signal_id)
                self._retry_at.pop(signal_id, None)
            except (HistoryError, StrategyFailed, SandboxDown, ValueError) as exc:
                self._retry_at[signal_id] = now + _RETRY
                self._trouble(signal_id, str(exc))
            except Exception as exc:  # one strategy's trouble must not stop the others
                log.exception("strategy of signal %d", signal_id)
                self._retry_at[signal_id] = now + _RETRY
                self._trouble(signal_id, "Something went wrong. The server log has details")
                failed = exc
        self._watch_levels()
        if failed is not None:
            raise failed

    def _trouble(self, signal_id: int, problem: str) -> None:
        with Session(self._engine) as session:
            row = session.get_one(LabLive, signal_id, with_for_update=True)
            if row.problem != problem[:500]:
                row.problem = problem[:500]
                signal = session.get_one(Signal, signal_id)
                more = " It holds a trade whose exit it cannot check." if row.held else ""
                raise_alert(session, f"{signal.name}: cannot read the market", problem + more)
            session.commit()

    # When a bar ends

    def _look(self, signal_id: int) -> None:
        now = self._clock()
        with Session(self._engine) as session:
            row = session.get_one(LabLive, signal_id)
            signal = session.get_one(Signal, signal_id)
            settings = MarketSettings.model_validate(row.settings)
            item = look_up(session, settings, now)
            if not signal.is_on and row.held is None:
                if row.wants is not None or row.last_bar is not None:
                    # It starts afresh when switched on.
                    row.wants = row.last_bar = row.waiting = None
                    session.commit()
                return
            due = last_bar(now, settings.minutes, is_india=item.is_india)
            if due is None or now < due.since + SETTLE or row.last_bar == due.end:
                return
            code = session.get_one(LabVersion, row.version_id).code
            since = row.since
        bars = self._store.current(item, settings.minutes, since)
        if not len(bars):
            raise HistoryError(f"There are no prices of {item.name}")
        got = datetime.fromtimestamp(int(bars.ends[-1]) * 60, UTC)
        if got < due.end and now < due.since + _WAIT_FOR_BAR:
            return  # the bar has ended, and its prices are not there yet
        self._act(signal_id, settings, item, bars, code, due)

    def _act(
        self,
        signal_id: int,
        settings: MarketSettings,
        item: Instruments,
        bars: Bars,
        code: str,
        due: Due,
    ) -> None:
        with self._make_box() as box:
            values = fit_values(box.load(code), settings.values)
            box.prices(bars)
            wishes = box.run(values, seconds=30)
        wants = int(wishes.position[-1])
        if (settings.direction, wants) in (("long", -1), ("short", 1)):
            wants = 0
        again = bool(wishes.entry is not None and wishes.entry[-1])
        levels, orders = _last(wishes.levels), _last(wishes.orders)
        if settings.direction != "both":
            orders.pop("short_at" if settings.direction == "long" else "long_at", None)
        ordered = int(reached_orders(bars, wishes, settings.direction)[0][-1])
        now = self._clock()
        # Stops are measured from where the trade starts, which can be far from the last close
        # after a night.
        price = self._last_prices([item]).get(item.symbol) or float(bars.close[-1])
        with Session(self._engine) as session:
            signal = session.get_one(Signal, signal_id, with_for_update=True)
            row = session.get_one(LabLive, signal_id, with_for_update=True)
            if row.last_bar == due.end or signal.removed_at is not None:
                return
            knew = row.wants is not None
            may_enter = (
                signal.is_on and now <= due.since + LATE and not self._closing(settings, now)
            )
            if row.waiting is not None and ordered and row.wants != ordered:
                raise_alert(
                    session,
                    f"{signal.name}: an entry was missed",
                    "The price reached it, but only so briefly that it was not seen. A test would"
                    " show this trade. It waits for the next one.",
                )
            side = next_step(
                row, wants, again, levels, price, may_enter=may_enter, now=now, ordered=ordered
            )
            # As at the start of a market entry, the first bar it sees only shows where it stands.
            waits = bool(orders) and wants == 0 and may_enter and knew
            row.waiting = {**levels, **orders} if waits else None
            row.last_bar, row.problem, row.checked_at = due.end, None, now
            if side is not None:
                self._ask_for(session, signal, side, f"At the end of the bar, {price:,.2f}", now)
            session.commit()

    def _closing(self, settings: MarketSettings, now: datetime) -> bool:
        if settings.close_at is None:
            return False
        local = now.astimezone(IST)
        return local.hour * 60 + local.minute >= settings.close_at

    def _ask_for(
        self, session: Session, signal: Signal, side: str, why: str, now: datetime
    ) -> None:
        body = json.dumps({"position": side, "sent": now.isoformat(), "why": why})
        add_event(session, signal.id, body, sender=signal.name, source="strategy", now=now)

    # Between bars

    def _watch_levels(self) -> None:
        now = self._clock()
        if now - self._watched_at < timedelta(seconds=3):
            return
        self._watched_at = now
        with Session(self._engine) as session:
            active = session.execute(
                select(LabLive, Signal)
                .join(Signal, Signal.id == LabLive.signal_id)
                .where(
                    LabLive.held.is_not(None) | LabLive.waiting.is_not(None),
                    Signal.removed_at.is_(None),
                )
            ).tuples()
            watched: dict[int, Instruments] = {}
            for row, signal in active:
                settings = MarketSettings.model_validate(row.settings)
                if row.held is None:
                    if not signal.is_on or self._closing(settings, now):
                        row.waiting = None
                        continue
                    item = look_up(session, settings, now)
                    due = last_bar(now, settings.minutes, is_india=item.is_india)
                    # It waits for one bar. What the next one says may have to be read first.
                    if due is not None and due.end == row.last_bar:
                        watched[signal.id] = item
                elif self._closing(settings, now):
                    self._let_go(session, signal, row, "The daily closing time", now)
                elif self._ended_elsewhere(session, signal, row, now):
                    self._let_go(session, signal, row, "Its trade was closed elsewhere", now)
                elif any(row.held[name] is not None for name in _LEVELS):
                    item = look_up(session, settings, now)
                    if last_bar(now, settings.minutes, is_india=item.is_india) is not None:
                        watched[signal.id] = item
            session.commit()
        if not watched:
            return
        unique = {item.symbol: item for item in watched.values()}
        try:
            prices = self._last_prices(list(unique.values()))
        except HistoryError as exc:
            for signal_id in watched:
                self._trouble(signal_id, str(exc))
            return
        for signal_id, item in watched.items():
            if (price := prices.get(item.symbol)) is None:
                continue
            with Session(self._engine) as session:
                signal = session.get_one(Signal, signal_id, with_for_update=True)
                row = session.get_one(LabLive, signal_id, with_for_update=True)
                if row.held is not None:
                    held = dict(row.held)
                    if (why := reached(held, price)) is not None:
                        self._let_go(session, signal, row, why, now)
                    elif held != row.held:
                        row.held = held
                elif row.waiting is not None and signal.is_on:
                    waiting = row.waiting
                    if (side := arrived(waiting, price)) != 0:
                        row.wants, row.waiting = side, None
                        level = waiting["long_at" if side > 0 else "short_at"]
                        asked = _enter(row, side, waiting, price, now)
                        why = f"The price reached the entry at {level:,.2f}"
                        self._ask_for(session, signal, asked, why, now)
                session.commit()

    def _let_go(
        self, session: Session, signal: Signal, row: LabLive, why: str, now: datetime
    ) -> None:
        row.held = None
        self._ask_for(session, signal, FLAT, why, now)

    def _ended_elsewhere(
        self, session: Session, signal: Signal, row: LabLive, now: datetime
    ) -> bool:
        """Every account's trade has ended, by a risk limit, by hand or because it was refused."""
        assert row.held is not None
        if now - datetime.fromisoformat(row.held["since"]) < _CLOSED_ELSEWHERE:
            return False
        busy = exists().where(
            SignalTrade.signal_id == signal.id, SignalTrade.ended_at.is_(None)
        ) | exists().where(SignalAccount.signal_id == signal.id, SignalAccount.next.is_not(None))
        return not session.scalar(select(busy))


def last_prices(engine: Engine, client: httpx.Client) -> LastPrices:
    """The last trade of each symbol."""

    def ask(items: list[Instruments]) -> dict[str, float]:
        found: dict[str, float] = {}
        for item in items:
            if item.source != "delta":
                continue
            try:
                reply = client.get(f"{DELTA_LIVE}/v2/tickers/{item.symbol}", timeout=10)
                price = float(reply.json()["result"]["close"])
            except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                raise HistoryError(f"Delta did not give a price of {item.symbol}") from exc
            found[item.symbol] = price
        symbols = [item.symbol for item in items if item.source == "fyers"]
        streamed = live_quotes.read(engine, symbols, datetime.now(UTC)).quotes
        found |= {symbol: float(quote["lp"]) for symbol, quote in streamed.items()}
        symbols = [symbol for symbol in symbols if symbol not in found]
        if symbols:
            fyers = FyersSource(engine, client, datetime.now(IST).date())
            for start in range(0, len(symbols), 50):
                part = symbols[start : start + 50]
                quotes = fyers._ask(lambda login, part=part: fyers._rest.quotes(login, part))  # type: ignore[misc]
                live_quotes.confirm(engine, quotes, datetime.now(UTC))
                for symbol, quote in quotes.items():
                    if (price := float(quote.get("lp") or 0)) > 0:
                        found[symbol] = price
        return found

    return ask


def main(engine: Engine) -> None:
    with httpx.Client() as client:
        runner = Runner(engine, BarStore(engine, client), last_prices(engine, client))
        run_until_stopped(NAME, lambda _: runner.step(), every_seconds=0.5)
