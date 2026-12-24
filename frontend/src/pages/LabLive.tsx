import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useNavigate, useParams } from "react-router";

import { api, type LabLive } from "../api";
import { formatChange, formatGain, formatPrice, formatTime, gainClass } from "../format";
import { Back, Loading, Title } from "../ui";
import { percent } from "./BacktestReport";
import { currencyOf, resultsOf, sideName } from "./Lab";
import { clockOf } from "./LabForm";
import { valuesText } from "./LabRun";
import { useQuickTest } from "./LabTrade";
import { Held, LiveTag, Log, PaperTag, Settings } from "./Signals";

/** What it made since it was started, beside what the backtest promised. */
function Results({ row }: { row: LabLive }) {
  const currency = currencyOf(row);
  const { test } = row;
  return (
    <section>
      <h2>Results since {formatTime(row.started_at)}</h2>
      <div className="scroll">
        <table>
          <thead>
            <tr>
              <th>Account</th>
              <th className="number">Closed trades</th>
              <th className="number">Gained</th>
              <th className="number">Charges</th>
              <th className="number">Open now</th>
              <th className="number">Result after charges</th>
            </tr>
          </thead>
          <tbody>
            {resultsOf(row).map((item) => (
              <tr key={item.account.account_id}>
                <td>
                  {item.account.account} {item.account.is_live ? <LiveTag /> : <PaperTag />}
                </td>
                <td className="number">{item.trades}</td>
                <td className="number">
                  {item.trades ? percent((item.won / item.trades) * 100, 0) : "–"}
                </td>
                <td className="number">{formatGain(String(-Number(item.fees)), currency)}</td>
                <td className={`number ${gainClass(item.open_net)}`}>
                  {Number(item.open_net) ? formatGain(item.open_net, currency) : "–"}
                </td>
                <td className={`number ${gainClass(item.net)}`}>
                  {formatGain(item.net, currency)}
                </td>
              </tr>
            ))}
          </tbody>
          {test && (
            <tfoot>
              <tr>
                <td>
                  <Link to={`/lab/runs/${test.run_id}`}>Its backtest</Link>
                </td>
                <td className="number">{test.trades}</td>
                <td className="number">{percent(test.win_rate, 0)}</td>
                <td />
                <td />
                <td className="number">
                  {test.return_pct === null ? "–" : formatChange(test.return_pct)}
                </td>
              </tr>
            </tfoot>
          )}
        </table>
      </div>
      {test && (
        <p className="muted small">
          The share of trades that gained should come close to the backtest once there are enough of
          them. If it stays far below, do not trust the backtest.
        </p>
      )}
    </section>
  );
}

/** From paper to real money, with the same version and settings. */
function Promote({ row }: { row: LabLive }) {
  const quick = useQuickTest(row.version_id, row.settings);
  return (
    <section className="card">
      <h2>Ready for real money?</h2>
      {row.test ? (
        <>
          <p>
            Start it on a broker account with the same version and settings. This one keeps running
            on paper, so that you can compare them.
          </p>
          <p className="row" style={{ marginTop: "0.75rem" }}>
            <Link
              className="button"
              to={`/lab/${row.strategy_id}/trade?mode=live&run=${row.test.run_id}`}
            >
              Go live with these settings
            </Link>
          </p>
        </>
      ) : (
        <>
          <p>
            Real money needs a finished backtest of exactly these settings, and there is none yet.
          </p>
          <p className="row" style={{ marginTop: "0.75rem" }}>
            <button disabled={quick.isPending} onClick={() => quick.mutate()}>
              Backtest the last year
            </button>
          </p>
          {quick.isError && <p className="bad-text">Not started. {quick.error.message}</p>}
        </>
      )}
    </section>
  );
}

export function LabLivePage() {
  const id = Number(useParams().id);
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const live = useQuery({
    queryKey: ["lab-live", "all"],
    queryFn: () => api.labLive(),
    refetchInterval: 2_000,
  });
  const signal = useQuery({
    queryKey: ["signals", id],
    queryFn: () => api.signal(id),
    refetchInterval: 2_000,
  });
  const change = useMutation({
    mutationFn: ({ isOn, close }: { isOn: boolean; close: boolean }) =>
      api.switchSignal(id, isOn, close),
    onSuccess: () => queryClient.invalidateQueries(),
  });
  const remove = useMutation({
    mutationFn: () => api.removeSignal(id),
    onSuccess: () => navigate("/lab"),
  });
  const row = live.data?.find((item) => item.signal.id === id);
  const problem = live.error ?? signal.error;
  if (!row || !signal.data) {
    if (problem || live.data) {
      return (
        <p className="notice bad">
          This is unavailable. {problem?.message} <Link to="/lab">See all strategies</Link>
        </p>
      );
    }
    return <Loading />;
  }
  const isLive = signal.data.accounts.some((item) => item.is_live);
  const busy = change.isPending || remove.isPending;
  const holds = signal.data.held.length > 0;
  const { settings } = row;
  return (
    <>
      <Back to={`/lab/${row.strategy_id}`}>The strategy and its tests</Back>
      <div className="heading">
        <Title>
          {signal.data.name} {isLive ? <LiveTag /> : <PaperTag />}
        </Title>
        <span className={`tag ${signal.data.is_on ? "good" : ""}`}>
          {signal.data.is_on ? "On" : "Off"}
        </span>
      </div>
      <div className="row" style={{ marginBottom: "0.75rem" }}>
        <button
          className="quiet"
          disabled={busy}
          onClick={() => change.mutate({ isOn: !signal.data.is_on, close: false })}
        >
          {signal.data.is_on ? "Switch off" : "Switch on"}
        </button>
        {holds ? (
          <button
            className="quiet"
            disabled={busy}
            onClick={() => {
              if (window.confirm("Close everything it holds, and switch it off?"))
                change.mutate({ isOn: false, close: true });
            }}
          >
            Close and switch off
          </button>
        ) : (
          <button
            className="quiet"
            disabled={busy}
            onClick={() => {
              if (window.confirm(`Stop trading ${signal.data.name} and remove it from this list?`))
                remove.mutate();
            }}
          >
            Remove
          </button>
        )}
      </div>
      {(change.error ?? remove.error) && (
        <p className="bad-text">That did not work. {(change.error ?? remove.error)?.message}</p>
      )}
      {row.problem && <p className="notice bad">{row.problem}</p>}
      {!signal.data.is_on && (
        <p className="notice">
          Switched off: it opens nothing new. If it holds a trade, that trade is still followed to
          its end.
        </p>
      )}
      <Results row={row} />
      <section>
        <h2>What it does now</h2>
        <dl>
          <dt>Follows</dt>
          <dd>
            {row.symbol}, {settings.timeframe} bars, version {row.version}
          </dd>
          <dt>Inputs</dt>
          <dd>{valuesText(settings.values, []) || "None"}</dd>
          <dt>The strategy wants</dt>
          <dd>
            {sideName(row.wants)}
            {row.wants !== null && !row.held && row.wants !== 0 && (
              <span className="muted"> · waiting for its next new signal before it enters</span>
            )}
          </dd>
          <dt>Last bar it looked at</dt>
          <dd>{row.last_bar ? `Ended ${formatTime(row.last_bar)}` : "None yet"}</dd>
          {row.held && (
            <>
              <dt>Entered</dt>
              <dd>
                {sideName(row.held.side)} near {formatPrice(row.held.price.toFixed(2))},{" "}
                {formatTime(row.held.since)}
              </dd>
            </>
          )}
          {row.waiting && signal.data.is_on && (
            <>
              <dt>Waiting to enter</dt>
              <dd>
                {[
                  row.waiting.long_at && `long at ${formatPrice(row.waiting.long_at.toFixed(2))}`,
                  row.waiting.short_at &&
                    `short at ${formatPrice(row.waiting.short_at.toFixed(2))}`,
                ]
                  .filter(Boolean)
                  .join(", or ")}
                <span className="muted"> · until this bar ends</span>
              </dd>
            </>
          )}
          {settings.close_at !== null && (
            <>
              <dt>Closes daily at</dt>
              <dd>{clockOf(settings.close_at)} IST</dd>
            </>
          )}
        </dl>
      </section>
      {!isLive && <Promote row={row} />}
      <Settings signal={signal.data} who="Strategy" />
      <Held signal={signal.data} />
      <Log signal={signal.data} title="What it asked for" />
    </>
  );
}
