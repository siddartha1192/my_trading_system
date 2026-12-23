import { keepPreviousData, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { Link } from "react-router";

import {
  api,
  type Currency,
  type OptionKind,
  type SavedSimulation,
  type SeenPosition,
  type SimulatorAsk,
  type SimulatorChain,
  type SimulatorPosition,
  type SimulatorSetup,
  type SimulatorView,
} from "../api";
import {
  formatChange,
  formatClock,
  formatDate,
  formatGain,
  formatMoney,
  formatPastTime,
  formatShort,
  gainClass,
} from "../format";
import { Loading } from "../ui";
import { LineChart } from "./charts";
import { InterestChart, PayoffChart } from "./SimulatorCharts";

const MINUTE = 60_000;
const DAY = 1440 * MINUTE;
const KEPT = "simulator";
const SPEEDS = [
  { minutes: 1, name: "1 minute a second" },
  { minutes: 5, name: "5 minutes a second" },
  { minutes: 15, name: "15 minutes a second" },
];

/** India is always 330 minutes ahead of UTC, and has no summer time. */
const inIndia = (iso: string | number) => {
  const text = new Date(new Date(iso).getTime() + 330 * MINUTE).toISOString();
  return { day: text.slice(0, 10), time: text.slice(11, 16) };
};
const fromIndia = (day: string, time: string) => new Date(`${day}T${time}:00+05:30`).toISOString();
const moved = (iso: string, by: number) => new Date(new Date(iso).getTime() + by).toISOString();

const price = (value: number) =>
  value.toLocaleString("en-IN", {
    minimumFractionDigits: value < 1000 ? 2 : 1,
    maximumFractionDigits: value < 1000 ? 2 : 1,
  });
const compact = (value: number) =>
  value.toLocaleString("en-IN", { notation: "compact", maximumFractionDigits: 1 });
const percent = (value: number | null | undefined, digits = 1) =>
  value == null ? "–" : `${(value * 100).toFixed(digits)}%`;
const newId = () => Math.random().toString(36).slice(2, 12);

interface Clock {
  setup: SimulatorSetup;
  step: 1 | -1; // where to look if the exchange was closed on that day
}

/** Carry on where the page was left, so that a reload loses nothing. */
function remembered(): Clock | null {
  try {
    const found = JSON.parse(localStorage.getItem(KEPT) ?? "null") as Clock | null;
    return found?.setup?.at && Array.isArray(found.setup.positions) ? found : null;
  } catch {
    return null;
  }
}

export function Simulator() {
  const options = useQuery({
    queryKey: ["simulator-options"],
    queryFn: api.simulatorOptions,
    staleTime: 60_000,
  });
  if (options.isPending) return <Loading />;
  if (options.isError) return <p className="notice bad">{options.error.message}</p>;
  const fresh: Clock = {
    // Bitcoin needs no login, so there is something to see at once.
    setup: {
      underlying: options.data.fyers === "none" ? "BTC" : "NIFTY",
      at: fromIndia(options.data.last_day, "10:00"),
      expiry: null,
      positions: [],
    },
    step: -1,
  };
  return <Desk options={options.data} start={remembered() ?? fresh} fresh={fresh} />;
}

function Desk({
  options,
  start,
  fresh,
}: {
  options: Awaited<ReturnType<typeof api.simulatorOptions>>;
  start: Clock;
  fresh: Clock;
}) {
  const queryClient = useQueryClient();
  const [{ setup, step }, setClock] = useState(start);
  const [around, setAround] = useState(8);
  const [shift, setShift] = useState(0);
  const [target, setTarget] = useState<string | null>(null);
  const [speed, setSpeed] = useState<number | null>(null);
  const chosen = options.underlyings.find((item) => item.key === setup.underlying);
  const currency: Currency = chosen?.currency ?? "INR";
  const [ownLots, setLots] = useState<number | null>(null);
  const lots = ownLots ?? (chosen?.market === "crypto" ? 100 : 1);

  useEffect(() => {
    localStorage.setItem(KEPT, JSON.stringify({ setup, step }));
  }, [setup, step]);

  const ask: SimulatorAsk = { setup, step, around, vol_shift: shift, target_at: target };
  const key = ["simulator", ask];
  const answer = useQuery({
    queryKey: key,
    queryFn: () => api.simulatorView(ask, false),
    // The past does not change. What was seen once is never asked for again, and the only
    // repeated question is whether a download has finished.
    staleTime: (query) => (query.state.data?.state === "ready" ? Infinity : 0),
    refetchInterval: (query) => (query.state.data?.state === "loading" ? 700 : false),
    refetchOnWindowFocus: false,
    placeholderData: keepPreviousData,
  });
  const again = useMutation({
    mutationFn: () => api.simulatorView(ask, true),
    onSuccess: (data) => queryClient.setQueryData(key, data),
  });

  // The last picture stays while the next one is loaded.
  const [view, setView] = useState<SimulatorView | null>(null);
  const seen =
    answer.data?.state === "ready" && !answer.isPlaceholderData ? answer.data.view : null;
  if (seen && seen !== view) setView(seen);
  const settled = seen !== null;
  const waiting = answer.data?.state === "loading" ? answer.data : null;
  const failed = answer.data?.state === "failed" ? answer.data : null;

  const at = settled && view ? view.at : setup.at;
  const go = (iso: string, way: 1 | -1) => {
    const latest = fromIndia(options.last_day, "23:59");
    setTarget(null);
    setClock((old) => ({ setup: { ...old.setup, at: iso > latest ? latest : iso }, step: way }));
  };
  const change = (part: Partial<SimulatorSetup>) =>
    setClock((old) => ({ ...old, setup: { ...old.setup, ...part } }));
  const changePosition = (id: string, part: Partial<SimulatorPosition>) =>
    setClock((old) => ({
      ...old,
      setup: {
        ...old.setup,
        positions: old.setup.positions.map((item) =>
          item.id === id ? { ...item, ...part } : item,
        ),
      },
    }));
  const add = (legs: Pick<SimulatorPosition, "expiry" | "strike" | "kind" | "side" | "lots">[]) =>
    setClock((old) => ({
      ...old,
      setup: {
        ...old.setup,
        positions: [
          ...old.setup.positions,
          ...legs.map((leg) => ({
            ...leg,
            id: newId(),
            opened_at: at,
            closed_at: null,
            counts: true,
          })),
        ],
      },
    }));

  // While it plays, the next step waits for the last one to be shown.
  useEffect(() => {
    if (speed === null || !settled || !view) return;
    const timer = setTimeout(() => {
      const next = moved(view.at, speed * MINUTE);
      if (view.day >= options.last_day && view.at >= view.last) setSpeed(null);
      else if (view.at >= view.last) go(fromIndia(inIndia(moved(view.at, DAY)).day, "00:00"), 1);
      else go(next > view.last ? view.last : next, 1);
    }, 1000);
    return () => clearTimeout(timer);
  });

  // A setup that cannot be shown must not lock the page.
  const startOver = (
    <button
      className="quiet"
      onClick={() => {
        setView(null);
        setSpeed(null);
        setTarget(null);
        setLots(null);
        setClock(fresh);
      }}
    >
      Start over
    </button>
  );
  const { day, time } = inIndia(at);
  const jump = (name: string, by: number) => (
    <button className="quiet" key={name} onClick={() => go(moved(at, by), by > 0 ? 1 : -1)}>
      {name}
    </button>
  );
  const changeUnderlying = (name: string) => {
    setSpeed(null);
    setLots(null);
    setTarget(null);
    change({ underlying: name, expiry: null, positions: [] });
    setView(null);
  };
  return (
    <div className="simulator">
      <h1 className="unseen">Option simulator</h1>
      <div className="clock card">
        <select
          aria-label="Underlying"
          value={setup.underlying}
          onChange={(event) => changeUnderlying(event.target.value)}
        >
          {options.underlyings.map((item) => (
            <option key={item.key}>{item.key}</option>
          ))}
        </select>
        {jump("« Day", -DAY)}
        <button className="quiet" disabled={!view} onClick={() => view && go(view.first, 1)}>
          Open
        </button>
        {jump("−1h", -60 * MINUTE)}
        {jump("−15m", -15 * MINUTE)}
        {jump("−5m", -5 * MINUTE)}
        {jump("−1m", -MINUTE)}
        <input
          type="date"
          aria-label="Day"
          value={day}
          min={chosen?.first_day}
          max={options.last_day}
          onChange={(event) => event.target.value && go(fromIndia(event.target.value, time), -1)}
        />
        <input
          type="time"
          aria-label="Time in India"
          value={time}
          onChange={(event) => event.target.value && go(fromIndia(day, event.target.value), 1)}
        />
        {jump("+1m", MINUTE)}
        {jump("+5m", 5 * MINUTE)}
        {jump("+15m", 15 * MINUTE)}
        {jump("+1h", 60 * MINUTE)}
        <button className="quiet" disabled={!view} onClick={() => view && go(view.last, 1)}>
          Close
        </button>
        {jump("Day »", DAY)}
        <button onClick={() => setSpeed(speed === null ? 5 : null)}>
          {speed === null ? "▶ Play" : "❚❚ Pause"}
        </button>
        {speed !== null && (
          <select
            aria-label="Speed"
            value={speed}
            onChange={(event) => setSpeed(Number(event.target.value))}
          >
            {SPEEDS.map((item) => (
              <option key={item.minutes} value={item.minutes}>
                {item.name}
              </option>
            ))}
          </select>
        )}
        <Saved setup={{ ...setup, at }} onOpen={(found) => {
          setView(null);
          setTarget(null);
          setLots(null);
          setSpeed(null);
          setClock({ setup: found, step: -1 });
        }} />
      </div>

      {view && <Facts view={view} currency={currency} />}
      {answer.isError && (
        <div className="notice bad" role="alert">
          <p>{answer.error.message}</p>
          <p className="row">{startOver}</p>
        </div>
      )}
      {waiting && (
        <div className="card loading" role="status">
          <strong>Getting these prices for the first time</strong>
          <progress value={waiting.progress} max={100} />
          <span className="muted small">
            {waiting.doing ?? "Waiting for its turn"}. They are kept, so this happens once.
          </span>
        </div>
      )}
      {failed && (
        <div className="notice bad" role="alert">
          <p>{failed.error}</p>
          <p className="row">
            <button className="quiet" onClick={() => again.mutate()} disabled={again.isPending}>
              Try again
            </button>
            {startOver}
            {chosen?.market === "india" && options.fyers === "none" && (
              <Link to="/market-data">Connect Fyers</Link>
            )}
          </p>
        </div>
      )}
      {view && (
        <div className="desk" data-busy={waiting !== null || failed !== null}>
          <Chain
            view={view}
            setup={setup}
            lots={lots}
            onLots={setLots}
            onExpiry={(expiry) => change({ expiry })}
            onAdd={add}
            busy={!settled && (waiting !== null || failed !== null)}
            onMore={() => setAround((old) => Math.min(old * 2, 60))}
          />
          <div className="stack">
            <Results
              view={view}
              currency={currency}
              shift={shift}
              onShift={setShift}
              target={target}
              onTarget={setTarget}
            />
            <Positions
              positions={setup.positions}
              view={view}
              currency={currency}
              onChange={changePosition}
              onClear={(keep) => change({ positions: keep })}
              onCloseAll={() =>
                change({
                  positions: setup.positions.map((item) =>
                    item.counts && !item.closed_at && item.opened_at <= at
                      ? { ...item, closed_at: at }
                      : item,
                  ),
                })
              }
              at={at}
            />
          </div>
        </div>
      )}
    </div>
  );
}

function Facts({ view, currency }: { view: SimulatorView; currency: Currency }) {
  const { chain } = view;
  const base = view.previous_close ?? view.day_open;
  const change = view.spot - base;
  const ratio = chain?.call_oi && chain.put_oi ? chain.put_oi / chain.call_oi : null;
  const money = (value: number) => formatMoney(String(value), currency);
  return (
    <div className="facts card">
      <span>
        <span>Spot</span> <strong>{money(view.spot)}</strong>{" "}
        <span className={change < 0 ? "down" : "up"}>
          {formatChange((change / base) * 100)}
          {view.previous_close === null && " since the open"}
        </span>
      </span>
      <span>
        <span>Day open</span> {money(view.day_open)}
      </span>
      {chain && (
        <>
          <span>
            <span>Synthetic future</span> {money(chain.forward)}
          </span>
          <span>
            <span>Volatility</span> {percent(chain.vol)}
          </span>
          {chain.straddle !== null && (
            <span>
              <span>Straddle</span> {money(chain.straddle)}
            </span>
          )}
          {ratio !== null && (
            <span>
              <span>Put/call ratio</span> {ratio.toFixed(2)}
            </span>
          )}
          {chain.max_pain !== null && (
            <span>
              <span>Max pain</span> {chain.max_pain}
            </span>
          )}
        </>
      )}
      <span className="muted">
        {view.recorded ? "Recorded by this system, every 3 minutes" : "Minute prices, saved here"}
      </span>
    </div>
  );
}

type NewLeg = Pick<SimulatorPosition, "expiry" | "strike" | "kind" | "side" | "lots">;

/** Well-known sets of options, by how many strikes from the money each leg is. */
const READY: { name: string; legs: [SimulatorPosition["side"], OptionKind, number][] }[] = [
  { name: "Short straddle", legs: [["sell", "CE", 0], ["sell", "PE", 0]] },
  { name: "Short strangle", legs: [["sell", "CE", 4], ["sell", "PE", -4]] },
  {
    name: "Iron condor",
    legs: [["buy", "CE", 7], ["buy", "PE", -7], ["sell", "CE", 4], ["sell", "PE", -4]],
  },
  {
    name: "Iron butterfly",
    legs: [["buy", "CE", 5], ["buy", "PE", -5], ["sell", "CE", 0], ["sell", "PE", 0]],
  },
  { name: "Bull put spread", legs: [["buy", "PE", -4], ["sell", "PE", 0]] },
  { name: "Bear call spread", legs: [["buy", "CE", 4], ["sell", "CE", 0]] },
  { name: "Bull call spread", legs: [["buy", "CE", 0], ["sell", "CE", 4]] },
  { name: "Bear put spread", legs: [["buy", "PE", 0], ["sell", "PE", -4]] },
  { name: "Long straddle", legs: [["buy", "CE", 0], ["buy", "PE", 0]] },
  { name: "Long strangle", legs: [["buy", "CE", 4], ["buy", "PE", -4]] },
];

function ready(name: string, chain: SimulatorChain, lots: number): NewLeg[] | null {
  const middle = chain.rows.findIndex((row) => row.strike === chain.at_the_money);
  const legs = READY.find((item) => item.name === name)?.legs ?? [];
  const found = legs.map(([side, kind, steps]) => {
    const row = chain.rows[middle + steps];
    return row && (kind === "CE" ? row.call : row.put)
      ? { expiry: chain.expiry, strike: row.strike, kind, side, lots }
      : null;
  });
  return found.every((leg) => leg !== null) ? found : null;
}

function Chain({
  view,
  setup,
  lots,
  onLots,
  onExpiry,
  onAdd,
  onMore,
  busy,
}: {
  view: SimulatorView;
  setup: SimulatorSetup;
  lots: number;
  onLots: (lots: number) => void;
  onExpiry: (expiry: string) => void;
  onAdd: (legs: NewLeg[]) => void;
  onMore: () => void;
  busy: boolean; // these prices are of another time than the clock
}) {
  const { chain } = view;
  const box = useRef<HTMLDivElement>(null);
  const [problem, setProblem] = useState("");
  // Start in the middle, and stay where the user scrolled to while the clock moves.
  const place = `${setup.underlying} ${view.day} ${chain?.expiry} ${chain?.rows.length}`;
  useLayoutEffect(() => {
    const row = box.current?.querySelector<HTMLElement>("tr[data-money]");
    if (box.current && row)
      box.current.scrollTop = row.offsetTop - box.current.clientHeight / 2 + row.offsetHeight / 2;
  }, [place]);
  const interest = chain?.call_oi || chain?.put_oi;
  const held = (strike: number, kind: OptionKind, side: SimulatorPosition["side"]) =>
    setup.positions.some(
      (item) =>
        item.expiry === chain?.expiry &&
        item.strike === strike &&
        item.kind === kind &&
        item.side === side &&
        !item.closed_at,
    );
  const buttons = (strike: number, kind: OptionKind, known: boolean) => (
    <td className="trade">
      {known &&
        chain &&
        (["buy", "sell"] as const).map((side) => (
          <button
            key={side}
            disabled={busy}
            className={side === "buy" ? "buys" : "sells"}
            data-held={held(strike, kind, side) || undefined}
            aria-label={`${side === "buy" ? "Buy" : "Sell"} ${strike} ${kind}`}
            onClick={() => onAdd([{ expiry: chain.expiry, strike, kind, side, lots }])}
          >
            {side === "buy" ? "B" : "S"}
          </button>
        ))}
    </td>
  );
  return (
    <section className="card">
      <div className="tabs" role="group" aria-label="Expiry">
        {view.expiries.map((expiry) => (
          <button
            key={expiry}
            aria-pressed={expiry === chain?.expiry}
            onClick={() => onExpiry(expiry)}
          >
            {formatDate(expiry).replace(/ \d{4}$/, "")}
          </button>
        ))}
      </div>
      <div className="what-if">
        <label>
          Lots
          <input
            type="number"
            min={1}
            max={1_000_000}
            value={lots}
            style={{ width: "6rem", padding: "0.25rem 0.5rem" }}
            onChange={(event) => onLots(Math.max(1, Math.round(Number(event.target.value)) || 1))}
          />
        </label>
        {chain && (
          <select
            aria-label="Add a ready-made strategy"
            disabled={busy}
            style={{ padding: "0.25rem 0.5rem" }}
            value=""
            onChange={(event) => {
              const legs = ready(event.target.value, chain, lots);
              setProblem(legs ? "" : "Not all of its strikes are shown. Show more strikes first.");
              if (legs) onAdd(legs);
            }}
          >
            <option value="">Add a ready-made strategy…</option>
            {READY.map((item) => (
              <option key={item.name}>{item.name}</option>
            ))}
          </select>
        )}
        {chain && <span className="muted small">1 lot is {chain.lot}</span>}
      </div>
      {problem && <p className="bad-text small">{problem}</p>}
      {!chain || chain.rows.length === 0 ? (
        <p className="muted">No options of this expiry were listed at this time.</p>
      ) : (
        <>
          <div className="chain" data-interest={interest ? "" : undefined} ref={box} tabIndex={0} aria-label="Option chain">
            <table>
              <thead>
                <tr>
                  <th aria-label="Trade the call" />
                  {interest && <th>OI (change)</th>}
                  <th>Call (Δ)</th>
                  <th className="iv">IV</th>
                  <th className="strike">Strike</th>
                  <th className="iv">IV</th>
                  <th>Put (Δ)</th>
                  {interest && <th>OI (change)</th>}
                  <th aria-label="Trade the put" />
                </tr>
              </thead>
              <tbody>
                {chain.rows.map((row) => (
                  <tr
                    key={row.strike}
                    data-money={row.strike === chain.at_the_money || undefined}
                  >
                    {buttons(row.strike, "CE", row.call !== null)}
                    {interest && <Interest option={row.call} />}
                    <Quote option={row.call} inside={row.strike < view.spot} />
                    <td className="muted iv">{percent(row.call?.vol)}</td>
                    <td className="strike">{row.strike}</td>
                    <td className="muted iv">{percent(row.put?.vol)}</td>
                    <Quote option={row.put} inside={row.strike > view.spot} />
                    {interest && <Interest option={row.put} />}
                    {buttons(row.strike, "PE", row.put !== null)}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {chain.more && (
            <button className="link small" onClick={onMore}>
              Show more strikes
            </button>
          )}
        </>
      )}
    </section>
  );
}

function Quote({
  option,
  inside,
}: {
  option: SimulatorChain["rows"][number]["call"];
  inside: boolean;
}) {
  if (!option) return <td className="muted">–</td>;
  return (
    <td className={inside ? "inside" : ""}>
      {price(option.price)}{" "}
      <span className="muted small">
        ({option.delta === null ? "–" : option.delta.toFixed(2)})
        {option.old && (
          <>
            <br />
            at {formatClock(option.old)}
          </>
        )}
      </span>
    </td>
  );
}

function Interest({ option }: { option: SimulatorChain["rows"][number]["call"] }) {
  if (option?.oi == null) return <td className="muted">–</td>;
  const change = option.oi_change ?? 0;
  return (
    <td>
      {compact(option.oi)}{" "}
      <span className={`small ${change < 0 ? "down" : "up"}`}>
        ({change > 0 ? "+" : ""}
        {compact(change)})
      </span>
    </td>
  );
}

const TABS = ["Payoff", "Profit over time", "Straddle", "Open interest"] as const;

function Results({
  view,
  currency,
  shift,
  onShift,
  target,
  onTarget,
}: {
  view: SimulatorView;
  currency: Currency;
  shift: number;
  onShift: (shift: number) => void;
  target: string | null;
  onTarget: (target: string | null) => void;
}) {
  const [tab, setTab] = useState<(typeof TABS)[number]>("Payoff");
  const { totals, chain } = view;
  const outlook = totals?.outlook;
  const money = (value: number) => formatMoney(String(value), currency);
  const now = new Date(view.at).getTime();
  const end = outlook ? new Date(outlook.expires_at).getTime() : now;
  const limit = (value: number | null) => (value === null ? "No limit" : money(value));
  const net = totals ? totals.pnl - totals.fees : 0;
  return (
    <section className="card">
      {totals && (
        <dl className="tiles">
          <Tile name="Profit now">
            <span className={gainClass(String(totals.pnl))}>
              {formatGain(String(totals.pnl), currency)}
            </span>
          </Tile>
          <Tile name="After charges">
            <span className={gainClass(String(net))}>{formatGain(String(net), currency)}</span>
          </Tile>
          {outlook && (
            <>
              <Tile name="Most profit">
                <span className="up">{limit(outlook.best)}</span>
              </Tile>
              <Tile name="Most loss">
                <span className="down">{limit(outlook.worst)}</span>
              </Tile>
              <Tile name="Reward : risk">
                {outlook.best !== null && outlook.worst !== null && outlook.worst < 0
                  ? `${Math.max(outlook.best / -outlook.worst, 0).toFixed(2)} : 1`
                  : "–"}
              </Tile>
              <Tile name="Chance of profit">{percent(outlook.chance, 0)}</Tile>
              <Tile name={totals.premium >= 0 ? "Net credit" : "Net debit"}>
                {money(Math.abs(totals.premium))}
              </Tile>
              <Tile name="Margin, estimated">{money(outlook.margin)}</Tile>
              <Tile name="Breakeven">
                {outlook.breakevens.length
                  ? outlook.breakevens
                      .map((item) => item.toLocaleString("en-IN", { maximumFractionDigits: 0 }))
                      .join(" · ")
                  : "–"}
              </Tile>
            </>
          )}
        </dl>
      )}
      {totals && totals.missing > 0 && (
        <p className="notice warn small">
          {totals.missing} position{totals.missing > 1 ? "s have" : " has"} no price at this time
          and {totals.missing > 1 ? "are" : "is"} left out.
        </p>
      )}
      <div className="tabs" role="group" aria-label="Chart">
        {TABS.map((name) => (
          <button key={name} aria-pressed={name === tab} onClick={() => setTab(name)}>
            {name}
          </button>
        ))}
      </div>
      {tab === "Payoff" &&
        (outlook ? (
          <>
            <PayoffChart
              outlook={outlook}
              spot={view.spot}
              currency={currency}
              targetName={
                target || shift
                  ? `If it were ${formatPastTime(outlook.target_at)}${
                      shift ? `, volatility ${shift > 0 ? "+" : "−"}${Math.abs(shift * 100).toFixed(0)}%` : ""
                    }`
                  : "Now"
              }
            />
            <div className="what-if">
              <label>
                Date
                <input
                  type="range"
                  min={now}
                  max={end}
                  step={Math.max(MINUTE, Math.round((end - now) / 60 / MINUTE) * MINUTE)}
                  value={target ? new Date(target).getTime() : now}
                  aria-valuetext={formatPastTime(outlook.target_at)}
                  onChange={(event) => onTarget(new Date(Number(event.target.value)).toISOString())}
                />
                <span className="small">{formatPastTime(outlook.target_at)}</span>
              </label>
              <label>
                Volatility
                <input
                  type="range"
                  min={-50}
                  max={100}
                  step={5}
                  value={Math.round(shift * 100)}
                  onChange={(event) => onShift(Number(event.target.value) / 100)}
                />
                <span className="small">{formatChange(shift * 100).replace(".00", "")}</span>
              </label>
              {(target || shift !== 0) && (
                <button
                  className="quiet"
                  onClick={() => {
                    onShift(0);
                    onTarget(null);
                  }}
                >
                  Reset
                </button>
              )}
            </div>
          </>
        ) : (
          <p className="muted">
            {totals
              ? "Everything is closed. Profit over time shows how it went."
              : "Press B or S in the option chain, or add a ready-made strategy."}
          </p>
        ))}
      {tab === "Profit over time" &&
        (totals && totals.course.length > 1 ? (
          <LineChart
            label="Profit since the first position was opened"
            height={320}
            fill
            points={totals.course.map((item) => ({
              at: new Date(item.at).getTime(),
              value: item.pnl,
            }))}
            baseline={{ value: 0, text: "Before charges. Nothing after the time shown is used." }}
            axis={(value) => formatShort(value, currency)}
            describe={(index) => ({
              title: formatPastTime(totals.course[index]?.at ?? view.at),
              lines: [formatGain(String(totals.course[index]?.pnl ?? 0), currency)],
            })}
          />
        ) : (
          <p className="muted">Open a position, then move the clock forward.</p>
        ))}
      {tab === "Straddle" &&
        (view.straddle.length > 1 ? (
          <LineChart
            label="Price of the call and put at the money"
            height={320}
            points={view.straddle.map((item) => ({
              at: new Date(item.at).getTime(),
              value: item.price,
            }))}
            caption={`The call and put at the money for ${formatDate(chain?.expiry ?? view.day)}, at the strike that was at the money at each moment.`}
            axis={(value) => price(value)}
            describe={(index) => ({
              title: formatPastTime(view.straddle[index]?.at ?? view.at),
              lines: [
                price(view.straddle[index]?.price ?? 0),
                `Strike ${view.straddle[index]?.strike ?? ""}`,
              ],
            })}
          />
        ) : (
          <p className="muted">Not enough prices yet at this time.</p>
        ))}
      {tab === "Open interest" &&
        (chain && (chain.call_oi || chain.put_oi) ? (
          <InterestChart chain={chain} />
        ) : (
          <p className="muted">
            Open interest is known only for Indian indices, on days that this system recorded.
          </p>
        ))}
    </section>
  );
}

function Tile({ name, children }: { name: string; children: React.ReactNode }) {
  return (
    <div>
      <dt>{name}</dt>
      <dd>{children}</dd>
    </div>
  );
}

const STATES: Record<SeenPosition["state"], string> = {
  open: "",
  closed: "Closed",
  expired: "Expired",
  waiting: "Not opened yet",
  "no price": "No price",
};

function Positions({
  positions,
  view,
  currency,
  at,
  onChange,
  onClear,
  onCloseAll,
}: {
  positions: SimulatorPosition[];
  view: SimulatorView;
  currency: Currency;
  at: string;
  onChange: (id: string, part: Partial<SimulatorPosition>) => void;
  onClear: (keep: SimulatorPosition[]) => void;
  onCloseAll: () => void;
}) {
  const [greeks, setGreeks] = useState(false);
  if (positions.length === 0) return null;
  const found = new Map(view.positions.map((item) => [item.id, item]));
  const sums = view.totals?.outlook?.greeks;
  // Crypto positions are small, so what counts is the first few digits.
  const number = (value: number | undefined) =>
    value === undefined
      ? "–"
      : value.toLocaleString("en-IN", { maximumSignificantDigits: Math.abs(value) < 1000 ? 3 : 6 });
  return (
    <section className="card">
      <div className="heading">
        <div className="tabs" role="group" aria-label="Columns">
          <button aria-pressed={!greeks} onClick={() => setGreeks(false)}>
            Positions
          </button>
          <button aria-pressed={greeks} onClick={() => setGreeks(true)}>
            Greeks
          </button>
        </div>
        <div className="actions">
          <button className="quiet" onClick={onCloseAll}>
            Close all now
          </button>
          <button className="quiet" onClick={() => onClear([])}>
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
                  <th>Opened</th>
                  <th className="number">Entry</th>
                  <th className="number">Price</th>
                  <th className="number">Delta</th>
                  <th className="number">Profit</th>
                </>
              )}
              <th />
            </tr>
          </thead>
          <tbody>
            {positions.map((item) => {
              const seen = found.get(item.id);
              const state = item.opened_at > at ? "waiting" : (seen?.state ?? "waiting");
              const name = `${item.strike} ${item.kind}`;
              return (
                <tr key={item.id} data-off={!item.counts || state !== "open" || undefined}>
                  <td>
                    <input
                      type="checkbox"
                      aria-label={`Count ${name}`}
                      checked={item.counts}
                      onChange={(event) => onChange(item.id, { counts: event.target.checked })}
                    />
                  </td>
                  <td>
                    <button
                      className={`side ${item.side}`}
                      title="Change between buy and sell"
                      aria-label={`${item.side === "buy" ? "Bought" : "Sold"}. Change`}
                      onClick={() =>
                        onChange(item.id, { side: item.side === "buy" ? "sell" : "buy" })
                      }
                    >
                      {item.side === "buy" ? "B" : "S"}
                    </button>
                  </td>
                  <td>
                    <strong>{name}</strong>{" "}
                    <span className="muted small">
                      {formatDate(item.expiry).replace(/ \d{4}$/, "")}
                    </span>{" "}
                    {STATES[state] && <span className="tag">{STATES[state]}</span>}
                  </td>
                  <td>
                    <input
                      type="number"
                      min={1}
                      aria-label={`Lots of ${name}`}
                      value={item.lots}
                      onChange={(event) =>
                        onChange(item.id, {
                          lots: Math.max(1, Math.round(Number(event.target.value)) || 1),
                        })
                      }
                    />
                  </td>
                  {greeks ? (
                    <>
                      <td className="number">{percent(seen?.vol)}</td>
                      <td className="number">{number(seen?.position_delta)}</td>
                      <td className="number">{number(seen?.gamma)}</td>
                      <td className="number">{number(seen?.theta)}</td>
                      <td className="number">{number(seen?.vega)}</td>
                    </>
                  ) : (
                    <>
                      <td className="small">
                        {formatPastTime(item.opened_at).replace(/ \d{4}/, "")}
                      </td>
                      <td className="number">{seen?.entry === undefined ? "–" : price(seen.entry)}</td>
                      <td className="number">{seen?.price === undefined ? "–" : price(seen.price)}</td>
                      <td className="number">{number(seen?.delta)}</td>
                      <td className={`number ${gainClass(String(seen?.pnl ?? 0))}`}>
                        {seen?.pnl === undefined ? "–" : formatGain(String(seen.pnl), currency)}
                      </td>
                    </>
                  )}
                  <td className="actions">
                    {item.closed_at ? (
                      <button
                        className="quiet"
                        onClick={() => onChange(item.id, { closed_at: null })}
                      >
                        Reopen
                      </button>
                    ) : (
                      state === "open" && (
                        <button
                          className="quiet"
                          onClick={() => onChange(item.id, { closed_at: at })}
                        >
                          Close
                        </button>
                      )
                    )}
                    <button
                      className="quiet"
                      aria-label={`Remove ${name}`}
                      onClick={() => onClear(positions.filter((other) => other.id !== item.id))}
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
                    <td className="number">{number(sums?.position_delta)}</td>
                    <td className="number">{number(sums?.gamma)}</td>
                    <td className="number">{number(sums?.theta)}</td>
                    <td className="number">{number(sums?.vega)}</td>
                  </>
                ) : (
                  <>
                    <td colSpan={4} className="muted small">
                      Charges so far {formatMoney(String(view.totals.fees), currency)}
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
      <p className="muted small">
        Each trade is filled at the last price, without slippage. Real orders do worse, most of all
        away from the money.
      </p>
    </section>
  );
}

function Saved({
  setup,
  onOpen,
}: {
  setup: SimulatorSetup;
  onOpen: (setup: SimulatorSetup) => void;
}) {
  const queryClient = useQueryClient();
  const saved = useQuery({ queryKey: ["simulations"], queryFn: api.simulations });
  const [open, setOpen] = useState<SavedSimulation | null>(null);
  const [name, setName] = useState<string | null>(null);
  const done = () => {
    setName(null);
    void queryClient.invalidateQueries({ queryKey: ["simulations"] });
  };
  const save = useMutation({
    mutationFn: async (title: string) => {
      const same = saved.data?.find((item) => item.name === title.trim());
      if (same) await api.changeSimulation(same.id, title, setup);
      else await api.createSimulation(title, setup);
    },
    onSuccess: done,
  });
  const remove = useMutation({
    mutationFn: api.deleteSimulation,
    onSuccess: () => {
      setOpen(null);
      done();
    },
  });
  if (name !== null)
    return (
      <form
        className="clock gap"
        onSubmit={(event) => {
          event.preventDefault();
          save.mutate(name);
        }}
      >
        <input
          autoFocus
          required
          maxLength={80}
          placeholder="Name"
          aria-label="Name of the simulation"
          value={name}
          onChange={(event) => setName(event.target.value)}
        />
        <button disabled={save.isPending || !name.trim()}>
          {saved.data?.some((item) => item.name === name.trim()) ? "Replace" : "Save"}
        </button>
        <button type="button" className="quiet" onClick={() => setName(null)}>
          Cancel
        </button>
        {save.isError && <span className="bad-text small">{save.error.message}</span>}
      </form>
    );
  return (
    <span className="clock gap">
      {(saved.data?.length ?? 0) > 0 && (
        <select
          aria-label="Saved simulations"
          value={open?.id ?? ""}
          onChange={(event) => {
            const found = saved.data?.find((item) => item.id === Number(event.target.value));
            setOpen(found ?? null);
            if (found) onOpen(found.setup);
          }}
        >
          <option value="">Saved…</option>
          {saved.data?.map((item) => (
            <option key={item.id} value={item.id}>
              {item.name}
            </option>
          ))}
        </select>
      )}
      <button className="quiet" onClick={() => setName(open?.name ?? "")}>
        Save
      </button>
      {open && (
        <button
          className="quiet"
          disabled={remove.isPending}
          onClick={() => window.confirm(`Delete ${open.name}?`) && remove.mutate(open.id)}
        >
          Delete
        </button>
      )}
      {remove.isError && <span className="bad-text small">{remove.error.message}</span>}
    </span>
  );
}
