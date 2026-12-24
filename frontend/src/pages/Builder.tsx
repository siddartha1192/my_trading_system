import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { Link, useNavigate } from "react-router";

import { api, type Currency, type LiveView, type Market, type PlannedLeg } from "../api";
import { formatChange, formatClock, formatDate, formatGain, formatMoney, gainClass } from "../format";
import { Loading } from "../ui";
import type { Mode } from "./Deploy";
import { click, type NewLeg, takeBack, useUndo } from "./oneClick";
import {
  asStrategy,
  Chain,
  ChainFacts,
  greek,
  percent,
  price,
  Results,
} from "./OptionDesk";
import type { TicketState } from "./OrderTicket";

const KEPT = "builder";
const MOST_LEGS = 8; // contracts in one order
const newId = () => Math.random().toString(36).slice(2, 12);

interface Plan {
  underlying: string;
  expiry: string | null; // null: the nearest
  legs: PlannedLeg[];
}

/** Carry on where the page was left. Legs that expired since then say so. */
function remembered(): Plan | null {
  try {
    const found = JSON.parse(localStorage.getItem(KEPT) ?? "null") as Plan | null;
    return found?.underlying && Array.isArray(found.legs) ? found : null;
  } catch {
    return null;
  }
}

/** Build an option strategy from what the market offers now, and trade it. */
export function Builder() {
  const options = useQuery({
    queryKey: ["builder-options"],
    queryFn: api.builderOptions,
    staleTime: Infinity,
  });
  if (options.isPending) return <Loading />;
  if (options.isError) return <p className="notice bad">{options.error.message}</p>;
  // Bitcoin needs no login, so there is something to see at once.
  const start = remembered() ?? { underlying: "BTC", expiry: null, legs: [] };
  return <LiveDesk underlyings={options.data} start={start} />;
}

function LiveDesk({
  underlyings,
  start,
}: {
  underlyings: { key: string; market: Market; currency: Currency }[];
  start: Plan;
}) {
  const [plan, setPlan] = useState(start);
  const [around, setAround] = useState(8);
  const [shift, setShift] = useState(0);
  const [target, setTarget] = useState<string | null>(null);
  const chosen = underlyings.find((item) => item.key === plan.underlying);
  const currency: Currency = chosen?.currency ?? "INR";
  const [ownLots, setLots] = useState<number | null>(null);
  const lots = ownLots ?? (chosen?.market === "crypto" ? 100 : 1);

  useEffect(() => localStorage.setItem(KEPT, JSON.stringify(plan)), [plan]);

  const ask = { ...plan, around, vol_shift: shift, target_at: target };
  const answer = useQuery({
    queryKey: ["builder", ask],
    queryFn: () => api.builderView(ask),
    placeholderData: keepPreviousData,
    refetchInterval: (query) => {
      const data = query.state.data;
      return data?.state === "ready" ? Math.max(data.view.refresh_seconds, 1.5) * 1000 : 5_000;
    },
    gcTime: 30_000, // old prices are of no use
  });
  // A problem does not take the last picture away, but it is no longer called live.
  const [shown, setShown] = useState<{ of: string; view: LiveView } | null>(null);
  const seen = answer.data?.state === "ready" ? answer.data.view : null;
  if (seen && !answer.isPlaceholderData && seen !== shown?.view)
    setShown({ of: plan.underlying, view: seen });
  const view = shown?.of === plan.underlying ? shown.view : null;
  const problem =
    answer.data?.state === "failed" ? answer.data.error : answer.isError ? answer.error.message : null;

  // A leg keeps the price at which it was added, so that its result can be followed.
  const fresh = answer.isPlaceholderData ? null : seen;
  useEffect(() => {
    if (!fresh) return;
    const entries = new Map(fresh.positions.map((item) => [item.id, item.entry]));
    setPlan((old) =>
      old.legs.some((leg) => leg.entry === null && entries.get(leg.id))
        ? {
            ...old,
            legs: old.legs.map((leg) => ({
              ...leg,
              entry: leg.entry ?? tidy(entries.get(leg.id)),
            })),
          }
        : old,
    );
  }, [fresh]);

  const [undo, setUndo] = useUndo<PlannedLeg>();
  const planned = (leg: NewLeg): PlannedLeg => ({
    ...leg,
    id: newId(),
    entry: null,
    counts: true,
  });
  const setLegs = (legs: PlannedLeg[]) => setPlan((old) => ({ ...old, legs: legs.slice(0, 40) }));
  const add = (legs: NewLeg[], name: string) => {
    const added = legs.map(planned);
    setLegs([...plan.legs, ...added]);
    setUndo({ text: `Added ${name}.`, before: [], added: added.map((leg) => leg.id) });
  };
  // Nothing is ordered here, so a leg that is cancelled was never there.
  const clickLeg = (leg: NewLeg) => {
    const { legs, undo: back } = click(plan.legs, leg, {
      isHeld: () => true,
      leave: () => null,
      enter: planned,
    });
    setLegs(legs);
    setUndo(back);
  };
  const changeLeg = (id: string, part: Partial<PlannedLeg>) =>
    setPlan((old) => ({
      ...old,
      legs: old.legs.map((leg) => (leg.id === id ? { ...leg, ...part } : leg)),
    }));

  return (
    <div className="simulator">
      <h1 className="unseen">Strategy builder</h1>
      <div className="clock card">
        <select
          aria-label="Underlying"
          value={plan.underlying}
          onChange={(event) => {
            setPlan({ underlying: event.target.value, expiry: null, legs: [] });
            setLots(null);
            setUndo(null);
            setTarget(null);
            setShift(0);
          }}
        >
          {underlyings.map((item) => (
            <option key={item.key}>{item.key}</option>
          ))}
        </select>
        {view && (
          <span className="live-state" data-live={(view.is_open && !problem) || undefined}>
            {problem
              ? `Prices of ${formatClock(view.at)}`
              : view.is_open
                ? `Live, ${formatClock(view.at)}`
                : "Market closed, last prices"}
          </span>
        )}
        <span className="muted small">
          Nothing is ordered until you place it.
        </span>
        <Link className="button quiet gap" to="/simulator">
          Practise on past days
        </Link>
      </div>
      {view && <LiveFacts view={view} currency={currency} market={chosen?.market} />}
      {problem && (
        <div className="notice bad" role="alert">
          <p>{problem} It is tried again by itself.</p>
          {chosen?.market === "india" && (
            <p>
              <Link to="/market-data">Open Market data</Link>
            </p>
          )}
        </div>
      )}
      {!view && !problem && <Loading />}
      {view && (
        <div className="desk">
          <Chain
            view={view}
            underlying={plan.underlying}
            held={plan.legs}
            lots={lots}
            onLots={setLots}
            onExpiry={(expiry) => setPlan((old) => ({ ...old, expiry }))}
            onAdd={add}
            onClick={clickLeg}
            undo={undo?.text ?? null}
            onUndo={() => {
              if (undo) setLegs(takeBack(plan.legs, undo));
              setUndo(null);
            }}
            onMore={() => setAround((old) => Math.min(old * 2, 60))}
            busy={false}
          />
          <div className="stack">
            <Results
              live
              view={view}
              currency={currency}
              shift={shift}
              onShift={setShift}
              target={target}
              onTarget={setTarget}
            />
            {plan.legs.length > 0 && (
              <Legs
                plan={plan}
                view={view}
                currency={currency}
                onChange={changeLeg}
                onKeep={(legs) => setPlan((old) => ({ ...old, legs }))}
              />
            )}
          </div>
        </div>
      )}
    </div>
  );
}

/** Two digits are enough, except for options that cost next to nothing. */
const tidy = (value: number | undefined) =>
  value === undefined ? null : Number(value.toFixed(2)) || value;

function LiveFacts({
  view,
  currency,
  market,
}: {
  view: LiveView;
  currency: Currency;
  market: Market | undefined;
}) {
  return (
    <div className="facts card">
      <span>
        <span>Spot</span> <strong>{formatMoney(String(view.spot), currency)}</strong>{" "}
        {view.change_pct !== null && (
          <span className={view.change_pct < 0 ? "down" : "up"}>
            {formatChange(view.change_pct)}
            {market === "crypto" && " in 24 hours"}
          </span>
        )}
      </span>
      {view.chain && <ChainFacts chain={view.chain} currency={currency} />}
    </div>
  );
}

/** One order for each contract, however many legs it is in. */
function asOrder(plan: Plan, view: LiveView): TicketState["legs"] {
  const seen = new Map(view.positions.map((item) => [item.id, item.instrument_id]));
  const lots = new Map<number, number>();
  for (const leg of plan.legs) {
    const id = seen.get(leg.id);
    if (!leg.counts || id === undefined) continue;
    lots.set(id, (lots.get(id) ?? 0) + (leg.side === "buy" ? leg.lots : -leg.lots));
  }
  return [...lots]
    .filter(([, count]) => count !== 0)
    .map(([id, count]) => ({
      instrument_id: id,
      side: count > 0 ? "buy" : "sell",
      lots: Math.abs(count),
    }));
}

const STATES: Record<string, string> = { expired: "Expired", "no price": "No price" };

function Legs({
  plan,
  view,
  currency,
  onChange,
  onKeep,
}: {
  plan: Plan;
  view: LiveView;
  currency: Currency;
  onChange: (id: string, part: Partial<PlannedLeg>) => void;
  onKeep: (legs: PlannedLeg[]) => void;
}) {
  const navigate = useNavigate();
  const [greeks, setGreeks] = useState(false);
  const { legs } = plan;
  const found = new Map(view.positions.map((item) => [item.id, item]));
  const counted = legs.filter((leg) => leg.counts);
  const unknown = counted.filter((leg) => {
    const seen = found.get(leg.id);
    return seen !== undefined && seen.state !== "open";
  });
  const order = asOrder(plan, view);
  const why =
    unknown.length > 0
      ? "Remove or switch off the legs without a price first."
      : order.length === 0
        ? "Switch on at least one leg."
        : order.length > MOST_LEGS
          ? `One order can have up to ${MOST_LEGS} contracts.`
          : null;
  const strategy = unknown.length === 0 ? asStrategy(plan.underlying, view, counted) : null;
  const trade = (mode: Mode) =>
    navigate("/trading/new", {
      state: {
        mode,
        market: currency === "INR" ? "india" : "crypto",
        legs: order,
      } satisfies TicketState,
    });
  const sums = view.totals?.outlook?.greeks;
  return (
    <section className="card">
      <div className="heading">
        <div className="tabs" role="group" aria-label="Columns">
          <button aria-pressed={!greeks} onClick={() => setGreeks(false)}>
            Legs
          </button>
          <button aria-pressed={greeks} onClick={() => setGreeks(true)}>
            Greeks
          </button>
        </div>
        <div className="actions">
          <button
            className="quiet"
            title="Enter every leg again at what is offered now"
            onClick={() => onKeep(legs.map((leg) => ({ ...leg, entry: null })))}
          >
            Use prices of now
          </button>
          <button className="quiet" onClick={() => onKeep([])}>
            Clear
          </button>
        </div>
      </div>
      <div className="scroll">
        <table className="held">
          <thead>
            <tr>
              <th aria-label="Counted" />
              <th aria-label="Side" />
              <th>Option</th>
              <th>Lots</th>
              {greeks ? (
                <>
                  <th className="number">IV</th>
                  <th className="number">Delta</th>
                  <th className="number">Gamma</th>
                  <th className="number">Theta a day</th>
                  <th className="number">Vega</th>
                </>
              ) : (
                <>
                  <th>Entry</th>
                  <th className="number">Price</th>
                  <th className="number">Bid / ask</th>
                  <th className="number">Delta</th>
                  <th className="number">Profit</th>
                </>
              )}
              <th />
            </tr>
          </thead>
          <tbody>
            {legs.map((leg) => {
              const seen = found.get(leg.id);
              const name = `${leg.strike} ${leg.kind}`;
              return (
                <tr
                  key={leg.id}
                  data-off={!leg.counts || (seen && seen.state !== "open") || undefined}
                >
                  <td>
                    <input
                      type="checkbox"
                      aria-label={`Count ${name}`}
                      checked={leg.counts}
                      onChange={(event) => onChange(leg.id, { counts: event.target.checked })}
                    />
                  </td>
                  <td>
                    <button
                      className={`side ${leg.side}`}
                      title="Change between buy and sell"
                      aria-label={`${leg.side === "buy" ? "Buy" : "Sell"} ${name}. Change`}
                      onClick={() =>
                        onChange(leg.id, {
                          side: leg.side === "buy" ? "sell" : "buy",
                          entry: null,
                        })
                      }
                    >
                      {leg.side === "buy" ? "B" : "S"}
                    </button>
                  </td>
                  <td>
                    <strong>{name}</strong>{" "}
                    <span className="muted small">
                      {formatDate(leg.expiry).replace(/ \d{4}$/, "")}
                    </span>{" "}
                    {seen && STATES[seen.state] && <span className="tag">{STATES[seen.state]}</span>}
                  </td>
                  <td>
                    <input
                      type="number"
                      min={1}
                      aria-label={`Lots of ${name}`}
                      value={leg.lots}
                      onChange={(event) =>
                        onChange(leg.id, {
                          lots: Math.max(1, Math.round(Number(event.target.value)) || 1),
                        })
                      }
                    />
                  </td>
                  {greeks ? (
                    <>
                      <td className="number">{percent(seen?.vol)}</td>
                      <td className="number">{greek(seen?.position_delta)}</td>
                      <td className="number">{greek(seen?.gamma)}</td>
                      <td className="number">{greek(seen?.theta)}</td>
                      <td className="number">{greek(seen?.vega)}</td>
                    </>
                  ) : (
                    <>
                      <td>
                        <input
                          // It starts anew when the price was set by the button above
                          key={leg.entry === null ? "none" : "own"}
                          className="wide"
                          type="number"
                          min={0}
                          step="any"
                          aria-label={`Entry price of ${name}`}
                          defaultValue={leg.entry ?? ""}
                          onChange={(event) => {
                            const value = event.target.valueAsNumber;
                            if (value > 0) onChange(leg.id, { entry: value });
                          }}
                        />
                      </td>
                      <td className="number">{seen?.price === undefined ? "–" : price(seen.price)}</td>
                      <td className="number muted">
                        {seen?.bid == null ? "–" : price(seen.bid)} /{" "}
                        {seen?.ask == null ? "–" : price(seen.ask)}
                      </td>
                      <td className="number">{greek(seen?.delta)}</td>
                      <td className={`number ${gainClass(String(seen?.pnl ?? 0))}`}>
                        {seen?.pnl === undefined ? "–" : formatGain(String(seen.pnl), currency)}
                      </td>
                    </>
                  )}
                  <td className="actions">
                    <button
                      className="quiet"
                      aria-label={`Remove ${name}`}
                      onClick={() => onKeep(legs.filter((other) => other.id !== leg.id))}
                    >
                      ✕
                    </button>
                  </td>
                </tr>
              );
            })}
          </tbody>
          {view.totals && (
            <tfoot>
              <tr>
                <td colSpan={4}>Total</td>
                {greeks ? (
                  <>
                    <td />
                    <td className="number">{greek(sums?.position_delta)}</td>
                    <td className="number">{greek(sums?.gamma)}</td>
                    <td className="number">{greek(sums?.theta)}</td>
                    <td className="number">{greek(sums?.vega)}</td>
                  </>
                ) : (
                  <>
                    <td colSpan={4} className="muted small">
                      Charges to enter {formatMoney(String(view.totals.fees), currency)}
                    </td>
                    <td className={`number ${gainClass(String(view.totals.pnl))}`}>
                      {formatGain(String(view.totals.pnl), currency)}
                    </td>
                  </>
                )}
                <td />
              </tr>
            </tfoot>
          )}
        </table>
      </div>
      <div className="row place">
        <button disabled={why !== null} onClick={() => void trade("paper")}>
          Trade on paper
        </button>
        <button className="danger" disabled={why !== null} onClick={() => void trade("live")}>
          Trade with real money
        </button>
        {strategy && (
          <Link
            className="button quiet"
            to={`/backtests/new?on=${plan.underlying}`}
            state={strategy}
            title="Test it on past days, or let it trade by itself every day"
          >
            Turn into a strategy
          </Link>
        )}
      </div>
      <p className="muted small">
        {why ??
          "Legs enter at what buyers and sellers offer now. You check the order, its margin and the risk limits on the next page before anything is placed."}
      </p>
    </section>
  );
}
