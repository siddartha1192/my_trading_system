import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ReceiptText } from "lucide-react";
import { Fragment, useState } from "react";
import { Link } from "react-router";

import { api, type Check, type OrderGroup } from "../api";
import { formatPrice, formatTime, trimNumber } from "../format";
import { Empty, Loading, Title, TradingNav } from "../ui";
import { Ask } from "./Copilot";

const STATES: Record<OrderGroup["state"], [label: string, tone: string]> = {
  queued: ["Waiting", "warn"],
  working: ["Working", "warn"],
  filled: ["Filled", "good"],
  partial: ["Partly filled", "bad"],
  rejected: ["Refused by risk checks", "bad"],
  expired: ["Too late", "bad"],
  cancelled: ["Cancelled", ""],
  failed: ["Not filled", "bad"],
};

const PURPOSES: Record<OrderGroup["purpose"], string> = {
  entry: "Open",
  exit: "Close",
  stop: "Stop order for",
};

export function OrderHistory() {
  const queryClient = useQueryClient();
  const [selected, setSelected] = useState<number | null>(null);
  const orders = useQuery({ queryKey: ["orders"], queryFn: api.orders, refetchInterval: 2_000 });
  const cancel = useMutation({
    mutationFn: api.cancelOrder,
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["orders"] }),
  });
  return (
    <>
      <div className="heading">
        <Title>Orders</Title>
        <TradingNav />
      </div>
      {orders.isError && <p className="notice bad">Orders are unavailable. {orders.error.message}</p>}
      {cancel.isError && <p className="notice bad">Not cancelled. {cancel.error.message}</p>}
      {orders.isPending && <Loading />}
      {orders.data?.length === 0 && (
        <Empty
          icon={ReceiptText}
          title="No orders yet"
          actions={
            <Link to="/trading/new" className="button">
              New order
            </Link>
          }
        >
          Every order appears here, with each risk check and what the broker answered.
        </Empty>
      )}
      {orders.data && orders.data.length > 0 && (
        <div className="scroll">
          <table>
            <thead>
              <tr>
                <th>Time</th>
                <th>Order</th>
                <th>Contracts</th>
                <th>Result</th>
                <th />
              </tr>
            </thead>
            <tbody>
              {orders.data.map((group) => {
                const [label, tone] = STATES[group.state];
                const active = group.state === "queued" || group.state === "working";
                return (
                  <Fragment key={group.id}>
                    <tr>
                      <td className="time">{formatTime(group.created_at)}</td>
                      <td>
                        {PURPOSES[group.purpose]} {group.trade}
                        <div className="muted small">{group.note ?? group.strategy}</div>
                      </td>
                      <td>
                        {group.legs.map((leg) => (
                          <div key={leg.instrument} className="leg-line">
                            <span className={`side ${leg.side}`}>
                              {leg.side === "buy" ? "Buy" : "Sell"}
                            </span>
                            <span>
                              <span className="code">{leg.instrument}</span>
                              <span className="muted small">
                                {" "}
                                {trimNumber(leg.filled)} of {trimNumber(leg.quantity)}
                                {leg.average_price && ` at ${formatPrice(leg.average_price)}`}
                              </span>
                            </span>
                          </div>
                        ))}
                      </td>
                      <td>
                        <span className={`tag ${tone}`}>{label}</span>
                        {group.outcome && group.state !== "filled" && (
                          <div className="muted small">{group.outcome}</div>
                        )}
                      </td>
                      <td className="actions">
                        {active && group.purpose === "entry" && (
                          <button
                            className="quiet"
                            onClick={() => cancel.mutate(group.id)}
                            disabled={group.cancel_requested || cancel.isPending}
                          >
                            {group.cancel_requested ? "Cancelling…" : "Cancel"}
                          </button>
                        )}
                        {["rejected", "partial", "expired", "failed"].includes(group.state) && (
                          <Ask text={`Why did order ${group.id} (${group.trade}) not go through, and what can I do?`}>
                            Explain
                          </Ask>
                        )}
                        <button
                          className="quiet"
                          aria-expanded={selected === group.id}
                          onClick={() => setSelected(selected === group.id ? null : group.id)}
                        >
                          {selected === group.id ? "Hide" : "Details"}
                        </button>
                      </td>
                    </tr>
                    {selected === group.id && (
                      <tr>
                        <td colSpan={5}>
                          <History id={group.id} active={active} />
                        </td>
                      </tr>
                    )}
                  </Fragment>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </>
  );
}

const WHAT: Record<string, string> = {
  requested: "Requested",
  approved: "Approved",
  started: "Started",
  sent: "Sent",
  open: "Waiting at the broker",
  filled: "Filled",
  partial: "Partly filled",
  refused: "Refused by the broker",
  rejected: "Refused by risk checks",
  unclear: "Answer lost",
  found: "Found at the broker",
  absent: "Never arrived",
  cancel: "Cancellation asked for",
  cancelled: "Cancelled",
  expired: "Too late",
  failed: "Gave up",
  warning: "Warning",
};

const clock = (iso: string) =>
  new Date(iso).toLocaleTimeString("en-IN", {
    hour12: false,
    timeZone: "Asia/Kolkata",
    fractionalSecondDigits: 3,
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });

function History({ id, active }: { id: number; active: boolean }) {
  const history = useQuery({
    queryKey: ["order-history", id, active],
    queryFn: () => api.orderHistory(id),
    refetchInterval: active ? 2_000 : false,
  });
  if (history.isError) return <p className="bad-text">Not available. {history.error.message}</p>;
  if (!history.data) return <Loading />;
  return (
    <div className="grid" style={{ marginTop: 0 }}>
      <div>
        <h3>What happened</h3>
        <dl className="small">
          {history.data.events.map((event, index) => (
            <Fragment key={index}>
              <dt className="time">{clock(event.at)}</dt>
              <dd>
                {WHAT[event.what] ?? event.what}
                {event.detail && <span className="muted">: {event.detail}</span>}
              </dd>
            </Fragment>
          ))}
        </dl>
      </div>
      {history.data.checks.length > 0 && (
        <div>
          <h3>Risk checks</h3>
          <Checks checks={history.data.checks} />
        </div>
      )}
    </div>
  );
}

const RESULTS: Record<Check["result"], [label: string, tone: string]> = {
  ok: ["Pass", "good"],
  warn: ["Note", "warn"],
  fail: ["Fail", "bad"],
};

export function Checks({ checks }: { checks: Check[] }) {
  return (
    <ul className="checks small">
      {checks.map((check, index) => {
        const [label, tone] = RESULTS[check.result];
        return (
          <li key={index}>
            <span>
              <span className={`tag ${tone}`}>{label}</span>
            </span>
            <span>
              {check.name}: <span className="muted">{check.detail}</span>
            </span>
          </li>
        );
      })}
    </ul>
  );
}
