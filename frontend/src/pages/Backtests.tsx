import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { Link } from "react-router";

import { api, type AutoRun, type BacktestOptions, type BacktestRun } from "../api";
import { formatDate, formatGain, formatMoney, gainClass } from "../format";
import { Loading, Title } from "../ui";
import { TradeLinks } from "./Deploy";
import { LiveTag, PaperTag } from "./Signals";

export const useBacktestOptions = () =>
  useQuery({ queryKey: ["backtest-options"], queryFn: api.backtestOptions, staleTime: 60_000 });

export const useAutoRuns = () =>
  useQuery({ queryKey: ["autoruns"], queryFn: api.autoRuns, refetchInterval: 3_000 });

function Trading({ runs }: { runs: AutoRun[] }) {
  if (runs.length === 0) return <span className="muted">No</span>;
  return (
    <Link to={runs.length === 1 ? `/trading/strategies/${runs[0]?.id}` : "/trading/strategies"}>
      {runs.some((run) => run.is_live) && <LiveTag />}{" "}
      {runs.some((run) => !run.is_live) && <PaperTag />}
    </Link>
  );
}

export const RUN_STATUS: Record<BacktestRun["status"], string> = {
  waiting: "Waiting",
  running: "Running",
  done: "Done",
  failed: "Failed",
  cancelled: "Cancelled",
};

export function Backtests() {
  const options = useBacktestOptions();
  const saved = useQuery({
    queryKey: ["strategies"],
    queryFn: api.strategies,
    refetchInterval: 5_000,
  });
  const autoRuns = useAutoRuns();
  const running = (id: number) =>
    (autoRuns.data ?? []).filter((run) => run.strategy_id === id && run.is_on);
  const problem = options.error ?? saved.error;
  if (problem && !(options.data && saved.data)) {
    return <p className="notice bad">Backtests are unavailable. {problem.message}</p>;
  }
  if (!options.data || !saved.data) return <Loading />;
  const currency = (key: string) =>
    options.data.underlyings.find((item) => item.key === key)?.currency ?? "USD";
  return (
    <>
      <Title>Backtests</Title>
      <p className="muted">
        Replays an option strategy on past prices, minute by minute, with charges and slippage. When
        a result convinces you, paper trade the strategy at live prices, then go live.
      </p>
      <section style={{ marginTop: "1.5rem" }}>
        <h2>My strategies</h2>
        {saved.data.length === 0 ? (
          <p className="muted">None yet. Start with an example below.</p>
        ) : (
          <div className="scroll">
            <table>
              <thead>
                <tr>
                  <th>Strategy</th>
                  <th>On</th>
                  <th>Last test</th>
                  <th className="number">Trades</th>
                  <th className="number">Result after costs</th>
                  <th className="number">Deepest fall</th>
                  <th className="number">Won</th>
                  <th>Trading</th>
                  <th className="actions">Put it to work</th>
                </tr>
              </thead>
              <tbody>
                {saved.data.map((item) => {
                  const run = item.last_run;
                  const summary = run?.summary;
                  const money = currency(item.definition.underlying);
                  return (
                    <tr key={item.id}>
                      <td>
                        <Link to={`/backtests/${item.id}`}>{item.name}</Link>
                      </td>
                      <td>{item.definition.underlying}</td>
                      <td>
                        {run ? (
                          <Link to={`/backtests/runs/${run.id}`}>
                            {run.status === "done"
                              ? `${formatDate(run.period.first_day)} to ${formatDate(run.period.last_day)}`
                              : RUN_STATUS[run.status]}
                          </Link>
                        ) : (
                          <span className="muted">Not tested</span>
                        )}
                      </td>
                      <td className="number">{summary?.trades ?? "–"}</td>
                      <td className={`number ${summary ? gainClass(String(summary.net)) : ""}`}>
                        {summary ? formatGain(String(summary.net), money) : "–"}
                      </td>
                      <td className="number">
                        {summary ? formatMoney(String(summary.max_drawdown), money) : "–"}
                      </td>
                      <td className="number">
                        {summary?.win_rate == null ? "–" : `${summary.win_rate.toFixed(0)}%`}
                      </td>
                      <td>
                        <Trading runs={running(item.id)} />
                      </td>
                      <td className="actions">
                        <TradeLinks
                          small
                          to={(mode) => `/backtests/${item.id}/start?mode=${mode}`}
                        />
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>
      <Templates options={options.data} />
    </>
  );
}

function Templates({ options }: { options: BacktestOptions }) {
  const [key, setKey] = useState(options.underlyings[0]?.key ?? "");
  const chosen = options.underlyings.find((item) => item.key === key);
  return (
    <section>
      <div className="heading">
        <h2>Start a new one</h2>
        <label>
          On{" "}
          <select value={key} onChange={(event) => setKey(event.target.value)}>
            {options.underlyings.map((item) => (
              <option key={item.key}>{item.key}</option>
            ))}
          </select>
        </label>
      </div>
      <PriceSource options={options} underlying={key} />
      <div className="grid">
        {chosen?.templates.map((template, index) => (
          <article key={template.name} className="card choice">
            <h3>
              <Link to={`/backtests/new?on=${key}&template=${index}`}>{template.name}</Link>
            </h3>
            <p className="muted small">{template.about}</p>
          </article>
        ))}
        <article className="card choice">
          <h3>
            <Link to={`/backtests/new?on=${key}`}>Your own</Link>
          </h3>
          <p className="muted small">Begin with one leg and add up to eight.</p>
        </article>
      </div>
    </section>
  );
}

/** Where the prices of an underlying come from, and what is still needed to get them. */
export function PriceSource({
  options,
  underlying,
}: {
  options: BacktestOptions;
  underlying: string;
}) {
  const chosen = options.underlyings.find((item) => item.key === underlying);
  if (!chosen) return null;
  if (chosen.market === "crypto") {
    return (
      <p className="muted">
        Uses Delta Exchange&apos;s own past prices, from {formatDate(chosen.first_day)}. No login is
        needed.
      </p>
    );
  }
  if (options.fyers === "none") {
    return (
      <p className="notice">
        Indian prices come from Fyers. <Link to="/market-data">Connect Fyers</Link> before you run a
        test. Past option prices need its Prime plan in practice.
      </p>
    );
  }
  return options.fyers === "prime" ? (
    <p className="muted">Uses past prices from your Fyers login.</p>
  ) : (
    <p className="notice">
      Fyers&apos; Standard plan allows about 10 past option prices a day, which is enough for only a
      few days of testing. What is downloaded is kept, but longer tests need Prime.
    </p>
  );
}
