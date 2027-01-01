import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { type LucideIcon, Scale, Target, TrendingDown, Wallet } from "lucide-react";
import { type ReactNode, useState } from "react";
import { Link, useNavigate, useParams } from "react-router";

import {
  api,
  type BacktestReport as Report,
  type Currency,
  type FullBacktestRun,
  type ResultGroup,
  type RobustnessReport,
} from "../api";
import {
  formatCount,
  formatDate,
  formatGain,
  formatMoney,
  formatPrice,
  formatShort,
  formatPastTime,
  gainClass,
  monthName,
  WEEKDAYS,
} from "../format";
import { Back, Badge, type Hue, Loading, Title } from "../ui";
import { Ask } from "./Copilot";
import { GainBar, LineChart } from "./charts";
import { TradeLinks } from "./Deploy";

const REASONS: Record<string, string> = {
  time: "Exit time",
  expiry: "Expiry",
  stop: "Leg stop",
  target: "Leg target",
  "overall stop": "Overall stop",
  "overall target": "Overall target",
};
const PAGE = 50;
export const reasonName = (reason: string) => REASONS[reason] ?? reason;

export const money = (value: number | null, currency: Currency) =>
  value === null ? "–" : formatMoney(String(value), currency);
export const percent = (value: number | null, digits = 1) =>
  value === null ? "–" : `${value.toFixed(digits)}%`;
export const ratio = (value: number | null) => (value === null ? "–" : value.toFixed(2));

export function Gain({ value, currency }: { value: number | null; currency: Currency }) {
  if (value === null) return <>–</>;
  return <span className={gainClass(String(value))}>{formatGain(String(value), currency)}</span>;
}

export function BacktestReport() {
  const id = Number(useParams().id);
  const run = useQuery({
    queryKey: ["backtest", id],
    queryFn: () => api.backtest(id),
    refetchInterval: (query) =>
      ["waiting", "running"].includes(query.state.data?.status ?? "") ? 1_000 : false,
  });
  if (run.isError && !run.data) {
    return (
      <p className="notice bad">
        This test is unavailable. {run.error.message}{" "}
        <Link to="/backtests">See all strategies</Link>
      </p>
    );
  }
  if (!run.data) return <Loading />;
  const { definition, period } = run.data;
  return (
    <>
      <Back to={`/backtests/${run.data.strategy_id}`}>{run.data.strategy_name}</Back>
      <Title>{run.data.kind === "test" ? "Backtest" : "Nearby settings"}</Title>
      <p className="muted">
        {definition.underlying}, {formatDate(period.first_day)} to {formatDate(period.last_day)},
        slippage {period.slippage_pct}% per order
      </p>
      {run.data.status === "done" && (
        <p className="row" style={{ alignItems: "center" }}>
          <TradeLinks
            to={(mode) => `/backtests/${run.data.strategy_id}/start?mode=${mode}`}
          />
          <Ask
            text={`Explain test ${run.data.id} (options) of ${run.data.strategy_name}. Can I trust it, and what should I test next?`}
          >
            Explain this test
          </Ask>
        </p>
      )}
      {run.data.status !== "done" ? (
        <Unfinished run={run.data} />
      ) : run.data.kind === "test" ? (
        <TestReport run={run.data} report={run.data.result as Report} />
      ) : (
        <Robustness report={run.data.result as RobustnessReport} />
      )}
    </>
  );
}

function Unfinished({ run }: { run: FullBacktestRun }) {
  const [openedAt] = useState(Date.now);
  const cancel = useMutation({ mutationFn: () => api.cancelBacktest(run.id) });
  if (run.status === "failed") return <p className="notice bad">{run.error}</p>;
  if (run.status === "cancelled") return <p className="notice">This test was cancelled.</p>;
  return (
    <div className="card">
      <p>
        {run.status === "running"
          ? `${run.progress}%. ${run.doing ?? ""}`
          : Date.now() - openedAt > 30_000
            ? "Still waiting. Another test may be running. If not, check the backtester container."
            : "Waiting to start…"}
      </p>
      <progress max={100} value={run.progress} aria-label="Progress" />
      <div className="row" style={{ marginTop: "0.75rem" }}>
        <button
          className="quiet"
          onClick={() => cancel.mutate()}
          disabled={cancel.isPending || cancel.isSuccess}
        >
          {cancel.isSuccess ? "Stopping…" : "Cancel"}
        </button>
        {cancel.isError && <span className="bad-text">{cancel.error.message}</span>}
      </div>
    </div>
  );
}

export function Tile({
  label,
  children,
  note,
  icon,
  hue,
}: {
  label: string;
  children: ReactNode;
  note?: ReactNode;
  icon: LucideIcon;
  hue: Hue;
}) {
  return (
    <article className={`card tile hue-${hue}`}>
      <h3 className="muted">{label}</h3>
      <Badge icon={icon} />
      <div className="figure">{children}</div>
      {note && <div className="note muted small">{note}</div>}
    </article>
  );
}

function TestReport({ run, report }: { run: FullBacktestRun; report: Report }) {
  const { summary, currency, drawdown } = report;
  if (summary.trades === 0) {
    return (
      <>
        <p className="notice">
          No trades. {quietDays(report)}
          {report.skipped_count > 0 && "Every day that fits the rules was left out:"}
        </p>
        <Skipped report={report} />
      </>
    );
  }
  return (
    <>
      {report.warnings.length > 0 && (
        <section className="notice warnings" aria-label="Warnings">
          <strong>Before you trust this result</strong>
          <ul>
            {report.warnings.map((text) => (
              <li key={text}>{text}</li>
            ))}
          </ul>
        </section>
      )}
      <section className="grid" aria-label="Summary">
        <Tile icon={Wallet} hue="indigo"
          label="Result after costs"
          note={`${percent(summary.return_pct)} of ${money(report.capital, currency)}`}
        >
          <Gain value={summary.net} currency={currency} />
        </Tile>
        <Tile icon={TrendingDown} hue="amber"
          label="Deepest fall"
          note={
            drawdown.recovered
              ? `${percent(summary.max_drawdown_pct)}, recovered`
              : `${percent(summary.max_drawdown_pct)}, not recovered yet`
          }
        >
          {money(summary.max_drawdown, currency)}
        </Tile>
        <Tile icon={Target} hue="teal" label="Trades that gained" note={`${formatCount(summary.trades)} trades`}>
          {percent(summary.win_rate, 0)}
        </Tile>
        <Tile icon={Scale} hue="violet"
          label="Average trade"
          note={`${money(summary.average_win, currency)} when it gained, ${money(summary.average_loss, currency)} when it lost`}
        >
          <Gain value={summary.average} currency={currency} />
        </Tile>
      </section>
      <Curve report={report} />
      <section>
        <h2>Costs</h2>
        <dl>
          <dt>At market prices, without costs</dt>
          <dd>
            <Gain value={summary.gross} currency={currency} />
          </dd>
          <dt>Slippage</dt>
          <dd>{money(-summary.slippage, currency)}</dd>
          <dt>Brokerage, fees and taxes</dt>
          <dd>{money(-summary.fees, currency)}</dd>
          <dt>After costs</dt>
          <dd>
            <Gain value={summary.net} currency={currency} />
          </dd>
          <dt>If slippage were twice as high</dt>
          <dd>
            <Gain value={summary.net_if_slippage_doubled} currency={currency} />
          </dd>
        </dl>
      </section>
      <section>
        <h2>Risk and return</h2>
        <dl>
          <dt>A year, on the capital</dt>
          <dd>{summary.yearly_pct === null ? "Too short to say" : percent(summary.yearly_pct)}</dd>
          <dt>A year, on the highest margin</dt>
          <dd>
            {summary.yearly_on_margin_pct === null
              ? "Too short to say"
              : percent(summary.yearly_on_margin_pct)}
          </dd>
          <dt>Highest margin, estimated</dt>
          <dd>{money(summary.highest_margin, currency)}</dd>
          <dt>Best and worst trade</dt>
          <dd>
            <Gain value={summary.best} currency={currency} />,{" "}
            <Gain value={summary.worst} currency={currency} />
          </dd>
          <dt>Losses in a row, at most</dt>
          <dd>{summary.losing_streak}</dd>
          <dt>Profit factor (gains divided by losses)</dt>
          <dd>{ratio(summary.profit_factor)}</dd>
          <dt>Sharpe, Sortino, Calmar</dt>
          <dd>
            {ratio(summary.sharpe)}, {ratio(summary.sortino)}, {ratio(summary.calmar)}
          </dd>
        </dl>
      </section>
      <Luck run={run} report={report} />
      <Months report={report} />
      <div className="split">
        <Groups
          title="By weekday"
          first="Entered on"
          groups={report.weekdays}
          name={(group) => WEEKDAYS[Number(group.name)] ?? ""}
          currency={currency}
        />
        <Groups
          title="By way out"
          first="Closed by"
          groups={report.reasons}
          name={(group) => reasonName(String(group.name))}
          currency={currency}
        />
      </div>
      {report.days_to_expiry.length > 1 && (
        <Groups
          title="By days to expiry"
          first="Days left at entry"
          groups={report.days_to_expiry}
          name={(group) => String(group.name)}
          currency={currency}
        />
      )}
      <Trades runId={run.id} currency={currency} />
      {report.quiet ? <p className="muted">{quietDays(report)}</p> : null}
      {report.requests !== undefined && (
        <p className="muted">
          {report.requests === 0
            ? "Every price came from your own database. Nothing was downloaded."
            : `This test asked for missing data ${report.requests === 1 ? "once" : `${formatCount(report.requests)} times`}. The prices are now kept in your database.`}
        </p>
      )}
      <Skipped report={report} />
      <Assumptions india={currency === "INR"} />
    </>
  );
}

function Curve({ report }: { report: Report }) {
  const { curve, currency, capital } = report;
  let peak = capital;
  const falls = curve.map((point) => {
    const fall = Math.min(point.low, point.money) - peak;
    peak = Math.max(peak, point.money);
    return { at: Date.parse(point.at), value: Math.min(fall, 0) };
  });
  const describe = (index: number) => {
    const point = curve[index];
    const before = index ? (curve[index - 1]?.money ?? capital) : capital;
    return {
      title: point ? formatPastTime(point.at) : "",
      lines: point
        ? [
            money(point.money, currency),
            `This trade ${formatGain(String(point.money - before), currency)}`,
          ]
        : [],
    };
  };
  const axis = (value: number) => formatShort(value, currency);
  return (
    <section>
      <h2>Capital after each trade</h2>
      <LineChart
        label="Capital after each trade"
        points={curve.map((point) => ({ at: Date.parse(point.at), value: point.money }))}
        baseline={{
          value: capital,
          text: `The dashed line is the starting capital of ${money(capital, currency)}.`,
        }}
        height={300}
        axis={axis}
        describe={describe}
      />
      <h2 style={{ marginTop: "1.5rem" }}>Below the highest point so far</h2>
      <LineChart
        label="Fall from the highest point so far"
        points={falls}
        baseline={{
          value: 0,
          text: "Counts the lowest point inside each trade, not only its end.",
        }}
        fill
        height={160}
        axis={axis}
        describe={(index) => ({
          title: formatPastTime(curve[index]?.at ?? ""),
          lines: [money(falls[index]?.value ?? 0, currency)],
        })}
      />
    </section>
  );
}

function Luck({ run, report }: { run: FullBacktestRun; report: Report }) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const start = useMutation({
    mutationFn: () => api.startBacktest(run.strategy_id, "robustness", run.definition, run.period),
    onSuccess: async (started) => {
      await queryClient.invalidateQueries({ queryKey: ["strategy", String(run.strategy_id)] });
      await navigate(`/backtests/runs/${started.id}`);
    },
  });
  const { chance, halves, currency } = report;
  const [low, middle, high] = chance?.net ?? [0, 0, 0];
  return (
    <section>
      <h2>Skill or luck?</h2>
      {halves.length > 0 && (
        <div className="scroll">
          <table>
            <thead>
              <tr>
                <th>Part</th>
                <th className="number">Trades</th>
                <th className="number">Result</th>
                <th className="number">Average trade</th>
                <th className="number">Gained</th>
              </tr>
            </thead>
            <tbody>
              {halves.map((part, index) => (
                <tr key={part.first_day}>
                  <td>
                    {index === 0 ? "First 70%" : "Last 30%"}
                    <div className="muted small">
                      {formatDate(part.first_day)} to {formatDate(part.last_day)}
                    </div>
                  </td>
                  <td className="number">{part.trades}</td>
                  <td className="number">
                    <Gain value={part.net} currency={currency} />
                  </td>
                  <td className="number">
                    <Gain value={part.average} currency={currency} />
                  </td>
                  <td className="number">{percent(part.win_rate, 0)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {chance && (
        <p style={{ marginTop: "0.75rem" }}>
          Drawing {report.summary.trades} trades at random from these, {formatCount(chance.draws)}{" "}
          times, lost money in {percent(chance.lost_money_pct, 0)} of the draws. The middle draw
          made {money(middle, currency)}, and 9 in 10 were between {money(low, currency)} and{" "}
          {money(high, currency)}. One in 20 fell by {money(chance.drawdown[1], currency)} or more
          on the way.
        </p>
      )}
      <p>
        {report.versions_tried === 1
          ? "This is the first version you tested."
          : `You have tested ${report.versions_tried} versions of this strategy. With each one, a good result by pure luck becomes more likely.`}
      </p>
      <button onClick={() => start.mutate()} disabled={start.isPending} className="quiet">
        Test nearby settings
      </button>
      {start.isError && <p className="bad-text">{start.error.message}</p>}
    </section>
  );
}

export function Months({ report }: { report: Pick<Report, "months" | "currency"> }) {
  const { months, currency } = report;
  const most = Math.max(...months.map((item) => Math.abs(item.net)));
  const years = [...new Set(months.map((item) => item.year))].sort();
  const find = (year: number, month: number) =>
    months.find((item) => item.year === year && item.month === month)?.net;
  return (
    <section>
      <h2>By month</h2>
      <div className="scroll">
        <table className="months">
          <thead>
            <tr>
              <th>Year</th>
              {Array.from({ length: 12 }, (_, index) => (
                <th key={index} className="number">
                  {monthName(index + 1)}
                </th>
              ))}
              <th className="number">Total</th>
            </tr>
          </thead>
          <tbody>
            {years.map((year) => (
              <tr key={year}>
                <th scope="row">{year}</th>
                {Array.from({ length: 12 }, (_, index) => {
                  const net = find(year, index + 1);
                  if (net === undefined) return <td key={index} />;
                  const share = Math.round((Math.abs(net) / (most || 1)) * 55);
                  return (
                    <td
                      key={index}
                      className="number"
                      title={`${monthName(index + 1)} ${year}: ${formatGain(String(net), currency)}`}
                      style={{
                        background: `color-mix(in oklab, var(${net < 0 ? "--loss" : "--gain"}) ${share}%, var(--neutral))`,
                      }}
                    >
                      {formatShort(net, currency)}
                    </td>
                  );
                })}
                <td className="number">
                  <strong>
                    {formatShort(
                      months
                        .filter((item) => item.year === year)
                        .reduce((sum, item) => sum + item.net, 0),
                      currency,
                    )}
                  </strong>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}

export function Groups({
  title,
  first,
  groups,
  name,
  currency,
}: {
  title: string;
  first: string;
  groups: ResultGroup[];
  name: (group: ResultGroup) => string;
  currency: Currency;
}) {
  const most = Math.max(...groups.map((group) => Math.abs(group.net)));
  return (
    <section>
      <h2>{title}</h2>
      <div className="scroll">
        <table>
          <thead>
            <tr>
              <th>{first}</th>
              <th className="number">Trades</th>
              <th className="number">Gained</th>
              <th className="number">Result</th>
              <th style={{ width: "30%" }} aria-hidden="true" />
            </tr>
          </thead>
          <tbody>
            {groups.map((group) => (
              <tr key={group.name}>
                <td>{name(group)}</td>
                <td className="number">{group.trades}</td>
                <td className="number">{percent(group.win_rate, 0)}</td>
                <td className="number">
                  <Gain value={group.net} currency={currency} />
                </td>
                <td>
                  <GainBar value={group.net} most={most} />
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}

function Trades({ runId, currency }: { runId: number; currency: Currency }) {
  const [offset, setOffset] = useState(0);
  const page = useQuery({
    queryKey: ["backtest-trades", runId, offset],
    queryFn: () => api.backtestTrades(runId, offset),
    staleTime: Infinity,
    placeholderData: (before) => before,
  });
  if (page.isError) return <p className="notice bad">No trades loaded. {page.error.message}</p>;
  if (!page.data) return <p className="muted">Loading trades…</p>;
  const last = offset + page.data.trades.length;
  return (
    <section>
      <div className="heading">
        <h2>Trades</h2>
        <a href={`/api/backtests/runs/${runId}/trades.csv`} download>
          Download as CSV
        </a>
      </div>
      <div className="scroll">
        <table>
          <thead>
            <tr>
              <th>Entered (IST)</th>
              <th>Closed (IST)</th>
              <th>Legs, with prices after slippage</th>
              <th>Closed by</th>
              <th className="number">Costs</th>
              <th className="number">Lowest point</th>
              <th className="number">Result</th>
            </tr>
          </thead>
          <tbody>
            {page.data.trades.map((trade) => (
              <tr key={trade.number}>
                <td className="time">{formatPastTime(trade.entered_at)}</td>
                <td className="time">{formatPastTime(trade.exited_at)}</td>
                <td className="small">
                  {trade.legs.map((leg, index) => (
                    <div key={index}>
                      {leg.side === "sell" ? "Sell" : "Buy"}{" "}
                      {trade.legs.some((other) => other.lots !== leg.lots) && `${leg.lots} × `}
                      {leg.strike}{" "}
                      {leg.kind === "CE" ? "call" : "put"},{" "}
                      {formatPrice(leg.opened_price.toFixed(2))} to{" "}
                      {formatPrice(leg.closed_price.toFixed(2))}
                    </div>
                  ))}
                </td>
                <td>{reasonName(trade.reason)}</td>
                <td className="number">{money(trade.fees + trade.slippage, currency)}</td>
                <td className="number">{money(trade.worst, currency)}</td>
                <td className="number">
                  <Gain value={trade.net} currency={currency} />
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {page.data.total > PAGE && (
        <div className="row" style={{ alignItems: "center", marginTop: "0.75rem" }}>
          <button
            className="quiet"
            disabled={offset === 0}
            onClick={() => setOffset(offset - PAGE)}
          >
            Earlier
          </button>
          <span className="muted">
            {offset + 1} to {last} of {formatCount(page.data.total)}
          </span>
          <button
            className="quiet"
            disabled={last >= page.data.total}
            onClick={() => setOffset(offset + PAGE)}
          >
            Later
          </button>
        </div>
      )}
    </section>
  );
}

/** Days on which a strategy that waits for a signal had nothing to do */
const quietDays = ({ quiet = 0 }: Report) =>
  quiet === 0
    ? ""
    : `The signal did not come on ${formatCount(quiet)} ${quiet === 1 ? "day" : "days"}. `;

function Skipped({ report }: { report: Report }) {
  if (report.skipped_count === 0) return null;
  return (
    <details style={{ marginBottom: "2rem" }} open={report.summary.trades === 0}>
      <summary>
        {formatCount(report.skipped_count)} days had no trade: holidays, or prices were missing
      </summary>
      <ul>
        {report.skipped.map((item) => (
          <li key={item.day}>
            {formatDate(item.day)}: {item.reason}
          </li>
        ))}
      </ul>
      {report.skipped_count > report.skipped.length && (
        <p className="muted">Only the first {report.skipped.length} are listed.</p>
      )}
    </details>
  );
}

function Assumptions({ india }: { india: boolean }) {
  return (
    <details>
      <summary>How this was calculated</summary>
      <ul>
        <li>
          An order decided at 09:20 uses prices up to 09:19 and fills at the first price of 09:20.
        </li>
        <li>If one minute reached both the stop and the target, the stop counts.</li>
        <li>A price that jumps past a stop fills where it landed.</li>
        <li>The number of lots stays the same. Profits are not reinvested.</li>
        {india ? (
          <li>
            Prices are those of real trades. Lot sizes, taxes and exchange charges are those of the
            day, and brokerage is Fyers&apos; ₹20 per order.
          </li>
        ) : (
          <>
            <li>
              Prices are Delta&apos;s mark prices, which it calculates every minute, because many
              options trade too rarely. Slippage stands for the gap to buyers and sellers.
            </li>
            <li>
              Options that expire with a value pay Delta&apos;s usual fee. Its exact rule for this
              could not be confirmed.
            </li>
          </>
        )}
        <li>Margin is an estimate. Your broker may ask for more, above all near expiry.</li>
        <li>Your own orders would have moved the price. That is not included.</li>
      </ul>
    </details>
  );
}

function Robustness({ report }: { report: RobustnessReport }) {
  const { versions, currency, walk_forward: walk } = report;
  const most = Math.max(...versions.map((item) => Math.abs(item.net)));
  return (
    <>
      <p className="notice">
        {report.profitable} of {report.compared} nearby versions made money. A real edge survives
        small changes, so most of them should, and by similar amounts.
      </p>
      <section style={{ marginTop: "1.5rem" }}>
        <h2>One setting changed at a time</h2>
        <div className="scroll">
          <table>
            <thead>
              <tr>
                <th>Version</th>
                <th className="number">Trades</th>
                <th className="number">Gained</th>
                <th className="number">Average trade</th>
                <th className="number">Deepest fall</th>
                <th className="number">Result</th>
                <th style={{ width: "22%" }} aria-hidden="true" />
              </tr>
            </thead>
            <tbody>
              {versions.map((item) => (
                <tr key={item.name}>
                  <td>{item.name}</td>
                  <td className="number">{item.trades}</td>
                  <td className="number">{percent(item.win_rate, 0)}</td>
                  <td className="number">
                    <Gain value={item.average} currency={currency} />
                  </td>
                  <td className="number">{money(item.max_drawdown, currency)}</td>
                  <td className="number">
                    <Gain value={item.net} currency={currency} />
                  </td>
                  <td>
                    <GainBar value={item.net} most={most} />
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>
      {walk && (
        <section>
          <h2>Always switching to the best version so far</h2>
          <p>
            Someone who did this would have made <Gain value={walk.net} currency={currency} />. The
            original, left alone over the same days, made{" "}
            <Gain value={walk.net_unchanged} currency={currency} />.
          </p>
          <div className="scroll">
            <table>
              <thead>
                <tr>
                  <th>From</th>
                  <th>Best until then</th>
                  <th className="number">Result in this part</th>
                </tr>
              </thead>
              <tbody>
                {walk.steps.map((step) => (
                  <tr key={step.first_day}>
                    <td className="time">{formatDate(step.first_day)}</td>
                    <td>{step.version}</td>
                    <td className="number">
                      <Gain value={step.net} currency={currency} />
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
      )}
    </>
  );
}
