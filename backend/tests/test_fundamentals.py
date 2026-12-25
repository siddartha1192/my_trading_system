import json
from datetime import UTC, date, timedelta
from typing import Any

import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session

from tests.market import TODAY, add_days, add_future, add_share
from tests.test_api import sign_in
from tests.test_scanner import EVENING, finish_day, found, rule, save_scan, scan_of, symbols
from tests.test_scanner import value as operand
from trading.alerts.models import Alert
from trading.copilot import shares
from trading.fundamentals import files, store
from trading.fundamentals.figures import clean, from_accounts, from_owners, growth, month_of
from trading.fundamentals.models import CompanyCheck, CompanyFacts, CompanyLink
from trading.fundamentals.service import REFUSED, Downloader, save_token
from trading.fundamentals.upstox import Upstox
from trading.indicators.scores import percentile
from trading.instruments.models import Instrument
from trading.scanner.data import PriceStore
from trading.scanner.models import ScanMatch
from trading.scanner.run import try_on_past
from trading.scanner.service import Scanner

YEARS = [month_of(date(year, 3, 1)) for year in (2023, 2024, 2025, 2026)]


def line(*values: float) -> dict[int, float]:
    return dict(zip(YEARS, values, strict=True))


# --- the figures


def test_growth() -> None:
    assert growth(line(100, 1, 1, 133.1), years=3) == pytest.approx(10)
    assert growth(line(1, 1, 100, 80), years=1) == pytest.approx(-20)
    assert growth(line(-5, 1, 1, 50), years=3) is None  # from a loss
    assert growth(line(50, 1, 1, -5), years=3) == -100  # into a loss
    assert growth({YEARS[-1]: 5}, years=1) is None


GOOD: dict[str, Any] = {
    "income": {
        "sales": line(100, 110, 120, 150),
        "profit": line(10, 11, 12, 20),
        "before_tax": line(12, 13, 14, 25),
    },
    "quarters": {},
    "balance": {
        "assets": line(100, 100, 100, 110),
        "current_assets": line(30, 30, 30, 40),
        "current_debts": line(20, 20, 20, 20),
        "long_debts": line(20, 20, 20, 15),
        "equity": line(60, 60, 60, 75),
    },
    "cash": {"operating": line(9, 12, 13, 25)},
}


def test_figures_from_accounts() -> None:
    facts, newest = from_accounts(**GOOD, today=TODAY)
    assert newest == "Mar 2026"
    assert (facts["sales"], facts["profit"], facts["health"]) == (150, 20, 8)
    assert facts["cash_to_profit"] == pytest.approx(100 * 50 / 43)
    assert facts["liabilities_to_equity"] == pytest.approx(35 / 75)
    worse = GOOD | {"cash": {"operating": line(9, 12, 13, -1)}}
    assert from_accounts(**worse, today=TODAY)[0]["health"] == 6
    # A missing line gives no score, not a low one.
    gap = GOOD | {"cash": {}}
    assert "health" not in from_accounts(**gap, today=TODAY)[0]


def test_old_accounts_are_not_used() -> None:
    assert from_accounts(**GOOD, today=date(2027, 9, 30))[0] != {}
    assert from_accounts(**GOOD, today=date(2027, 10, 1))[0] == {}


def test_who_owns_it() -> None:
    march = month_of(date(2026, 3, 1))
    rows = {
        "promoters": {march: 50.0, march - 9: 52.0},
        "fii": {march: 20.0, march - 9: 18.0},
        "other_dii": {march: 5.0, march - 9: 5.0},
        "mutual_funds": {march: 6.0},
    }
    assert from_owners(rows) == {"promoters": 50, "promoters_change": -2, "institutions": 31}


def test_misleading_figures_are_dropped() -> None:
    facts = {"pe": -4.0, "pb": 2.0, "roe": -3.0, "roce": 9.0, "health": 3.0}
    assert clean(facts, "Steel") == {
        "pb": 2, "roe": -3, "roce": 9, "health": 3, "is_financial": 0
    }  # fmt: skip
    assert clean(facts, "Private Sector Bank") == {"pb": 2, "roe": -3, "is_financial": 1}
    assert clean({"pb": float("nan")}, None) == {}


# --- files


def test_a_file_from_screener() -> None:
    table = files.read(
        "\ufeffName,BSE Code,NSE Code,Industry Group,Price to Earning,Industry PE,"
        "Return on capital employed,Market Capitalization,FII holding,DII holding,Mystery\n"
        '"Alpha, Ltd",500001,AAA,Steel,10,20,"1,018.5","12,345.6",3,4.5,x\n'
        "Only BSE,500002,,Steel,10,20,18,100,3,4,x\n"
        "Loss Ltd,500003,LOSS,Private Banks,-5,20,,100,,4,x\n"
    )
    first, second = table.rows
    assert (first.symbol, first.sector) == ("AAA", "Steel")
    assert first.facts == {
        "pe": 10, "pe_to_sector": 0.5, "roce": 1018.5, "market_cap": 12345.6, "institutions": 7.5,
        "is_financial": 0,
    }  # fmt: skip
    assert second.facts == {"market_cap": 100, "is_financial": 1}
    assert table.ignored == ["Name", "BSE Code", "Mystery"]


@pytest.mark.parametrize(
    ("bad", "message"),
    [
        ("", "no rows"),
        ("Name,ROCE\nA,5\n", "NSE Code"),
        ("NSE Code,Price\nA,5\n", "no column that the scanner knows"),
        ("NSE Code,ROCE\nA,\n", "No row"),
        ("NSE Code,Market Cap\nA,19400000000000\n", "in crores"),
    ],
)
def test_files_that_cannot_be_used(bad: str, message: str) -> None:
    with pytest.raises(files.FileProblem, match=message):
        files.read(bad)


def test_adding_a_file(client: TestClient, db: Session) -> None:
    sign_in(client, db)
    share = add_share(db, "AAA")
    assert client.get("/api/fundamentals").json()["found"] == 0
    reply = client.post(
        "/api/fundamentals/file", json={"text": "NSE Code,ROCE %\nAAA,21\nGONE,5\n"}
    )
    assert reply.json() == {
        "companies": 1, "unknown": ["GONE"], "unknown_count": 1, "used": ["NSE Code", "ROCE %"],
        "ignored": [],
    }  # fmt: skip
    # A second file on the same day adds to the first.
    client.post("/api/fundamentals/file", json={"text": "Symbol,ROE %\nAAA,17\n"})
    assert db.scalars(select(CompanyFacts.facts)).one() == {"roce": 21, "roe": 17}
    shown = client.get("/api/fundamentals").json()
    assert (shown["found"], shown["connected"]) == (1, False)
    assert {"label": "Return on equity %", "upstox": 0, "file": 1} in shown["figures"]
    bad = client.post("/api/fundamentals/file", json={"text": "hello"})
    assert (bad.status_code, share) == (400, share)


# --- Upstox, with the replies printed in its documentation


def months(*rows: tuple[str, float]) -> list[dict[str, Any]]:
    return [{"period": period, "value": amount} for period, amount in rows]


def yearly(*values: float) -> list[dict[str, Any]]:
    return months(*zip(("Mar 2026", "Mar 2025", "Mar 2024", "Mar 2023"), values, strict=True))


def named(name: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {"particular": name, "history": rows}


REPLIES: dict[str, Any] = {
    "profile": {"company_profile": "Oil and more", "sector": "Refineries"},
    "key-ratios": [
        {"name": "P/E", "company_value": "20.15", "sector_value": "12.46"},
        {"name": "ROE", "company_value": "8.94%", "sector_value": "16.46%"},
        {"name": "ROCE", "company_value": "10.39%", "sector_value": "16.9%"},
        {"name": "EV/EBITDA", "company_value": "-", "sector_value": "6.94"},
    ],
    "yearly": {
        "income_statement": [
            {"category": "revenue", "history": yearly(1086181, 982671, 917121, 889569)},
            {"category": "net_profit", "history": yearly(95610, 80787, 78633, 74088)},
        ],
        "full_statement": [named("Profit Before Tax", yearly(123162, 106017, 104340, 94046))],
    },
    "quarterly": {
        "income_statement": [
            {"category": "revenue", "history": months(("Sep 2026", 110), ("Sep 2025", 100))},
            {"category": "net_profit", "history": months(("Sep 2026", 12), ("Sep 2025", 10))},
        ]
    },
    "balance-sheet": {
        "full_statement": [
            named("Total Assets", yearly(2000000, 1950121, 1755986, 1607431)),
            named("Current Assets", yearly(500000, 499270, 470100, 425296)),
            named("Current Liabilities", yearly(440000, 453737, 397367, 395743)),
            named("Non-Current Liabilities", yearly(480000, 486758, 432831, 382807)),
            named("Equity Capital", yearly(1080000, 1009626, 925788, 828881)),
        ]
    },
    "cash-flow": {
        "cash_flow": [{"category": "operating", "history": yearly(190000, 178703, 158788, 115032)}]
    },
    "share-holdings": [
        {"category": "promoters", "history": months(("Sep 2026", 50.0), ("Dec 2025", 50.01))},
        {"category": "fii", "history": months(("Sep 2026", 18.67), ("Dec 2025", 19.21))},
        {"category": "other_dii", "history": months(("Sep 2026", 10.77), ("Dec 2025", 10.48))},
        {"category": "mutual_funds", "history": months(("Sep 2026", 9.78), ("Dec 2025", 9.32))},
    ],
}


class Fake:
    def __init__(self, status: int = 200) -> None:
        self.status = status
        self.only_standalone = False
        self.asked: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.asked.append(request)
        if self.status != 200:
            return httpx.Response(self.status, json={"status": "error"})
        what = request.url.path.rpartition("/")[2]
        key = request.url.params.get("time_period", what)
        if self.only_standalone and request.url.params.get("type") == "consolidated":
            return httpx.Response(200, json={"status": "success", "data": {}})
        return httpx.Response(200, json={"status": "success", "data": REPLIES[key]})

    @property
    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self))


def test_reading_a_company() -> None:
    fake = Fake()
    company = Upstox(fake.client, "secret", lambda: None).company("INE002A01018", TODAY)
    assert (company.sector, company.accounts) == ("Refineries", "Mar 2026")
    facts = company.facts
    assert facts["profit_growth"] == pytest.approx(8.87, abs=0.01)
    assert facts["pe_to_sector"] == pytest.approx(20.15 / 12.46, rel=1e-5)
    assert facts["profit_growth_quarter"] == pytest.approx(20)
    assert facts["liabilities_to_equity"] == pytest.approx(92 / 108, rel=1e-5)
    assert facts["institutions_change"] == pytest.approx(0.21)
    assert (facts["roe"], facts["is_financial"], facts["health"]) == (8.94, 0, 8)
    assert "ev_ebitda" not in facts
    assert {request.url.host for request in fake.asked} == {"api.upstox.com"}
    assert fake.asked[0].headers["authorization"] == "Bearer secret"


def test_a_company_without_subsidiaries() -> None:
    fake = Fake()
    fake.only_standalone = True
    company = Upstox(fake.client, "secret", lambda: None).company("INE002A01018", TODAY)
    assert (company.accounts, company.facts["profit"]) == ("Mar 2026", 95610)


def with_isin(db: Session, symbol: str, isin: str) -> int:
    share = add_share(db, symbol)
    db.get_one(Instrument, share).isin = isin
    db.commit()
    return share


def test_downloading_in_turn(engine: Engine, db: Session) -> None:
    plain, future = with_isin(db, "AAA", "INE000A01011"), with_isin(db, "FUT", "INE000A01029")
    with_isin(db, "FUND", "INF000A01010")
    add_future(db, "FUT")
    now = EVENING.astimezone(UTC)
    fake = Fake()
    downloader = Downloader(engine, fake.client, lambda: now, lambda _: None)
    assert not downloader.step()  # no token yet
    save_token(db, "a-long-enough-token-for-this")
    db.commit()
    assert [downloader.step() for _ in range(3)] == [True, True, False]
    order = db.scalars(select(CompanyCheck.instrument_id).order_by(CompanyCheck.tried_at)).all()
    assert set(order) == {plain, future}
    assert "INE000A01029" in fake.asked[0].url.path

    now += timedelta(days=8)  # the same again: the row lasts longer, and none is added
    assert downloader.step()
    rows = db.execute(select(CompanyFacts.seen_on, CompanyFacts.checked_on)).all()
    assert sorted((row.checked_on - row.seen_on).days for row in rows) == [0, 8]


def test_a_refused_token_is_reported_once(engine: Engine, db: Session) -> None:
    with_isin(db, "AAA", "INE000A01011")
    now = EVENING.astimezone(UTC)
    fake = Fake(status=401)
    downloader = Downloader(engine, fake.client, lambda: now, lambda _: None)
    save_token(db, "a-long-enough-token-for-this")
    db.commit()
    for _ in range(3):
        assert not downloader.step()
        now += timedelta(hours=2)
    assert db.scalars(select(CompanyLink.problem)).one() == REFUSED
    assert len(db.scalars(select(Alert)).all()) == 1
    assert len(fake.asked) == 3
    fake.status = 200
    save_token(db, "another-token-that-is-long")
    db.commit()
    now -= timedelta(hours=2)
    assert downloader.step()  # a new one is tried at once
    db.expire_all()
    assert db.scalars(select(CompanyLink.problem)).one() is None


def test_the_token_is_sealed_and_never_shown(client: TestClient, db: Session) -> None:
    sign_in(client, db)
    token = "a-secret-token-of-some-length"
    assert (
        client.put("/api/fundamentals/upstox", json={"token": "bad\ntoken" * 4}).status_code == 400
    )
    assert client.put("/api/fundamentals/upstox", json={"token": token}).status_code == 204
    shown = client.get("/api/fundamentals")
    assert shown.json()["connected"]
    assert token not in shown.text
    assert token.encode() not in db.scalars(select(CompanyLink.token_encrypted)).one()
    assert token not in json.dumps([str(r) for r in db.execute(text("SELECT * FROM audit_log"))])
    client.delete("/api/fundamentals/upstox")
    assert not client.get("/api/fundamentals").json()["connected"]


# --- scans


def know(
    db: Session, share: int, day: date = TODAY, source: str = "upstox", **facts: float
) -> None:
    store.save(db, share, source, facts, None, None, day)
    db.commit()


def test_scans_use_company_figures(engine: Engine, db: Session) -> None:
    good, bad, blank = (add_share(db, name) for name in ("GOOD", "BAD", "BLANK"))
    for share in (good, bad, blank):
        add_days(db, share, [10, 11])
    know(db, good, roe=20)
    know(db, bad, roe=5)
    result = found(engine, scan_of(rule(operand("roe"), "above", 15)))
    assert (symbols(result), result.checked, result.unknown) == (["GOOD"], 2, {blank})
    assert result.matches[0].values[0]["left"] == 20


def test_upstox_goes_before_a_file(engine: Engine, db: Session) -> None:
    share = add_share(db, "AAA")
    add_days(db, share, [10, 11])
    know(db, share, source="file", roe=5, market_cap=900)
    know(db, share, roe=20)
    both = scan_of(rule(operand("roe"), "above", 15), rule(operand("market_cap"), "above", 800))
    assert symbols(found(engine, both)) == ["AAA"]


def test_old_figures_stop_counting(engine: Engine, db: Session) -> None:
    fresh, stale = add_share(db, "FRESH"), add_share(db, "STALE")
    for share in (fresh, stale):
        add_days(db, share, [10, 11])
    know(db, fresh, TODAY - timedelta(days=100), roe=20)
    know(db, stale, TODAY - timedelta(days=101), roe=20)
    result = found(engine, scan_of(rule(operand("roe"), "above", 15)))
    assert (symbols(result), result.unknown) == (["FRESH"], {stale})


def test_the_past_only_knows_what_was_known(engine: Engine, db: Session) -> None:
    share, other = add_share(db, "AAA"), add_share(db, "BBB")
    days = add_days(db, share, [100] * 60)
    add_days(db, other, [100] * 60)
    scan = scan_of(rule(operand("roe"), "above", 15))
    prices = PriceStore(engine)
    with pytest.raises(ValueError, match="not known yet"):
        try_on_past(prices, scan, EVENING)
    know(db, share, days[-10], roe=20)
    with pytest.raises(ValueError, match="at least 20 trading days"):
        try_on_past(prices, scan, EVENING)
    know(db, other, days[20], roe=20)
    result = try_on_past(prices, scan, EVENING)
    # Hearing of a company for the first time is not a signal.
    assert (result["from_day"], result["signals"]) == (days[20].isoformat(), 0)
    know(db, other, days[30], roe=10)
    know(db, other, days[40], roe=30)
    result = try_on_past(prices, scan, EVENING)
    assert [example["day"] for example in result["examples"]] == [days[40].isoformat()]


def test_percentiles() -> None:
    values = np.arange(24.0).reshape(2, 12) % 12
    values[1] = 7  # all equal
    day = np.repeat([[1], [2]], 12, axis=1)
    everyone = np.ones(values.shape, dtype=np.bool_)
    first, second = percentile(values, day, everyone)
    assert (first[0], first[11]) == (0, 100)
    assert np.allclose(np.diff(first), 100 / 11)
    assert set(second) == {50}
    few = everyone.copy()
    few[0, 9:] = False
    assert np.isnan(percentile(values, day, few)[0]).all()  # nine are too few to compare


def test_scores_and_the_best_first(engine: Engine, db: Session) -> None:
    lender = add_share(db, "BANK")
    add_days(db, lender, [100] * 25, volume=1_000_000)
    know(db, lender, roe=99, is_financial=1)
    for number in range(12):
        share = add_share(db, f"S{number:02}")
        add_days(db, share, [100] * 25, volume=1_000_000)
        know(db, share, roe=number, roce=number, is_financial=0)
    sleepy = add_share(db, "SLEEPY")
    add_days(db, sleepy, [100] * 25, volume=10)
    know(db, sleepy, roe=50, roce=50, is_financial=0)
    scan = scan_of(rule(operand("quality_score"), "above", 80), best_first=operand("roe"))
    result = found(engine, scan)
    assert symbols(result) == ["S11", "S10", "S09"]
    assert [match.score for match in result.matches] == [11, 10, 9]
    assert lender in result.unknown  # one lender has no peers


def test_steady_momentum(engine: Engine, db: Session) -> None:
    steady, wild, short = (add_share(db, name) for name in ("STEADY", "WILD", "SHORT"))
    path = [100 * 1.002**day for day in range(280)]
    add_days(db, steady, [price * (1.002 if day % 2 else 1) for day, price in enumerate(path)])
    add_days(db, wild, [price * (1.05 if day % 2 else 1) for day, price in enumerate(path)])
    add_days(db, short, path[:273])
    result = found(
        engine, scan_of(rule(operand("momentum"), "above", 0), best_first=operand("momentum"))
    )
    assert symbols(result) == ["STEADY", "WILD"]
    assert result.unknown == {short}


@pytest.mark.parametrize(
    "bad", [operand("is_financial"), operand("rsi", "week"), operand("nothing")]
)
def test_what_cannot_come_first(bad: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match=r"cannot be used|no filter"):
        scan_of(rule(operand("close"), "above", 1), best_first=bad)


def test_company_scans_run_again_after_a_change(engine: Engine, db: Session) -> None:
    first, second = add_share(db, "AAA"), add_share(db, "BBB")
    for share in (first, second):
        add_days(db, share, [10, 11], last=TODAY)
    save_scan(db, scan_of(rule(operand("roe"), "above", 15), best_first=operand("roe")))
    know(db, first, roe=5)
    service = Scanner(engine)
    now = finish_day(db, TODAY)
    service.step(now)
    know(db, second, roe=20)  # its first figures are not news
    service.step(now + timedelta(minutes=11))
    assert db.scalars(select(ScanMatch.score)).all() == [20]
    assert db.scalars(select(Alert)).all() == []
    know(db, first, roe=30)
    service.step(now + timedelta(minutes=22))
    assert [alert.body for alert in db.scalars(select(Alert))] == ["AAA 11.00 (+10.00%)"]


def test_the_copilot_sees_the_figures(engine: Engine, db: Session) -> None:
    share = add_share(db, "AAA")
    add_days(db, share, [10, 11])
    seen = shares.look(engine, db, "AAA", EVENING)
    assert seen is not None
    assert seen["company"] is None
    know(db, share, roe=20, is_financial=0)
    seen = shares.look(engine, db, "AAA", EVENING)
    assert seen is not None
    assert seen["company"]["figures"] == {
        "Return on equity %": 20, "Is a bank, lender or insurer": False
    }  # fmt: skip
