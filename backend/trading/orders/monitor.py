"""Watches open trades: prices them, enforces stops and loss limits, saves the risk record."""

import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import Engine, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from trading.alerts.service import raise_alert
from trading.orders import contracts, intraday, stops
from trading.orders.broker import Broker, BrokerDown, NoPrice
from trading.orders.engine import clear_problem, set_problem
from trading.orders.ledger import (
    Figures,
    Summary,
    day_start,
    is_old,
    summarise,
    unrealised,
)
from trading.orders.models import (
    ACTIVE_GROUPS,
    OUTSIDE,
    Account,
    Halt,
    OrderGroup,
    OrderLeg,
    Position,
    Purpose,
    RiskLimits,
    RiskSnapshot,
    Trade,
)
from trading.orders.requests import NO_ENTRIES, active_halts, halt, request_exit
from trading.risk.report import save_exposure

log = logging.getLogger(__name__)

SNAPSHOT_MINUTES = 3
# A stop order at the broker gets this long to sell by itself.
_STOP_ORDER_MAY_TAKE = timedelta(seconds=10)


class Monitor:
    def __init__(
        self,
        engine: Engine,
        make_broker: Callable[[Account], Broker],
        clock: Callable[[], datetime],
    ) -> None:
        self._engine = engine
        self._make_broker = make_broker
        self._clock = clock
        self._saved: dict[int, datetime] = {}
        self._measured: dict[int, datetime] = {}
        # Since when a price has been past its stop order, by trade and contract.
        self._passed: dict[tuple[int, int], datetime] = {}

    def step(self) -> None:
        with Session(self._engine) as session:
            ids = session.scalars(
                select(Account.id).where(Account.is_active).order_by(Account.id)
            ).all()
        failed: Exception | None = None
        for account_id in ids:
            try:
                self._price(account_id)
                self._judge(account_id)
                self._measure(account_id)
            except Exception as exc:  # one account's trouble must not leave others unwatched
                log.exception("account %d could not be checked", account_id)
                failed = exc
        if failed is not None:
            raise failed

    def _price(self, account_id: int) -> None:
        now = self._clock()
        with Session(self._engine) as session:
            account = session.get_one(Account, account_id)
            held = session.scalars(
                select(Position.instrument_id)
                .where(Position.account_id == account_id, Position.quantity != 0)
                .distinct()
            ).all()
            known = contracts.load(session, held, now)
        trading = [contract for contract in known.values() if not contract.closed_reason(now)]
        if not trading:
            return
        # No database connection is held while prices are fetched.
        try:
            marks = self._make_broker(account).venue.marks(trading)
        except (BrokerDown, NoPrice) as exc:
            log.warning("account %d: no prices: %s", account_id, exc)
            return
        with Session(self._engine) as session:
            for instrument_id, mark in marks.items():
                session.execute(
                    update(Position)
                    .where(
                        Position.account_id == account_id,
                        Position.instrument_id == instrument_id,
                        Position.quantity != 0,
                    )
                    .values(mark=mark.price, mark_at=mark.at, spot=mark.spot)
                )
            session.commit()

    def _judge(self, account_id: int) -> None:
        now = self._clock()
        with Session(self._engine, expire_on_commit=False) as session:
            account = session.get_one(Account, account_id)
            limits = session.get_one(RiskLimits, account_id)
            self._check_stops(session, account, now)
            self._avoid_delivery(session, account, now)
            self._close_intraday(session, account, now)
            summary = summarise(session, account, now)
            if not summary.account.is_stale:
                account.peak_equity = max(account.peak_equity, summary.account.equity)
            self._check_losses(session, account, limits, summary, now)
            self._save(session, account, summary, now)
            session.commit()

    def _check_stops(self, session: Session, account: Account, now: datetime) -> None:
        trades = session.scalars(
            select(Trade).where(Trade.account_id == account.id, Trade.closed_at.is_(None))
        ).all()
        unwatched = []
        for trade in trades:
            positions = session.scalars(select(Position).where(Position.trade_id == trade.id)).all()
            known = contracts.load(session, [p.instrument_id for p in positions], now)
            if any(is_old(p, known.get(p.instrument_id), now) for p in positions):
                unwatched.append(trade.name)
            if stops.is_wanted(trade):
                for position in positions:
                    contract = known.get(position.instrument_id)
                    if contract is not None:
                        self._back_up_stop_order(session, trade, position, contract, now)
            if trade.stop_loss is None:
                continue
            # Old prices still count here: if they already show the loss, waiting is worse.
            result = sum((p.realised + unrealised(p) - p.fees for p in positions), Decimal(0))
            if result <= -trade.stop_loss and any(p.quantity for p in positions):
                note = f"Stop loss: down {-result:,.2f} {account.currency}"
                _, is_new = request_exit(
                    session, trade, source="stop_loss", by="system", note=note, now=now
                )
                if is_new:
                    raise_alert(session, f"{trade.name}: stop loss reached", f"{note}. Closing it.")
        if unwatched:
            set_problem(
                session,
                account,
                "old_prices",
                "Prices have stopped, so stop losses cannot be checked for: "
                + ", ".join(unwatched[:10]),
            )
        else:
            clear_problem(session, account, "old_prices")

    def _back_up_stop_order(
        self,
        session: Session,
        trade: Trade,
        position: Position,
        contract: contracts.Contract,
        now: datetime,
    ) -> None:
        """Sell if the price is past the level and the broker's stop order has not done it.

        There may be none, or the price may have jumped past its limit.
        """
        key = (trade.id, position.instrument_id)
        level = stops.level(trade, position, contract.tick)
        if (
            level is None
            or position.mark is None
            or position.mark > level
            or contract.closed_reason(now)
        ):
            self._passed.pop(key, None)
            return
        since = self._passed.setdefault(key, now)
        waits = any(
            order.instrument_id == position.instrument_id
            for order in session.scalars(stops.waiting(trade.id))
        )
        if waits and now - since < _STOP_ORDER_MAY_TAKE:
            return
        why = ", and the stop order at the broker has not sold it" if waits else ""
        note = f"The price fell to {position.mark:.8g}{why}"
        if stops.sell(session, trade, position, contract, note, now):
            raise_alert(session, f"{trade.name}: stop loss reached", f"{note}. Selling it.")

    def _avoid_delivery(self, session: Session, account: Account, now: datetime) -> None:
        """Close trades in share futures and options before they turn into shares."""
        held = session.execute(
            select(Trade, Position.instrument_id)
            .join(Position, Position.trade_id == Trade.id)
            .where(Trade.account_id == account.id, Position.quantity != 0)
        ).tuples()
        for trade, instrument_id in held.all():
            contract = contracts.load(session, [instrument_id], now)[instrument_id]
            if not contract.is_near_delivery(now) or contract.closed_reason(now):
                continue
            note = f"{contract.key} ends in delivery of the shares today"
            _, is_new = request_exit(
                session, trade, source="delivery", by="system", note=note, now=now
            )
            if is_new:
                raise_alert(session, f"{trade.name}: closed before delivery", f"{note}.")

    def _close_intraday(self, session: Session, account: Account, now: datetime) -> None:
        """Close intraday trades before the broker does it for a fee.

        Those that were traded outside this system are the user's own, so they are left alone.
        """
        trades = session.scalars(
            select(Trade).where(
                Trade.account_id == account.id,
                Trade.is_intraday,
                Trade.closed_at.is_(None),
                Trade.strategy != OUTSIDE,
            )
        ).all()
        for trade in trades:
            held = session.scalars(
                select(Position.instrument_id).where(
                    Position.trade_id == trade.id, Position.quantity != 0
                )
            ).all()
            asked = session.scalars(
                select(OrderLeg.instrument_id)
                .join(OrderGroup, OrderGroup.id == OrderLeg.group_id)
                .where(
                    OrderGroup.trade_id == trade.id,
                    OrderGroup.purpose == Purpose.ENTRY,
                    OrderGroup.state.in_(ACTIVE_GROUPS),
                )
            ).all()
            known = contracts.load(session, {*held, *asked}, now).values()
            ours = intraday.closes_at(account.kind, known)
            if (
                ours is None
                or not intraday.is_over(trade.opened_at, ours, now)
                or any(contract.closed_reason(now) for contract in known)
            ):
                continue
            if account.is_live and all(
                intraday.is_over(
                    trade.opened_at, intraday.broker_closes_at(account.kind, contract), now
                )
                for contract in known
            ):
                continue  # the broker has closed it, which the account's worker finds out
            note = f"Intraday trades are closed from {ours:%H:%M}"
            _, is_new = request_exit(
                session, trade, source="intraday", by="system", note=note, now=now
            )
            if is_new and held:
                raise_alert(session, f"{trade.name}: closed for the day", f"{note}.")

    def _check_losses(
        self,
        session: Session,
        account: Account,
        limits: RiskLimits,
        summary: Summary,
        now: datetime,
    ) -> None:
        equity = max(summary.account.equity, Decimal(0))
        tomorrow = day_start(now) + timedelta(days=1)
        halts = active_halts(session, account.id, now)
        if -summary.account.day_pnl >= equity * limits.day_loss_pct / 100:
            loss = f"{-summary.account.day_pnl:,.2f} {account.currency}"
            self._halt_once(
                session, halts, account, "day_loss", None, f"Lost {loss} today", tomorrow, now
            )
        for strategy, figures in summary.strategies.items():
            if -figures.day_pnl >= equity * limits.strategy_day_loss_pct / 100:
                loss = f"{-figures.day_pnl:,.2f} {account.currency}"
                reason = f"{strategy} lost {loss} today"
                self._halt_once(
                    session, halts, account, "strategy_day_loss", strategy, reason, tomorrow, now
                )
        if summary.account.drawdown_pct >= limits.drawdown_stop_pct:
            reason = f"Down {summary.account.drawdown_pct:.1f}% from the peak"
            self._halt_once(session, halts, account, "drawdown", None, reason, None, now)

    def _halt_once(
        self,
        session: Session,
        halts: list[Halt],
        account: Account,
        rule: str,
        strategy: str | None,
        reason: str,
        until: datetime | None,
        now: datetime,
    ) -> None:
        if any((h.rule, h.strategy, h.account_id) == (rule, strategy, account.id) for h in halts):
            return
        halt(
            session,
            level=NO_ENTRIES,
            reason=reason,
            by="system",
            now=now,
            account_id=account.id,
            strategy=strategy,
            rule=rule,
            until=until,
        )
        ends = "until tomorrow" if until is not None else "until you resume them"
        raise_alert(session, f"{account.name}: no new trades {ends}", reason)

    def _save(self, session: Session, account: Account, summary: Summary, now: datetime) -> None:
        moment = now.replace(
            minute=now.minute - now.minute % SNAPSHOT_MINUTES, second=0, microsecond=0
        )
        if self._saved.get(account.id) == moment:
            return
        rows = [("", summary.account), *summary.strategies.items()]
        session.execute(
            insert(RiskSnapshot)
            .values([_row(account.id, name, moment, figures, summary) for name, figures in rows])
            .on_conflict_do_nothing()
        )
        self._saved[account.id] = moment

    def _measure(self, account_id: int) -> None:
        """Save what the account could lose, after its stops and limits have been dealt with."""
        moment = self._saved.get(account_id)
        if moment is None or self._measured.get(account_id) == moment:
            return
        self._measured[account_id] = moment
        try:
            with Session(self._engine) as session:
                save_exposure(session, account_id, moment, self._clock())
                session.commit()
        except Exception:  # a report must never keep the stops from being checked
            log.exception("account %d: its risk could not be saved", account_id)


def _row(
    account_id: int, strategy: str, at: datetime, figures: Figures, summary: Summary
) -> dict[str, object]:
    return {
        "account_id": account_id,
        "strategy": strategy,
        "at": at,
        "pnl": figures.pnl,
        "realised": figures.realised,
        "unrealised": figures.unrealised,
        "fees": figures.fees,
        "day_pnl": figures.day_pnl,
        "margin": figures.margin,
        "drawdown_pct": min(summary.account.drawdown_pct, Decimal(999)),
        "is_stale": figures.is_stale,
    }
