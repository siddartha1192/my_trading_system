import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Hourglass, Target, TrendingDown, Wallet } from "lucide-react";
import { useState } from "react";
import { Link, useNavigate, useParams } from "react-router";

import {
  api,
  type InputValue,
  type InputValues,
  type LabCheck,
  type LabInput,
  type LabPart,
  type LabReport,
  type LabRun as Run,
  type LabSearchReport,
  type LabSettings,
} from "../api";
import {
  formatChange,
  formatCount,
  formatDate,
  formatGain,
  formatPastTime,
  formatPrice,
  formatShort,
} from "../format";
import { Back, Loading, Title } from "../ui";
import { Ask } from "./Copilot";
import { Gain, Groups, money, Months, percent, ratio, Tile } from "./BacktestReport";
import { GainBar, LineChart } from "./charts";
import { TradeLinks } from "./Deploy";
import { LabForm } from "./LabForm";

const REASONS: Record<string, string> = {
  signal: "The strategy",
  stop: "Stop",
  trail: "Trailing stop",
  target: "Target",
  day_end: "Daily close",
  test_end: "End of the test",
};
const PAGE = 50;

export const valueText = (value: InputValue | undefined) =>
  typeof value === "boolean" ? (value ? "On" : "Off") : String(value ?? "–");

export const valuesText = (values: InputValues, inputs: LabInput[]) =>
  Object.entries(values)
    .map(([name, value]) => {
      const title = inputs.find((input) => input.name === name)?.title ?? name;
      return `${title} ${valueText(value)}`;
    })
    .join(", ");

export function LabRun() {
  const id = Number(useParams().id);
  const run = useQuery({
    queryKey: ["lab-run", id],
    queryFn: () => api.labRun(id),
    refetchInterval: (query) =>
      ["waiting", "running"].includes(query.state.data?.status ?? "") ? 1_000 : false,
  });
  if (run.isError && !run.data) {
    return (
      <p className="notice bad">
        This test is unavailable. {run.error.message} <Link to="/lab">See all strategies</Link>
      </p>
    );
  }
  if (!run.data) return <Loading />;
  const { settings, kind } = run.data;
  return (
    <>
      <Back to={`/lab/${run.data.strategy_id}`}>{run.data.strategy_name}</Back>
      <Title>
        {kind === "test" ? "Test" : "Best inputs"} on {run.data.symbol}
      </Title>
      <p className="muted">
        Version {run.data.version}, {settings.timeframe} bars, {formatDate(settings.first)} to{" "}
        {formatDate(settings.last)}, slippage {settings.slippage_pct}% per order
      </p>
      {run.data.status === "done" && (
        <p>
          <Ask
            text={`Explain test ${run.data.id} (code) of ${run.data.strategy_name}. Can I trust it, and what should I test next?`}
          >
            Explain this test
          </Ask>
        </p>
      )}
      {run.data.status !== "done" ? (
        <Unfinished run={run.data} />
      ) : kind === "test" ? (
        <Report run={run.data} report={run.data.result as LabReport} />
      ) : (
        <Found run={run.data} report={run.data.result as LabSearchReport} />
      )}
    </>
  );
}

function Unfinished({ run }: { run: Run }) {
  const [openedAt] = useState(Date.now);
  const cancel = useMutation({ mutationFn: () => api.cancelLab(run.id) });
  if (run.status === "failed") return <p className="notice bad">{run.error}</p>;
  if (run.status === "cancelled") return <p className="notice">This was stopped.</p>;
  return (
    <div className="card">
      <p>
        {run.status === "running"
          ? `${run.progress}%. ${run.doing ?? ""}`
          : Date.now() - openedAt > 30_000
            ? "Still waiting. Another test may be running. If not, check the lab container."
            : "Waiting to start…"}
      </p>
      <progress max={100} value={run.progress} aria-label="Progress" />
      <div className="row" style={{ marginTop: "0.75rem" }}>
        <button
          className="quiet"
          onClick={() => cancel.mutate()}
          disabled={cancel.isPending || cancel.isSuccess}
        >
          {cancel.isSuccess ? "Stopping…" : "Stop"}
        </button>
        {cancel.isError && <span className="bad-text">{cancel.error.message}</span>}
      </div>
    </div>
  );
}

const TONES = { true: ["good", "Passed"], false: ["bad", "Failed"], null: ["warn", "Unclear"] };

function Checks({ checks }: { checks: LabCheck[] }) {
  const passed = checks.filter((item) => item.ok).length;
  return (
    <section>
      <h2>
        Can you trust it? {passed} of {checks.length} checks passed
      </h2>
      <ul className="checks">
        {checks.map((item, index) => {
          const [tone, label] = TONES[String(item.ok) as keyof typeof TONES];
          return (
            <li key={index}>
              <span className={`tag ${tone}`}>{label}</span>
              <span>
                {item.name}
                <span className="muted small" style={{ display: "block" }}>
                  {item.detail}
                </span>
              </span>
            </li>
          );
        })}
      </ul>
    </section>
  );
}

const useVersion = (run: Run) => {
  const strategy = useQuery({
    queryKey: ["lab", run.strategy_id],
    queryFn: () => api.labStrategy(run.strategy_id),
  });
  return strategy.data?.versions.find((item) => item.id === run.version_id);
};

function Report({ run, report }: { run: Run; report: LabReport }) {
  const { summary, currency } = report;
  const version = useVersion(run);
  return (
    <>
      <section className="grid" aria-label="Summary">
        <Tile icon={Wallet} hue="indigo"
          label="Result after costs"
          note={`${formatChange(summary.return_pct)} of ${money(report.capital, currency)}`}
        >
          <Gain value={summary.net} currency={currency} />
        </Tile>
        <Tile icon={Hourglass} hue="sky"
          label="Buying and holding instead"
          note={`The strategy was in the market ${percent(summary.in_market_pct, 0)} of the time`}
        >
          {formatChange(summary.hold_pct)}
        </Tile>
        <Tile icon={TrendingDown} hue="amber" label="Deepest fall" note={percent(summary.max_drawdown_pct)}>
          {money(summary.max_drawdown, currency)}
        </Tile>
        <Tile icon={Target} hue="teal" label="Trades that gained" note={`${formatCount(summary.trades)} trades`}>
          {percent(summary.win_rate, 0)}
        </Tile>
      </section>
      <div className="row" style={{ marginBottom: "2rem", alignItems: "center" }}>
        <TradeLinks to={(mode) => `/lab/${run.strategy_id}/trade?mode=${mode}&run=${run.id}`} />
        <span className="muted small">
          Paper trading is the forward test: the same rules at live prices, with invented money.
        </span>
      </div>
      <Checks checks={report.checks} />
      {report.notes.length > 0 && (
        <section className="notice">
          <strong>Left out of this test</strong>
          <ul style={{ margin: "0.25rem 0 0", paddingLeft: "1.25rem" }}>
            {report.notes.map((text) => (
              <li key={text}>{text}</li>
            ))}
          </ul>
        </section>
      )}
      {version && (
        <details style={{ marginBottom: "2rem" }}>
          <summary>Change the inputs and test again</summary>
          <div className="card" style={{ marginTop: "0.5rem" }}>
            <LabForm key={run.id} version={version} last={run} />
          </div>
        </details>
      )}
      <Curve report={report} />
      <Recent report={report} timeframe={run.settings.timeframe} />
      <section>
        <h2>Details</h2>
        <dl>
          {Object.keys(report.values).length > 0 && (
            <>
              <dt>Inputs</dt>
              <dd>{valuesText(report.values, version?.inputs ?? [])}</dd>
            </>
          )}
          <dt>At market prices, without costs</dt>
          <dd>
            <Gain value={summary.gross} currency={currency} />
          </dd>
          <dt>Slippage</dt>
          <dd>{money(-summary.slippage, currency)}</dd>
          <dt>Brokerage, fees and taxes</dt>
          <dd>{money(-summary.fees, currency)}</dd>
          <dt>A year, on the capital</dt>
          <dd>
            {summary.yearly_pct === null ? "Too short to say" : formatChange(summary.yearly_pct)}
          </dd>
          <dt>Average trade</dt>
          <dd>
            <Gain value={summary.average} currency={currency} />, gains{" "}
            {money(summary.average_win, currency)}, losses {money(summary.average_loss, currency)}
          </dd>
          <dt>Best and worst trade</dt>
          <dd>
            <Gain value={summary.best} currency={currency} />,{" "}
            <Gain value={summary.worst} currency={currency} />
          </dd>
          <dt>Profit factor (gains divided by losses)</dt>
          <dd>{ratio(summary.profit_factor)}</dd>
          <dt>Sharpe, Sortino, Calmar</dt>
          <dd>
            {ratio(summary.sharpe)}, {ratio(summary.sortino)}, {ratio(summary.calmar)}
          </dd>
          {report.chance && (
            <>
              <dt>If the trades had come in another mix</dt>
              <dd>
                {money(report.chance.net[0], currency)} to {money(report.chance.net[2], currency)}{" "}
                in 9 of 10 cases. {percent(report.chance.lost_money_pct, 0)} lost money.
              </dd>
            </>
          )}
        </dl>
      </section>
      {report.months.length > 0 && <Months report={report} />}
      {summary.trades > 0 && (
        <div className="split">
          <Groups
            title="By side"
            first="Side"
            groups={report.sides}
            name={(group) => (group.name === "long" ? "Long" : "Short")}
            currency={currency}
          />
          <Groups
            title="By way out"
            first="Closed by"
            groups={report.reasons}
            name={(group) => REASONS[String(group.name)] ?? String(group.name)}
            currency={currency}
          />
        </div>
      )}
      <Trades run={run} report={report} />
    </>
  );
}

function Curve({ report }: { report: LabReport }) {
  const { curve, currency, capital } = report;
  return (
    <section>
      <h2>Capital at the end of each day</h2>
      <LineChart
        label="Capital at the end of each day"
        points={curve.map((point) => ({ at: Date.parse(point.day), value: point.money }))}
        baseline={{
          value: capital,
          text: `The dashed line is the starting capital of ${money(capital, currency)}.`,
        }}
        height={300}
        axis={(value) => formatShort(value, currency)}
        describe={(index) => {
          const point = curve[index];
          if (!point) return { title: "", lines: [] };
          return {
            title: formatDate(point.day),
            lines: [
              money(point.money, currency),
              `Buying and holding: ${money(point.held, currency)}`,
            ],
          };
        }}
      />
    </section>
  );
}

function Recent({ report, timeframe }: { report: LabReport; timeframe: string }) {
  const { recent, trades, currency } = report;
  const first = recent[0]?.[0];
  if (first === undefined) return null;
  const from = first * 60_000;
  const marks = trades.flatMap((trade) => [
    { at: Date.parse(trade.entered_at), value: trade.entry_price, up: trade.side === "long" },
    ...(trade.reason === "test_end"
      ? []
      : [{ at: Date.parse(trade.exited_at), value: trade.exit_price, up: trade.side !== "long" }]),
  ]);
  return (
    <section>
      <h2>The last {recent.length} bars</h2>
      <LineChart
        label="Price at the end of each bar, with trades"
        points={recent.map((bar) => ({ at: bar[0] * 60_000, value: bar[4] }))}
        marks={marks.filter((mark) => mark.at >= from)}
        caption="Filled arrows up are purchases, hollow arrows down are sales. The line is the price at the end of each bar."
        height={300}
        axis={(value) => formatShort(value, currency)}
        describe={(index) => {
          const bar = recent[index];
          if (!bar) return { title: "", lines: [] };
          const [, open, high, low, close] = bar.map((value) => formatPrice(value.toFixed(2)));
          return {
            title: `${formatPastTime(new Date(bar[0] * 60_000).toISOString())}, ${timeframe}`,
            lines: [`Close ${close}`, `Open ${open}`, `High ${high}, low ${low}`],
          };
        }}
      />
    </section>
  );
}

function Trades({ run, report }: { run: Run; report: LabReport }) {
  const { currency } = report;
  const [offset, setOffset] = useState(0);
  const trades = [...report.trades].reverse();
  if (trades.length === 0) return <p className="notice">It made no trades in this period.</p>;
  const shown = trades.slice(offset, offset + PAGE);
  return (
    <section>
      <div className="heading">
        <h2>Trades</h2>
        <a href={`/api/lab/runs/${run.id}/trades.csv`} download>
          Download as CSV
        </a>
      </div>
      <div className="scroll">
        <table>
          <thead>
            <tr>
              <th>Entered (IST)</th>
              <th>Closed (IST)</th>
              <th>Side</th>
              <th className="number">Quantity</th>
              <th className="number">From</th>
              <th className="number">To</th>
              <th>Closed by</th>
              <th className="number">Costs</th>
              <th className="number">Result</th>
            </tr>
          </thead>
          <tbody>
            {shown.map((trade) => (
              <tr key={trade.entered_at + trade.exited_at}>
                <td className="time">{formatPastTime(trade.entered_at)}</td>
                <td className="time">{formatPastTime(trade.exited_at)}</td>
                <td>{trade.side === "long" ? "Long" : "Short"}</td>
                <td className="number">{Number(trade.units.toPrecision(8))}</td>
                <td className="number">{formatPrice(trade.entry_price.toFixed(2))}</td>
                <td className="number">{formatPrice(trade.exit_price.toFixed(2))}</td>
                <td>{REASONS[trade.reason] ?? trade.reason}</td>
                <td className="number">{money(trade.fees + trade.slippage, currency)}</td>
                <td className="number">
                  <Gain value={trade.net} currency={currency} />
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {trades.length > PAGE && (
        <div className="row" style={{ alignItems: "center", marginTop: "0.75rem" }}>
          <button
            className="quiet"
            disabled={offset === 0}
            onClick={() => setOffset(offset - PAGE)}
          >
            Later
          </button>
          <span className="muted">
            {offset + 1} to {offset + shown.length} of {formatCount(trades.length)}, newest first
          </span>
          <button
            className="quiet"
            disabled={offset + PAGE >= trades.length}
            onClick={() => setOffset(offset + PAGE)}
          >
            Earlier
          </button>
        </div>
      )}
    </section>
  );
}

// The best inputs

function Found({ run, report }: { run: Run; report: LabSearchReport }) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const version = useVersion(run);
  const test = useMutation({
    mutationFn: () => {
      const { ranges: _r, method: _m, goal: _g, tries: _t, ...rest } = run.settings;
      const { least_trades: _l, ...settings } = rest as LabSettings & { least_trades?: number };
      return api.startLab(run.version_id, "test", { ...settings, values: report.best });
    },
    onSuccess: async ({ id }) => {
      await navigate(`/lab/runs/${id}`);
      await queryClient.invalidateQueries({ queryKey: ["lab"] });
    },
  });
  const failed = report.checks.filter((item) => item.ok === false);
  const { currency } = report;
  const rows: [string, (part: LabPart) => string][] = [
    ["Result after costs", (part) => formatChange(part.return_pct)],
    ["Trades", (part) => formatCount(part.trades)],
    ["Trades that gained", (part) => percent(part.win_rate, 0)],
    ["Deepest fall", (part) => percent(part.max_drawdown_pct)],
    ["Sharpe", (part) => ratio(part.sharpe)],
  ];
  const [learned, unseen] = report.parts.best;
  const [startLearned, startUnseen] = report.parts.start;
  return (
    <>
      {failed.length > 0 ? (
        <p className="notice bad">
          Do not trust these values yet. {failed.length} of {report.checks.length} checks failed, so
          a good result may be luck.
        </p>
      ) : (
        <p className="notice">
          These values passed every check that could be made. Past results still do not promise
          future ones, so run them on paper first.
        </p>
      )}
      <section>
        <h2>Best values</h2>
        <div className="scroll">
          <table>
            <thead>
              <tr>
                <th>Input</th>
                <th className="number">Best</th>
                <th className="number">You started with</th>
              </tr>
            </thead>
            <tbody>
              {report.inputs.map((input) => (
                <tr key={input.name}>
                  <td>{input.title}</td>
                  <td className="number">
                    <strong>{valueText(report.best[input.name])}</strong>
                  </td>
                  <td className="number">{valueText(report.start[input.name])}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        <div className="row" style={{ marginTop: "0.75rem" }}>
          <button disabled={test.isPending} onClick={() => test.mutate()}>
            Test these values
          </button>
        </div>
        {test.isError && <p className="bad-text">Not started. {test.error.message}</p>}
      </section>
      <section>
        <h2>On days it learned from, and on unseen days</h2>
        <div className="scroll">
          <table>
            <thead>
              <tr>
                <th />
                <th className="number">Best, learned from</th>
                <th className="number">Best, unseen</th>
                <th className="number">Yours, learned from</th>
                <th className="number">Yours, unseen</th>
              </tr>
            </thead>
            <tbody>
              {rows.map(([name, text]) => (
                <tr key={name}>
                  <th scope="row">{name}</th>
                  <td className="number">{text(learned)}</td>
                  <td className="number">
                    <strong>{text(unseen)}</strong>
                  </td>
                  <td className="number">{text(startLearned)}</td>
                  <td className="number">{text(startUnseen)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        <p className="muted small">The unseen days start on {formatDate(report.split_day)}.</p>
      </section>
      <Checks checks={report.checks} />
      <section>
        <h2>How each input matters</h2>
        <p className="muted small">
          The typical score of all tries with that value. Good values with good neighbours are safer
          than one that stands alone.
        </p>
        <div
          className="grid"
          style={{ gridTemplateColumns: "repeat(auto-fit, minmax(17rem, 1fr))" }}
        >
          {report.profiles.map((profile) => (
            <Profile key={profile.name} profile={profile} best={report.best[profile.name]} />
          ))}
        </div>
      </section>
      <section>
        <h2>Best tries while learning</h2>
        <div className="scroll">
          <table>
            <thead>
              <tr>
                {report.inputs.map((input) => (
                  <th key={input.name} className="number">
                    {input.title}
                  </th>
                ))}
                <th className="number">Trades</th>
                <th className="number">Result after costs</th>
              </tr>
            </thead>
            <tbody>
              {report.top.map((row, index) => (
                <tr key={index}>
                  {report.inputs.map((input) => (
                    <td key={input.name} className="number">
                      {valueText(row.values[input.name])}
                    </td>
                  ))}
                  <td className="number">{formatCount(row.trades)}</td>
                  <td className="number">
                    {formatGain(String(row.net), currency)}
                    {row.is_best && <div className="small muted">Chosen</div>}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        <p className="muted small">
          Tried {formatCount(report.tried)} of {formatCount(report.combinations)} combinations:{" "}
          {report.methods.map((item) => `${item.name} ${item.tried}`).join(", ")}.
          {report.failed > 0 && ` ${report.failed} could not be used.`} The highest result is not
          always chosen: values whose neighbours also do well are preferred.
        </p>
      </section>
      {version && (
        <details>
          <summary>Search again with other settings</summary>
          <div className="card" style={{ marginTop: "0.5rem" }}>
            <LabForm key={run.id} version={version} last={run} />
          </div>
        </details>
      )}
    </>
  );
}

function Profile({
  profile,
  best,
}: {
  profile: LabSearchReport["profiles"][number];
  best: InputValue | undefined;
}) {
  const most = Math.max(...profile.points.map((point) => Math.abs(point.typical)));
  const isBest = (point: (typeof profile.points)[number]) =>
    typeof best === "number"
      ? best >= Number(point.from) && best <= Number(point.to)
      : best === point.from;
  return (
    <div className="scroll">
      <table>
        <thead>
          <tr>
            <th>{profile.title}</th>
            <th className="number">Score</th>
            <th />
          </tr>
        </thead>
        <tbody>
          {profile.points.map((point) => (
            <tr key={String(point.from)}>
              <td className="time">
                {point.from === point.to
                  ? valueText(point.from)
                  : `${valueText(point.from)} to ${valueText(point.to)}`}
                {isBest(point) && <span className="muted small"> · chosen</span>}
              </td>
              <td className="number">{point.typical.toFixed(2)}</td>
              <td style={{ width: "45%" }}>
                <GainBar value={point.typical} most={most} />
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
