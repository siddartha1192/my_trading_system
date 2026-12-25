"""Sends orders to Delta Exchange India, or to its testnet, which uses no real money."""

import hashlib
import hmac
import json
import logging
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from urllib.parse import urlencode

import httpx

from trading.instruments.models import Kind
from trading.orders.broker import (
    BrokerDown,
    Holding,
    OutsideFill,
    Refused,
    Ticket,
    Unclear,
    Update,
)
from trading.orders.contracts import Contract
from trading.orders.models import OrderState
from trading.orders.venues import DeltaVenue

log = logging.getLogger(__name__)

_LEVERAGE = 10  # Delta's own default is up to 200
_HEARTBEAT_EVERY = timedelta(seconds=10)
_HEARTBEAT_LASTS_MS = 60_000
# The market did not offer enough at our price, so trying again is reasonable.
_THIN_MARKET = frozenset(
    {
        "order_size_exceed_available",
        "order_size_not_available_in_orderbook",
        "no_liquidity_for_market_order",
        "stale_order",
    }
)


class DeltaBroker:
    def __init__(
        self, account_id: int, key: str, secret: str, client: httpx.Client, address: str
    ) -> None:
        self.venue = DeltaVenue(client, address)
        self._address = address
        self._client = client
        self._key = key
        self._secret = secret.encode()
        self._heartbeat_id = f"trading-{account_id}"
        self._heartbeat_made = False
        self._heartbeat_off = False
        self._heartbeat_at: datetime | None = None
        self._leverage_set: set[int] = set()

    def _call(
        self, method: str, path: str, query: dict[str, Any] | None = None, body: Any = None
    ) -> httpx.Response:
        text = f"?{urlencode(query)}" if query else ""
        content = json.dumps(body, separators=(",", ":")) if body is not None else ""
        # Delta refuses a request that arrives over 5 seconds after this time, so an order
        # that was lost on the way cannot turn up later.
        moment = str(int(time.time()))
        signed = f"{method}{moment}{path}{text}{content}".encode()
        return self._client.request(
            method,
            f"{self._address}{path}{text}",
            content=content or None,
            headers={
                "api-key": self._key,
                "timestamp": moment,
                "signature": hmac.new(self._secret, signed, hashlib.sha256).hexdigest(),
                "User-Agent": "python-httpx",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            timeout=10,
        )

    def _ask(self, method: str, path: str, query: Any = None, body: Any = None) -> dict[str, Any]:
        """For anything except placing an order. The reply is {} if there is no such thing."""
        try:
            response = self._call(method, path, query, body)
            reply = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise BrokerDown(f"Delta did not answer ({type(exc).__name__})") from exc
        if isinstance(reply, dict) and reply.get("success") is True:
            return reply
        if response.status_code == 404 and isinstance(reply, dict) and "success" in reply:
            return {}
        raise BrokerDown(f"Delta: {_reason(reply)[1]}")

    def place(self, ticket: Ticket) -> Update:
        try:
            product = self.venue.product(ticket.contract)
            if product is None:
                raise Refused("Not listed on this Delta exchange")
            self._set_leverage(ticket.contract, int(product["id"]))
        except BrokerDown as exc:  # the order itself was not sent
            raise Refused(str(exc), can_retry=True) from exc
        body = {
            "product_id": int(product["id"]),
            "size": int(ticket.quantity),
            "side": ticket.side,
            "order_type": "limit_order",
            "limit_price": f"{ticket.limit_price.normalize():f}",
            "time_in_force": "gtc" if ticket.rests else "ioc",
            "reduce_only": ticket.reduce_only,
            "client_order_id": ticket.reference,
        }
        if ticket.trigger_price is not None:
            body |= {
                "stop_order_type": "stop_loss_order",
                "stop_price": f"{ticket.trigger_price.normalize():f}",
                # One odd trade in a quiet option must not set it off.
                "stop_trigger_method": "mark_price",
            }
        try:
            response = self._call("POST", "/v2/orders", body=body)
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            raise Refused("Could not connect to Delta", can_retry=True) from exc
        except httpx.HTTPError as exc:
            raise Unclear(f"Delta did not answer ({type(exc).__name__})") from exc
        try:
            reply = response.json()
        except ValueError:
            reply = None
        if isinstance(reply, dict) and reply.get("success") is True:
            try:
                return _update(reply["result"])
            except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
                raise Unclear("Delta's answer could not be read") from exc
        if response.status_code >= 500 or not isinstance(reply, dict) or "error" not in reply:
            raise Unclear(f"Delta answered with an error ({response.status_code})")
        code, message = _reason(reply)
        can_retry = response.status_code == 429 or code in _THIN_MARKET
        raise Refused(f"Delta: {message}", can_retry=can_retry)

    def _set_leverage(self, contract: Contract, product_id: int) -> None:
        if contract.kind == Kind.OPTION or product_id in self._leverage_set:
            return
        self._ask(
            "POST", f"/v2/products/{product_id}/orders/leverage", body={"leverage": str(_LEVERAGE)}
        )
        self._leverage_set.add(product_id)

    def find(self, ticket_reference: str, contract: Contract, since: datetime) -> Update | None:
        reply = self._ask("GET", f"/v2/orders/client_order_id/{ticket_reference}")
        if reply.get("result"):
            return _update(reply["result"])
        # Its history is searched too, in case that lookup only covers recent orders.
        start = int((since - timedelta(seconds=30)).timestamp() * 1_000_000)
        query = {"start_time": start, "page_size": 50}
        for _ in range(20):
            reply = self._ask("GET", "/v2/orders/history", query)
            for row in reply.get("result") or []:
                if row.get("client_order_id") == ticket_reference:
                    return _update(row)
            after = (reply.get("meta") or {}).get("after")
            if not after:
                return None
            query["after"] = after
        raise BrokerDown("Delta's order history is too long to search")

    def cancel(self, reference: str, broker_order_id: str, contract: Contract) -> None:
        product = self.venue.product(contract)
        if product is None:
            return
        body = {"id": int(broker_order_id), "product_id": int(product["id"])}
        try:
            self._ask("DELETE", "/v2/orders", body=body)
        except BrokerDown as exc:
            # It may have just filled. Asking for the order again shows what happened.
            log.warning("cancel of %s not confirmed: %s", reference, exc)

    def holdings(self) -> dict[str, Holding]:
        reply = self._ask("GET", "/v2/positions/margined")
        return {
            row["product_symbol"]: Holding(Decimal(row["size"]), Decimal(row["entry_price"]))
            for row in reply.get("result") or []
            if row["size"]
        }

    def fills(self, since: datetime) -> list[OutsideFill]:
        query: dict[str, Any] = {"start_time": int(since.timestamp() * 1_000_000), "page_size": 50}
        fills = []
        while True:
            reply = self._ask("GET", "/v2/fills", query)
            for row in reply.get("result") or []:
                fills.append(
                    OutsideFill(
                        key=str(row["id"]),
                        broker_order_id=str(row.get("order_id") or ""),
                        symbol=row["product_symbol"],
                        side=row["side"],
                        quantity=Decimal(row["size"]),
                        price=Decimal(row["price"]),
                        fee=Decimal(row.get("commission") or 0),
                        at=_moment(row["created_at"]),
                        kind=row.get("fill_type") or "normal",
                    )
                )
            after = (reply.get("meta") or {}).get("after")
            if not after:
                return fills
            query["after"] = after

    def funds(self) -> Decimal | None:
        rows = self._ask("GET", "/v2/wallet/balances").get("result") or []
        for row in rows:
            if row.get("asset_symbol") == "USD":
                return Decimal(row["available_balance"])
        return None

    def keep_alive(self, now: datetime, *, has_stops: bool = False) -> bool:
        """Keep Delta's own safety switch from firing.

        If this machine dies, Delta cancels our waiting orders a minute later. It cannot tell
        a stop order from the others, so the switch is off while there is one.
        """
        if has_stops:
            return self._switch_off_heartbeat()
        self._heartbeat_off = False
        if self._heartbeat_at is not None and now - self._heartbeat_at < _HEARTBEAT_EVERY:
            return False
        self._heartbeat_at = now
        if not self._heartbeat_made:
            self._ask(
                "POST",
                "/v2/heartbeat/create",
                body={
                    "heartbeat_id": self._heartbeat_id,
                    "impact": "contracts",
                    "contract_types": ["perpetual_futures", "call_options", "put_options"],
                    "default_ttl": _HEARTBEAT_LASTS_MS,
                    "config": [{"action": "cancel_orders", "unhealthy_count": 1}],
                },
            )
            self._heartbeat_made = True
        self._ask(
            "POST",
            "/v2/heartbeat",
            body={"heartbeat_id": self._heartbeat_id, "ttl": _HEARTBEAT_LASTS_MS},
        )
        return True

    def _switch_off_heartbeat(self) -> bool:
        if self._heartbeat_off:
            return False
        body = {"heartbeat_id": self._heartbeat_id, "ttl": 0}
        try:
            response = self._call("POST", "/v2/heartbeat", body=body)
            reply = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise BrokerDown(f"Delta did not answer ({type(exc).__name__})") from exc
        if not isinstance(reply, dict) or "success" not in reply or response.status_code >= 500:
            raise BrokerDown(f"Delta answered with an error ({response.status_code})")
        is_absent = response.status_code in (400, 404) and not self._heartbeat_made
        # If this run has not made one, and Delta knows of none, there is nothing to switch off.
        if reply["success"] is not True and not is_absent:
            raise BrokerDown(f"Delta: {_reason(reply)[1]}")
        self._heartbeat_off, self._heartbeat_made, self._heartbeat_at = True, False, None
        return True


def _update(row: dict[str, Any]) -> Update:
    size, unfilled = Decimal(row["size"]), Decimal(row["unfilled_size"])
    filled = size - unfilled
    if row["state"] in ("open", "pending"):
        state = OrderState.PARTIAL if filled else OrderState.OPEN
    elif row["state"] in ("closed", "cancelled"):
        state = OrderState.CANCELLED if unfilled else OrderState.FILLED
    else:
        raise ValueError(f"unknown order state {row['state']}")
    average = row.get("average_fill_price")
    if filled and not average:
        raise ValueError("filled order without a price")
    return Update(
        broker_order_id=str(row["id"]),
        state=state,
        filled=filled,
        average_price=Decimal(average) if average and filled else None,
        fee=Decimal(row.get("paid_commission") or 0),
        reason=row.get("cancellation_reason"),
    )


def _reason(reply: Any) -> tuple[str, str]:
    error = reply.get("error") if isinstance(reply, dict) else None
    code = error.get("code") if isinstance(error, dict) else error
    code = str(code or "no reason given")
    return code, code.replace("_", " ")


def _moment(value: str | int) -> datetime:
    if isinstance(value, int) or value.isdigit():
        return datetime.fromtimestamp(int(value) / 1_000_000, UTC)
    return datetime.fromisoformat(value)
