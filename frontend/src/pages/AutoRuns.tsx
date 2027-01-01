import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Bot } from "lucide-react";
import type { ReactNode } from "react";
import { Link, useParams } from "react-router";

import {
  api,
  type AutoDay,
  type AutoLeg,
  type AutoRun,
  type Currency,
  type LabLive,
  type OiReason,
} from "../api";
import { formatDate, formatGain, formatMoney, formatTime, gainClass } from "../format";
import { Back, Empty, Loading, Title, TradingNav } from "../ui";
import { reasonName } from "./BacktestReport";
import { useAutoRuns } from "./Backtests";
import { sideName, useLives } from "./Lab";
import { clockOf } from "./OiCharts";
import { LiveTag, PaperTag } from "./Signals";

const DAY_STATE: Record<AutoDay["state"], string> = {
  entering: "Entering",
  open: "Open",
  leaving: "Closing",
  done: "Closed",
  skipped: "No trade",
};
const LEG_STATE: Record<AutoLeg["state"], string> = {
  opening: "Opening",
  open: "Open",
  closing: "Closing",
  closed: "Closed",
  failed: "Not opened",
};
const UNFINISHED: AutoDay["state"][] = ["entering", "open", "leaving"];

function Gain({ value, currency }: { value: string | number; currency: Currency }) {
  const text = String(value);
  return <span className={gainClass(text)}>{formatGain(text, currency)}</span>;
}

const price = (value: number | null) =>
  value === null
    ? "–"
    : value.toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const clock = (iso: string | null) =>
  iso
    ? new Date(iso).toLocaleTimeString("en-IN", {
        hour: "2-digit",
        minute: "2-digit",
        hour12: false,
        timeZone: "Asia/Kolkata",
      })
    : "–";

/** Its container takes a few seconds to notice a strategy that was just started. */
const isStarting = (run: AutoRun) => Date.now() - Date.parse(run.started_at) < 20_000;

/** What a strategy is doing, in a few words. */
function Status({ run }: { run: AutoRun }) {
  const open = run.today && UNFINISHED.includes(run.today.state);
  if (!run.is_on && !open) return <span className="muted">Stopped</span>;
  if (!run.is_running && isStarting(run)) return <>Starting…</>;
  if (!run.is_running) return <span className="bad-text">Not being watched</span>;
  if (open) return <>{run.is_on ? "Trade open" : "Stopping after this trade"}</>;
  if (run.enter_until)
    return (
      <>
        Waiting for a signal, {run.enter_at} to {run.enter_until}
      </>
    );
  if (run.days_before)
    return (
      <>
        Waiting for {run.enter_at}, {run.days_before} trading days before a monthly expiry
      </>
    );
  return <>Waiting for {run.enter_at}</>;
}

/** One strategy on one account, whichever way it was written. */
interface Row {
  key: string;
  to: string;
  name: string;
  what: string;
  account: string;
  isLive: boolean;
  isActive: boolean; // still takes trades, or holds one
  status: ReactNode;
  problem: string | null;
  since: string;
  open: string | null;
  trades: number;
  won: number;
  net: string;
  currency: Currency;
  promote: string | null; // where paper goes on to real money
}

const optionRow = (run: AutoRun): Row => {
  const open = run.today !== null && UNFINISHED.includes(run.today.state);
  return {
    key: `options-${run.id}`,
    to: `/trading/strategies/${run.id}`,
    name: run.name,
    what: `Options on ${run.underlying}`,
    account: run.account,
    isLive: run.is_live,
    isActive: run.is_on || open,
    status: <Status run={run} />,
    problem: run.problem,
    since: run.started_at,
    open: open && run.today ? run.today.net : null,
    trades: run.trades,
    won: run.won,
    net: run.net,
    currency: run.currency,
    promote: run.is_live ? null : `/backtests/${run.strategy_id}/start?mode=live`,
  };
};

const labRows = (live: LabLive): Row[] =>
  live.signal.accounts.map((account) => {
    const result = live.results.find((item) => item.account_id === account.account_id);
    const holds = live.signal.held.length > 0;
    return {
      key: `lab-${live.signal.id}-${account.account_id}`,
      to: `/lab/live/${live.signal.id}`,
      name: live.signal.name,
      what: `${live.symbol}, ${live.settings.timeframe} bars`,
      account: account.account,
      isLive: account.is_live,
      isActive: live.signal.is_on || holds,
      status: !live.signal.is_on ? (
        <span className="muted">{holds ? "Stopping after this trade" : "Stopped"}</span>
      ) : holds ? (
        sideName(live.held?.side ?? null)
      ) : (
        "Waiting for a signal"
      ),
      problem: live.problem,
      since: live.started_at,
      open: result && Number(result.open_net) ? result.open_net : null,
      trades: result?.trades ?? 0,
      won: result?.won ?? 0,
      net: result?.net ?? "0",
      currency: account.currency,
      promote: account.is_live
        ? null
        : live.test
          ? `/lab/${live.strategy_id}/trade?mode=live&run=${live.test.run_id}`
          : `/lab/live/${live.signal.id}`,
    };
  });

export function AutoRuns() {
  const runs = useAutoRuns();
  const lives = useLives();
  const problem = runs.error ?? lives.error;
  if (problem && !(runs.data && lives.data)) {
    return <p className="notice bad">Running strategies are unavailable. {problem.message}</p>;
  }
  if (!runs.data || !lives.data) return <Loading />;
  const rows = [...runs.data.map(optionRow), ...lives.data.flatMap(labRows)].sort((a, b) =>
    a.since < b.since ? 1 : -1,
  );
  const active = rows.filter((row) => row.isActive);
  const stopped = rows.filter((row) => !row.isActive);
  return (
    <>
      <div className="heading">
        <Title>Running strategies</Title>
        <TradingNav />
      </div>
      <p className="muted">
        These trade by themselves. Their orders pass the same risk checks and kill switch as yours.
        Strategies that follow a TradingView alert are under <Link to="/signals">TradingView</Link>.
      </p>
      {rows.length === 0 ? (
        <Empty
          icon={Bot}
          title="No strategy is running"
          actions={
            <>
              <Link to="/lab" className="button">
                Strategy lab
              </Link>
              <Link to="/backtests" className="button quiet">
                Option strategies
              </Link>
            </>
          }
        >
          Choose a strategy, then “Paper trade” to test it at live prices, or “Go live” for real
          money.
        </Empty>
      ) : (
        <>
          <section>
            <h2>Real money</h2>
            <Rows
              rows={active.filter((row) => row.isLive)}
              none="No strategy trades real money now."
            />
          </section>
          <section>
            <h2>Paper trading (forward tests)</h2>
            <Rows
              rows={active.filter((row) => !row.isLive)}
              none="No strategy is on paper now."
            />
          </section>
          {stopped.length > 0 && (
            <details>
              <summary>Stopped ({stopped.length})</summary>
              <div style={{ marginTop: "0.75rem" }}>
                <Rows rows={stopped} none="" />
              </div>
            </details>
          )}
        </>
      )}
    </>
  );
}

function Rows({ rows, none }: { rows: Row[]; none: string }) {
  if (rows.length === 0) return <p className="muted">{none}</p>;
  const promotes = rows.some((row) => row.promote);
  return (
    <div className="scroll">
      <table>
        <thead>
          <tr>
            <th>Strategy</th>
            <th>Account</th>
            <th>Now</th>
            <th className="number">Open trade</th>
            <th className="number">Closed trades</th>
            <th className="number">Gained</th>
            <th className="number">Result after charges</th>
            {promotes && <th aria-label="Next step" />}
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => (
            <tr key={row.key}>
              <td>
                <Link to={row.to}>{row.name}</Link>
                <div className="muted small">
                  {row.what}, since {formatTime(row.since)}
                </div>
              </td>
              <td>
                {row.account} {row.isLive ? <LiveTag /> : <PaperTag />}
              </td>
              <td>
                {row.status}
                {row.problem && <div className="bad-text small">{row.problem}</div>}
              </td>
              <td className="number">
                {row.open === null ? "–" : <Gain value={row.open} currency={row.currency} />}
              </td>
              <td className="number">{row.trades}</td>
              <td className="number">
                {row.trades ? `${((row.won / row.trades) * 100).toFixed(0)}%` : "–"}
              </td>
              <td className="number">
                {row.trades ? <Gain value={row.net} currency={row.currency} /> : "–"}
              </td>
              {promotes && (
                <td className="actions">
                  {row.promote && (
                    <Link className="button quiet" to={row.promote}>
                      Go live
                    </Link>
                  )}
                </td>
              )}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export function AutoRunPage() {
  const id = Number(useParams().id);
  const queryClient = useQueryClient();
  const run = useQuery({
    queryKey: ["autoruns", id],
    queryFn: () => api.autoRun(id),
    refetchInterval: 2_000,
  });
  const stop = useMutation({
    mutationFn: (close: boolean) => api.stopAutoRun(id, close),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["autoruns"] }),
  });
  if (run.isError && !run.data) {
    return (
      <p className="notice bad">
        This strategy is unavailable. {run.error.message}{" "}
        <Link to="/trading/strategies">See all running strategies</Link>
      </p>
    );
  }
  if (!run.data) return <Loading />;
  const { days, currency } = run.data;
  const open = days.filter((day) => UNFINISHED.includes(day.state));
  const past = days.filter((day) => !UNFINISHED.includes(day.state));
  return (
    <>
      {run.data.signal_id ? (
        <Back to={`/signals/${run.data.signal_id}`}>The TradingView signal</Back>
      ) : (
        <Back to="/trading/strategies">Running strategies</Back>
      )}
      <Title>{run.data.name}</Title>
      <p className="muted">
        {run.data.is_live ? <LiveTag /> : <PaperTag />} On {run.data.account} since {formatTime(run.data.started_at)}. Each trade may lose at most{" "}
        {formatMoney(run.data.max_loss, currency)}.{" "}
        <Link to={`/backtests/${run.data.strategy_id}`}>See its rules and tests</Link>
      </p>
      {(run.data.is_on || open.length > 0) && !run.data.is_running && !isStarting(run.data) && (
        <p className="notice bad">
          Nothing is watching this strategy, so its stops and exits are not followed. Check that the
          strategy-runner container is running.
        </p>
      )}
      {run.data.problem && <p className="notice bad">Held up: {run.data.problem}.</p>}
      {run.data.is_on && run.data.is_outdated && (
        <p className="notice">
          The strategy was edited after this was started. This still uses the old rules. To use the
          new ones, stop it and start it again.
        </p>
      )}
      <p>
        <strong>
          <Status run={run.data} />
        </strong>
      </p>
      <div className="row" style={{ margin: "0.75rem 0" }}>
        {run.data.is_on && (
          <button className="quiet" disabled={stop.isPending} onClick={() => stop.mutate(false)}>
            Stop
          </button>
        )}
        {open.length > 0 && (
          <button
            className="quiet"
            disabled={stop.isPending}
            onClick={() => {
              if (window.confirm("Close the open trade at market prices and stop this strategy?"))
                stop.mutate(true);
            }}
          >
            Stop and close the open trade
          </button>
        )}
        {!run.data.is_live && !run.data.signal_id && (
          <Link
            className="button quiet"
            to={`/backtests/${run.data.strategy_id}/start?mode=live`}
          >
            Go live with real money
          </Link>
        )}
      </div>
      {run.data.is_on && open.length > 0 && (
        <p className="muted small">
          “Stop” takes no new trades. The open one goes on by its rules until it ends.
        </p>
      )}
      {stop.error && <p className="bad-text">That did not work. {stop.error.message}</p>}

      {open.map((day) => (
        <OpenTrade key={day.id} day={day} currency={currency} />
      ))}
      <Comparison days={past} currency={currency} slippage={run.data.slippage_pct} />
      <section style={{ marginTop: "1.5rem" }}>
        <h2>Days</h2>
        {past.length === 0 ? (
          <p className="muted">None have ended yet.</p>
        ) : (
          past.map((day) => <PastDay key={day.id} day={day} currency={currency} />)
        )}
      </section>
    </>
  );
}

function OpenTrade({ day, currency }: { day: AutoDay; currency: Currency }) {
  return (
    <section style={{ marginTop: "1.5rem" }}>
      <h2>
        {DAY_STATE[day.state]} trade: <Gain value={day.net} currency={currency} />
      </h2>
      <p className="muted">
        {day.entered_at ? `Entered at ${clock(day.entered_at)}. ` : ""}
        {day.ends_at ? `Ends by ${formatTime(day.ends_at)}. ` : ""}
        {day.stop !== null ? `Stops at a loss of ${formatMoney(String(day.stop), currency)}. ` : ""}
        {day.target !== null ? `Target ${formatMoney(String(day.target), currency)}. ` : ""}
        Charges so far {formatMoney(day.fees, currency)}.
      </p>
      <Legs legs={day.legs} currency={currency} />
    </section>
  );
}

function Legs({ legs, currency }: { legs: AutoLeg[]; currency: Currency }) {
  return (
    <div className="scroll">
      <table>
        <thead>
          <tr>
            <th>Option</th>
            <th>Side</th>
            <th className="number">Lots</th>
            <th className="number">Opened at</th>
            <th className="number">Now, or closed at</th>
            <th className="number">Stop</th>
            <th className="number">Target</th>
            <th className="number">Result</th>
            <th>State</th>
          </tr>
        </thead>
        <tbody>
          {legs.map((leg, index) => (
            <tr key={index}>
              <td className="time">{leg.symbol}</td>
              <td>{leg.side === "buy" ? "Bought" : "Sold"}</td>
              <td className="number">{leg.lots}</td>
              <td className="number">{price(leg.opened_price)}</td>
              <td className="number">{price(leg.closed_price ?? leg.last)}</td>
              <td className="number">{price(leg.stop)}</td>
              <td className="number">{price(leg.target)}</td>
              <td className="number">
                <Gain value={leg.net} currency={currency} />
              </td>
              <td>
                {leg.reason ?? LEG_STATE[leg.state]}
                {leg.waits && ", to be opened again"}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

const contracts = (legs: { kind: string; strike: number; expiry: string; side: string }[]) =>
  legs
    .map((leg) => `${leg.side} ${leg.kind} ${leg.strike} ${leg.expiry}`)
    .sort()
    .join();

/** Did both open the same contracts, equally often? */
function agrees(day: AutoDay) {
  if (day.comparison?.status !== "traded" || day.state !== "done") return false;
  return contracts(day.legs) === contracts(day.comparison.legs);
}

function Comparison({
  days,
  currency,
  slippage,
}: {
  days: AutoDay[];
  currency: Currency;
  slippage: number;
}) {
  const both = days.filter((day) => day.state === "done" && day.comparison?.status === "traded");
  if (both.length === 0) return null;
  const paper = both.reduce((sum, day) => sum + Number(day.net), 0);
  const test = both.reduce(
    (sum, day) => sum + (day.comparison?.status === "traded" ? day.comparison.net : 0),
    0,
  );
  const same = both.filter(agrees).length;
  return (
    <section style={{ marginTop: "1.5rem" }}>
      <h2>Trades against backtest</h2>
      <div className="grid">
        <div className="card">
          <div className="muted small">
            Traded, {both.length === 1 ? "1 day" : `${both.length} days`}
          </div>
          <div className="figure">
            <Gain value={paper} currency={currency} />
          </div>
        </div>
        <div className="card">
          <div className="muted small">Backtest of the same days</div>
          <div className="figure">
            <Gain value={test} currency={currency} />
          </div>
        </div>
        <div className="card">
          <div className="muted small">Days with the same contracts</div>
          <div className="figure">
            {same} of {both.length}
          </div>
        </div>
      </div>
      <p className="muted small">
        Prices are checked about once a second when trading. The backtest uses one-minute prices and assumes {slippage}% slippage. Small differences are normal. Different contracts
        or many different exits are worth a look.
      </p>
    </section>
  );
}

/** The open interest behind a trade */
function Why({ signal }: { signal: OiReason }) {
  const agree = signal.parts.filter((part) => part.points * signal.score > 0);
  return (
    <p className="small">
      Open interest pointed {signal.direction} at {clockOf(signal.minute)}, score{" "}
      {Math.abs(signal.score)}. {agree.map((part) => `${part.name}: ${part.text}`).join(". ")}.
    </p>
  );
}

function PastDay({ day, currency }: { day: AutoDay; currency: Currency }) {
  const test = day.comparison;
  return (
    <details className="card" style={{ marginBottom: "0.75rem" }}>
      <summary>
        {formatDate(day.day)}:{" "}
        {day.state === "skipped" ? (
          "no trade"
        ) : (
          <>
            <Gain value={day.net} currency={currency} />, {(day.reason ?? "").toLowerCase()}
          </>
        )}
        {test?.status === "traded" && (
          <>
            . Backtest <Gain value={test.net} currency={currency} />
            {day.state === "done" && !agrees(day) && ", different contracts"}
          </>
        )}
      </summary>
      {day.state === "skipped" && <p>{day.reason}.</p>}
      {day.signal && <Why signal={day.signal} />}
      {day.legs.some((leg) => leg.opened_at) && (
        <>
          <p className="muted small">
            Traded {clock(day.entered_at)} to {clock(day.exited_at)}. Charges{" "}
            {formatMoney(day.fees, currency)}, lowest point{" "}
            {formatGain(String(day.worst), currency)}.
          </p>
          <Legs legs={day.legs.filter((leg) => leg.opened_at)} currency={currency} />
        </>
      )}
      {test === null ? (
        <p className="muted small">The backtest of this day is added after midnight.</p>
      ) : test.status === "traded" ? (
        <>
          <p className="muted small" style={{ marginTop: "1rem" }}>
            In the backtest, {clock(test.entered_at)} to {clock(test.exited_at)}. Charges{" "}
            {formatMoney(String(test.fees), currency)}, slippage{" "}
            {formatMoney(String(test.slippage), currency)}.
          </p>
          <div className="scroll">
            <table>
              <thead>
                <tr>
                  <th>Option</th>
                  <th>Side</th>
                  <th className="number">Opened at</th>
                  <th className="number">Closed at</th>
                  <th className="number">Result</th>
                  <th>Closed by</th>
                </tr>
              </thead>
              <tbody>
                {test.legs.map((leg, index) => (
                  <tr key={index}>
                    <td>
                      {leg.strike} {leg.kind}, {formatDate(leg.expiry)}
                    </td>
                    <td>{leg.side === "buy" ? "Bought" : "Sold"}</td>
                    <td className="number">{price(leg.opened_price)}</td>
                    <td className="number">{price(leg.closed_price)}</td>
                    <td className="number">
                      <Gain value={leg.net} currency={currency} />
                    </td>
                    <td>{reasonName(leg.reason)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </>
      ) : (
        <p className="muted small">
          {test.status === "failed"
            ? "The backtest of this day failed: "
            : "The backtest did not trade either: "}
          {test.reason}.
        </p>
      )}
    </details>
  );
}
