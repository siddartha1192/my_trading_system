import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { type FormEvent, useState } from "react";
import { Link, useLocation, useNavigate, useParams, useSearchParams } from "react-router";

import {
  api,
  type BacktestOptions,
  type BacktestPeriod,
  type BacktestRun,
  type MonthlyCycle,
  type OiRsi,
  type OiSignal,
  type SavedStrategy,
  type StrategyDefinition,
  type StrategyLeg,
} from "../api";
import {
  formatChange,
  formatDate,
  formatGain,
  formatMoney,
  formatTime,
  gainClass,
  todayInIndia,
  WEEKDAYS,
} from "../format";
import { Back, Loading, Title } from "../ui";
import type { GivenStrategy } from "./OptionDesk";
import { type Mode, Stages, TradeLinks, tradingStages } from "./Deploy";
import { PriceSource, RUN_STATUS, useAutoRuns, useBacktestOptions } from "./Backtests";

type Draft = StrategyDefinition;
type EditedLeg = StrategyLeg & { id: number };

let nextId = 1;
const withId = (leg: StrategyLeg): EditedLeg => ({ ...leg, id: nextId++ });

const LOT_UNITS: Record<string, string> = { BTC: "0.001 BTC", ETH: "0.01 ETH" };

const blankLeg = (india: boolean): StrategyLeg => ({
  side: "sell",
  option: "CE",
  lots: india ? 1 : 100,
  expiry: "nearest",
  strike: { by: "steps", value: 0 },
  stop_pct: null,
  target_pct: null,
  trail: false,
  reentries: 0,
  reenter: "at_cost",
});

export function StrategyEditor() {
  const { id = "new" } = useParams();
  const [search] = useSearchParams();
  const options = useBacktestOptions();
  // From the strategy builder or the simulator
  const given = useLocation().state as GivenStrategy | null;
  const saved = useQuery({
    queryKey: ["strategy", id],
    queryFn: () => api.strategy(Number(id)),
    enabled: id !== "new",
    refetchInterval: 5_000,
  });
  const problem = options.error ?? saved.error;
  if (problem && !(options.data && (saved.data || id === "new"))) {
    return (
      <p className="notice bad">
        This strategy is unavailable. {problem.message}{" "}
        <Link to="/backtests">See all strategies</Link>
      </p>
    );
  }
  if (!options.data || (id !== "new" && !saved.data)) return <Loading />;

  const on = options.data.underlyings.find((item) => item.key === (search.get("on") ?? "NIFTY"));
  const template = on?.templates[Number(search.get("template") ?? -1)];
  const example = on?.templates[0]?.definition;
  if (!on || !example) return <p className="notice bad">Nothing is known about this underlying.</p>;
  const start =
    saved.data?.definition ??
    template?.definition ??
    ({ ...example, legs: given?.legs ?? [blankLeg(on.market === "india")] } satisfies Draft);
  return (
    <Editor
      key={id}
      options={options.data}
      start={start}
      name={saved.data?.name ?? (template ? `${on.key} ${template.name.replace(/^[A-Z](?=[a-z])/, (letter) => letter.toLowerCase())}` : (given?.name ?? ""))}
      notes={id === "new" ? given?.notes : undefined}
      saved={saved.data}
      runs={saved.data?.runs ?? []}
    />
  );
}

function defaultPeriod(
  options: BacktestOptions,
  underlying: string,
  months = 6,
): BacktestPeriod {
  const chosen = options.underlyings.find((item) => item.key === underlying);
  const last = new Date(`${todayInIndia()}T00:00:00Z`);
  last.setUTCDate(last.getUTCDate() - 1);
  const first = new Date(last);
  first.setUTCMonth(first.getUTCMonth() - months);
  const day = (moment: Date) => moment.toISOString().slice(0, 10);
  const earliest = chosen?.first_day ?? day(first);
  return {
    first_day: day(first) < earliest ? earliest : day(first),
    last_day: day(last),
    capital: chosen?.currency === "INR" ? 500_000 : 5_000,
    slippage_pct: 1,
  };
}

function Editor({
  options,
  start,
  name: startName,
  notes,
  saved,
  runs,
}: {
  options: BacktestOptions;
  start: Draft;
  name: string;
  notes: string[] | undefined; // given with legs that another page made
  saved: SavedStrategy | undefined;
  runs: BacktestRun[];
}) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [name, setName] = useState(startName);
  const [draft, setDraft] = useState(start);
  const [legs, setLegs] = useState(() => start.legs.map(withId));
  const [period, setPeriod] = useState<BacktestPeriod>(
    // With about one trade a month, half a year says nothing.
    () =>
      runs[0]?.period ?? defaultPeriod(options, start.underlying, start.cycle ? 24 : undefined),
  );
  const chosen = options.underlyings.find((item) => item.key === draft.underlying);
  const india = chosen?.market === "india";
  const currency = chosen?.currency ?? "USD";
  const change = (part: Partial<Draft>) => setDraft((now) => ({ ...now, ...part }));

  const switchTo = (key: string) => {
    const next = options.underlyings.find((item) => item.key === key);
    if (!next) return;
    const example = next.templates[0]?.definition;
    if (next.market !== chosen?.market && example) {
      // Hours, lots and money differ too much between the markets to carry over.
      change({
        underlying: key,
        enter_at: example.enter_at,
        exit_at: example.exit_at,
        cycle: undefined,
        ...(draft.limit_unit === "money" ? { stop: null, target: null, trail: false } : {}),
      });
      setLegs((now) =>
        now.map((leg) => ({
          ...leg,
          lots: next.market === "india" ? 1 : 100,
          strike: leg.strike.by === "premium" ? { by: "steps", value: 0 } : leg.strike,
        })),
      );
    } else change({ underlying: key });
    const usual = defaultPeriod(options, key);
    setPeriod((now) => ({
      ...now,
      capital: next.currency === currency ? now.capital : usual.capital,
      first_day: now.first_day < next.first_day ? next.first_day : now.first_day,
    }));
  };

  /** Trade each monthly expiry once. Everything else that chooses a day gives way to that. */
  const setCycle = (cycle: MonthlyCycle | undefined) => {
    change(
      cycle
        ? { cycle, signal: undefined, days_to_expiry: [], hold_to_expiry: true }
        : { cycle: undefined },
    );
    if (cycle) setLegs((now) => now.map((leg) => ({ ...leg, expiry: "monthly" })));
  };

  const save = useMutation({
    mutationFn: async (test: boolean) => {
      const definition = { ...draft, legs: legs.map(({ id: _, ...leg }) => leg) };
      const id = saved?.id ?? (await api.createStrategy(name, definition)).id;
      if (saved) await api.changeStrategy(id, name, definition);
      const run = test ? await api.startBacktest(id, "test", definition, period) : undefined;
      return { id, run };
    },
    onSuccess: async ({ id, run }) => {
      await queryClient.invalidateQueries({ queryKey: ["strategies"] });
      await queryClient.invalidateQueries({ queryKey: ["strategy", String(id)] });
      if (run) await navigate(`/backtests/runs/${run.id}`);
      else if (!saved) await navigate(`/backtests/${id}`, { replace: true });
    },
  });
  const remove = useMutation({
    mutationFn: api.deleteStrategy,
    onSuccess: async () => {
      await navigate("/backtests");
      await queryClient.invalidateQueries({ queryKey: ["strategies"] });
    },
  });
  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const button = (event.nativeEvent as SubmitEvent).submitter as HTMLButtonElement | null;
    save.mutate(button?.value !== "save");
  };
  const problem = save.error ?? remove.error;
  return (
    <>
      <Back to="/backtests">All strategies</Back>
      <Title>{saved ? saved.name : "New strategy"}</Title>
      {saved && <Progress saved={saved} />}
      {notes && (
        <p className="notice">
          These are the legs you built, written as rules so that they can be opened on any day.
          Check when it enters and leaves, then save it to test it, or to trade it on paper or live.
          {notes.map((note) => ` ${note}`)}
        </p>
      )}
      <form onSubmit={submit}>
        <div className="fields">
          <label>
            Name
            <input
              value={name}
              required
              maxLength={80}
              onChange={(event) => setName(event.target.value)}
            />
          </label>
          <label>
            Trade options on
            <select value={draft.underlying} onChange={(event) => switchTo(event.target.value)}>
              {options.underlyings.map((item) => (
                <option key={item.key}>{item.key}</option>
              ))}
            </select>
          </label>
        </div>
        <PriceSource options={options} underlying={draft.underlying} />

        <section style={{ marginTop: "1.5rem" }}>
          <h2>Legs</h2>
          {LOT_UNITS[draft.underlying] ? (
            <p className="muted small">One lot is {LOT_UNITS[draft.underlying]}.</p>
          ) : (
            <p className="muted small">
              Each trade uses the lot size of its day, because the exchanges changed it over time.
            </p>
          )}
          <div className="legs">
            {legs.map((leg, index) => (
              <LegFields
                key={leg.id}
                leg={leg}
                number={index + 1}
                india={india}
                monthly={draft.cycle !== undefined}
                onChange={(part) =>
                  setLegs((now) =>
                    now.map((item) => (item.id === leg.id ? { ...item, ...part } : item)),
                  )
                }
                onRemove={
                  legs.length > 1
                    ? () => setLegs((now) => now.filter((item) => item.id !== leg.id))
                    : undefined
                }
              />
            ))}
          </div>
          <button
            type="button"
            className="quiet"
            style={{ marginTop: "0.75rem" }}
            disabled={legs.length >= 8}
            onClick={() =>
              setLegs((now) => [...now, withId(now[now.length - 1] ?? blankLeg(india))])
            }
          >
            Add a leg
          </button>
        </section>

        <section>
          <h2>When to trade</h2>
          <div className="fields">
            {india && (
              <label>
                How often
                <select
                  value={draft.cycle ? "cycle" : "days"}
                  onChange={(event) =>
                    setCycle(event.target.value === "cycle" ? USUAL_CYCLE : undefined)
                  }
                >
                  <option value="days">On every day that fits</option>
                  <option value="cycle">Once for each monthly expiry</option>
                </select>
              </label>
            )}
            {draft.cycle && (
              <CycleFields
                cycle={draft.cycle}
                onChange={(part) => change({ cycle: { ...(draft.cycle as MonthlyCycle), ...part } })}
              />
            )}
            {!draft.cycle && <label>
              Enter
              <select
                value={draft.signal?.setup ?? "time"}
                onChange={(event) => {
                  const setup = event.target.value;
                  const usual =
                    setup === "rsi" ? { strikes: 5, min_score: 80 } : { strikes: 6, min_score: 60 };
                  const isOther = (setup === "rsi") !== (draft.signal?.setup === "rsi");
                  change({
                    signal:
                      setup === "time"
                        ? undefined
                        : {
                            ...(draft.signal ?? {
                              until: "14:00", lookback: 15, ...usual,
                            }),
                            ...(isOther ? usual : {}),
                            setup: setup as OiSignal["setup"],
                            rsi: setup === "rsi" ? USUAL_RSI : undefined,
                          },
                  });
                }}
              >
                <option value="time">At a fixed time</option>
                <option value="wall">When a wall of open interest breaks</option>
                <option value="flow">When open interest and price agree</option>
                <option value="rsi">When puts minus calls and RSI agree</option>
              </select>
            </label>}
            <label>
              {draft.signal ? "Look from" : "Enter at"} (India time)
              <input
                type="time"
                required
                value={draft.enter_at.slice(0, 5)}
                onChange={(event) => change({ enter_at: event.target.value })}
              />
            </label>
            {draft.signal && (
              <SignalFields
                key={draft.signal.setup} // the fields keep what was typed, so start them anew
                signal={draft.signal}
                onChange={(part) =>
                  change({ signal: { ...(draft.signal as OiSignal), ...part } })
                }
              />
            )}
            <label>
              Close
              <select
                value={draft.hold_to_expiry ? "expiry" : "time"}
                onChange={(event) => change({ hold_to_expiry: event.target.value === "expiry" })}
              >
                <option value="time">At a fixed time</option>
                <option value="expiry">At expiry</option>
              </select>
            </label>
            {!draft.hold_to_expiry && (
              <>
                <label>
                  Exit at (India time)
                  <input
                    type="time"
                    required
                    value={draft.exit_at.slice(0, 5)}
                    onChange={(event) => change({ exit_at: event.target.value })}
                  />
                </label>
                <label>
                  {india ? "Trading days later" : "Days later"} (0 is the same day)
                  <NumberField
                    value={draft.exit_after_days}
                    least={0}
                    most={45}
                    whole
                    onChange={(value) => change({ exit_after_days: value ?? 0 })}
                  />
                </label>
              </>
            )}
            {!draft.cycle && <label>
              Only this many days before expiry
              <DaysField
                value={draft.days_to_expiry}
                onChange={(days) => change({ days_to_expiry: days })}
              />
            </label>}
          </div>
          {draft.cycle && (
            <p className="muted small">
              One trade is open at a time, {draft.cycle.days_before} trading days before its
              monthly expiry.{" "}
              {draft.cycle.after_limit === "next_month" &&
                `After a stop or target it goes on with the next month: on its usual day, or the next time it is ${draft.enter_at.slice(0, 5)} if that day has passed. `}
              {draft.cycle.after_limit === "next_month" ? "After an expiry" : "After each trade"}, a
              month with fewer than {draft.cycle.at_least} trading days left is passed over.
            </p>
          )}
          {draft.signal && (
            <p className="muted small">
              Write the legs for a rising market. When the signal points down, calls and puts change
              places. It enters at most once a day, at the first signal, and on many days not at all.{" "}
              <Link to="/open-interest">See the signal on the Open interest page.</Link>
            </p>
          )}
          <fieldset className="days">
            <legend className="muted small">On these days</legend>
            {WEEKDAYS.map((day, index) => (
              <label key={day} className="check">
                <input
                  type="checkbox"
                  checked={draft.weekdays.includes(index)}
                  disabled={draft.weekdays.length === 1 && draft.weekdays[0] === index}
                  onChange={(event) =>
                    change({
                      weekdays: event.target.checked
                        ? [...draft.weekdays, index].sort()
                        : draft.weekdays.filter((item) => item !== index),
                    })
                  }
                />
                {day}
              </label>
            ))}
          </fieldset>
        </section>

        <section>
          <h2>Limits for the whole trade</h2>
          <div className="fields">
            <label>
              Measured in
              <select
                value={draft.limit_unit}
                onChange={(event) =>
                  change({ limit_unit: event.target.value as Draft["limit_unit"] })
                }
              >
                <option value="money">{currency}</option>
                <option value="premium">% of the premium at entry</option>
              </select>
            </label>
            <label>
              Stop after losing
              <NumberField
                value={draft.stop}
                least={0.01}
                placeholder="No limit"
                onChange={(stop) => change({ stop, ...(stop === null ? { trail: false } : {}) })}
              />
            </label>
            <label>
              Leave after gaining
              <NumberField
                value={draft.target}
                least={0.01}
                placeholder="No limit"
                onChange={(target) => change({ target })}
              />
            </label>
          </div>
          {draft.limit_unit === "premium" && (
            <p className="muted small">
              100% is all the premium paid or received when the trade is opened. For a Batman,
              strangle or condor, that is the profit of the flat middle of its payoff at expiry,
              before charges.
            </p>
          )}
          <label className="check">
            <input
              type="checkbox"
              checked={draft.trail}
              disabled={draft.stop === null}
              onChange={(event) => change({ trail: event.target.checked })}
            />
            <span>Trail the stop: measure it from the best result so far</span>
          </label>
          {legs.length > 1 && (
            <label className="check">
              <input
                type="checkbox"
                checked={draft.move_to_cost}
                onChange={(event) => change({ move_to_cost: event.target.checked })}
              />
              <span>When a leg is stopped, move the stops of the others to their entry price</span>
            </label>
          )}
        </section>

        <section>
          <h2>Test it on</h2>
          <div className="fields">
            <label>
              From
              <input
                type="date"
                required
                min={chosen?.first_day}
                max={period.last_day}
                value={period.first_day}
                onChange={(event) => setPeriod({ ...period, first_day: event.target.value })}
              />
            </label>
            <label>
              To
              <input
                type="date"
                required
                min={period.first_day}
                max={todayInIndia()}
                value={period.last_day}
                onChange={(event) => setPeriod({ ...period, last_day: event.target.value })}
              />
            </label>
            <label>
              Capital in {currency}
              <NumberField
                value={period.capital}
                least={1}
                required
                onChange={(capital) => setPeriod({ ...period, capital: capital ?? 0 })}
              />
            </label>
            <label>
              Slippage per order, % of the option price
              <NumberField
                value={period.slippage_pct}
                least={0}
                most={25}
                required
                onChange={(value) => setPeriod({ ...period, slippage_pct: value ?? 0 })}
              />
            </label>
          </div>
          <p className="muted small">
            The first test of a period downloads its prices, about 2 minutes for a year with 2 legs
            on Delta. After that they are kept, and tests take seconds.
          </p>
        </section>

        {problem && <p className="bad-text">That did not work. {problem.message}</p>}
        <div className="row">
          <button disabled={save.isPending}>Save and test</button>
          <button value="save" className="quiet" disabled={save.isPending}>
            Save only
          </button>
          {saved && (
            <button
              type="button"
              className="quiet"
              disabled={remove.isPending}
              onClick={() => {
                if (window.confirm(`Delete “${saved.name}” and all of its tests and paper results?`))
                  remove.mutate(saved.id);
              }}
            >
              Delete
            </button>
          )}
        </div>
      </form>
      {runs.length > 0 && <Runs runs={runs} currency={currency} />}
    </>
  );
}

/** How far the saved strategy has come, and the way on. */
function Progress({ saved }: { saved: SavedStrategy }) {
  const autoRuns = useAutoRuns();
  const { last_run: run } = saved;
  const start = (mode: Mode) => `/backtests/${saved.id}/start?mode=${mode}`;
  return (
    <>
      <Stages
        stages={[
          { name: "Written", detail: `Saved ${formatTime(saved.updated_at)}`, done: true },
          {
            name: "Backtest",
            detail: run?.summary
              ? formatChange(run.summary.return_pct)
              : run
                ? RUN_STATUS[run.status]
                : "Not tested yet",
            to: run ? `/backtests/runs/${run.id}` : undefined,
            done: run?.status === "done",
          },
          ...tradingStages(
            (autoRuns.data ?? [])
              .filter((item) => item.strategy_id === saved.id)
              .map((item) => ({
                is_live: item.is_live,
                is_on: item.is_on,
                to: `/trading/strategies/${item.id}`,
              })),
            start,
          ),
        ]}
      />
      <p className="row" style={{ alignItems: "center" }}>
        <TradeLinks to={start} />
        <span className="muted small">They use the rules as they were last saved.</span>
      </p>
    </>
  );
}

const USUAL_CYCLE: MonthlyCycle = {
  days_before: 40,
  at_least: 30,
  after_limit: "next_month",
};

function CycleFields({
  cycle,
  onChange,
}: {
  cycle: MonthlyCycle;
  onChange: (part: Partial<MonthlyCycle>) => void;
}) {
  return (
    <>
      <label>
        Trading days before expiry
        <NumberField
          value={cycle.days_before}
          least={2}
          most={50}
          whole
          required
          onChange={(value) => onChange({ days_before: value ?? USUAL_CYCLE.days_before })}
        />
      </label>
      <label>
        Pass over a month with fewer than
        <NumberField
          value={cycle.at_least}
          least={1}
          most={cycle.days_before}
          whole
          required
          onChange={(value) => onChange({ at_least: value ?? 1 })}
        />
      </label>
      <label>
        After a stop or target
        <select
          value={cycle.after_limit}
          onChange={(event) =>
            onChange({ after_limit: event.target.value as MonthlyCycle["after_limit"] })
          }
        >
          <option value="next_month">Go on with the next month</option>
          <option value="schedule">Wait for the usual day</option>
        </select>
      </label>
    </>
  );
}

const USUAL_RSI: OiRsi = { min_push_pct: 2, length: 14, start: 55, stretched: 75, fresh: 15 };

function SignalFields({
  signal,
  onChange,
}: {
  signal: OiSignal;
  onChange: (part: Partial<OiSignal>) => void;
}) {
  return (
    <>
      <label>
        Last entry (India time)
        <input
          type="time"
          required
          value={signal.until.slice(0, 5)}
          onChange={(event) => onChange({ until: event.target.value })}
        />
      </label>
      {/* With RSI, a score is high enough whenever all conditions hold. */}
      {!signal.rsi && (
        <label>
          Score needed, 30 to 95
          <NumberField
            value={signal.min_score}
            least={30}
            most={95}
            whole
            required
            onChange={(value) => onChange({ min_score: value ?? 60 })}
          />
        </label>
      )}
      <label>
        Compare with this long ago
        <select
          value={signal.lookback}
          onChange={(event) => onChange({ lookback: Number(event.target.value) })}
        >
          {[...new Set([9, 15, 30, 45, 60, signal.lookback])]
            .sort((a, b) => a - b)
            .map((minutes) => (
              <option key={minutes} value={minutes}>
                {minutes} minutes
              </option>
            ))}
        </select>
      </label>
      <label>
        Strikes on each side of the money
        <NumberField
          value={signal.strikes}
          least={3}
          most={15}
          whole
          required
          onChange={(value) => onChange({ strikes: value ?? 6 })}
        />
      </label>
      {signal.rsi && (
        <RsiFields
          rsi={signal.rsi}
          onChange={(part) => onChange({ rsi: { ...(signal.rsi as OiRsi), ...part } })}
        />
      )}
    </>
  );
}

function RsiFields({ rsi, onChange }: { rsi: OiRsi; onChange: (part: Partial<OiRsi>) => void }) {
  return (
    <>
      <label>
        Change of puts minus calls needed, %
        <NumberField
          value={rsi.min_push_pct}
          least={0.1}
          most={50}
          required
          onChange={(value) => onChange({ min_push_pct: value ?? USUAL_RSI.min_push_pct })}
        />
      </label>
      <label>
        RSI length, in steps of 3 minutes
        <NumberField
          value={rsi.length}
          least={2}
          most={50}
          whole
          required
          onChange={(value) => onChange({ length: value ?? USUAL_RSI.length })}
        />
      </label>
      <label>
        Call when RSI crosses above (put: below {100 - rsi.start})
        <NumberField
          value={rsi.start}
          least={51}
          most={90}
          required
          onChange={(value) => onChange({ start: value ?? USUAL_RSI.start })}
        />
      </label>
      <label>
        No call when RSI is above (put: below {100 - rsi.stretched})
        <NumberField
          value={rsi.stretched}
          least={Math.min(rsi.start + 1, 100)}
          most={100}
          required
          onChange={(value) => onChange({ stretched: value ?? USUAL_RSI.stretched })}
        />
      </label>
      <label>
        RSI crossed at most this long ago
        <select
          value={rsi.fresh}
          onChange={(event) => onChange({ fresh: Number(event.target.value) })}
        >
          {[...new Set([3, 6, 9, 15, 30, 45, 60, rsi.fresh])]
            .sort((a, b) => a - b)
            .map((minutes) => (
              <option key={minutes} value={minutes}>
                {minutes} minutes
              </option>
            ))}
        </select>
      </label>
    </>
  );
}

function NumberField({
  value,
  onChange,
  least,
  most,
  whole = false,
  required = false,
  placeholder,
}: {
  value: number | null;
  onChange: (value: number | null) => void;
  least?: number;
  most?: number;
  whole?: boolean;
  required?: boolean;
  placeholder?: string;
}) {
  return (
    <input
      type="number"
      step={whole ? 1 : "any"}
      min={least}
      max={most}
      required={required}
      placeholder={placeholder}
      defaultValue={value ?? ""}
      onChange={(event) => onChange(event.target.value === "" ? null : event.target.valueAsNumber)}
    />
  );
}

/** Reads "0, 1, 2". It keeps what is typed, so that a comma does not vanish. */
function DaysField({ value, onChange }: { value: number[]; onChange: (days: number[]) => void }) {
  const [text, setText] = useState(value.join(", "));
  return (
    <input
      value={text}
      placeholder="Any day"
      pattern="\s*(\d+\s*(,\s*\d+\s*)*)?"
      title="Numbers with commas between them, such as 0, 1"
      onChange={(event) => {
        setText(event.target.value);
        const days = (event.target.value.match(/\d+/g) ?? []).map(Number);
        onChange([...new Set(days)].sort((a, b) => a - b));
      }}
    />
  );
}

function LegFields({
  leg,
  number,
  india,
  monthly,
  onChange,
  onRemove,
}: {
  leg: StrategyLeg;
  number: number;
  india: boolean;
  monthly: boolean; // it has to be
  onChange: (part: Partial<StrategyLeg>) => void;
  onRemove: (() => void) | undefined;
}) {
  const { strike } = leg;
  return (
    <fieldset className="card leg">
      <legend className="unseen">Leg {number}</legend>
      <label>
        Side
        <select
          value={leg.side}
          onChange={(event) => onChange({ side: event.target.value as StrategyLeg["side"] })}
        >
          <option value="sell">Sell</option>
          <option value="buy">Buy</option>
        </select>
      </label>
      <label>
        Option
        <select
          value={leg.option}
          onChange={(event) => onChange({ option: event.target.value as StrategyLeg["option"] })}
        >
          <option value="CE">Call</option>
          <option value="PE">Put</option>
        </select>
      </label>
      <label>
        Lots
        <NumberField
          value={leg.lots}
          least={1}
          whole
          required
          onChange={(lots) => onChange({ lots: lots ?? 0 })}
        />
      </label>
      <label>
        Expiry
        <select
          value={leg.expiry}
          disabled={monthly}
          onChange={(event) => onChange({ expiry: event.target.value as StrategyLeg["expiry"] })}
        >
          <option value="nearest">{india ? "Nearest" : "Same day"}</option>
          <option value="next">{india ? "The one after" : "Next day"}</option>
          {!india && <option value="weekly">Friday</option>}
          <option value="monthly">{india ? "Monthly" : "Last Friday of the month"}</option>
        </select>
      </label>
      <label>
        Strike by
        <select
          value={strike.by}
          onChange={(event) => {
            const by = event.target.value as StrategyLeg["strike"]["by"];
            const value = { steps: 0, percent: 2, premium: 100, delta: 0.3 }[by];
            onChange({ strike: { by, value } });
          }}
        >
          <option value="steps">Steps from the money</option>
          <option value="percent">Distance in %</option>
          <option value="premium">Premium closest to</option>
          <option value="delta">Delta closest to</option>
        </select>
      </label>
      <label>
        {
          {
            steps: "Steps out (−1 is in)",
            percent: "% out of the money",
            premium: "Premium",
            delta: "Delta, 0.01 to 0.99",
          }[strike.by]
        }
        <NumberField
          key={strike.by}
          value={strike.value}
          whole={strike.by === "steps"}
          required
          onChange={(value) => onChange({ strike: { ...strike, value: value ?? 0 } })}
        />
      </label>
      <label>
        Stop loss %
        <NumberField
          value={leg.stop_pct}
          least={0.1}
          placeholder="None"
          onChange={(stop_pct) =>
            onChange({ stop_pct, ...(stop_pct === null ? { trail: false, reentries: 0 } : {}) })
          }
        />
      </label>
      <label>
        Target %
        <NumberField
          value={leg.target_pct}
          least={0.1}
          placeholder="None"
          onChange={(target_pct) => onChange({ target_pct })}
        />
      </label>
      {leg.stop_pct !== null && (
        <>
          <label>
            Stop type
            <select
              value={leg.trail ? "trail" : "fixed"}
              onChange={(event) => onChange({ trail: event.target.value === "trail" })}
            >
              <option value="fixed">Fixed</option>
              <option value="trail">Trailing</option>
            </select>
          </label>
          <label>
            Open again
            <select
              value={leg.reentries}
              onChange={(event) => onChange({ reentries: Number(event.target.value) })}
            >
              {[0, 1, 2, 3, 4, 5].map((count) => (
                <option key={count} value={count}>
                  {count === 0 ? "Never" : count === 1 ? "Once" : `${count} times`}
                </option>
              ))}
            </select>
          </label>
          {leg.reentries > 0 && (
            <label>
              Open it
              <select
                value={leg.reenter}
                onChange={(event) =>
                  onChange({ reenter: event.target.value as StrategyLeg["reenter"] })
                }
              >
                <option value="at_cost">When its price returns</option>
                <option value="now">At once, with a new strike</option>
              </select>
            </label>
          )}
        </>
      )}
      {onRemove && (
        <button type="button" className="quiet" onClick={onRemove}>
          Remove
        </button>
      )}
    </fieldset>
  );
}

function Runs({ runs, currency }: { runs: BacktestRun[]; currency: "INR" | "USD" }) {
  return (
    <section style={{ marginTop: "2rem" }}>
      <h2>Tests so far</h2>
      <p className="muted small">
        The more versions you try, the more likely it is that the best one was only lucky.
      </p>
      <div className="scroll">
        <table>
          <thead>
            <tr>
              <th>Started</th>
              <th>Period</th>
              <th>Status</th>
              <th className="number">Trades</th>
              <th className="number">Result after costs</th>
              <th className="number">Deepest fall</th>
              <th className="number">Sharpe</th>
            </tr>
          </thead>
          <tbody>
            {runs.map((run) => (
              <tr key={run.id}>
                <td className="time">
                  <Link to={`/backtests/runs/${run.id}`}>{formatTime(run.created_at)}</Link>
                </td>
                <td className="time">
                  {formatDate(run.period.first_day)} to {formatDate(run.period.last_day)}
                </td>
                <td>
                  {run.kind === "robustness" ? "Nearby settings, " : ""}
                  {RUN_STATUS[run.status].toLowerCase()}
                </td>
                <td className="number">{run.summary?.trades ?? "–"}</td>
                <td className={`number ${run.summary ? gainClass(String(run.summary.net)) : ""}`}>
                  {run.summary ? formatGain(String(run.summary.net), currency) : "–"}
                </td>
                <td className="number">
                  {run.summary ? formatMoney(String(run.summary.max_drawdown), currency) : "–"}
                </td>
                <td className="number">{run.summary?.sharpe?.toFixed(2) ?? "–"}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}
