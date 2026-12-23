import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { CalendarX, Gauge, Wallet, Zap } from "lucide-react";
import { type CSSProperties, useState } from "react";
import { Link, useSearchParams } from "react-router";

import { api, type CoursePoint, type Currency, type Greeks, type RiskReport } from "../api";
import {
  formatClock,
  formatDate,
  formatGain,
  formatMoney,
  formatPrice,
  formatShort,
  formatTime,
} from "../format";
import { Loading, Tabs, Title } from "../ui";
import { Gain, money, percent, Tile } from "./BacktestReport";
import { LineChart } from "./charts";
import { Ask } from "./Copilot";
import { ACCOUNT_KINDS } from "./Trading";

export function RiskNav() {
  return (
    <Tabs
      label="Risk"
      items={[
        ["/risk", "Now"],
        ["/risk/days", "Daily report"],
        ["/risk/history", "Past results"],
      ]}
    />
  );
}

export function Risk() {
  const [params, setParams] = useSearchParams();
  const wanted = params.get("scope");
  const risk = useQuery({
    queryKey: ["risk", wanted],
    queryFn: () => api.risk(wanted),
    refetchInterval: 5_000,
    placeholderData: keepPreviousData,
  });
  const report = risk.data?.report;
  return (
    <>
      <div className="heading">
        <Title>Risk now</Title>
        <RiskNav />
      </div>
      {risk.isError && (
        <p className="notice bad">The risk report is unavailable. {risk.error.message}</p>
      )}
      {risk.isPending && <Loading />}
      {risk.data && !report && (
        <p className="notice">
          Start by <Link to="/trading/accounts">adding an account</Link>.
        </p>
      )}
      {risk.data?.scope && report && (
        <>
          <div className="row">
            <label>
              Account
              <select
                value={risk.data.scope}
                onChange={(event) => setParams({ scope: event.target.value }, { replace: true })}
              >
                {risk.data.scopes.map((scope) => (
                  <option key={scope.id} value={scope.id}>
                    {scope.name}
                    {scope.is_live && !scope.name.includes("real money") && " (real money)"}
                  </option>
                ))}
              </select>
            </label>
            <Ask text="Explain my largest risk now, and what would reduce it.">Explain this</Ask>
            <span className="muted small">Updated {formatTime(report.at)}</span>
          </div>
          <Live key={risk.data.scope} report={report} scope={risk.data.scope} />
        </>
      )}
    </>
  );
}

const describeMove = (move: number) =>
  move === 0 ? "No move" : `${move > 0 ? "Up" : "Down"} ${Math.abs(move)}%`;
const describeVolatility = (change: number) =>
  change === 0
    ? "Volatility unchanged"
    : `Volatility ${Math.abs(change)}% ${change > 0 ? "higher" : "lower"}`;

function Live({ report, scope }: { report: RiskReport; scope: string }) {
  const { currency, worst } = report;
  const atRisk = report.value_at_risk;
  return (
    <>
      {report.warnings.length > 0 && (
        <div className="notice warnings" role="status">
          <strong>Look at this first</strong>
          <ul>
            {report.warnings.map((warning) => (
              <li key={warning}>{warning}</li>
            ))}
          </ul>
        </div>
      )}
      <section className="grid" aria-label="Main figures">
        <Tile icon={Wallet} hue="indigo"
          label="Today, after charges"
          note={`Open trades ${formatGain(String(report.unrealised), currency)}`}
        >
          <Gain value={report.day_pnl} currency={currency} />
        </Tile>
        <Tile icon={Zap} hue="orange"
          label="Worst case, 5% market move"
          note={
            worst.result < 0
              ? `${describeMove(worst.move)}, ${describeVolatility(worst.volatility_change).toLowerCase()}`
              : "No loss in any of these cases"
          }
        >
          <Gain value={worst.result} currency={currency} />
        </Tile>
        <Tile icon={CalendarX} hue="amber"
          label="Loss on 1 bad day in 20"
          note={
            atRisk
              ? `1 in 100: ${money(atRisk.loss_99, currency)}`
              : (report.no_value_at_risk ?? "Nothing is held")
          }
        >
          {atRisk ? money(atRisk.loss_95, currency) : "–"}
        </Tile>
        <Tile icon={Gauge} hue="sky"
          label="Margin used"
          note={`${percent((report.margin * 100) / Math.max(report.equity, 1))} of ${money(report.equity, currency)}`}
        >
          {money(report.margin, currency)}
        </Tile>
      </section>
      {report.positions === 0 ? (
        <p className="notice">
          Nothing is held now, so nothing can be lost. <Link to="/trading/new">New order</Link>
        </p>
      ) : (
        <>
          <Stress report={report} />
          <GreeksTable report={report} />
        </>
      )}
      {report.accounts.length > 1 && <ByAccount report={report} />}
      <section>
        <h2>Limits</h2>
        <Limits report={report} />
      </section>
      <Course scope={scope} currency={currency} />
      {report.holdings.length > 0 && <Holdings report={report} />}
    </>
  );
}

/** Blue for gains and red for losses, stronger as they grow. The number is always shown. */
const shade = (value: number, most: number): CSSProperties => {
  const share = most ? Math.min(Math.abs(value) / most, 1) : 0;
  const colour = value < 0 ? "var(--loss)" : "var(--gain)";
  return {
    background: `color-mix(in srgb, ${colour} ${Math.round(Math.sqrt(share) * 42)}%, var(--neutral))`,
  };
};

function Stress({ report }: { report: RiskReport }) {
  const [name, setName] = useState("");
  const { currency, moves, volatility_changes: changes } = report;
  const chosen = report.underlyings.find((row) => row.name === name);
  const grid = chosen?.grid ?? report.grid;
  const worst = chosen?.worst ?? report.worst;
  const most = Math.max(...grid.flat().map(Math.abs));
  const atRisk = report.value_at_risk;
  return (
    <section>
      <h2>What if the market jumps?</h2>
      <p className="muted">
        The gain or loss of everything held if it happened now, with options priced again for each
        case.
      </p>
      {report.underlyings.length > 1 && (
        <div className="row">
          <label>
            Show
            <select value={chosen?.name ?? ""} onChange={(event) => setName(event.target.value)}>
              <option value="">Everything moves together</option>
              {report.underlyings.map((row) => (
                <option key={row.name} value={row.name}>
                  Only {row.name}
                </option>
              ))}
            </select>
          </label>
        </div>
      )}
      <div className="split stress-split">
        <div className="scroll">
          <table className="stress">
            <thead>
              <tr>
                <th rowSpan={2} scope="col">
                  Market
                </th>
                <th colSpan={changes.length} scope="colgroup">
                  Volatility
                </th>
              </tr>
              <tr>
                {changes.map((change) => (
                  <th key={change} scope="col">
                    {change === 0 ? "Same" : `${change > 0 ? "+" : "−"}${Math.abs(change)}%`}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {moves
                .map((move, column) => ({ move, column }))
                .reverse()
                .map(({ move, column }) => (
                  <tr key={move}>
                    <th scope="row">{describeMove(move)}</th>
                    {changes.map((change, row) => {
                      const value = grid[row]?.[column] ?? 0;
                      const isWorst =
                        worst.result < 0 &&
                        worst.move === move &&
                        worst.volatility_change === change;
                      return (
                        <td
                          key={change}
                          style={shade(value, most)}
                          data-worst={isWorst || undefined}
                          title={`${describeMove(move)}, ${describeVolatility(change).toLowerCase()}: ${formatGain(String(value), currency)}`}
                        >
                          {Math.abs(value) < 0.005 ? "0" : formatShort(value, currency)}
                        </td>
                      );
                    })}
                  </tr>
                ))}
            </tbody>
          </table>
          <p className="muted small">
            {worst.result < 0 && "The outlined case is the worst for a move of up to 5%. "}
            Volatility of +25% means that 12% becomes 15%.
          </p>
        </div>
        <aside className="card">
          <h3>What past days would have done</h3>
          {atRisk ? (
            <>
              <dl>
                <dt>1 day in 20 loses more than</dt>
                <dd>{money(atRisk.loss_95, currency)}</dd>
                <dt>On those days, on average</dt>
                <dd>{money(atRisk.beyond_95, currency)}</dd>
                <dt>1 day in 100 loses more than</dt>
                <dd>{money(atRisk.loss_99, currency)}</dd>
                <dt>Worst day, {formatDate(atRisk.worst_day)}</dt>
                <dd>{money(atRisk.worst, currency)}</dd>
              </dl>
              <p className="muted small">
                Value at Risk: the daily moves of {atRisk.days} days, from{" "}
                {formatDate(atRisk.first)} to {formatDate(atRisk.last)}, applied to what is held
                now. It leaves out changes in volatility and days worse than these, so it is too
                low for sold options. Trust the table more.
              </p>
            </>
          ) : (
            <p className="muted">
              {report.no_value_at_risk
                ? `Not available. ${report.no_value_at_risk}. They are downloaded once a position is open, within about 30 minutes.`
                : "Not available for what is held."}
            </p>
          )}
          <h3>If every stop loss is reached</h3>
          <p>
            {report.stops.total > 0
              ? `${money(report.stops.total, currency)} over ${report.stops.trades - report.stops.without.length} trades, `
              : "No trade has a stop loss, "}
            <span className="muted">
              if they all work at their exact amount. A sudden gap can cost more.
            </span>
          </p>
        </aside>
      </div>
    </section>
  );
}

function GreekCells({ row, currency }: { row: Greeks; currency: Currency }) {
  return (
    <>
      <td className="number">{formatMoney(String(row.delta), currency)}</td>
      <td className="number">
        <Gain value={row.delta / 100} currency={currency} />
      </td>
      <td className="number">{formatMoney(String(row.gamma), currency)}</td>
      <td className="number">
        <Gain value={row.theta} currency={currency} />
      </td>
      <td className="number">
        <Gain value={row.vega} currency={currency} />
      </td>
    </>
  );
}

function GreeksHead({ first, open = false }: { first: string; open?: boolean }) {
  return (
    <thead>
      <tr>
        <th>{first}</th>
        {open && <th className="number">Open profit</th>}
        <th className="number">Moves like (delta)</th>
        <th className="number">Market up 1%</th>
        <th className="number">Delta change per 1% (gamma)</th>
        <th className="number">Each day (theta)</th>
        <th className="number">Volatility +1 point (vega)</th>
      </tr>
    </thead>
  );
}

function GreeksTable({ report }: { report: RiskReport }) {
  const { currency } = report;
  return (
    <section>
      <h2>What moves the result</h2>
      <p className="muted">
        Small moves only. For larger ones, use the table above. &quot;Moves like&quot; is the value
        of the underlying that would gain and lose the same.
      </p>
      <div className="scroll">
        <table>
          <GreeksHead first="Underlying" open />
          <tbody>
            {report.underlyings.map((row) => (
              <tr key={row.name}>
                <td>
                  {row.name}
                  {row.price !== null && (
                    <div className="muted small">{formatPrice(row.price.toFixed(2))}</div>
                  )}
                </td>
                <td className="number">
                  <Gain value={row.unrealised} currency={currency} />
                </td>
                <GreekCells row={row} currency={currency} />
              </tr>
            ))}
            {report.underlyings.length > 1 && (
              <tr className="strong">
                <td>Together</td>
                <td className="number">
                  <Gain value={report.unrealised} currency={currency} />
                </td>
                <GreekCells row={report} currency={currency} />
              </tr>
            )}
          </tbody>
        </table>
      </div>
      {report.expiries.length > new Set(report.expiries.map((row) => row.underlying)).size && (
        <div className="scroll">
          <table>
            <GreeksHead first="Expiry" />
            <tbody>
              {report.expiries.map((row) => (
                <tr key={row.underlying + row.expiry}>
                  <td>
                    {formatDate(row.expiry)}
                    <div className="muted small">
                      {row.underlying},{" "}
                      {row.days <= 0 ? "today" : row.days === 1 ? "1 day" : `${row.days} days`}
                    </div>
                  </td>
                  <GreekCells row={row} currency={currency} />
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}

function ByAccount({ report }: { report: RiskReport }) {
  const { currency } = report;
  return (
    <section>
      <h2>By account</h2>
      <div className="scroll">
        <table>
          <thead>
            <tr>
              <th>Account</th>
              <th className="number">Value</th>
              <th className="number">Today</th>
              <th className="number">Margin used</th>
              <th className="number">Free at the broker</th>
              <th className="number">Worst case, 5% move</th>
            </tr>
          </thead>
          <tbody>
            {report.accounts.map((row) => (
              <tr key={row.name}>
                <td>
                  {row.name}
                  <div className="muted small">{ACCOUNT_KINDS[row.kind]}</div>
                </td>
                <td className="number">{money(row.equity, currency)}</td>
                <td className="number">
                  <Gain value={row.day_pnl} currency={currency} />
                </td>
                <td className="number">{money(row.margin, currency)}</td>
                <td className="number">{money(row.broker_funds, currency)}</td>
                <td className="number">
                  <Gain value={row.worst.result} currency={currency} />
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}

function Limits({ report }: { report: RiskReport }) {
  const show = (value: number, isPercent: boolean) =>
    isPercent ? percent(value) : money(value, report.currency);
  const several = new Set(report.limits.map((row) => row.account_id)).size > 1;
  return (
    <>
      <div className="scroll">
        <table>
          <thead>
            <tr>
              <th>Limit</th>
              <th className="number">Used</th>
              <th className="number">Allowed</th>
              <th style={{ width: "35%" }}>Share used</th>
            </tr>
          </thead>
          <tbody>
            {report.limits.map((row) => {
              const level = row.share >= 1 ? "bad" : row.share >= 0.8 ? "warn" : "";
              return (
                <tr key={`${row.account_id} ${row.name}`}>
                  <td>
                    {row.name}
                    {several && <div className="muted small">{row.account}</div>}
                  </td>
                  <td className="number">{show(row.used, row.is_percent)}</td>
                  <td className="number">{show(row.limit, row.is_percent)}</td>
                  <td>
                    <div className="meter" data-level={level || undefined}>
                      <span style={{ width: `${Math.min(row.share, 1) * 100}%` }} />
                    </div>
                    <span className="small">
                      {Math.round(row.share * 100)}%
                      {level === "bad" && " (reached)"}
                      {level === "warn" && " (close)"}
                    </span>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      <p className="muted small">
        Change them under <Link to="/trading/accounts">Accounts and limits</Link>.
      </p>
    </>
  );
}

const toPoints = (rows: CoursePoint[]) =>
  rows.map((row) => ({ at: Date.parse(row.at), value: row.value }));

function Course({ scope, currency }: { scope: string; currency: Currency }) {
  const course = useQuery({
    queryKey: ["risk-course", scope],
    queryFn: () => api.riskCourse(scope),
    refetchInterval: 30_000,
  });
  if (!course.data || course.data.day_pnl.length < 2) return null;
  const { day_pnl: results, worst } = course.data;
  return (
    <section>
      <h2>Today, every 3 minutes</h2>
      <div className="split">
        <DayChart label="Result today" rows={results} currency={currency} />
        {worst.length > 1 && (
          <DayChart
            label="Worst case for a move of up to 5%"
            rows={worst}
            currency={currency}
          />
        )}
      </div>
    </section>
  );
}

export function DayChart({
  label,
  rows,
  currency,
}: {
  label: string;
  rows: CoursePoint[];
  currency: Currency;
}) {
  return (
    <div>
      <h3>{label}</h3>
      <LineChart
        label={`${label}, now ${formatGain(String(rows[rows.length - 1]?.value ?? 0), currency)}`}
        points={toPoints(rows)}
        baseline={{ value: 0, text: "" }}
        fill
        height={200}
        axis={(value) => formatShort(value, currency)}
        describe={(index) => ({
          title: formatClock(rows[index]?.at ?? ""),
          lines: [formatGain(String(rows[index]?.value ?? 0), currency)],
        })}
      />
    </div>
  );
}

function Holdings({ report }: { report: RiskReport }) {
  const { currency } = report;
  return (
    <details>
      <summary>Every contract held ({report.holdings.length})</summary>
      <div className="scroll">
        <table>
          <thead>
            <tr>
              <th>Contract</th>
              <th className="number">Quantity</th>
              <th className="number">Price</th>
              <th className="number">Volatility</th>
              <th className="number">Delta</th>
              <th className="number">Gamma</th>
              <th className="number">Theta</th>
              <th className="number">Vega</th>
            </tr>
          </thead>
          <tbody>
            {report.holdings.map((row) => (
              <tr key={`${row.trade_id} ${row.instrument}`}>
                <td>
                  {row.instrument}
                  <div className="muted small">{row.trade}</div>
                </td>
                <td className="number">{row.quantity.toLocaleString("en-IN")}</td>
                <td className="number">{formatPrice(row.price.toFixed(2))}</td>
                <td className="number">
                  {row.volatility === null ? "–" : percent(row.volatility * 100)}
                </td>
                <td className="number">{formatMoney(String(row.delta), currency)}</td>
                <td className="number">{formatMoney(String(row.gamma), currency)}</td>
                <td className="number">{formatMoney(String(row.theta), currency)}</td>
                <td className="number">{formatMoney(String(row.vega), currency)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </details>
  );
}
