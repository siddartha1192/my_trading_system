import { keepPreviousData, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { Link } from "react-router";

import {
  api,
  type Currency,
  type SavedSimulation,
  type SeenPosition,
  type SimulatorAsk,
  type SimulatorPosition,
  type SimulatorSetup,
  type SimulatorView,
} from "../api";
import {
  formatChange,
  formatDate,
  formatGain,
  formatMoney,
  formatPastTime,
  gainClass,
} from "../format";
import { Loading } from "../ui";
import { click, moveStrike, type NewLeg, takeBack, type Undo, useUndo } from "./oneClick";
import { asStrategy, Chain, ChainFacts, greek, percent, price, Results } from "./OptionDesk";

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
const timeOf = (iso: string) => new Date(iso).getTime();

/** Trading that never stops for the night has no gap between one day and the next. */
const neverCloses = (view: SimulatorView) =>
  timeOf(view.last) - timeOf(view.first) > 23 * 60 * MINUTE;

/** The last moment of a day that belongs to it. Midnight is already the next one. */
const endOf = (view: SimulatorView) => (neverCloses(view) ? moved(view.last, -MINUTE) : view.last);

type Move = { at: string; step: 1 | -1 };

/** Where the clock is after so much more trading time, forwards or back.
 *
 * At the end of a day it goes on at the open of the next, and before the open it goes back to
 * the close of the day before. What is left of the time is carried over. The opening hours of
 * the other day are not known yet, so they are taken to be those of this one. The server
 * corrects them, and passes over days on which the exchange was closed.
 */
function shifted(view: SimulatorView, by: number): Move {
  const [at, first, last] = [timeOf(view.at), timeOf(view.first), timeOf(view.last)];
  const next = at + by;
  const to = (time: number): Move => ({
    at: new Date(time).toISOString(),
    step: by > 0 ? 1 : -1,
  });
  if (neverCloses(view)) {
    // The first price of a day is known one minute after midnight.
    return to(by < 0 && next < first ? Math.min(next, first - 2 * MINUTE) : next);
  }
  // At the close, the first minute leads to the open, and the other way round.
  if (next > last) {
    const left = Math.min(at < last ? next - last : by - MINUTE, last - first);
    return to(first + DAY + left);
  }
  if (next < first) {
    const left = Math.min(at > first ? first - next : -by - MINUTE, last - first);
    return to(last - DAY - left);
  }
  return to(next);
}

/** The next picture while it plays. The close is shown before the next day opens. */
function playedOn(view: SimulatorView, minutes: number): Move {
  const passesClose = timeOf(view.at) + minutes * MINUTE > timeOf(view.last);
  if (!neverCloses(view) && timeOf(view.at) < timeOf(view.last) && passesClose)
    return { at: view.last, step: 1 };
  return shifted(view, minutes * MINUTE);
}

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
  // Bitcoin needs no login, so there is something to see at once.
  const usual = options.data.underlyings.find(
    (item) => item.key === (options.data.fyers === "none" ? "BTC" : "NIFTY"),
  );
  const fresh: Clock = {
    setup: {
      underlying: usual?.key ?? "BTC",
      at: fromIndia(usual?.last_day ?? options.data.last_day, "10:00"),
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
  const lastDay = chosen?.last_day ?? options.last_day;
  // Nothing comes after this, because today is not over yet.
  const atEnd =
    settled && view !== null && view.day >= lastDay && timeOf(view.at) >= timeOf(endOf(view));
  const go = (iso: string, way: 1 | -1) => {
    const latest = fromIndia(lastDay, "23:59");
    setTarget(null);
    setClock((old) => ({
      setup: { ...old.setup, at: timeOf(iso) > timeOf(latest) ? latest : iso },
      step: way,
    }));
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
  const [undo, setUndo] = useUndo<SimulatorPosition>();
  const opened = (leg: NewLeg): SimulatorPosition => ({
    ...leg,
    id: newId(),
    opened_at: at,
    closed_at: null,
    counts: true,
  });
  // The clock is set to the time that is shown. Until now it may ask for a day that was closed,
  // and the next click has to find the position at the time at which this one opened it.
  const trade = (positions: SimulatorPosition[], back: Undo<SimulatorPosition> | null) => {
    change({ at, positions });
    setUndo(back);
  };
  const add = (legs: NewLeg[], name: string) => {
    const added = legs.map(opened);
    trade([...setup.positions, ...added], {
      text: `Added ${name}.`,
      before: [],
      added: added.map((item) => item.id),
    });
  };
  const isOpen = (item: SimulatorPosition) =>
    timeOf(item.opened_at) <= timeOf(at) &&
    (item.closed_at === null || timeOf(item.closed_at) > timeOf(at));
  const clickLeg = (leg: NewLeg) => {
    const { legs, undo: back } = click(setup.positions, leg, {
      isHeld: isOpen,
      // What was opened at this very minute was a slip. Anything older has made or lost money,
      // which has to stay in the result.
      leave: (item) =>
        timeOf(item.opened_at) === timeOf(at) ? null : { ...item, closed_at: at },
      enter: opened,
    });
    trade(legs, back);
  };

  const changeStrike = (id: string, strike: number) => {
    const done = moveStrike(setup.positions, id, strike, {
      isNew: (item) => timeOf(item.opened_at) === timeOf(at),
      leave: (item) => ({ ...item, closed_at: at }),
      enter: (item) => ({ ...item, id: newId(), opened_at: at, closed_at: null }),
    });
    if (done) trade(done.legs, done.undo);
  };

  const ahead = useAhead(setup, around, settled ? view : null);

  // While it plays, the picture after this one is fetched before its turn comes.
  useEffect(() => {
    if (speed === null || !settled || !view || atEnd) return;
    const next = playedOn(view, speed);
    const coming: SimulatorAsk = {
      ...ask,
      setup: { ...setup, at: next.at },
      step: next.step,
      target_at: null,
    };
    void queryClient.prefetchQuery({
      queryKey: ["simulator", coming],
      queryFn: () => api.simulatorView(coming, false),
      staleTime: Infinity,
    });
  });

  // While it plays, the next step waits for the last one to be shown.
  useEffect(() => {
    if (speed === null || !settled || !view) return;
    const timer = setTimeout(() => {
      if (atEnd) return setSpeed(null);
      const next = playedOn(view, speed);
      go(next.at, next.step);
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
  /** A whole day keeps the time of the day. Anything shorter runs on into the next day. */
  const jump = (name: string, by: number) => (
    <button
      className="quiet"
      disabled={by > 0 && (atEnd || (by === DAY && day >= lastDay))}
      onClick={() => {
        if (view && day === view.day && Math.abs(by) < DAY) {
          const next = shifted({ ...view, at }, by);
          go(next.at, next.step);
        } else go(moved(at, by), by > 0 ? 1 : -1);
      }}
    >
      {name}
    </button>
  );
  const changeUnderlying = (name: string) => {
    setSpeed(null);
    setLots(null);
    setTarget(null);
    change({ underlying: name, expiry: null, positions: [] });
    setUndo(null);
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
        <button className="quiet" onClick={() => go(fromIndia(day, "00:00"), 1)}>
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
          max={lastDay}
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
        <button className="quiet" onClick={() => go(fromIndia(day, "23:59"), -1)}>
          Close
        </button>
        {jump("Day »", DAY)}
        <button disabled={atEnd} onClick={() => setSpeed(speed === null ? 5 : null)}>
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

      {view && <Facts view={view} currency={currency} ahead={atEnd ? LAST : ahead} />}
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
            {view && (
              <button
                className="quiet"
                onClick={() => {
                  setSpeed(null);
                  go(view.at, -1);
                }}
              >
                Go back to {formatPastTime(view.at)}
              </button>
            )}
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
            underlying={setup.underlying}
            held={setup.positions.filter(isOpen)}
            lots={lots}
            onLots={setLots}
            onExpiry={(expiry) => change({ expiry })}
            onAdd={add}
            onClick={clickLeg}
            undo={undo?.text ?? null}
            onUndo={() => undo && trade(takeBack(setup.positions, undo), null)}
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
              underlying={setup.underlying}
              onChange={changePosition}
              onStrike={changeStrike}
              busy={!settled && (waiting !== null || failed !== null)}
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

const LAST = "This is the end of the latest day. Today can be shown from tomorrow.";

/** Gets the next days ready in the background, and says how far that is. */
function useAhead(setup: SimulatorSetup, around: number, view: SimulatorView | null) {
  const wanted = view && {
    setup: {
      ...setup,
      at: fromIndia(view.day, "00:00"),
      // Which prices are needed depends on the contracts and on nothing else about a position.
      positions: setup.positions.map((item) => ({
        ...item,
        side: "buy" as const,
        lots: 1,
        counts: true,
        closed_at: null,
      })),
    },
    around,
  };
  const days = useQuery({
    queryKey: ["simulator-ahead", wanted],
    queryFn: () => (wanted ? api.prepareSimulator(wanted) : Promise.reject(new Error("no day"))),
    enabled: wanted !== null,
    staleTime: 60_000,
    refetchInterval: (query) =>
      query.state.data?.days.some((item) => item.state === "loading") ? 1_500 : false,
    placeholderData: keepPreviousData,
  });
  const next = days.data?.days.find((item) => item.day > (view?.day ?? ""));
  const loading = days.data?.days.find((item) => item.state === "loading");
  const name = (day: string) => formatDate(day).replace(/ \d{4}$/, "");
  if (days.isPlaceholderData) return null;
  if (next?.state === "ready") return `${name(next.day)} is ready to follow`;
  return loading ? `Getting ${name(loading.day)} ready in the background…` : null;
}

function Facts({
  view,
  currency,
  ahead,
}: {
  view: SimulatorView;
  currency: Currency;
  ahead: string | null;
}) {
  const { chain } = view;
  const base = view.previous_close ?? view.day_open;
  const change = view.spot - base;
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
      {chain && <ChainFacts chain={chain} currency={currency} />}
      <span className="muted">
        {view.recorded ? "Recorded by this system, every 3 minutes" : "Minute prices, saved here"}
        {ahead && <> · {ahead}</>}
      </span>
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

/** The strikes a position can move to, without those known to have no price yet. */
function strikesFor(view: SimulatorView, { expiry, strike, kind }: SimulatorPosition): number[] {
  const listed = view.strikes[expiry]?.[kind] ?? [];
  const rows = view.chain?.expiry === expiry ? view.chain.rows : [];
  const priced = new Set(
    rows.filter((row) => (kind === "CE" ? row.call : row.put)).map((row) => row.strike),
  );
  const [low, high] = [rows[0]?.strike ?? Infinity, rows[rows.length - 1]?.strike ?? -Infinity];
  const found = listed.filter((each) => each < low || each > high || priced.has(each));
  return [...new Set([...found, strike])].sort((one, two) => one - two);
}

function Strike({
  position,
  strikes,
  rolls,
  disabled,
  onPick,
}: {
  position: SimulatorPosition;
  strikes: number[];
  rolls: boolean;
  disabled: boolean;
  onPick: (strike: number) => void;
}) {
  const { strike, kind } = position;
  const place = strikes.indexOf(strike);
  const how = rolls ? "Closes this one at the price of now and opens" : "Changes it to";
  const step = (sign: "−" | "+", to: number | undefined) => (
    <button
      className="quiet"
      disabled={disabled || to === undefined}
      aria-label={`${sign === "+" ? "Higher" : "Lower"} strike than ${strike} ${kind}`}
      title={to === undefined ? "There is no other strike" : `${how} ${to} ${kind}`}
      onClick={() => to !== undefined && onPick(to)}
    >
      {sign}
    </button>
  );
  return (
    <span className="strike-picker">
      {step("−", strikes[place - 1])}
      <select
        aria-label={`Strike of ${strike} ${kind}`}
        title={rolls ? "Another strike closes this one at the price of now" : "Change the strike"}
        disabled={disabled}
        value={strike}
        onChange={(event) => onPick(Number(event.target.value))}
      >
        {strikes.map((each) => (
          <option key={each}>{each}</option>
        ))}
      </select>
      {step("+", strikes[place + 1])}
      <strong>{kind}</strong>
    </span>
  );
}

function Positions({
  positions,
  view,
  currency,
  underlying,
  at,
  busy,
  onChange,
  onStrike,
  onClear,
  onCloseAll,
}: {
  positions: SimulatorPosition[];
  view: SimulatorView;
  currency: Currency;
  underlying: string;
  at: string;
  busy: boolean; // these prices are of another time than the clock
  onChange: (id: string, part: Partial<SimulatorPosition>) => void;
  onStrike: (id: string, strike: number) => void;
  onClear: (keep: SimulatorPosition[]) => void;
  onCloseAll: () => void;
}) {
  const [greeks, setGreeks] = useState(false);
  if (positions.length === 0) return null;
  const found = new Map(view.positions.map((item) => [item.id, item]));
  const open = positions.filter(
    (item) => item.counts && item.opened_at <= at && !item.closed_at && item.expiry >= view.day,
  );
  const strategy = asStrategy(underlying, view, open);
  const sums = view.totals?.outlook?.greeks;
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
          {strategy && (
            <Link
              className="button quiet"
              to={`/backtests/new?on=${underlying}`}
              state={strategy}
              title="Test the open positions on many days, then trade them on paper or live"
            >
              Turn into a strategy
            </Link>
          )}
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
              const known = found.get(item.id);
              // Until the prices of a new strike are there, show none and not those of the old.
              const seen = known?.strike === item.strike ? known : undefined;
              const state = item.opened_at > at ? "waiting" : (known?.state ?? "waiting");
              const isNew = timeOf(item.opened_at) === timeOf(at) && !item.closed_at;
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
                    {isNew || (state === "open" && !item.closed_at) ? (
                      <Strike
                        position={item}
                        strikes={strikesFor(view, item)}
                        rolls={!isNew}
                        // A new one can still be changed when its prices could not be had.
                        disabled={busy && !isNew}
                        onPick={(strike) => onStrike(item.id, strike)}
                      />
                    ) : (
                      <strong>{name}</strong>
                    )}{" "}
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
                      <td className="number">{greek(seen?.position_delta)}</td>
                      <td className="number">{greek(seen?.gamma)}</td>
                      <td className="number">{greek(seen?.theta)}</td>
                      <td className="number">{greek(seen?.vega)}</td>
                    </>
                  ) : (
                    <>
                      <td className="small">
                        {formatPastTime(item.opened_at).replace(/ \d{4}/, "")}
                      </td>
                      <td className="number">{seen?.entry === undefined ? "–" : price(seen.entry)}</td>
                      <td className="number">{seen?.price === undefined ? "–" : price(seen.price)}</td>
                      <td className="number">{greek(seen?.delta)}</td>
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
                    <td className="number">{greek(sums?.position_delta)}</td>
                    <td className="number">{greek(sums?.gamma)}</td>
                    <td className="number">{greek(sums?.theta)}</td>
                    <td className="number">{greek(sums?.vega)}</td>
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
