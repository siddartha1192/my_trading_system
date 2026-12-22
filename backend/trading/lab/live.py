"""Trades strategies written in code.

When a bar ends, the strategy is asked what it wants, on the same kind of bars as in its test.
A change becomes an alert to its signal, exactly like one from TradingView, so it passes the
same queue, risk checks, limits and kill switch as every other order.

It follows the rules of the simulation: it acts at the start of the next bar, watches the stops
and targets that the strategy gave, and after one of those waits until the strategy changes its
mind. When it is switched on it waits for the next new signal instead of joining a trade that
its test would have entered at another price.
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
from trading.lab.market import Instruments, look_up
from trading.lab.models import LabLive, LabVersion
from trading.lab.prices import BarStore
from trading.lab.settings import Market as MarketSettings
from trading.lab.settings import fit_values
from trading.market_data.calendar import is_trading_day, last_trading_day
from trading.orders.venues import DELTA_LIVE
from trading.sandbox.client import Sandbox, SandboxDown, StrategyFailed
from trading.signals.models import FLAT, LONG, SHORT, Signal, SignalAccount, SignalTrade
from trading.signals.receiver import add_event

log = logging.getLogger(__name__)

NAME = "lab-runner"
SETTLE = timedelta(seconds=2)  # for the last trades of a bar to arrive
_WAIT_FOR_BAR = timedelta(seconds=20)
LATE = timedelta(seconds=90)
_RETRY = timedelta(seconds=15)
_CLOSED_ELSEWHERE = timedelta(seconds=60)
_WARM_UP_BARS = 3000
_LEVELS = ("stop", "target", "stop_distance", "target_distance", "trail_distance")

type LastPrices = Callable[[list[Instruments]], dict[str, float]]


def first_day(settings: MarketSettings, today: date, *, is_india: bool) -> date:
    """Enough history for slow averages to settle, and the same start every time."""
    if settings.minutes >= 1440:
        return today - timedelta(days=365 * 4)
    a_day = -(-(INDIA_CLOSES - INDIA_OPENS) // settings.minutes) if is_india else 1440
    if not is_india:
        a_day = 1440 // settings.minutes
    days = _WARM_UP_BARS / a_day * (1.5 if is_india else 1)
    return today - timedelta(days=int(days) + 5)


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
) -> str | None:
    """Update what it holds after a bar. Returns the side to ask for, or None for no change."""
    before, row.wants = row.wants, wants
    held = row.held
    if held is not None and wants == held["side"]:
        row.held = {**held, "stop": levels.get("stop"), "target": levels.get("target")}
        return None
    leaves = held is not None
    row.held = None
    enters = wants != 0 and before is not None and (wants != before or again) and may_enter
    if not enters:
        return FLAT if leaves else None
    row.held = {
        "side": wants,
        "price": price,
        "best": price,
        "since": now.isoformat(),
        **{name: levels.get(name) for name in _LEVELS},
    }
    return LONG if wants > 0 else SHORT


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
                    row.wants = row.last_bar = None  # it starts afresh when switched on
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
        levels = {
            name: float(values[-1])
            for name, values in wishes.levels.items()
            if values[-1] == values[-1]
        }
        now = self._clock()
        # Stops are measured from where the trade starts, which can be far from the last close
        # after a night.
        price = self._last_prices([item]).get(item.symbol) or float(bars.close[-1])
        with Session(self._engine) as session:
            signal = session.get_one(Signal, signal_id, with_for_update=True)
            row = session.get_one(LabLive, signal_id, with_for_update=True)
            if row.last_bar == due.end or signal.removed_at is not None:
                return
            may_enter = (
                signal.is_on and now <= due.since + LATE and not self._closing(settings, now)
            )
            side = next_step(row, wants, again, levels, price, may_enter=may_enter, now=now)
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
            holding = session.execute(
                select(LabLive, Signal)
                .join(Signal, Signal.id == LabLive.signal_id)
                .where(LabLive.held.is_not(None), Signal.removed_at.is_(None))
            ).tuples()
            watched: dict[int, Instruments] = {}
            for row, signal in holding:
                settings = MarketSettings.model_validate(row.settings)
                assert row.held is not None
                if self._closing(settings, now):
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
        if symbols:
            fyers = FyersSource(engine, client, datetime.now(IST).date())
            for start in range(0, len(symbols), 50):
                part = symbols[start : start + 50]
                quotes = fyers._ask(lambda login, part=part: fyers._rest.quotes(login, part))  # type: ignore[misc]
                for symbol, quote in quotes.items():
                    if (price := float(quote.get("lp") or 0)) > 0:
                        found[symbol] = price
        return found

    return ask


def main(engine: Engine) -> None:
    with httpx.Client() as client:
        runner = Runner(engine, BarStore(engine, client), last_prices(engine, client))
        run_until_stopped(NAME, lambda _: runner.step(), every_seconds=0.5)
