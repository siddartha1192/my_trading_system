"""What the scheduler does for the risk reports: past prices, and the result of each day."""

import logging
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal

import httpx
from sqlalchemy import Engine, exists, select
from sqlalchemy.orm import Session

from trading.alerts.service import raise_alert
from trading.core.config import IST
from trading.instruments.models import Market
from trading.lab.prices import BarStore
from trading.market_data.calendar import is_trading_day
from trading.orders.models import Account, Fill, Position
from trading.risk import closes, history

log = logging.getLogger(__name__)

# After the closing auction, F&O at 15:45 and the settlement of expired options.
_INDIA_REPORTS_AT = time(16, 0)


def _day_to_report(market: Market, now: datetime) -> date | None:
    """The last day that is over, unless it ended so long ago that the news is old."""
    local = now.astimezone(IST)
    if market == Market.CRYPTO:
        return local.date() - timedelta(days=1) if local.hour < 12 else None
    if local.time() >= _INDIA_REPORTS_AT and is_trading_day(local.date()):
        return local.date()
    return None


def report_days(engine: Engine, now: datetime) -> None:
    """Send yesterday's or today's result once, for accounts that traded or held something."""
    with Session(engine) as session:
        for account in session.scalars(select(Account).where(Account.is_active)).all():
            day = _day_to_report(Market(account.market), now)
            if day is None or (account.reported_day is not None and account.reported_day >= day):
                continue
            account.reported_day = day
            start, end = history.bounds(day)
            is_used = session.scalar(
                select(
                    exists().where(Position.account_id == account.id, Position.quantity != 0)
                    | exists().where(Fill.account_id == account.id, Fill.at >= start, Fill.at < end)
                )
            )
            if is_used:
                report = history.day(session, account, day, now)
                if report["is_recorded"]:
                    raise_alert(session, *_message(report))
            session.commit()


def _message(report: dict[str, object]) -> tuple[str, str]:
    def money(name: str, sign: str = "") -> str:
        amount = report[name]
        assert isinstance(amount, Decimal)
        return f"{amount:{sign},.2f} {report['currency']}"

    trades, held, refused = report["trades"], report["held"], report["refused"]
    assert isinstance(trades, list) and isinstance(held, list) and isinstance(refused, list)
    lines = [
        f"After {money('charges')} of charges. Lowest during the day: {money('lowest', '+')}.",
        f"Trades ended: {len(trades)}. Contracts still held: {len(held)}.",
    ]
    if refused:
        lines.append(f"Orders not filled: {len(refused)}.")
    if isinstance(at_risk := report["worst_exposure"], Decimal) and at_risk < 0 and held:
        lines.append(
            f"At the riskiest moment, a market move of up to 5% could have lost"
            f" {-at_risk:,.2f} {report['currency']}."
        )
    lines.append("See Risk, Daily report.")
    return (
        f"{report['account']}, {report['day']:%d %b}: {money('net', '+')}",
        "\n".join(lines),
    )


def run_due(engine: Engine, now: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
    with httpx.Client() as client:
        store = BarStore(engine, client, now)
        closes.refresh(engine, lambda item, first, last: store.load(item, 1440, first, last), now())
    report_days(engine, now())
