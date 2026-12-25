import { keepPreviousData, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Search } from "lucide-react";
import { useDeferredValue, useMemo, useState } from "react";
import { Link, useLocation, useNavigate, useSearchParams } from "react-router";

import { type Account, api, type Instrument, type Market, type OrderDraft } from "../api";
import { formatMoney, formatPrice, trimNumber } from "../format";
import { Empty, Title, TradingNav } from "../ui";
import { type Mode, NoAccount } from "./Deploy";
import { Checks } from "./OrderHistory";
import { useAccounts } from "./Trading";

interface Leg {
  instrument: Instrument;
  lotSize: number;
  side: "buy" | "sell";
  lots: string;
  limit: string;
}

/** What the strategy builder hands over */
export interface TicketState {
  mode: Mode;
  market: Market;
  legs: { instrument_id: number; side: "buy" | "sell"; lots: number }[];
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
  const [params] = useSearchParams();
  const built = useLocation().state as TicketState | null;
  const drafted = useDraft(Number(params.get("draft")) || null);
  const planned = usePlanned(built);
  const draft = built ? planned : drafted;
  const usable = built ? active.filter((item) => item.market === built.market) : active;
  // The builder knows whether real money is meant, but not which account.
  const suited = usable.find((item) =>
    built?.mode === "live" ? item.is_live : item.kind === "paper",
  );
  const wanted = chosen || String((built ? suited?.id : drafted.data?.account) ?? "");
  const account =
    usable.find((item) => String(item.id) === wanted) ?? (built ? undefined : active[0]);
  // Its contracts belong to the account that it was written for.
  const start = built
    ? planned.data
    : drafted.data?.account === account?.id
      ? drafted.data
      : undefined;
  return (
    <>
      <div className="heading">
        <Title>New order</Title>
        <TradingNav />
      </div>
      {accounts.isError && (
        <p className="notice bad">Accounts are unavailable. {accounts.error.message}</p>
      )}
      {built && accounts.isSuccess && !account && (
        <NoAccount market={built.market} mode={built.mode} />
      )}
      {!built && accounts.isSuccess && active.length === 0 && (
        <p className="notice">
          First <Link to="/trading/accounts">add a paper account</Link>.
        </p>
      )}
      {draft.isLoading && <p className="muted">Loading the order…</p>}
      {draft.isError && (
        <p className="notice bad">The order could not be opened. {draft.error.message}</p>
      )}
      {account && !draft.isLoading && (
        <>
          <label className="row" style={{ alignItems: "center", marginBottom: "1rem" }}>
            Account
            <select value={account.id} onChange={(event) => setChosen(event.target.value)}>
              {usable.map((item) => (
                <option key={item.id} value={item.id}>
                  {item.name}
                  {item.is_live && " (real money)"}
                </option>
              ))}
            </select>
          </label>
          {start && (
            <p className="notice">
              {built ? "These are the legs you built. " : "The co-pilot wrote this draft. "}
              Prices may have moved since, so check it before you place it.
            </p>
          )}
          <Ticket key={account.id} account={account} start={start} />
        </>
      )}
    </>
  );
}

interface Start {
  id: number | null; // of the co-pilot's draft
  account: number | null;
  name: string;
  stop: string;
  legs: Leg[];
}

const asLeg = async (id: number, leg: Pick<Leg, "side" | "lots" | "limit">): Promise<Leg> => {
  const instrument = await api.instrument(id);
  return { ...leg, instrument, lotSize: Number(instrument.specs[0]?.lot_size ?? 1) };
};

/** The legs from the strategy builder, with the details of their contracts. */
const usePlanned = (built: TicketState | null) =>
  useQuery({
    queryKey: ["planned-order", built],
    enabled: built !== null,
    staleTime: Infinity,
    queryFn: async (): Promise<Start> => ({
      id: null,
      account: null,
      name: "",
      stop: "",
      legs: await Promise.all(
        (built?.legs ?? []).map((leg) =>
          asLeg(leg.instrument_id, { side: leg.side, lots: String(leg.lots), limit: "" }),
        ),
      ),
    }),
  });

/** An order that the co-pilot wrote, with today's details of its contracts. */
const useDraft = (id: number | null) =>
  useQuery({
    queryKey: ["draft", id],
    enabled: id !== null,
    staleTime: Infinity,
    queryFn: async (): Promise<Start> => {
      const draft = await api.copilotDraft(id ?? 0);
      if (draft.kind !== "order") throw new Error("It is not an order");
      const { body } = draft;
      const legs = body.legs.map((leg) =>
        asLeg(leg.contract_id, {
          side: leg.side,
          lots: String(leg.lots),
          limit: trimNumber(body.limit_price ?? ""),
        }),
      );
      return {
        id: draft.id,
        account: body.account_id,
        name: body.name,
        stop: trimNumber(body.stop_loss ?? ""),
        legs: await Promise.all(legs),
      };
    },
  });

function Ticket({ account, start }: { account: Account; start: Start | undefined }) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [legs, setLegs] = useState<Leg[]>(start?.legs ?? []);
  const [name, setName] = useState(start?.name ?? "");
  const [strategy, setStrategy] = useState("manual");
  const [stop, setStop] = useState(start?.stop ?? "");
  const suggestedStop = account.limits.stop_order_pct;
  const [protect, setProtect] = useState(suggestedStop !== null);
  const [stopKind, setStopKind] = useState<"percent" | "price">("percent");
  const [stopAt, setStopAt] = useState(trimNumber(suggestedStop ?? "10"));
  const indian = account.market === "india";
  const [intraday, setIntraday] = useState(indian && account.limits.prefers_intraday);
  const [keep, setKeep] = useState(false);
  const [minutes, setMinutes] = useState("60");
  const money = account.currency;

  const first = legs[0];
  const suggested = first
    ? `${first.instrument.underlying} ${legs.length === 1 ? (first.side === "buy" ? "bought" : "sold") : `${legs.length} legs`}`
    : "";
  // Selling the bought cover alone would leave a sold option without any.
  const allBought = legs.every((leg) => leg.side === "buy");
  const byPrice = stopKind === "price" && legs.length === 1;
  const hasStopOrder = protect && allBought;
  const ready =
    legs.length > 0 &&
    legs.every((leg) => Number(leg.lots) > 0 && Number.isInteger(+leg.lots)) &&
    (!hasStopOrder || (Number(stopAt) > 0 && (byPrice || Number(stopAt) < 100)));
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
    stop_order: !hasStopOrder ? null : byPrice ? { price: stopAt } : { percent: stopAt },
    is_intraday: indian && intraday,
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
    mutationFn: () => api.placeOrder({ ...order, key, draft_id: start?.id ?? null }),
    onSuccess: () => {
      // The co-pilot's draft now shows that it was placed.
      void queryClient.invalidateQueries({ queryKey: ["chat"] });
      return navigate("/trading/orders");
    },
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
      {legs.length === 0 && (
        <Empty icon={Search} title="Find a contract to begin">
          Search above by name, strike and type. Add up to 8 to trade them together, then check the
          order. Nothing is sent until you place it.
        </Empty>
      )}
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
            {indian && (
              <label>
                How long to hold it
                <select
                  value={intraday ? "intraday" : "delivery"}
                  onChange={(event) => setIntraday(event.target.value === "intraday")}
                >
                  <option value="delivery">Delivery: can be kept overnight</option>
                  <option value="intraday">Intraday: closed today</option>
                </select>
              </label>
            )}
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
          <div>
            <label className="check">
              <input
                type="checkbox"
                checked={hasStopOrder}
                disabled={!allBought}
                onChange={(event) => setProtect(event.target.checked)}
              />
              Also place a stop-loss order at the broker once this is bought
            </label>
            {!allBought && (
              <p className="muted small">
                Only possible when every leg is bought. For this trade, use the stop loss for the
                whole trade, which closes all legs together.
              </p>
            )}
            {hasStopOrder && (
              <>
                <div className="row" style={{ alignItems: "center", marginTop: "0.5rem" }}>
                  <label className="row" style={{ alignItems: "center" }}>
                    Sell if the price falls {byPrice ? "to" : "by"}
                    <input
                      type="number"
                      min="0"
                      max={byPrice ? undefined : 99}
                      step="any"
                      required
                      value={stopAt}
                      onChange={(event) => setStopAt(event.target.value)}
                      style={{ width: "7rem" }}
                    />
                  </label>
                  {legs.length === 1 ? (
                    <select
                      aria-label="How the stop order is given"
                      value={stopKind}
                      onChange={(event) => {
                        setStopKind(event.target.value as typeof stopKind);
                        setStopAt("");
                      }}
                    >
                      <option value="percent">% below the buying price</option>
                      <option value="price">exact price</option>
                    </select>
                  ) : (
                    <span>% below the buying price, for each leg</span>
                  )}
                </div>
                <p className="muted small">
                  It is cancelled by itself when you close the trade
                  {intraday ? "." : ", and placed again each morning while you hold it."}
                </p>
              </>
            )}
          </div>
          {legs.length > 1 && !allBought && legs.some((leg) => leg.side === "buy") && (
            <p className="muted small">
              The bought legs are filled first. Nothing is sold until they are complete.
            </p>
          )}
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
