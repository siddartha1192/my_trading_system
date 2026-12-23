import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Bot } from "lucide-react";
import { Link, useParams } from "react-router";

import { api, type AutoDay, type AutoLeg, type AutoRun, type Currency } from "../api";
import { formatDate, formatGain, formatMoney, formatTime, gainClass } from "../format";
import { Back, Empty, Loading, Title, TradingNav } from "../ui";
import { reasonName } from "./BacktestReport";
import { LiveTag } from "./Signals";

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

/** What a strategy is doing, in a few words. */
function Status({ run }: { run: AutoRun }) {
  const open = run.today && UNFINISHED.includes(run.today.state);
  if (!run.is_on && !open) return <span className="muted">Stopped</span>;
  if (!run.is_running) return <span className="bad-text">Not being watched</span>;
  if (open) return <>{run.is_on ? "Trade open" : "Stopping after this trade"}</>;
  return <>Waiting for {run.enter_at}</>;
}

export function AutoRuns() {
  const runs = useQuery({ queryKey: ["autoruns"], queryFn: api.autoRuns, refetchInterval: 3_000 });
  if (runs.isError && !runs.data) {
    return <p className="notice bad">Running strategies are unavailable. {runs.error.message}</p>;
  }
  if (!runs.data) return <Loading />;
  return (
    <>
      <div className="heading">
        <Title>Running strategies</Title>
        <TradingNav />
      </div>
      <p className="muted">
        These trade by themselves. Their orders pass the same risk checks and kill switch as yours.
        Strategies that a TradingView alert started are shown with{" "}
        <Link to="/signals">their signal</Link>.
      </p>
      {runs.data.length === 0 ? (
        <Empty
          icon={Bot}
          title="No strategy is running"
          actions={
            <Link to="/backtests" className="button">
              Choose a strategy
            </Link>
          }
        >
          Open a saved strategy under Backtests and choose “Run it by itself”.
        </Empty>
      ) : (
        <div className="scroll">
          <table>
            <thead>
              <tr>
                <th>Strategy</th>
                <th>Account</th>
                <th>Now</th>
                <th className="number">Latest trade</th>
                <th className="number">Closed trades</th>
                <th className="number">Result after charges</th>
              </tr>
            </thead>
            <tbody>
              {runs.data.map((run) => (
                <tr key={run.id}>
                  <td>
                    <Link to={`/trading/strategies/${run.id}`}>{run.name}</Link>
                  </td>
                  <td>
                    {run.account} {run.is_live && <LiveTag />}
                  </td>
                  <td>
                    <Status run={run} />
                    {run.problem && <div className="bad-text small">{run.problem}</div>}
                  </td>
                  <td className="number">
                    {run.today && run.today.state !== "skipped" ? (
                      <Gain value={run.today.net} currency={run.currency} />
                    ) : run.today ? (
                      <span className="muted">No trade</span>
                    ) : (
                      "–"
                    )}
                  </td>
                  <td className="number">{run.trades}</td>
                  <td className="number">
                    {run.trades ? <Gain value={run.net} currency={run.currency} /> : "–"}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </>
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
        {run.data.is_live && <LiveTag />} On {run.data.account} since {formatTime(run.data.started_at)}. Each trade may lose at most{" "}
        {formatMoney(run.data.max_loss, currency)}.{" "}
        <Link to={`/backtests/${run.data.strategy_id}`}>See its rules and tests</Link>
      </p>
      {(run.data.is_on || open.length > 0) && !run.data.is_running && (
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
