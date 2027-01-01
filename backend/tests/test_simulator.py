"""The option simulator: no look-ahead, no needless downloads, and sums that can be checked."""

import math
import threading
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any

import numpy as np
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, delete, insert, select, update
from sqlalchemy.orm import Session

from tests.test_api import sign_in
from tests.test_backtest import FakeSource, flat
from tests.test_backtest import each_day as days_between
from trading.backtest.definition import Underlying
from trading.backtest.history import DayPrices, HistoryError, Option, Stopped, from_minute, midnight
from trading.core.config import IST
from trading.instruments.models import ContractSpec, Instrument
from trading.market_data.calendar import is_trading_day
from trading.market_data.models import OptionSnapshot
from trading.risk.options import value
from trading.simulator import maths
from trading.simulator.maths import YEAR, Holding
from trading.simulator.models import SimulatorLoad
from trading.simulator.service import Desk, Loader

MONDAY = date(2026, 12, 14)
EXPIRY = date(2026, 12, 15)

type Ask = Callable[..., dict[str, Any]]


def at(clock: str, day: date = MONDAY) -> str:
    return f"{day}T{clock}:00+05:30"


def position(strike: float, kind: str, side: str, **more: Any) -> dict[str, Any]:
    return {
        "id": f"{strike}{kind}{side}",
        "expiry": str(more.pop("expiry", EXPIRY)),
        "strike": strike,
        "kind": kind,
        "side": side,
        "lots": 1000,  # 1 BTC
        "opened_at": at("10:00"),
        **more,
    }


@pytest.fixture
def source() -> FakeSource:
    return FakeSource()


@pytest.fixture
def ask(
    client: TestClient,
    db: Session,
    engine: Engine,
    source: FakeSource,
    monkeypatch: pytest.MonkeyPatch,
) -> Ask:
    """Asks for a moment, and does the download when one is queued."""
    sign_in(client, db)
    desk = Desk(engine, lambda *_: source)
    monkeypatch.setattr("trading.api.simulator.desk", lambda: desk)
    loader = Loader(engine, lambda *_: source)

    def ask(
        moment: str,
        positions: list[dict[str, Any]] | None = None,
        *,
        load: bool = True,
        underlying: str = "BTC",
        expiry: date | None = None,
        **more: Any,
    ) -> dict[str, Any]:
        setup = {
            "underlying": underlying,
            "at": moment,
            "expiry": str(expiry) if expiry else None,
            "positions": positions or [],
        }

        def once() -> dict[str, Any]:
            reply = client.post("/api/simulator/view", json={"setup": setup, **more})
            assert reply.status_code == 200, reply.text
            found: dict[str, Any] = reply.json()
            return found

        answer = once()
        if load and answer["state"] == "loading":
            assert loader.step(threading.Event())
            more.pop("again", None)
            answer = once()
        return answer["view"] if load and answer["state"] == "ready" else answer

    return ask


# Downloads


def test_a_day_is_downloaded_once(ask: Ask, source: FakeSource) -> None:
    held = [position(50_000, "CE", "sell"), position(50_000, "PE", "sell")]
    assert ask(at("10:00"), held, load=False)["state"] == "loading"
    assert source.asked == []  # a request never downloads by itself
    ask(at("10:00"), held)
    calls = len(source.asked)
    assert calls > 0
    for clock in ("10:01", "16:00", "09:00", "17:29"):
        view = ask(at(clock), held, load=False)
        assert view["state"] == "ready"
        shown = datetime.fromisoformat(view["view"]["at"])
        assert shown == datetime.fromisoformat(at(clock))
    # Other sizes, sides and what-ifs are worked out from the same prices.
    other = [{**held[0], "side": "buy", "lots": 5}, held[1]]
    assert ask(at("11:00"), other, load=False, vol_shift=0.2)["state"] == "ready"
    assert len(source.asked) == calls


def test_the_same_request_is_queued_once(ask: Ask, db: Session) -> None:
    for clock in ("10:00", "10:01", "10:02"):
        ask(at(clock), load=False)
    assert len(db.scalars(select(SimulatorLoad)).all()) == 1


def test_a_failed_download_waits_for_the_user(ask: Ask, source: FakeSource, engine: Engine) -> None:
    def refuse(*_: Any) -> Any:
        raise HistoryError("Not today")

    fetch, source.fetch = source.fetch, refuse  # type: ignore[method-assign]
    for _ in range(2):
        answer = ask(at("10:00"))
        assert (answer["state"], answer["error"]) == ("failed", "Not today")
    assert not Loader(engine, lambda *_: source).step(threading.Event())  # nothing is queued
    source.fetch = fetch  # type: ignore[method-assign]
    assert ask(at("10:00"), again=True)["spot"] == 50_000


def test_what_nobody_waits_for_is_not_downloaded(
    ask: Ask, db: Session, engine: Engine, source: FakeSource
) -> None:
    ask(at("10:00"), load=False)
    db.execute(update(SimulatorLoad).values(asked_at=datetime.now(UTC) - timedelta(minutes=1)))
    db.commit()
    assert not Loader(engine, lambda *_: source).step(threading.Event())
    assert source.asked == []


def test_a_download_that_was_cut_off_is_done_again(ask: Ask, db: Session, engine: Engine) -> None:
    ask(at("10:00"), load=False)
    loader = Loader(engine, lambda *_: FakeSource())
    for attempts, status in ((1, "waiting"), (3, "failed")):
        db.execute(update(SimulatorLoad).values(status="running", attempts=attempts))
        db.commit()
        loader.recover()
        assert db.scalar(select(SimulatorLoad.status)) == status


# Days that are prepared


def prepare(client: TestClient, day: date = MONDAY, underlying: str = "BTC", **more: Any) -> Any:
    setup = {"underlying": underlying, "at": at("10:00", day), "expiry": None, "positions": []}
    reply = client.post("/api/simulator/prepare", json={"setup": setup, **more})
    assert reply.status_code == 200, reply.text
    return reply.json()


def test_the_next_days_are_there_before_the_clock_is(
    ask: Ask, client: TestClient, engine: Engine, source: FakeSource
) -> None:
    ask(at("10:00"))
    loader = Loader(engine, lambda *_: source)
    seen = []
    while True:
        states = [(day["day"][-2:], day["state"]) for day in prepare(client)["days"]]
        seen.append(states)
        if not loader.step(threading.Event()):
            break
    # First the evening of this day, whose contracts are others. Then the days after it, one by
    # one, because only prices tell on which day the exchange was open next.
    assert seen[0] == [("14", "loading")]
    assert seen[1] == [("15", "loading")]
    assert [("15", "ready"), ("16", "loading")] in seen
    assert seen[-1] == [("15", "ready"), ("16", "ready")]
    calls = len(source.asked)
    assert ask(at("18:00"), load=False)["state"] == "ready"
    for day in (15, 16):
        for clock in ("00:01", "09:15", "18:00"):
            view = ask(at(clock, date(2026, 12, day)), load=False, step=1)
            assert (view["state"], view["view"]["day"]) == ("ready", f"2026-12-{day}")
    assert len(source.asked) == calls


def test_nothing_is_prepared_after_the_last_day(client: TestClient, ask: Ask) -> None:
    yesterday = datetime.now(IST).date() - timedelta(days=1)
    found = prepare(client, yesterday)
    assert ([day["day"] for day in found["days"]], found["last"]) == ([str(yesterday)], True)


def test_what_the_user_waits_for_comes_first(
    ask: Ask, client: TestClient, db: Session, engine: Engine, source: FakeSource
) -> None:
    ask(at("10:00"))
    prepare(client)
    friday = date(2026, 12, 18)

    def first_need() -> str | None:
        return db.scalar(select(SimulatorLoad.need["day"].as_string()).limit(1).where(
            SimulatorLoad.status == "done"
        ).order_by(SimulatorLoad.finished_at.desc()))  # fmt: skip

    ask(at("10:00", friday), load=False)
    db.execute(  # even if it was asked for before
        update(SimulatorLoad)
        .where(SimulatorLoad.is_background.is_(False))
        .values(asked_at=SimulatorLoad.asked_at - timedelta(seconds=5))
    )
    db.commit()
    assert Loader(engine, lambda *_: source).step(threading.Event())
    assert first_need() == str(friday)


def test_preparing_makes_way(
    ask: Ask, client: TestClient, db: Session, engine: Engine, source: FakeSource
) -> None:
    ask(at("10:00"))
    prepare(client)
    background = SimulatorLoad.is_background
    db.execute(update(SimulatorLoad).where(background).values(status="running"))
    db.commit()
    ask(at("10:00", date(2026, 12, 18)), load=False)
    assert db.scalar(select(SimulatorLoad.cancel_requested).where(background))
    # It starts again later, and is not stopped at once by the old request.
    db.execute(update(SimulatorLoad).where(background).values(status="waiting"))
    db.execute(delete(SimulatorLoad).where(~background))
    db.commit()

    fetch = source.fetch

    def stopped(*given: Any) -> Any:
        raise Stopped

    source.fetch = stopped  # type: ignore[method-assign]
    loader = Loader(engine, lambda *_: source)
    assert loader.step(threading.Event())
    row = db.execute(select(SimulatorLoad.status, SimulatorLoad.cancel_requested)).one()
    assert tuple(row) == ("waiting", False)
    source.fetch = fetch  # type: ignore[method-assign]
    assert loader.step(threading.Event())
    assert ask(at("18:00"), load=False)["state"] == "ready"


def test_a_failure_nobody_saw_is_tried_again(
    ask: Ask, client: TestClient, engine: Engine, source: FakeSource
) -> None:
    ask(at("10:00"))

    def refuse(*_: Any) -> Any:
        raise HistoryError("Not today")

    fetch, source.fetch = source.fetch, refuse  # type: ignore[method-assign]
    prepare(client)
    assert Loader(engine, lambda *_: source).step(threading.Event())
    assert prepare(client)["days"][0]["state"] == "failed"
    source.fetch = fetch  # type: ignore[method-assign]
    assert ask(at("18:00"))["day"] == str(MONDAY)


def test_a_small_daily_limit_is_left_to_the_user(ask: Ask, client: TestClient, db: Session) -> None:
    """Nifty needs Fyers, and only its Prime plan has calls to spare."""
    assert prepare(client, underlying="NIFTY")["days"][0]["state"] == "skipped"
    assert db.scalars(select(SimulatorLoad)).all() == []


# What is shown


def test_nothing_is_known_before_it_happened(ask: Ask, source: FakeSource) -> None:
    jump = {11 * 60: 53_000.0}
    source.spot[MONDAY] = flat(50_000, jump)
    source.prices[f"CE-50000-{EXPIRY:%d%m}"] = flat(500, {11 * 60: 3200.0})
    held = [position(50_000, "CE", "sell")]
    before = ask(at("11:00"), held, expiry=EXPIRY)
    after = ask(at("11:01"), held, expiry=EXPIRY)
    # The minute that starts at 11:00 is over at 11:01.
    assert (before["spot"], after["spot"]) == (50_000, 53_000)
    assert before["positions"][0]["pnl"] == 0
    assert after["positions"][0]["pnl"] == pytest.approx(-2700)
    assert before["totals"]["course"][-1]["at"] == before["at"]
    assert {item["pnl"] for item in before["totals"]["course"]} == {0}
    assert {item["price"] for item in before["straddle"]} == {1000}


def test_strikes_do_not_tell_where_the_price_goes(ask: Ask, source: FakeSource) -> None:
    source.spot[MONDAY] = flat(50_000, {11 * 60: 52_000.0})
    strikes = [row["strike"] for row in ask(at("10:00"), around=1)["chain"]["rows"]]
    assert strikes == [47_000, 48_000, 49_000, 50_000, 51_000, 52_000, 53_000]


def test_an_iron_condor(ask: Ask, source: FakeSource) -> None:
    for name, price in {
        "CE-52000": 300.0,
        "PE-48000": 250,
        "CE-53000": 100,
        "PE-47000": 90,
    }.items():
        source.prices[f"{name}-{EXPIRY:%d%m}"] = flat(price)
    held = [
        position(52_000, "CE", "sell"),
        position(48_000, "PE", "sell"),
        position(53_000, "CE", "buy"),
        position(47_000, "PE", "buy"),
    ]
    totals = ask(at("10:00"), held)["totals"]
    outlook = totals["outlook"]
    assert totals["premium"] == pytest.approx(360)
    assert (outlook["best"], outlook["worst"]) == (pytest.approx(360), pytest.approx(-640))
    assert outlook["breakevens"] == [pytest.approx(47_640), pytest.approx(52_360)]
    assert 0.5 < outlook["chance"] < 1
    assert outlook["margin"] == pytest.approx(640)  # Delta's own rules are not known
    # Without the bought call, a rise can cost any amount.
    held[2]["counts"] = False
    assert ask(at("10:00"), held)["totals"]["outlook"]["worst"] is None


class NiftySource(FakeSource):
    """Nifty on 9 December 2026 with the options of 29 December, at a volatility of 13.5%."""

    SPOT, EXPIRY = 25_938.35, date(2026, 12, 29)
    TRADED = {"PE-25750": 196.55, "PE-25850": 229.05, "CE-26050": 341.65, "CE-26150": 292.95}

    def expiries(self, underlying: Underlying, first: date, last: date) -> list[date]:
        return [self.EXPIRY] if first <= self.EXPIRY <= last else []

    def contracts(self, underlying: Underlying, expiry: date, *, monthly: bool) -> list[Option]:
        return [
            Option(
                symbol=f"{kind}-{strike}", underlying=underlying, expiry=expiry,
                expires_at=midnight(expiry) + 930, strike=strike, kind=kind, size=65,
            )
            for strike in range(24_500, 27_550, 50)
            for kind in ("CE", "PE")
        ]  # fmt: skip

    def fetch(
        self, symbol: str, first: date, last: date, expiry: date | None
    ) -> dict[date, DayPrices]:
        price = self.SPOT
        if symbol != "SPOT":
            kind, strike = symbol.split("-")
            numbers = (
                np.array([each]) for each in (price * 1.0055, float(strike), 20 / 365, 0.135)
            )
            sign = np.array([1.0 if kind == "CE" else -1.0])
            price = self.TRADED.get(symbol) or float(value(*numbers, sign, np.zeros(1))[0])
        return {day: flat(price) for day in days_between(first, last)}


def test_the_margin_in_india(
    client: TestClient, ask: Ask, engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A broker wants 2% of the contract value for each sold option, however well it is covered.

    With the file of NSE Clearing for that day this trade needs 74,279: 6,774 for the price
    risk and 67,505 of exposure.
    """
    source = NiftySource()
    monkeypatch.setattr("trading.api.simulator.desk", lambda: Desk(engine, lambda *_: source))
    day, expiry = date(2026, 12, 9), source.EXPIRY
    held = [
        position(strike, kind, side, expiry=expiry, lots=1, opened_at=at("10:00", day))
        for strike, kind, side in (
            (25_750, "PE", "buy"),
            (25_850, "PE", "sell"),
            (26_050, "CE", "sell"),
            (26_150, "CE", "buy"),
        )
    ]
    assert ask(at("10:00", day), held, load=False, underlying="NIFTY")["state"] == "loading"
    assert Loader(engine, lambda *_: source).step(threading.Event())
    totals = ask(at("10:00", day), held, underlying="NIFTY")["totals"]
    outlook = totals["outlook"]
    assert totals["premium"] == pytest.approx(5278)
    assert (outlook["best"], outlook["worst"]) == (pytest.approx(5278), pytest.approx(-1222))
    assert outlook["margin_parts"]["exposure"] == pytest.approx(67_440, abs=1)
    assert outlook["margin_parts"]["price_risk"] == pytest.approx(6_774, rel=0.1)
    assert outlook["margin"] == pytest.approx(74_279, rel=0.01)


class MovedExpiries(NiftySource):
    """Fyers' list around the 24th of November 2026, a holiday. It still has the 31st of
    December, on which the contracts of the 29th were first going to expire."""

    DAYS = (
        date(2026, 11, 17), date(2026, 11, 23), date(2026, 12, 1), date(2026, 12, 8),
        date(2026, 12, 15), date(2026, 12, 22), date(2026, 12, 29), date(2026, 12, 31),
        date(2027, 1, 5), date(2027, 1, 12), date(2027, 1, 19), date(2027, 1, 25),
    )  # fmt: skip

    def expiries(self, underlying: Underlying, first: date, last: date) -> list[date]:
        return [day for day in self.DAYS if first <= day <= last]


def test_the_expiries_of_the_exchange(
    ask: Ask, engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, day = MovedExpiries(), date(2026, 11, 23)
    desk = Desk(engine, lambda *_: source)
    monkeypatch.setattr("trading.api.simulator.desk", lambda: desk)

    def look(expiry: date | None, held: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        more: dict[str, Any] = {"underlying": "NIFTY", "expiry": expiry, "load": False}
        if ask(at("10:00", day), held, **more)["state"] == "loading":
            assert Loader(engine, lambda *_: source).step(threading.Event())
        found: dict[str, Any] = ask(at("10:00", day), held, **more)["view"]
        return found

    view = look(None)
    assert view["expiries"] == [
        "2026-11-23", "2026-12-01", "2026-12-08", "2026-12-15", "2026-12-22", "2026-12-29",
        "2027-01-25",
    ]  # fmt: skip
    notes = {note["expiry"]: (note["monthly"], note["moved_from"]) for note in view["expiry_notes"]}
    assert notes["2026-11-23"] == (True, "2026-11-24")
    assert notes["2026-12-22"] == (False, None)
    assert notes["2026-12-29"] == (True, None)
    assert notes["2027-01-25"] == (True, "2027-01-26")
    # A setup that was left at the day that is gone shows the one that took its place.
    assert look(date(2026, 12, 31))["chain"]["expiry"] == "2026-12-29"
    # What a position can be moved to is there even if another expiry is on the screen.
    held = [
        position(25_900, "PE", "sell", expiry=date(2026, 12, 8), lots=1, opened_at=at("09:30", day))
    ]
    strikes = look(None, held)["strikes"]
    assert strikes == {"2026-12-08": dict.fromkeys(("CE", "PE"), list(range(24_500, 27_550, 50)))}


def test_a_strike_is_offered_once_it_is_listed(ask: Ask, source: FakeSource) -> None:
    source.listed_at = {55_000: midnight(MONDAY) + 11 * 60}
    held = [position(50_000, "CE", "sell")]
    before, after = (ask(at(clock), held)["strikes"][str(EXPIRY)] for clock in ("11:00", "11:01"))
    assert (before["CE"][-1], after["CE"][-1]) == (54_000, 55_000)


def test_closed_and_expired_positions(ask: Ask, source: FakeSource) -> None:
    source.prices[f"PE-50000-{MONDAY:%d%m}"] = flat(500, {12 * 60 - 1: 200.0})
    source.spot[MONDAY] = flat(50_000, {15 * 60: 50_700.0})
    held = [
        position(50_000, "PE", "sell", expiry=MONDAY, closed_at=at("12:00")),
        position(50_000, "CE", "buy", expiry=MONDAY),
    ]
    noon, evening = ask(at("12:30"), held), ask(at("18:00"), held)
    assert [item["state"] for item in noon["positions"]] == ["closed", "open"]
    assert [item["state"] for item in evening["positions"]] == ["closed", "expired"]
    assert noon["totals"]["booked"] == pytest.approx(300)
    assert evening["totals"]["pnl"] == pytest.approx(300 + 200)  # worth 700, paid 500
    assert evening["totals"]["outlook"] is None
    # Before it was closed, the position is open and the close is not known.
    assert ask(at("11:00"), held)["positions"][0]["state"] == "open"
    # In the evening the contracts of the day are gone.
    assert evening["chain"]["expiry"] == str(EXPIRY)


def test_a_position_is_followed_over_days(ask: Ask, source: FakeSource) -> None:
    held = [position(50_000, "CE", "sell", expiry=date(2026, 12, 18))]
    view = ask(at("10:00", date(2026, 12, 16)), held)
    course = view["totals"]["course"]
    assert (course[0]["at"], course[-1]["at"]) == ("2026-12-14T04:30:00Z", view["at"])
    early = ask(at("09:00"), held)
    assert (early["positions"][0]["state"], early["totals"]) == ("waiting", None)


def test_limits(ask: Ask, client: TestClient) -> None:
    def status(moment: str, held: dict[str, Any]) -> int:
        setup = {"underlying": "BTC", "at": moment, "positions": [held]}
        return client.post("/api/simulator/view", json={"setup": setup}).status_code

    held = position(50_000, "CE", "sell", expiry=date(2027, 3, 26))
    assert status(at("10:00", date(2027, 3, 1)), held) == 422  # followed for too long
    assert status("2026-12-14T10:00:00", held) == 422  # which time zone?
    assert status(at("10:00"), {**held, "closed_at": at("09:00")}) == 422
    answer = ask(at("10:00"), [position(50_500, "CE", "sell")])
    assert answer["error"] == "BTC 50500 CE 15 Dec 2026 was not found"


# Recorded days


def record(
    engine: Engine, day: date, expiry: date, *, minutes: range, spot: float = 26_000
) -> None:
    """What the collector saves: Nifty rises by a point a minute, at a volatility of 12%."""
    strikes = [spot + 50 * n for n in range(-20, 21)]
    expires_at = midnight(expiry) + 930
    with Session(engine) as session:
        items = {}
        for strike in strikes:
            for kind in ("CE", "PE"):
                name = f"NFO:NIFTY:{expiry}:{strike:g}:{kind}"
                item = session.scalar(select(Instrument).where(Instrument.key == name))
                if item is None:
                    item = Instrument(
                        key=name, market="india", exchange="NFO", kind="OPT", underlying="NIFTY",
                        name=name, expiry=expiry, expires_at=from_minute(expires_at),
                        strike=strike, option_type=kind, search_text=name, is_active=True,
                    )  # fmt: skip
                    session.add(item)
                    session.flush()
                    session.add(
                        ContractSpec(
                            instrument_id=item.id, valid_from=date(2026, 1, 1), lot_size=65,
                            tick_size=0.05, contract_value=1,
                        )
                    )  # fmt: skip
                items[strike, kind] = item.id
        rows = []
        for minute in minutes:
            now, level = midnight(day) + minute, spot + minute - minutes[0]
            for (strike, kind), number in items.items():
                price = value(
                    np.array([level]), np.array([strike]), np.array([(expires_at - now) / YEAR]),
                    np.array([0.12]), np.array([1.0 if kind == "CE" else -1.0]), np.zeros(1),
                )[0]  # fmt: skip
                out = max(strike - spot if kind == "CE" else spot - strike, 0)
                interest = round(650_000 * math.exp(-((out - 300) ** 2) / 80_000) / 65) * 65
                rows.append(
                    {
                        "instrument_id": number,
                        "ts": from_minute(now),
                        "captured_at": from_minute(now),
                        "spot": level,
                        "ltp": max(round(price / 0.05) * 0.05, 0.05),
                        "volume": 100,
                        "oi": interest + 65 * (minute - minutes[0]),
                    }
                )
        for start in range(0, len(rows), 2000):
            session.execute(insert(OptionSnapshot), rows[start : start + 2000])
        session.commit()


FULL = range(9 * 60 + 15, 15 * 60 + 31, 3)


EMPTY = DayPrices((), (), (), (), ())


class NoSource(FakeSource):
    """Fyers without a login."""

    def expiries(self, *_: Any) -> list[date]:
        raise HistoryError("Connect Fyers first")

    def contracts(self, *_: Any, **__: Any) -> Any:
        raise HistoryError("Connect Fyers first")

    def fetch(self, *_: Any) -> Any:
        raise HistoryError("Connect Fyers first")


def test_a_recorded_day_needs_no_broker(ask: Ask, engine: Engine, db: Session) -> None:
    record(engine, MONDAY, EXPIRY, minutes=FULL)
    held = [position(26_000, "CE", "sell", lots=1), position(26_000, "PE", "sell", lots=1)]
    answer = ask(at("12:00"), held, load=False, underlying="NIFTY")
    assert answer["state"] == "ready"
    assert db.scalars(select(SimulatorLoad)).all() == []
    view, chain = answer["view"], answer["view"]["chain"]
    assert (view["recorded"], view["expiries"], chain["lot"]) == (True, [str(EXPIRY)], 65)
    # Captured at 11:57, which is known from 11:58 on. The one of 12:00 is not yet known.
    assert view["spot"] == 26_000 + 11 * 60 + 57 - FULL[0]
    assert chain["vol"] == pytest.approx(0.12, abs=0.002)
    row = next(row for row in chain["rows"] if row["strike"] == 26_300)
    assert row["call"]["oi_change"] == 65 * (11 * 60 + 57 - FULL[0])
    assert chain["call_oi"] and chain["put_oi"] and chain["max_pain"]
    assert view["totals"]["fees"] > 40  # two orders of 20 rupees, and the taxes


def test_a_day_recorded_in_part(ask: Ask, engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    """It is used only if the whole day cannot be downloaded."""
    record(engine, MONDAY, EXPIRY, minutes=range(9 * 60 + 15, 11 * 60, 3))
    none = NoSource()
    desk = Desk(engine, lambda *_: none)
    monkeypatch.setattr("trading.api.simulator.desk", lambda: desk)
    assert ask(at("10:00"), load=False, underlying="NIFTY")["state"] == "loading"
    assert Loader(engine, lambda *_: none).step(threading.Event())
    view = ask(at("10:00"), underlying="NIFTY")
    assert (view["recorded"], view["last"]) == (True, "2026-12-14T05:28:00Z")
    # Another day has nothing at all, and says why.
    ask(at("10:00", EXPIRY + timedelta(days=1)), load=False, underlying="NIFTY")
    Loader(engine, lambda *_: none).step(threading.Event())
    answer = ask(at("10:00", EXPIRY + timedelta(days=1)), load=False, underlying="NIFTY")
    assert (answer["state"], answer["error"]) == ("failed", "Connect Fyers first")


def test_a_closed_day_moves_on(ask: Ask, engine: Engine, source: FakeSource) -> None:
    source.spot |= {date(2026, 12, day): EMPTY for day in (12, 13)}
    sunday = date(2026, 12, 13)
    assert ask(at("10:00", sunday), step=1)["day"] == "2026-12-14"
    assert ask(at("10:00", sunday), step=-1)["day"] == "2026-12-11"


# Saved simulations


def test_saved_simulations(ask: Ask, client: TestClient) -> None:
    setup = {"underlying": "BTC", "at": at("10:00"), "positions": [position(50_000, "CE", "buy")]}
    body = {"name": " Monday ", "setup": setup}
    number = client.post("/api/simulator/saved", json=body).json()["id"]
    assert client.post("/api/simulator/saved", json=body).status_code == 409
    [saved] = client.get("/api/simulator/saved").json()
    assert (saved["name"], saved["setup"]["positions"][0]["strike"]) == ("Monday", 50_000)
    path = f"/api/simulator/saved/{number}"
    # What was saved can be sent back as it is.
    assert client.put(path, json={"name": "A", "setup": saved["setup"]}).status_code == 204
    assert [item["name"] for item in client.get("/api/simulator/saved").json()] == ["A"]
    assert client.delete(path).status_code == 204
    assert client.delete(path).status_code == 404


def test_options(ask: Ask, client: TestClient) -> None:
    found = client.get("/api/simulator/options").json()
    assert found["fyers"] == "none"
    assert {item["key"] for item in found["underlyings"]} == {str(item) for item in Underlying}
    # The last day that can be shown: Delta never closes, and the exchanges do on a Sunday.
    today = datetime.now(IST).date()
    last = {item["market"]: date.fromisoformat(item["last_day"]) for item in found["underlyings"]}
    assert last["crypto"] == today - timedelta(days=1)
    assert last["india"] < today
    assert is_trading_day(last["india"])


# Sums


def test_greeks_agree_with_the_price() -> None:
    """Each is compared with how much the price really changes."""
    years, vol, strike = 7 / 365, 0.15, np.array([26_100.0])
    one = np.ones(1)

    def worth(level: float, left: float, vol: float) -> float:
        return float(value(level * one, strike, left * one, vol * one, one, 0 * one)[0])

    delta, gamma, theta, vega = maths.greeks(26_000 * one, strike, years, vol * one, one)[:, 0]
    up, now, down = (worth(26_000 + step, years, vol) for step in (5, 0, -5))
    assert delta == pytest.approx((up - down) / 10, rel=1e-3)
    assert gamma == pytest.approx((up - 2 * now + down) / 25, rel=1e-3)
    hour = 1 / 365 / 24
    assert theta == pytest.approx((worth(26_000, years - hour, vol) - now) * 24, rel=1e-2)
    assert vega == pytest.approx(worth(26_000, years, vol + 0.01) - now, rel=1e-2)


def test_the_chance_of_profit() -> None:
    """Compared with many random prices at expiry."""
    end, vol, spot = 7 * 1440, 0.2, 26_000.0
    held = [
        Holding(True, 26_300, end, -65, 120, vol, 1.001),
        Holding(False, 25_700, end, -65, 110, vol, 1.001),
    ]
    found = maths.outlook(held, 0, spot, 0, vol)
    spread = vol * math.sqrt(end / YEAR)
    steps = np.random.default_rng(1).normal(-(spread**2) / 2, spread, 400_000)
    results = maths.result(held, spot * 1.001 * np.exp(steps), end)
    assert found.chance == pytest.approx(float((results > 0).mean()), abs=0.003)
    assert found.breakevens == [pytest.approx(25_470), pytest.approx(26_530)]
    assert (found.worst, found.best) == (None, pytest.approx(65 * 230))


def test_max_pain() -> None:
    # At 100 the calls and puts end without value.
    assert maths.most_painful([90, 100, 110], [0, 5, 9], [9, 5, 0]) == 100
