import { keepPreviousData, useMutation, useQuery } from "@tanstack/react-query";
import { useDeferredValue, useMemo, useState } from "react";
import { Link, useNavigate } from "react-router";

import { type Account, api, type Instrument, type OrderDraft } from "../api";
import { formatMoney, formatPrice, trimNumber } from "../format";
import { Checks } from "./OrderHistory";
import { useAccounts } from "./Trading";

interface Leg {
  instrument: Instrument;
  lotSize: number;
  side: "buy" | "sell";
  lots: string;
  limit: string;
}

/** Works on plain http too, unlike crypto.randomUUID. */
const newKey = () =>
  Array.from(crypto.getRandomValues(new Uint8Array(16)), (byte) =>
    byte.toString(16).padStart(2, "0"),
  ).join("");

export function OrderTicket() {
  const accounts = useAccounts();
  const active = accounts.data?.filter((account) => account.is_active) ?? [];
  const [chosen, setChosen] = useState("");
  const account = active.find((item) => String(item.id) === chosen) ?? active[0];
  return (
    <>
      <div className="heading">
        <h1>New order</h1>
        <Link to="/trading">Trading</Link>
      </div>
      {accounts.isError && (
        <p className="notice bad">Accounts are unavailable. {accounts.error.message}</p>
      )}
      {accounts.isSuccess && active.length === 0 && (
        <p className="notice">
          First <Link to="/trading/accounts">add a paper account</Link>.
        </p>
      )}
      {account && (
        <>
          <label className="row" style={{ alignItems: "center", marginBottom: "1rem" }}>
            Account
            <select value={account.id} onChange={(event) => setChosen(event.target.value)}>
              {active.map((item) => (
                <option key={item.id} value={item.id}>
                  {item.name}
                  {item.is_live && " (real money)"}
                </option>
              ))}
            </select>
          </label>
          <Ticket key={account.id} account={account} />
        </>
      )}
    </>
  );
}

function Ticket({ account }: { account: Account }) {
  const navigate = useNavigate();
  const [legs, setLegs] = useState<Leg[]>([]);
  const [name, setName] = useState("");
  const [strategy, setStrategy] = useState("manual");
  const [stop, setStop] = useState("");
  const [keep, setKeep] = useState(false);
  const [minutes, setMinutes] = useState("60");
  const money = account.currency;

  const first = legs[0];
  const suggested = first
    ? `${first.instrument.underlying} ${legs.length === 1 ? (first.side === "buy" ? "bought" : "sold") : `${legs.length} legs`}`
    : "";
  const ready =
    legs.length > 0 && legs.every((leg) => Number(leg.lots) > 0 && Number.isInteger(+leg.lots));
  const order: OrderDraft = {
    account_id: account.id,
    name: name.trim() || suggested,
    strategy: strategy.trim() || "manual",
    legs: legs.map((leg) => ({
      instrument_id: leg.instrument.id,
      side: leg.side,
      quantity: String(Number(leg.lots) * leg.lotSize),
      limit_price: legs.length === 1 && leg.limit ? leg.limit : null,
    })),
    stop_loss: stop || null,
    on_incomplete: keep ? "keep" : "unwind",
    valid_minutes: Number(minutes) || 60,
  };
  const content = JSON.stringify(order);
  // One key for each version of the order, so pressing the button twice places it once.
  const key = useMemo(() => (content ? newKey() : ""), [content]);

  const preview = useMutation({
    mutationFn: async () => ({ content, result: await api.previewOrder(order) }),
  });
  const place = useMutation({
    mutationFn: () => api.placeOrder({ ...order, key }),
    onSuccess: () => navigate("/trading/orders"),
  });
  const checked = preview.data?.content === content ? preview.data.result : null;
  const change = (index: number, update: Partial<Leg>) =>
    setLegs(legs.map((leg, i) => (i === index ? { ...leg, ...update } : leg)));

  return (
    <div className="stack">
      <AddLeg
        account={account}
        full={legs.length >= 8}
        chosen={legs.map((leg) => leg.instrument.id)}
        onAdd={(instrument, lotSize) =>
          setLegs([...legs, { instrument, lotSize, side: "buy", lots: "1", limit: "" }])
        }
      />
      {legs.length > 0 && (
        <section className="card legs" aria-label="Legs" style={{ margin: 0 }}>
          {legs.map((leg, index) => (
            <div className="leg" key={leg.instrument.id}>
              <label>
                Side
                <select
                  value={leg.side}
                  onChange={(event) => change(index, { side: event.target.value as Leg["side"] })}
                >
                  <option value="buy">Buy</option>
                  <option value="sell">Sell</option>
                </select>
              </label>
              <label>
                {account.market === "crypto" ? "Contracts" : `Lots of ${leg.lotSize}`}
                <input
                  type="number"
                  min="1"
                  step="1"
                  value={leg.lots}
                  onChange={(event) => change(index, { lots: event.target.value })}
                />
              </label>
              {legs.length === 1 && (
                <label>
                  Limit price (optional)
                  <input
                    type="number"
                    min="0"
                    step="any"
                    placeholder="Market"
                    value={leg.limit}
                    onChange={(event) => change(index, { limit: event.target.value })}
                  />
                </label>
              )}
              <span className="what">
                <span className="code">{leg.instrument.key}</span>
                {checked?.prices[leg.instrument.id] && (
                  <span className="muted">
                    {" "}
                    about {formatPrice(checked.prices[leg.instrument.id] ?? "0")}
                  </span>
                )}
              </span>
              <button
                className="quiet"
                aria-label={`Remove ${leg.instrument.key}`}
                onClick={() => setLegs(legs.filter((_, i) => i !== index))}
              >
                Remove
              </button>
            </div>
          ))}
        </section>
      )}
      {legs.length > 0 && (
        <>
          <div className="fields" style={{ margin: 0 }}>
            <label>
              Stop loss for the whole trade ({money})
              <input
                type="number"
                min="0"
                step="any"
                placeholder="None"
                value={stop}
                onChange={(event) => setStop(event.target.value)}
              />
            </label>
            <label>
              Name
              <input
                value={name}
                maxLength={120}
                placeholder={suggested}
                onChange={(event) => setName(event.target.value)}
              />
            </label>
            <label>
              Strategy
              <input
                value={strategy}
                maxLength={40}
                pattern="[\w .\-]+"
                onChange={(event) => setStrategy(event.target.value)}
              />
            </label>
            {legs.length === 1 && first?.limit && (
              <label>
                Cancel it if not filled after (minutes)
                <input
                  type="number"
                  min="1"
                  max="1440"
                  value={minutes}
                  onChange={(event) => setMinutes(event.target.value)}
                />
              </label>
            )}
          </div>
          {legs.length > 1 && (
            <label className="check">
              <input
                type="checkbox"
                checked={keep}
                onChange={(event) => setKeep(event.target.checked)}
              />
              If only some legs fill, keep them. Otherwise whatever filled is closed again.
            </label>
          )}
          <div className="row">
            <button onClick={() => preview.mutate()} disabled={!ready || preview.isPending}>
              {preview.isPending ? "Checking…" : "Check order"}
            </button>
            {checked?.ok && (
              <button
                className={account.is_live ? "danger" : undefined}
                onClick={() => place.mutate()}
                disabled={place.isPending || place.isSuccess}
              >
                {place.isPending
                  ? "Placing…"
                  : account.is_live
                    ? "Place order with real money"
                    : "Place order"}
              </button>
            )}
          </div>
        </>
      )}
      {preview.isError && <p className="bad-text">Not checked. {preview.error.message}</p>}
      {place.isError && <p className="bad-text">Not placed. {place.error.message}</p>}
      {checked && (
        <section className="card" aria-label="Risk checks" style={{ margin: 0 }}>
          <h2>{checked.ok ? "Ready to place" : "This order would be refused"}</h2>
          <p className="muted">
            Most it can lose at expiry:{" "}
            {checked.worst ? formatMoney(checked.worst, money) : "no limit"}
            {checked.margin && `. Estimated margin: ${formatMoney(checked.margin, money)}`}
          </p>
          {checked.account_worst !== null && checked.account_worst_after !== null && (
            <p>
              If the market jumped by up to 5%, the whole account could lose{" "}
              {formatMoney(String(-checked.account_worst_after), money)} with this order, and{" "}
              {formatMoney(String(-checked.account_worst), money)} without it.
            </p>
          )}
          <Checks checks={checked.checks} />
          <p className="muted small">The same checks run again when the order is sent.</p>
        </section>
      )}
    </div>
  );
}

function AddLeg({
  account,
  chosen,
  full,
  onAdd,
}: {
  account: Account;
  chosen: number[];
  full: boolean;
  onAdd: (instrument: Instrument, lotSize: number) => void;
}) {
  const [text, setText] = useState("");
  const query = useDeferredValue(text.trim());
  const crypto = account.market === "crypto";
  const results = useQuery({
    queryKey: ["instruments", query, "", account.market],
    queryFn: () => api.search(query, "", crypto ? "DELTA" : undefined),
    enabled: query.length >= 2,
    placeholderData: keepPreviousData,
  });
  const add = useMutation({
    mutationFn: async (instrument: Instrument) => {
      const detail = await api.instrument(instrument.id);
      return { instrument, lotSize: Number(detail.specs[0]?.lot_size ?? 1) };
    },
    onSuccess: ({ instrument, lotSize }) => {
      onAdd(instrument, lotSize);
      setText("");
    },
  });
  const rows = (query.length >= 2 ? (results.data ?? []) : [])
    .filter((row) => row.kind !== "INDEX" && !chosen.includes(row.id))
    .filter((row) => crypto || row.exchange !== "DELTA")
    .slice(0, 12);
  if (full) return <p className="muted">An order can have up to 8 legs.</p>;
  return (
    <div>
      <input
        type="search"
        aria-label="Add a contract"
        placeholder={crypto ? "Add a contract, such as: btc 90000 ce" : "Add a contract, such as: nifty 26000 ce"}
        value={text}
        maxLength={60}
        onChange={(event) => setText(event.target.value)}
        style={{ width: "min(100%, 32rem)" }}
      />
      {results.isError && <p className="bad-text">Search failed. {results.error.message}</p>}
      {add.isError && <p className="bad-text">Not added. {add.error.message}</p>}
      {query.length >= 2 && results.isSuccess && rows.length === 0 && (
        <p className="muted">Nothing this account can trade matches “{query}”.</p>
      )}
      {rows.length > 0 && (
        <div className="scroll">
          <table className="pick" style={{ maxWidth: "46rem" }}>
            <tbody>
              {rows.map((row) => (
                <tr key={row.id}>
                  <td>
                    <button
                      className="link"
                      onClick={() => add.mutate(row)}
                      disabled={add.isPending}
                    >
                      {row.key}
                    </button>
                  </td>
                  <td>{row.expiry ?? ""}</td>
                  <td className="number">{row.strike ? trimNumber(row.strike) : ""}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
