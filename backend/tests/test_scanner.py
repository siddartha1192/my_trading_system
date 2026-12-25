from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session

from tests.market import TODAY, add_days, add_future, add_share, at
from trading.alerts.models import Alert
from trading.market_data.candles import history_rows, save_staged, stage
from trading.market_data.models import MarketSnapshot, WatchedInstrument
from trading.scanner.data import PriceStore
from trading.scanner.models import Scan, ScanMatch, ScanRun
from trading.scanner.rules import Definition
from trading.scanner.run import Result, rule_text, run_scan, try_on_past
from trading.scanner.service import Scanner
from trading.scanner.templates import TEMPLATES

EVENING = at("16:05")


def value(indicator: str, timeframe: str = "day", ago: int = 0, **params: float) -> dict[str, Any]:
    return {"indicator": indicator, "timeframe": timeframe, "ago": ago, "params": params}


def rule(left: Any, compare: str, right: Any = None, times: float = 1) -> dict[str, Any]:
    side = {"right": right} if isinstance(right, dict) else {"value": right}
    return {"type": "rule", "left": left, "compare": compare, "times": times} | side


def group(match: str, *items: Any) -> dict[str, Any]:
    return {"type": "group", "match": match, "items": items}


def scan_of(*items: Any, match: str = "all", **options: Any) -> Definition:
    return Definition.model_validate({"rules": group(match, *items), **options})


def found(engine: Engine, definition: Definition, now: datetime = EVENING) -> Result:
    return run_scan(PriceStore(engine), definition, now)


def symbols(result: Result) -> list[str]:
    return [match.symbol for match in result.matches]


CLOSE = value("close")


# --- rules


@pytest.mark.parametrize(
    ("bad", "message"),
    [
        (rule(value("magic"), "above", 1), "no filter called"),
        (rule(value("vwap"), "above", 1), "does not work on Day"),
        (rule(value("rsi", length=0), "above", 1), "must be between"),
        (rule(value("rsi", length=2.5), "above", 1), "must be between"),
        (rule(value("rsi", size=3), "above", 1), "no setting"),
        (rule(value("macd", fast=30, slow=20), "above", 1), "Fast must be smaller"),
        (rule(value("rsi"), "above", CLOSE), "measure different things"),
        (rule(value("rsi"), "above"), "compare with either"),
        (rule(value("doji"), "above", 1), "cannot be compared that way"),
        (rule(CLOSE, "is_true"), "cannot be compared that way"),
        (rule(CLOSE, "above", float("nan")), "finite"),
        (group("all"), "at least 1 item"),
    ],
)
def test_impossible_rules_are_refused(bad: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        scan_of(bad)


def test_size_limits() -> None:
    one = rule(CLOSE, "above", 1)
    with pytest.raises(ValidationError, match="at most 20 rules"):
        scan_of(group("any", *[one] * 11), group("any", *[one] * 11))
    with pytest.raises(ValidationError, match="nested too deeply"):
        scan_of(group("any", group("any", group("any", one))))
    with pytest.raises(ValidationError, match="at least one symbol"):
        scan_of(one, shares="custom")


# --- live scans


def test_groups_and_lists(engine: Engine, db: Session) -> None:
    low, high = add_share(db, "LOW"), add_share(db, "HIGH")
    add_days(db, low, [10, 11, 12])
    add_days(db, high, [100, 99, 98])
    add_future(db, "HIGH")
    db.add(WatchedInstrument(instrument_id=low))
    db.commit()
    cheap, rising = rule(CLOSE, "below", 50), rule(value("change"), "above", 0)
    either = rule(CLOSE, "above", 0)
    assert symbols(found(engine, scan_of(cheap, rising))) == ["LOW"]
    assert symbols(found(engine, scan_of(cheap, rising, match="none"))) == ["HIGH"]
    assert symbols(found(engine, scan_of(either, group("none", cheap)))) == ["HIGH"]
    assert symbols(found(engine, scan_of(cheap, either, match="any"))) == ["HIGH", "LOW"]
    assert symbols(found(engine, scan_of(either, shares="fno"))) == ["HIGH"]
    assert symbols(found(engine, scan_of(either, shares="watchlist"))) == ["LOW"]
    listed = scan_of(either, shares="custom", symbols=["low", "NOSUCH"])
    assert symbols(found(engine, listed)) == ["LOW"]


def test_a_match_shows_its_reasons(engine: Engine, db: Session) -> None:
    add_days(db, add_share(db, "AAA"), [100, 100, 110])
    rules = rule(CLOSE, "above", value("sma", length=2), 1.02)
    (match,) = found(engine, scan_of(rules)).matches
    assert (match.price, match.change) == (110, 10)
    assert match.values == [
        {
            "rule": "Price (close), day: is above 1.02 × Simple average (2), day",
            "unit": "price",
            "left": 110,
            "right": 107.1,
        }
    ]


def test_large_limits_are_readable() -> None:
    (written,) = scan_of(rule(value("turnover"), "above", 50_000_000)).all_rules()
    assert rule_text(written) == "Turnover (rupees), day: is above 50,000,000"


def test_missing_data_is_not_a_no(engine: Engine, db: Session) -> None:
    new, old, idle = (add_share(db, name) for name in ("NEW", "OLD", "IDLE"))
    add_days(db, new, [10, 11])
    add_days(db, old, [10, 11, 12, 13])
    add_days(db, idle, [10, 11, 12, 13], last=date(2026, 12, 18))  # did not trade on Monday
    average = rule(CLOSE, "above", value("sma", length=3))
    result = found(engine, scan_of(average))
    assert (symbols(result), result.checked, result.unknown) == (["OLD"], 1, {new, idle})
    # Another rule can settle the answer without it.
    result = found(engine, scan_of(average, rule(CLOSE, "above", 1), match="any"))
    assert symbols(result) == ["NEW", "OLD"]
    result = found(engine, scan_of(average, rule(CLOSE, "above", 1000)))
    assert (symbols(result), result.checked) == ([], 2)


def test_crossing_is_only_the_first_bar(engine: Engine, db: Session) -> None:
    add_days(db, add_share(db, "NOW"), [10, 10, 10, 12])
    add_days(db, add_share(db, "BEFORE"), [10, 10, 12, 13])
    crossed = scan_of(rule(CLOSE, "crosses_above", value("sma", length=2)))
    assert symbols(found(engine, crossed)) == ["NOW"]


def test_a_day_in_progress_counts_only_when_asked(engine: Engine, db: Session) -> None:
    share = add_share(db, "AAA")
    today = datetime.now(UTC).astimezone(EVENING.tzinfo).date()
    add_days(db, share, [10, 10], last=today - timedelta(days=1))
    add_days(db, share, [20], last=today, final=False)
    high = rule(CLOSE, "above", 15)
    now = at("11:00", today)
    assert symbols(found(engine, scan_of(high), now)) == []
    assert symbols(found(engine, scan_of(high, early=True), now)) == ["AAA"]


def test_weeks_end_on_friday(engine: Engine, db: Session) -> None:
    # Thursday 17 December to Monday 21 December.
    add_days(db, add_share(db, "AAA"), [10, 20, 30])
    weekly = scan_of(rule(value("close", "week"), "above", 25))
    assert symbols(found(engine, weekly)) == []  # this week is not over
    last_week = scan_of(rule(value("close", "week"), "above", 15))
    assert symbols(found(engine, last_week)) == ["AAA"]
    early = scan_of(rule(value("close", "week"), "above", 25), early=True)
    assert symbols(found(engine, early)) == ["AAA"]


def add_minutes(engine: Engine, db: Session, share: int, day: date, prices: list[float]) -> None:
    opened = int(at("09:15", day).timestamp())
    rows = [[opened + 60 * i, p, p, p, p, 100] for i, p in enumerate(prices)]
    stage(db, history_rows(share, rows))
    save_staged(db, "live")
    db.commit()
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
        connection.execute(text("CALL refresh_continuous_aggregate('candles_3m', NULL, NULL)"))


def test_intraday_bars_mix_with_daily_ones(engine: Engine, db: Session) -> None:
    share = add_share(db, "AAA")
    add_days(db, share, [10, 10, 10])
    # The first 15 minutes reach 11; the price breaks out in the 09:33 candle.
    add_minutes(engine, db, share, TODAY, [10.5] * 14 + [11] + [10.8] * 3 + [11.5] * 3)
    breakout = rule(value("close", "3m"), "crosses_above", value("opening_high", "3m", minutes=15))
    above_average = rule(value("close", "3m"), "above", value("sma", length=3))
    definition = scan_of(breakout, above_average)
    assert symbols(found(engine, definition, at("09:33:05"))) == []
    result = found(engine, definition, at("09:36:05"))
    assert symbols(result) == ["AAA"]
    assert result.prices_at == at("09:36")
    assert result.matches[0].change == 15

    quarter = scan_of(rule(value("close", "15m"), "below", 11.2))
    assert symbols(found(engine, quarter, at("09:36:05"))) == ["AAA"]  # 09:30 is not over
    assert symbols(found(engine, quarter.model_copy(update={"early": True}), at("09:36:05"))) == []


def test_ready_made_scans_run_on_an_empty_system(engine: Engine, db: Session) -> None:
    add_share(db, "AAA")
    for _, _, definition in TEMPLATES:
        assert found(engine, definition).matches == []


# --- testing on the past


def test_past_results(engine: Engine, db: Session) -> None:
    jumper, other = add_share(db, "JUMP"), add_share(db, "OTHER")
    add_days(db, other, [100] * 40)
    days = add_days(db, jumper, [100] * 10 + [110] + [121] * 29)
    result = try_on_past(PriceStore(engine), scan_of(rule(CLOSE, "above", 105)), EVENING)
    assert result["signals"] == 1  # staying above is not a new signal
    one, five, twenty, _ = result["results"]
    # Bought at the next open, 121, so the jump to 121 itself is not counted as a gain.
    assert (one["days"], one["average"], one["market_average"]) == (1, 0, 0)
    assert (five["signals"], twenty["signals"]) == (1, 1)
    (example,) = result["examples"]
    assert (example["symbol"], example["day"]) == ("JUMP", days[10].isoformat())


def test_past_results_compare_with_the_market(engine: Engine, db: Session) -> None:
    first, second = add_share(db, "AAA"), add_share(db, "BBB")
    # AAA signals on the third day. From the next open to five days later it gains 10%.
    add_days(db, first, [100, 100, 120, 120, 120, 120, 120, 132])
    add_days(db, second, [50] * 8)
    result = try_on_past(PriceStore(engine), scan_of(rule(CLOSE, "above", 110)), EVENING)
    five = result["results"][1]
    assert (five["average"], five["market_average"], five["won_percent"]) == (10, 5, 100)
    assert result["results"][2] == {"days": 20, "signals": 0}


def test_weekly_signals_are_dated_to_the_last_day_of_the_week(engine: Engine, db: Session) -> None:
    add_days(db, add_share(db, "AAA"), [10] * 8 + [14] * 8, last=date(2026, 12, 18))
    weekly = scan_of(rule(value("close", "week"), "above", 12))
    (example,) = try_on_past(PriceStore(engine), weekly, EVENING)["examples"]
    assert example["day"] == "2026-12-11"


def test_only_finished_days_can_be_tested(engine: Engine) -> None:
    high = rule(CLOSE, "above", 1)
    for definition in (scan_of(high, early=True), scan_of(rule(value("vwap", "3m"), "above", 1))):
        with pytest.raises(ValueError, match="completed days"):
            try_on_past(PriceStore(engine), definition, EVENING)


# --- the service


def finish_day(db: Session, day: date) -> datetime:
    done = at("16:03", day)
    db.add(MarketSnapshot(day=day, finished_at=done, is_final=True, shares=1))
    db.commit()
    return done + timedelta(seconds=5)


def save_scan(db: Session, definition: Definition) -> int:
    scan = Scan(name="High", definition=definition.model_dump(mode="json"), alerts=True)
    db.add(scan)
    db.commit()
    return scan.id


def current(db: Session) -> dict[int, bool]:
    db.expire_all()
    rows = db.execute(select(ScanMatch.instrument_id, ScanMatch.is_current)).all()
    return {row.instrument_id: row.is_current for row in rows}


def test_alerts_only_for_new_matches(engine: Engine, db: Session) -> None:
    already, later = add_share(db, "ALREADY"), add_share(db, "LATER")
    friday, monday = date(2026, 12, 18), date(2026, 12, 21)
    add_days(db, already, [20, 20], last=friday)
    add_days(db, later, [14, 14], last=friday)
    save_scan(db, scan_of(rule(CLOSE, "above", 15)))
    service = Scanner(engine)
    service.step(finish_day(db, friday))
    assert current(db) == {already: True}
    assert db.scalars(select(Alert)).all() == []  # it matched before the scan existed

    add_days(db, already, [21], last=monday)
    add_days(db, later, [16], last=monday)
    now = finish_day(db, monday)
    service.step(now)
    service.step(now + timedelta(seconds=1))
    alert = db.scalars(select(Alert)).one()
    assert (alert.title, alert.body, alert.telegram) == (
        "High: 1 new match",
        "LATER 16.00 (+14.29%)",
        "off",
    )
    assert current(db) == {already: True, later: True}

    add_days(db, already, [9], last=TODAY)  # LATER has no candle, which is not an answer
    service.step(finish_day(db, TODAY))
    assert current(db) == {already: False, later: True}


def test_one_alert_a_day_for_each_share(engine: Engine, db: Session) -> None:
    share = add_share(db, "AAA")
    save_scan(db, scan_of(rule(value("close", "3m"), "above", 15)))
    service = Scanner(engine)
    prices = [10.0] * 3 + [16.0] * 3 + [10.0] * 3 + [16.0] * 3
    for upto in (3, 6, 9, 12):
        add_minutes(engine, db, share, TODAY, prices[:upto])
        service.step(at("09:15:06") + timedelta(minutes=upto))
    assert db.scalars(select(Alert.title)).all() == ["High: 1 new match"]
    assert current(db) == {share: True}


def test_past_minutes_are_loaded_before_the_market_opens(engine: Engine, db: Session) -> None:
    share = add_share(db, "AAA")
    add_minutes(engine, db, share, date(2026, 12, 21), [10.0] * 60)
    save_scan(db, scan_of(rule(value("close", "15m"), "crosses_above", 12)))
    service = Scanner(engine)
    service.step(at("08:55"))
    db.execute(text("TRUNCATE candles_1m"))  # proves that they are not read again
    db.commit()
    add_minutes(engine, db, share, TODAY, [13.0] * 15)
    service.step(at("09:30:06"))
    assert current(db) == {share: True}


def test_requests_are_answered(engine: Engine, db: Session) -> None:
    add_days(db, add_share(db, "AAA"), [14, 16, 18])
    good = scan_of(rule(CLOSE, "above", 15)).model_dump(mode="json")
    intraday = scan_of(rule(value("vwap", "3m"), "above", 1)).model_dump(mode="json")
    db.add_all(
        [
            ScanRun(kind="try", definition=good),
            ScanRun(kind="history", definition=good),
            ScanRun(kind="history", definition=intraday),
        ]
    )
    db.commit()
    Scanner(engine).step(datetime.now(UTC))
    tried, past, failed = db.scalars(select(ScanRun).order_by(ScanRun.id))
    assert tried.result is not None
    assert tried.result["matches"][0]["symbol"] == "AAA"
    assert past.result is not None
    assert past.result["signals"] == 1
    assert (failed.status, failed.error is not None) == ("failed", True)


def test_a_broken_scan_does_not_stop_the_others(engine: Engine, db: Session) -> None:
    add_days(db, add_share(db, "AAA"), [10, 20])
    db.add(Scan(name="Broken", definition={"rules": "gone"}))
    db.commit()
    save_scan(db, scan_of(rule(CLOSE, "above", 15)))
    Scanner(engine).step(EVENING)
    broken, working = db.scalars(select(Scan).order_by(Scan.id))
    assert broken.error is not None
    assert (working.error, working.checked) == (None, 1)
