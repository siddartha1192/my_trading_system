import { keepPreviousData, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { BellRing, Check, ChevronLeft, ChevronRight, X } from "lucide-react";
import { type ReactNode, useState } from "react";
import { Link, useNavigate } from "react-router";

import {
  api,
  type Currency,
  type OiAnswer,
  type OiAsk,
  type OiCandles,
  type OiDay,
  type OiIndex,
  type OiMoment,
  type OiOptions,
  type OiReading,
  type OiSetup,
  type OiWatch,
} from "../api";
import { formatDate, formatMoney } from "../format";
import { Loading } from "../ui";
import { Ask } from "./Copilot";
import type { Mode } from "./Deploy";
import { clockOf, compact, type Panel, Panels, type Series, signed, StrikeBars } from "./OiCharts";
import { OiGoalCard } from "./OiGoal";
import type { TicketState } from "./OrderTicket";
import { STEPS } from "./PriceChart";

const KEPT = "open-interest";
/** Checked for colour blindness in this order, on both backgrounds. */
const COLORS = [1, 2, 3, 4, 5].map((n) => `var(--strike-${n})`);
const CALLS = "var(--series)";
const PUTS = "var(--puts)";
/** Figures come every three minutes. */
const STALE = 10 * 60_000;
const MOST_LINES = COLORS.length;

interface Choice {
  underlying: string;
  setup: number; // position in the list
  day: string | null; // null: today
  expiry: string | null;
}

const remembered = (): Pick<Choice, "underlying" | "setup"> => {
  try {
    const found = JSON.parse(localStorage.getItem(KEPT) ?? "null") as Choice | null;
    if (found?.underlying) return { underlying: found.underlying, setup: found.setup || 0 };
  } catch {
    // A broken entry counts as none.
  }
  return { underlying: "NIFTY", setup: 0 };
};

const level = (value: number) => value.toLocaleString("en-IN", { maximumFractionDigits: 0 });
const priceText = (value: number) =>
  value.toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });

const nextDay = (day: string, by: number, india: boolean) => {
  const moved = new Date(`${day}T00:00:00Z`);
  do moved.setUTCDate(moved.getUTCDate() + by);
  while (india && [0, 6].includes(moved.getUTCDay()));
  return moved.toISOString().slice(0, 10);
};

/** What option writers do, on any index, live and in the past, and whether that is a setup. */
export function OpenInterest() {
  const options = useQuery({
    queryKey: ["oi-options"],
    queryFn: api.oiOptions,
    refetchInterval: 30_000,
  });
  if (options.isPending) return <Loading />;
  if (options.isError) return <p className="notice bad">{options.error.message}</p>;
  return <Desk options={options.data} />;
}

function Desk({ options }: { options: OiOptions }) {
  const [choice, setChoice] = useState<Choice>({ ...remembered(), day: null, expiry: null });
  const [picked, setPicked] = useState<number | null>(null); // null: the latest moment
  const [again, setAgain] = useState(false);
  const index =
    options.underlyings.find((item) => item.key === choice.underlying) ?? options.underlyings[0];
  const setup = index?.setups[choice.setup] ?? index?.setups[0];
  const ask: OiAsk = {
    underlying: index?.key ?? "",
    day: choice.day,
    expiry: choice.expiry,
    rule: {
      start: setup?.definition.enter_at ?? "09:45",
      signal: setup?.definition.signal ?? {
        setup: "wall", until: "14:00", lookback: 15, strikes: 6, min_score: 60,
      },
    },
  };
  const change = (part: Partial<Choice>) => {
    const next = { ...choice, ...part };
    localStorage.setItem(KEPT, JSON.stringify(next));
    setChoice(next);
    setPicked(null);
    setAgain(false);
  };

  const day = useQuery({
    queryKey: ["oi-day", ask],
    queryFn: () => api.oiDay(ask, again),
    refetchInterval: ({ state: { data } }) => {
      if (data?.state === "loading") return 1_000;
      return choice.day === null ? 30_000 : false;
    },
  });
  const ready = day.data?.state === "ready" ? day.data : null;
  const minutes = ready?.view.minutes ?? [];
  const at = picked === null ? minutes.length - 1 : Math.min(picked, minutes.length - 1);
  const minute = picked === null ? null : (minutes[at] ?? null);
  const moment = useQuery({
    queryKey: ["oi-moment", ask, minute],
    queryFn: () => api.oiMoment(ask, minute),
    enabled: ready !== null,
    placeholderData: (old, query) =>
      JSON.stringify(query?.queryKey[1]) === JSON.stringify(ask) ? keepPreviousData(old) : undefined,
    refetchInterval: ready?.live && minute === null ? 10_000 : false,
  });
  if (!index || !setup) return <p className="notice bad">No index has option strategies.</p>;
  const seen = moment.data?.state === "ready" ? moment.data.view : null;
  const isFresh = Boolean(
    ready?.live && picked === null && seen && Date.now() - Date.parse(seen.at) < STALE,
  );
  const india = index.market === "india";
  const shownDay = choice.day ?? options.today;

  return (
    <div className="simulator">
      <h1 className="unseen">Open interest</h1>
      <div className="clock card">
        <div className="tabs" role="group" aria-label="Index">
          {options.underlyings.map((item) => (
            <button
              key={item.key}
              aria-pressed={item.key === index.key}
              onClick={() =>
                change({
                  underlying: item.key,
                  expiry: null,
                  day: choice.day && choice.day < item.first_day ? item.first_day : choice.day,
                })
              }
            >
              {item.key}
            </button>
          ))}
        </div>
        <div className="tabs" role="group" aria-label="Live or past">
          <button
            aria-pressed={choice.day === null}
            onClick={() => change({ day: null, expiry: null })}
          >
            Live
          </button>
          <button
            aria-pressed={choice.day !== null}
            onClick={() => change({ day: nextDay(options.today, -1, india), expiry: null })}
          >
            Past day
          </button>
        </div>
        {choice.day !== null && (
          <>
            <button
              className="icon-button"
              aria-label="The day before"
              onClick={() => change({ day: nextDay(shownDay, -1, india), expiry: null })}
            >
              <ChevronLeft />
            </button>
            <input
              type="date"
              aria-label="Day"
              min={index.first_day}
              max={index.last_day}
              value={choice.day}
              onChange={(event) =>
                event.target.value && change({ day: event.target.value, expiry: null })
              }
            />
            <button
              className="icon-button"
              aria-label="The day after"
              disabled={choice.day >= index.last_day}
              onClick={() => change({ day: nextDay(shownDay, 1, india), expiry: null })}
            >
              <ChevronRight />
            </button>
          </>
        )}
        {ready && (
          <select
            aria-label="Expiry"
            value={ready.view.expiry}
            onChange={(event) => change({ expiry: event.target.value })}
          >
            {ready.expiries.map((expiry) => (
              <option key={expiry} value={expiry}>
                {formatDate(expiry)}
              </option>
            ))}
          </select>
        )}
        {ready?.live && seen && (
          <span className="live-state" data-live={isFresh || undefined}>
            {isFresh ? "Live" : "Last figures"}, {clockOf(minutes[minutes.length - 1] ?? 0)}
          </span>
        )}
      </div>

      <Problem
        answer={day.data}
        error={day.error}
        india={india}
        onDay={(last) => change({ day: last, expiry: null })}
        onAgain={() => {
          setAgain(true);
          setTimeout(() => void day.refetch().then(() => setAgain(false)));
        }}
      />
      {day.isPending && <Loading />}
      {ready?.partly && (
        <p className="notice warn">
          This day was recorded only in part, so its totals and its signal can be wrong.
        </p>
      )}

      {ready && seen && (
        <>
          <Facts view={seen} />
          <div className="desk">
            <SignalCard
              index={index}
              setup={setup}
              onSetup={(number) => change({ setup: number })}
              view={seen}
              day={ready.view}
              live={ready.live && picked === null}
              fresh={isFresh}
              watch={options.watches.find((item) => item.underlying === index.key)}
              ask={ask}
              onSignal={() => {
                const found = minutes.indexOf(ready.view.signal?.minute ?? -1);
                if (found >= 0) setPicked(found);
              }}
            />
            {ready.live && picked === null ? (
              <TradePlan index={index} setup={setup} view={seen} />
            ) : (
              <WhatFollowed index={index} setup={setup} day={ready.view} />
            )}
          </div>
          <TimeBar minutes={minutes} at={at} live={ready.live} onAt={setPicked} latest={picked === null} />
          <Charts
            index={index}
            live={ready.live}
            day={ready.view}
            view={seen}
            at={at}
            onAt={setPicked}
            setup={setup}
          />
        </>
      )}
      <OiGoalCard />
    </div>
  );
}

function Problem({
  answer,
  error,
  india,
  onDay,
  onAgain,
}: {
  answer: OiAnswer<OiDay> | undefined;
  error: Error | null;
  india: boolean;
  onDay: (day: string) => void;
  onAgain: () => void;
}) {
  if (error) return <p className="notice bad">Open interest is unavailable. {error.message}</p>;
  if (!answer || answer.state === "ready") return null;
  if (answer.state === "loading") {
    return (
      <div className="card loading" role="status">
        <strong>{answer.doing ?? "Waiting to begin"}</strong>
        <progress max={100} value={answer.progress} />
        <span className="muted small">
          This is needed once for each day. After that it is kept and opens at once.
        </span>
      </div>
    );
  }
  const last = answer.last_day;
  return (
    <div className="notice warn">
      <p>{answer.error}.</p>
      <div className="row">
        {last && <button onClick={() => onDay(last)}>Show {formatDate(last)}</button>}
        {!last && (
          <button className="quiet" onClick={onAgain}>
            Try again
          </button>
        )}
        {india && (
          <Link className="button quiet" to="/market-data">
            Connect Fyers
          </Link>
        )}
      </div>
    </div>
  );
}

function Facts({ view }: { view: OiMoment }) {
  const { reading } = view;
  const facts: [string, ReactNode][] = [
    ["Price", priceText(view.spot)],
    ["Put-call ratio", view.pcr?.toFixed(2) ?? "–"],
    ["Max pain", view.max_pain === null ? "–" : level(view.max_pain)],
    ["Call wall", reading?.call_wall ? level(reading.call_wall) : "–"],
    ["Put wall", reading?.put_wall ? level(reading.put_wall) : "–"],
    ["Usual move until the close", reading?.move ? `±${level(reading.move)}` : "–"],
    ["Expires in", view.days_to_expiry === 0
        ? "less than a day"
        : `${view.days_to_expiry} ${view.days_to_expiry === 1 ? "day" : "days"}`],
  ];
  return (
    <div className="facts card">
      {facts.map(([name, value]) => (
        <span key={name}>
          <span>{name}</span> <strong>{value}</strong>
        </span>
      ))}
    </div>
  );
}

function SignalCard({
  index,
  setup,
  onSetup,
  view,
  day,
  live,
  fresh,
  watch,
  ask,
  onSignal,
}: {
  index: OiIndex;
  setup: OiSetup;
  onSetup: (number: number) => void;
  view: OiMoment;
  day: OiDay;
  live: boolean;
  fresh: boolean;
  watch: OiWatch | undefined;
  ask: OiAsk;
  onSignal: () => void;
}) {
  const { reading } = view;
  const { signal, enter_at: start } = setup.definition;
  const hours = `${start.slice(0, 5)} to ${signal.until.slice(0, 5)}`;
  const kind = reading?.direction === "down" ? "put" : "call";
  const missing = reading?.gates.filter((gate) => !gate.ok) ?? [];
  const isSetup = Boolean(reading?.fires && view.in_window);
  const title = !reading ? "Not enough data yet" : isSetup ? `Setup to buy a ${kind}` : "Wait";
  const why = !reading
    ? `It compares with ${signal.lookback} minutes earlier.`
    : isSetup
      ? "Every condition holds at this moment."
      : reading.fires
        ? `Every condition holds, but it only looks for a trade from ${hours}.`
        : `${missing.length} of ${reading.gates.length} conditions ${missing.length === 1 ? "is" : "are"} not met.`;
  return (
    <section className="card signal-card" data-setup={isSetup || undefined}>
      <div className="heading">
        <div>
          <div className="muted small">
            {fresh ? "Now" : clockOf(view.minute)} on {index.key}
          </div>
          <h2 className="verdict">{title}</h2>
        </div>
        <label className="small">
          <span className="unseen">Strategy</span>
          <select
            value={index.setups.indexOf(setup)}
            onChange={(event) => onSetup(Number(event.target.value))}
          >
            {index.setups.map((item, n) => (
              <option key={item.name} value={n}>
                {item.name}
              </option>
            ))}
          </select>
        </label>
      </div>
      <p>{why}</p>
      {reading && <Score reading={reading} least={signal.min_score} />}
      {reading && (
        <ul className="gates">
          {reading.gates.map((gate) => (
            <li key={gate.key} data-ok={gate.ok}>
              {gate.ok ? <Check aria-label="Met" /> : <X aria-label="Not met" />}
              <span>
                <strong>{gate.name}</strong> <span className="muted small">{gate.text}</span>
              </span>
            </li>
          ))}
        </ul>
      )}
      {day.signal ? (
        <p>
          The first signal of the day came at <strong>{clockOf(day.signal.minute)}</strong>, pointing{" "}
          {day.signal.direction}, at {level(day.signal.spot)}. The strategy trades only this one.{" "}
          {view.minute !== day.signal.minute && (
            <button className="quiet" onClick={onSignal}>
              See that moment
            </button>
          )}
        </p>
      ) : (
        <p className="muted">
          No signal {live ? "so far today" : "on this day"}. It looks from {hours}, and many days have
          none.
        </p>
      )}
      <div className="row">
        {live && <WatchButton underlying={index.key} watch={watch} ask={ask} />}
        <Ask
          text={`What speaks against the "${setup.name}" setup on ${index.key} right now? Look at its open interest, my open trades, my risk and how my tests of it did.`}
        >
          Ask what speaks against it
        </Ask>
      </div>
      {watch?.problem && <p className="bad-text small">The alert is held up: {watch.problem}.</p>}
      {watch && !watch.is_running && (
        <p className="bad-text small">The alert service has not reported yet. Check that it runs.</p>
      )}
      <details>
        <summary className="muted small">What the score is made of</summary>
        {reading && (
          <table>
            <tbody>
              {reading.parts.map((part) => (
                <tr key={part.key}>
                  <td>
                    {part.name}
                    <div className="muted small">{part.text}</div>
                  </td>
                  <td className="number">
                    {part.points > 0 ? "+" : ""}
                    {part.points.toFixed(0)} <span className="muted">of {part.most}</span>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
        <p className="muted small">
          {setup.about} The score is a rule, not a probability. It takes a rise in open interest to
          mean that somebody sells the option. Every sale has a buyer too, so nothing counts unless the
          price agrees.
        </p>
      </details>
    </section>
  );
}

function Score({ reading, least }: { reading: OiReading; least: number }) {
  const { score } = reading;
  const text = score === 0 ? "even" : `${Math.abs(score)} ${score > 0 ? "up" : "down"}`;
  return (
    <div className="score" role="img" aria-label={`Score ${text}. A trade needs ${least}.`}>
      <div className="score-bar">
        <span
          style={{
            left: `${score < 0 ? 50 + score / 2 : 50}%`,
            width: `${Math.abs(score) / 2}%`,
          }}
        />
        <i style={{ left: `${50 - least / 2}%` }} />
        <i style={{ left: `${50 + least / 2}%` }} />
      </div>
      <div className="score-names muted small">
        <span>Down</span>
        <strong>Score {text}</strong>
        <span>Up</span>
      </div>
    </div>
  );
}

function WatchButton({
  underlying,
  watch,
  ask,
}: {
  underlying: string;
  watch: OiWatch | undefined;
  ask: OiAsk;
}) {
  const queryClient = useQueryClient();
  const same =
    watch?.rule.setup === ask.rule.signal.setup && watch.rule.min_score === ask.rule.signal.min_score;
  const change = useMutation({
    mutationFn: async () => {
      await (same ? api.unwatchOi(underlying) : api.watchOi(underlying, ask.rule));
    },
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["oi-options"] }),
  });
  return (
    <>
      <button
        className={same ? "quiet" : ""}
        disabled={change.isPending}
        onClick={() => change.mutate()}
      >
        <BellRing aria-hidden="true" /> {same ? "Alert is on. Turn off" : "Tell me when it comes"}
      </button>
      {change.isError && <span className="bad-text">{change.error.message}</span>}
    </>
  );
}

const riskKey = (currency: Currency) => `oi-risk-${currency}`;

/** The option that the setup would buy now, and how much of it fits the risk. */
function TradePlan({ index, setup, view }: { index: OiIndex; setup: OiSetup; view: OiMoment }) {
  const navigate = useNavigate();
  const { currency } = index;
  const [risk, setRisk] = useState(
    () => Number(localStorage.getItem(riskKey(currency))) || (currency === "INR" ? 2000 : 20),
  );
  const { reading, contracts } = view;
  const down = reading?.direction === "down";
  const option = contracts ? (down ? contracts.PE : contracts.CE) : null;
  const [leg] = setup.definition.legs;
  const single = setup.definition.legs.length === 1;
  const stop = leg?.stop_pct ?? null;
  const target = leg?.target_pct ?? null;
  const test = `/backtests/new?on=${index.key}&template=${setup.template}`;
  const loss = option && stop ? (option.price * stop * option.units) / 100 : null;
  const lots = loss ? Math.floor(risk / loss) : 0;
  const isSetup = Boolean(reading?.fires && view.in_window);
  const order = (mode: Mode) => {
    if (!option) return;
    const state: TicketState = {
      mode,
      market: index.market,
      legs: [{ instrument_id: option.instrument_id, side: "buy", lots }],
    };
    void navigate("/trading/new", { state });
  };
  const money = (value: number) => formatMoney(String(value), currency);
  return (
    <section className="card">
      <h2>{isSetup ? "The trade" : "The trade, if the signal came now"}</h2>
      {!option && (
        <p className="muted">
          There are no live prices for this expiry now, so no contract can be shown. The market may
          be closed.
        </p>
      )}
      {option && !single && (
        <p>
          Buy the {level(option.strike)} {down ? "put" : "call"} at about{" "}
          {priceText(option.price)}, and sell the one two strikes further out. As a strategy, both are
          placed together and closed after losing {setup.definition.stop}% or gaining{" "}
          {setup.definition.target}% of what was paid.
        </p>
      )}
      {option && single && stop && target && loss && (
        <>
          <dl className="tiles">
            <div>
              <dt>Buy</dt>
              <dd>
                {level(option.strike)} {down ? "put" : "call"}
              </dd>
            </div>
            <div>
              <dt>At about</dt>
              <dd>{priceText(option.price)}</dd>
            </div>
            <div>
              <dt>Stop, −{stop}%</dt>
              <dd>{priceText(option.price * (1 - stop / 100))}</dd>
            </div>
            <div>
              <dt>Target, +{target}%</dt>
              <dd>{priceText(option.price * (1 + target / 100))}</dd>
            </div>
            <div>
              <dt>Close by</dt>
              <dd>{setup.definition.exit_at.slice(0, 5)}</dd>
            </div>
          </dl>
          <div className="row">
            <label>
              Risk on this trade in {currency}
              <input
                type="number"
                min={1}
                step="any"
                value={risk || ""}
                onChange={(event) => {
                  setRisk(event.target.valueAsNumber || 0);
                  localStorage.setItem(riskKey(currency), event.target.value);
                }}
              />
            </label>
            <p>
              {lots >= 1 ? (
                <>
                  <strong>
                    {lots.toLocaleString("en-IN")} {lots === 1 ? "lot" : "lots"}
                  </strong>{" "}
                  for {money(option.price * option.units * lots)}. At the stop, that loses about{" "}
                  {money(loss * lots)}.
                </>
              ) : (
                <>
                  One lot loses about <strong>{money(loss)}</strong> at the stop, which is more than
                  that. Skip it, or look at the spread.
                </>
              )}
            </p>
          </div>
          {option.spread_pct !== null && option.spread_pct > 2 && (
            <p className="bad-text small">
              Buyers and sellers are {option.spread_pct.toFixed(1)}% apart, so getting out costs a lot.
            </p>
          )}
          <p className="muted small">
            Before charges. A price can jump past a stop, so a loss can be larger. The stop trails as a
            strategy; an order from the ticket has the stop you set there.
          </p>
        </>
      )}
      <div className="row">
        {option && single && (
          <>
            <button disabled={lots < 1} onClick={() => order("paper")}>
              Paper order
            </button>
            <button className="quiet" disabled={lots < 1} onClick={() => order("live")}>
              Real order
            </button>
          </>
        )}
        <Link className="button quiet" to={test}>
          Test it, or let it trade by itself
        </Link>
      </div>
    </section>
  );
}

/** For a past day: what the option did after the signal. */
function WhatFollowed({ index, setup, day }: { index: OiIndex; setup: OiSetup; day: OiDay }) {
  const after = day.signal?.after;
  const change = (value: number) => {
    const share = after ? (value / after.price - 1) * 100 : 0;
    return `${share > 0 ? "+" : ""}${share.toFixed(0)}%`;
  };
  return (
    <section className="card">
      <h2>What followed</h2>
      {after && day.signal ? (
        <>
          <p>
            At {clockOf(day.signal.minute)} the {level(after.strike)}{" "}
            {after.kind === "CE" ? "call" : "put"} cost {priceText(after.price)}.
          </p>
          <dl className="tiles">
            {(
              [
                ["Highest after that", after.highest],
                ["Lowest after that", after.lowest],
                [`At ${clockOf(after.last_minute)}`, after.last],
              ] as const
            ).map(([name, value]) => (
              <div key={name}>
                <dt>{name}</dt>
                <dd>
                  {priceText(value)}{" "}
                  <span className={value > after.price ? "up" : value < after.price ? "down" : ""}>
                    {change(value)}
                  </span>
                </dd>
              </div>
            ))}
          </dl>
          <p className="muted small">
            Prices every three minutes, before charges, without the stop and the target. One day proves
            nothing. A backtest counts them all, with costs.
          </p>
        </>
      ) : (
        <p className="muted">
          {day.signal
            ? "The option had no price at that moment."
            : "The signal did not come, so the strategy stayed out."}
        </p>
      )}
      <Link className="button quiet" to={`/backtests/new?on=${index.key}&template=${setup.template}`}>
        Test it over many days
      </Link>
    </section>
  );
}

function TimeBar({
  minutes,
  at,
  live,
  latest,
  onAt,
}: {
  minutes: number[];
  at: number;
  live: boolean;
  latest: boolean;
  onAt: (at: number | null) => void;
}) {
  return (
    <div className="card time-bar">
      <strong>{clockOf(minutes[at] ?? 0)}</strong>
      <input
        type="range"
        aria-label="Time of day"
        aria-valuetext={clockOf(minutes[at] ?? 0)}
        min={0}
        max={Math.max(minutes.length - 1, 0)}
        value={at}
        onChange={(event) => onAt(Number(event.target.value))}
      />
      <button className="quiet" disabled={latest} onClick={() => onAt(null)}>
        {live ? "Back to now" : "End of the day"}
      </button>
    </div>
  );
}

// Charts

type Tab = "day" | "strikes" | "ratio" | "gamma" | "table";
const TABS: [Tab, string][] = [
  ["day", "Through the day"],
  ["strikes", "By strike"],
  ["ratio", "Put-call ratio and max pain"],
  ["gamma", "Gamma exposure"],
  ["table", "Table"],
];
type Which = "all" | "near" | "most" | "own";

function Charts({
  index,
  live,
  day,
  view,
  at,
  onAt,
  setup,
}: {
  index: OiIndex;
  live: boolean;
  day: OiDay;
  view: OiMoment;
  at: number;
  onAt: (at: number) => void;
  setup: OiSetup;
}) {
  const [tab, setTab] = useState<Tab>("day");
  const mark = day.signal?.minute ?? null;
  return (
    <section className="card">
      <div className="tabs" role="group" aria-label="Chart">
        {TABS.map(([key, name]) => (
          <button key={key} aria-pressed={tab === key} onClick={() => setTab(key)}>
            {name}
          </button>
        ))}
      </div>
      {tab === "day" && (
        <DayCharts
          key={index.key}
          index={index}
          live={live}
          day={day}
          at={at}
          onAt={onAt}
          mark={mark}
          setup={setup}
        />
      )}
      {tab === "strikes" && <ByStrike view={view} lookback={setup.definition.signal.lookback} />}
      {tab === "ratio" && (
        <>
          <Panels
            minutes={day.minutes}
            at={at}
            mark={mark}
            onAt={onAt}
            panels={[
              {
                title: "Price and max pain",
                height: 200,
                show: level,
                series: [
                  { name: "Price", color: "var(--text)", values: day.spot },
                  { name: "Max pain", color: "var(--strike-3)", values: day.max_pain, dashed: true },
                ],
              },
              {
                title: "Put-call ratio",
                height: 200,
                show: (value) => value.toFixed(2),
                lines: [1],
                series: [{ name: "Puts for each call", color: CALLS, values: day.pcr }],
              },
            ]}
          />
          <p className="muted small">
            Over the strikes that are loaded. Max pain is where all options together would pay the
            least at expiry. Neither is part of the signal, because we found no test of them on days
            they had not seen.
          </p>
        </>
      )}
      {tab === "gamma" && (
        <>
          <StrikeBars
            label="Gamma exposure"
            strikes={view.rows.map((row) => row.strike)}
            bars={[{ name: "Gamma exposure", color: CALLS, values: view.rows.map((r) => r.gamma) }]}
            spot={view.spot}
            show={compact}
            note="Money that would have to be traded in the index to stay hedged after a move of 1%. Calls count up, puts down."
          />
          <p>
            In total <strong>{view.gamma === null ? "–" : signed(view.gamma)}</strong>. Above zero,
            hedging would calm the market. Below zero, it would add to moves.
          </p>
          <p className="muted small">
            This takes for granted that dealers bought the calls and sold the puts. No exchange
            publishes who holds what, and in India individuals sell options too. So the sign can be
            wrong, and the signal does not use it.
          </p>
        </>
      )}
      {tab === "table" && <Table view={view} lookback={setup.definition.signal.lookback} />}
    </section>
  );
}

type PriceAs = "auto" | "line" | `${number}`;
const PRICE_AS = "open-interest-price";

/** Which part of the day is on the charts. It stays while the user looks around in it. */
function useRange(first: number, last: number, minute: number, isLatest: boolean) {
  const [length, setLength] = useState<number | null>(null); // null: the whole day
  const [end, setEnd] = useState<number | null>(null); // null: the latest
  const [followed, setFollowed] = useState(minute);
  const size = Math.min(length ?? last - first, last - first);
  const until = Math.max(first + size, Math.min(last, end ?? last));
  // A moment that was chosen elsewhere on the page comes into view.
  if (followed !== minute) {
    setFollowed(minute);
    const out = minute < until - size || minute > until;
    if (out && (!isLatest || minute - followed > 10)) setEnd(isLatest ? null : minute + size / 2);
  }
  const move = (way: number) => {
    const next = Math.max(first + size, Math.min(last, until + (way * size) / 2));
    setEnd(next >= last ? null : next);
  };
  // Closer in means closer to the chosen moment.
  const zoom = (minutes: number | null) => {
    setLength(minutes);
    setEnd(isLatest || minutes === null ? null : minute + minutes / 2);
  };
  return { shown: [until - size, until] as [number, number], length, zoom, move };
}

function DayCharts({
  index,
  live,
  day,
  at,
  onAt,
  mark,
  setup,
}: {
  index: OiIndex;
  live: boolean;
  day: OiDay;
  at: number;
  onAt: (at: number) => void;
  mark: number | null;
  setup: OiSetup;
}) {
  const [which, setWhich] = useState<Which>("near");
  const [count, setCount] = useState(5);
  const [own, setOwn] = useState<number[]>([]);
  const [each, setEach] = useState(false);
  const [changes, setChanges] = useState(false);
  const [priceAs, setPriceAs] = useState(
    () => (localStorage.getItem(PRICE_AS) ?? "auto") as PriceAs,
  );
  const [waiting, setWaiting] = useState(false); // for a download
  const candles = useQuery({
    queryKey: ["oi-candles", index.key, day.day],
    queryFn: () => api.oiCandles(index.key, day.day),
    refetchInterval: ({ state: { data } }) =>
      data?.is_open || (waiting && data?.missing) ? 5_000 : live ? 60_000 : false,
  });
  // With most of the day missing, a line of the recorded prices says more.
  const found = candles.data;
  const real = found && found.minutes.length > found.missing ? found : null;
  const range = useRange(
    Math.min(day.minutes[0] ?? 0, real?.minutes[0] ?? Infinity),
    Math.max(day.minutes[day.minutes.length - 1] ?? 1, (real?.minutes[real.minutes.length - 1] ?? 0) + 1),
    day.minutes[at] ?? 0,
    at === day.minutes.length - 1,
  );

  const { strikes, calls, puts } = day;
  const last = calls.length - 1;
  const spot = day.spot[day.spot.length - 1] ?? 0;
  const money = strikes.reduce(
    (best, strike, n) => (Math.abs(strike - spot) < Math.abs((strikes[best] ?? 0) - spot) ? n : best),
    0,
  );
  const heavy = strikes
    .map((_, n) => ({ n, size: (calls[last]?.[n] ?? 0) + (puts[last]?.[n] ?? 0) }))
    .sort((a, b) => b.size - a.size)
    .map(({ n }) => n);
  const wanted: Record<Which, number[]> = {
    all: strikes.map((_, n) => n),
    near: strikes.map((_, n) => n).filter((n) => Math.abs(n - money) <= count),
    most: heavy.slice(0, count),
    own: own.map((strike) => strikes.indexOf(strike)).filter((n) => n >= 0),
  };
  const chosen = [...wanted[which]].sort((a, b) => a - b);
  // More lines than colours could not be told apart.
  const lines =
    chosen.length <= MOST_LINES
      ? chosen
      : [...chosen]
          .sort((a, b) => heavy.indexOf(a) - heavy.indexOf(b))
          .slice(0, MOST_LINES)
          .sort((a, b) => a - b);

  const total = (rows: (number | null)[][]) => {
    const sums = rows.map((row) => {
      const known = chosen.map((n) => row[n]).filter((value) => value !== null && value !== undefined);
      return known.length ? known.reduce((sum, value) => sum + value, 0) : null;
    });
    return changes ? fromFirst(sums) : sums;
  };
  const one = (rows: (number | null)[][], n: number) => {
    const values = rows.map((row) => row[n] ?? null);
    return changes ? fromFirst(values) : values;
  };
  const show = changes ? signed : compact;
  const zero = changes ? [0] : [];
  const word = changes ? "Change in open interest" : "Open interest";
  const callSum = total(calls);
  const putSum = total(puts);
  const single = (rows: (number | null)[][]): Series[] =>
    lines.map((n, color) => ({
      name: level(strikes[n] ?? 0),
      color: COLORS[color] ?? CALLS,
      values: one(rows, n),
    }));
  const panels: Panel[] = [
    ...(real
      ? []
      : [
          {
            title: "Price",
            height: 230,
            show: level,
            series: [{ name: "Index", color: "var(--text)", values: day.spot }],
          },
        ]),
    ...(each
      ? [
          { title: `${word}, calls`, height: 190, show, lines: zero, series: single(calls) },
          { title: `${word}, puts`, height: 190, show, lines: zero, series: single(puts) },
        ]
      : [
          {
            title: word,
            height: 190,
            show,
            lines: zero,
            series: [
              { name: "Calls", color: CALLS, values: callSum },
              { name: "Puts", color: PUTS, values: putSum },
            ],
          },
          {
            title: "Puts minus calls",
            height: 120,
            show: signed,
            lines: [0],
            series: [
              {
                name: "Difference",
                color: "var(--strike-3)",
                values: putSum.map((put, n) => {
                  const call = callSum[n];
                  return put === null || call === null || call === undefined ? null : put - call;
                }),
              },
            ],
          },
        ]),
    {
      title: "Score",
      height: 110,
      show: (value) => String(Math.round(value)),
      lines: [0, setup.definition.signal.min_score, -setup.definition.signal.min_score],
      series: [{ name: setup.name, color: "var(--strike-5)", values: day.scores }],
    },
  ];
  const near = strikes.filter((_, n) => Math.abs(n - money) <= 12);
  return (
    <>
      <div className="filters">
        <label>
          Time
          <select
            value={range.length ?? ""}
            onChange={(event) => range.zoom(Number(event.target.value) || null)}
          >
            <option value="">Whole day</option>
            <option value={180}>3 hours</option>
            <option value={60}>1 hour</option>
          </select>
        </label>
        {range.length !== null && (
          <span className="steps">
            <button className="icon-button" aria-label="Earlier" onClick={() => range.move(-1)}>
              <ChevronLeft />
            </button>
            <button className="icon-button" aria-label="Later" onClick={() => range.move(1)}>
              <ChevronRight />
            </button>
          </span>
        )}
        {real && (
          <label>
            Price
            <select
              value={priceAs}
              onChange={(event) => {
                localStorage.setItem(PRICE_AS, event.target.value);
                setPriceAs(event.target.value as PriceAs);
              }}
            >
              <option value="auto">Candles, best fit</option>
              {STEPS.map((step) => (
                <option key={step} value={step}>
                  {step === 60 ? "1-hour" : `${step}-minute`} candles
                </option>
              ))}
              <option value="line">Line</option>
            </select>
          </label>
        )}
        <label>
          Strikes
          <select value={which} onChange={(event) => setWhich(event.target.value as Which)}>
            <option value="near">Near the money</option>
            <option value="most">With the most open interest</option>
            <option value="own">Your own choice</option>
            <option value="all">All that are loaded</option>
          </select>
        </label>
        {(which === "near" || which === "most") && (
          <label>
            {which === "near" ? "On each side" : "How many"}
            <select value={count} onChange={(event) => setCount(Number(event.target.value))}>
              {[1, 2, 3, 5, 8, 10, 15].map((n) => (
                <option key={n}>{n}</option>
              ))}
            </select>
          </label>
        )}
        <label>
          Show
          <select
            value={each ? "each" : "sum"}
            onChange={(event) => setEach(event.target.value === "each")}
          >
            <option value="sum">Calls against puts</option>
            <option value="each">Every strike</option>
          </select>
        </label>
        <label>
          As
          <select
            value={changes ? "change" : "all"}
            onChange={(event) => setChanges(event.target.value === "change")}
          >
            <option value="all">Open interest</option>
            <option value="change">Change since the start of the day</option>
          </select>
        </label>
      </div>
      {which === "own" && (
        <div className="strikes" role="group" aria-label="Strikes">
          {near.map((strike) => (
            <button
              key={strike}
              className="quiet"
              aria-pressed={own.includes(strike)}
              onClick={() =>
                setOwn((now) =>
                  now.includes(strike) ? now.filter((item) => item !== strike) : [...now, strike],
                )
              }
            >
              {level(strike)}
            </button>
          ))}
        </div>
      )}
      {chosen.length === 0 ? (
        <p className="muted">Choose one strike or more.</p>
      ) : (
        <Panels
          minutes={day.minutes}
          panels={panels}
          at={at}
          mark={mark}
          onAt={onAt}
          shown={range.shown}
          price={
            real
              ? { day: real, step: Number(priceAs) || null, asLine: priceAs === "line" }
              : undefined
          }
        />
      )}
      <NoCandles
        found={found}
        error={candles.error}
        drawn={real !== null}
        live={live}
        onAsked={() => setWaiting(true)}
      />
      <p className="muted small">
        {real && "Drag across the price to measure a move. "}
        {each && chosen.length > lines.length
          ? `The ${lines.length} of these strikes with the most open interest have a line. `
          : ""}
        Open interest is in units of the underlying. Point at a time to read it, and click to see that
        moment above.{mark !== null && " The broken line marks the signal."}
      </p>
    </>
  );
}

/** Says what is missing from the price, and gets it if the broker has it. */
function NoCandles({
  found,
  error,
  drawn,
  live,
  onAsked,
}: {
  found: OiCandles | undefined;
  error: Error | null;
  drawn: boolean;
  live: boolean;
  onAsked: () => void;
}) {
  const download = useMutation({ mutationFn: api.importHistory, onSuccess: onAsked });
  if (error && !found) return <p className="notice warn">No candles. {error.message}</p>;
  // The feed fills in the last minutes of a live day by itself.
  if (!found || found.missing <= (live ? 3 : 0)) return null;
  const { instrument_id: instrument } = found;
  return (
    <div className="notice warn">
      <p>
        {drawn
          ? `${found.missing} minutes of this day have no price, so the candles there are missing or incomplete.`
          : "There are no real candles for this day, only one price every three minutes. Candles from those would have invented highs and lows, so this is a line."}
        {found.problem && ` ${found.problem}.`}
      </p>
      {instrument !== null && (
        <div className="row">
          <button
            disabled={download.isPending || download.isSuccess}
            onClick={() =>
              download.mutate({ instrument_id: instrument, from_day: found.day, to_day: found.day })
            }
          >
            Get them from Fyers
          </button>
          {download.isSuccess && (
            <span className="muted">
              Asked for. They appear here by themselves. This needs a Fyers login of today.
            </span>
          )}
          {download.isError && <span className="bad-text">Not asked for. {download.error.message}</span>}
        </div>
      )}
    </div>
  );
}

const fromFirst = (values: (number | null)[]) => {
  const first = values.find((value) => value !== null);
  return values.map((value) =>
    value === null || first === undefined || first === null ? null : value - first,
  );
};

type Measure = "all" | "today" | "now";

function ByStrike({ view, lookback }: { view: OiMoment; lookback: number }) {
  const [measure, setMeasure] = useState<Measure>("all");
  const names = {
    all: ["call", "put"],
    today: ["call_today", "put_today"],
    now: ["call_now", "put_now"],
  } as const;
  const [call, put] = names[measure];
  return (
    <>
      <div className="filters">
        <label>
          Show
          <select value={measure} onChange={(event) => setMeasure(event.target.value as Measure)}>
            <option value="all">Open interest</option>
            <option value="today">Change since the start of the day</option>
            <option value="now">Change in the last {lookback} minutes</option>
          </select>
        </label>
      </div>
      <StrikeBars
        label="Open interest"
        strikes={view.rows.map((row) => row.strike)}
        bars={[
          { name: "Calls", color: CALLS, values: view.rows.map((row) => row[call]) },
          { name: "Puts", color: PUTS, values: view.rows.map((row) => row[put]) },
        ]}
        spot={view.spot}
        show={measure === "all" ? compact : signed}
        note={`At ${clockOf(view.minute)}, in units of the underlying.`}
      />
    </>
  );
}

function Table({ view, lookback }: { view: OiMoment; lookback: number }) {
  const cell = (value: number | null, show: (value: number) => string) =>
    value === null ? "–" : show(value);
  const money = view.reading?.at_the_money;
  return (
    <div className="chain">
      <table>
        <caption className="unseen">Open interest at {clockOf(view.minute)}</caption>
        <thead>
          <tr>
            <th>Last {lookback} min</th>
            <th>Today</th>
            <th>Call OI</th>
            <th>Price</th>
            <th className="strike">Strike</th>
            <th>Price</th>
            <th>Put OI</th>
            <th>Today</th>
            <th>Last {lookback} min</th>
            <th>IV</th>
          </tr>
        </thead>
        <tbody>
          {view.rows.map((row) => (
            <tr key={row.strike} data-money={row.strike === money || undefined}>
              <td>{cell(row.call_now, signed)}</td>
              <td>{cell(row.call_today, signed)}</td>
              <td>{cell(row.call, compact)}</td>
              <td>{cell(row.call_price, priceText)}</td>
              <td className="strike">{level(row.strike)}</td>
              <td>{cell(row.put_price, priceText)}</td>
              <td>{cell(row.put, compact)}</td>
              <td>{cell(row.put_today, signed)}</td>
              <td>{cell(row.put_now, signed)}</td>
              <td>{cell(row.volatility, (value) => `${(value * 100).toFixed(1)}%`)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

