import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { Link } from "react-router";

import { api, type Currency, type OiGoalAsk } from "../api";
import { formatGain, formatMoney, gainClass } from "../format";

const START = { target: 20_000, risk_pct: 1, win_pct: 45, win: 3000, loss: 2000, trades: 12 };
type Numbers = typeof START;

const FIELDS: [keyof Numbers, string][] = [
  ["win_pct", "Trades that win, %"],
  ["win", "Usual win"],
  ["loss", "Usual loss"],
  ["trades", "Trades a month"],
];

/** What a wanted monthly income would take, from a test or from the user's own numbers. */
export function OiGoalCard() {
  const [numbers, setNumbers] = useState<Numbers>(START);
  const [run, setRun] = useState<number | null>(null);
  const tests = useQuery({ queryKey: ["oi-tests"], queryFn: api.oiTests });
  const { target, risk_pct, ...own } = numbers;
  const ask: OiGoalAsk = { target, risk_pct, ...(run === null ? own : { run_id: run }) };
  const usable = Object.values(numbers).every((value) => value > 0);
  const goal = useQuery({
    queryKey: ["oi-goal", ask],
    queryFn: () => api.oiGoal(ask),
    enabled: usable,
    placeholderData: keepPreviousData,
    retry: false,
  });
  const found = goal.data;
  const currency: Currency = found?.currency ?? "INR";
  const money = (value: number) => formatMoney(String(Math.round(value)), currency).replace(/\.00$/, "");
  const gain = (value: number) => (
    <span className={gainClass(String(value))}>
      {formatGain(String(Math.round(value)), currency).replace(/\.00$/, "")}
    </span>
  );
  const field = (key: keyof Numbers, name: string) => (
    <label key={key}>
      {name}
      <input
        type="number"
        min={0}
        step="any"
        value={numbers[key] || ""}
        onChange={(event) =>
          setNumbers((now) => ({ ...now, [key]: event.target.valueAsNumber || 0 }))
        }
      />
    </label>
  );
  return (
    <section className="card">
      <h2>Your monthly goal</h2>
      <p className="muted">
        What it would take, if later trades were like these. No setup earns the same sum every month.
      </p>
      <div className="fields goal-fields">
        {field("target", "Goal for a month")}
        <label>
          Worked out from
          <select
            value={run ?? ""}
            onChange={(event) => setRun(event.target.value ? Number(event.target.value) : null)}
          >
            <option value="">Your own numbers</option>
            {(tests.data ?? []).map((test) => (
              <option key={test.id} value={test.id}>
                Test {test.id}: {test.name}, {test.trades} trades
              </option>
            ))}
          </select>
        </label>
        {run === null && FIELDS.map(([key, name]) => field(key, name))}
        {field("risk_pct", "Risk on a trade, %")}
      </div>
      {goal.isError && <p className="bad-text">{goal.error.message}</p>}
      {found && usable && !goal.isError && (
        <>
          <p className="goal-answer">
            {found.times === null || found.capital === null ? (
              <>
                {found.average < -1
                  ? `These trades lose ${money(-found.average)} in an average month.`
                  : "On average, these trades earn nothing."}{" "}
                <strong>No size reaches the goal.</strong> A larger one only risks more.
              </>
            ) : (
              <>
                To average {money(target)} a month, trade{" "}
                <strong>{found.times.toFixed(1)} times this size</strong> with about{" "}
                <strong>{money(found.capital)}</strong> of capital.
              </>
            )}
          </p>
          <dl className="tiles">
            <div>
              <dt>Average month at this size</dt>
              <dd>{gain(found.average)}</dd>
            </div>
            <div>
              <dt>8 of 10 months are between</dt>
              <dd>
                {gain(found.low)} and {gain(found.high)}
              </dd>
            </div>
            <div>
              <dt>Months with a loss</dt>
              <dd>{found.losing_months_pct.toFixed(0)}%</dd>
            </div>
            <div>
              <dt>Months that reach the goal</dt>
              <dd>{found.reached_pct.toFixed(0)}%</dd>
            </div>
            <div>
              <dt>Years with a loss</dt>
              <dd>{found.losing_year_pct.toFixed(0)}%</dd>
            </div>
            {found.times !== null && (
              <div>
                <dt>1 year in 10 falls by more than</dt>
                <dd>{money(found.worst_fall)}</dd>
              </div>
            )}
          </dl>
        </>
      )}
      <p className="muted small">
        {run === null
          ? "The numbers above are only an example. "
          : `From ${found?.tested ?? 0} tested trades, drawn again at random. `}
        <Link to="/backtests">Test a strategy</Link> to use real ones. SEBI counted 87.7% of
        individuals in futures and options with a loss in 2025-26, and those who mainly bought options
        did worse than those who sold them.
      </p>
    </section>
  );
}
