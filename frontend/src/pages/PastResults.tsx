import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { CalendarCheck, Scale, TrendingDown, Wallet } from "lucide-react";
import { Link, useSearchParams } from "react-router";

import { api, type PastResults as Results } from "../api";
import { formatDate, formatGain, formatMoney, formatShort, monthName } from "../format";
import { Title } from "../ui";
import { Ask } from "./Copilot";
import { Gain, money, percent, ratio, Tile } from "./BacktestReport";
import { GainBar, LineChart } from "./charts";
import { RiskNav } from "./Risk";
import { AccountPicker, chooseAccount } from "./RiskDay";
import { useAccounts } from "./Trading";

const PERIODS: [number, string][] = [
  [30, "Last 30 days"],
  [90, "Last 90 days"],
  [365, "Last year"],
  [3660, "Everything"],
];

export function PastResults() {
  const [params, setParams] = useSearchParams();
  const accounts = useAccounts();
  const account = chooseAccount(accounts.data, params.get("account"));
  const days = Number(params.get("days") ?? 90);
  const choose = (change: Record<string, string>) =>
    setParams(
      { account: String(account?.id ?? ""), days: String(days), ...change },
      { replace: true },
    );
  const results = useQuery({
    queryKey: ["risk-history", account?.id, days],
    queryFn: () => api.pastResults(account?.id ?? 0, days),
    enabled: account !== undefined,
    refetchInterval: 60_000,
    placeholderData: keepPreviousData,
  });
  return (
    <>
      <div className="heading">
        <Title>Past results</Title>
        <RiskNav />
      </div>
      {accounts.isError && (
        <p className="notice bad">Accounts are unavailable. {accounts.error.message}</p>
      )}
      {accounts.data?.length === 0 && (
        <p className="notice">
          Start by <Link to="/trading/accounts">adding an account</Link>.
        </p>
      )}
      {account && accounts.data && (
        <div className="row">
          <AccountPicker
            accounts={accounts.data}
            value={account.id}
            onChange={(id) => choose({ account: id })}
          />
          <label>
            Period
            <select value={days} onChange={(event) => choose({ days: event.target.value })}>
              {PERIODS.map(([count, text]) => (
                <option key={count} value={count}>
                  {text}
                </option>
              ))}
            </select>
          </label>
          <Ask
            text={`Look for patterns in the last ${days} days of account ${account.id} (${account.name}). What works, and what costs the most?`}
          >
            Find patterns
          </Ask>
        </div>
      )}
      {results.isError && (
        <p className="notice bad">Past results are unavailable. {results.error.message}</p>
      )}
      {account && results.data && !results.isPlaceholderData && (
        <Summary results={results.data} account={account.id} />
      )}
    </>
  );
}

function Summary({ results, account }: { results: Results; account: number }) {
  const { summary, currency, days, trades } = results;
  if (!summary) return <p className="notice">Nothing is recorded in this period.</p>;
  const most = Math.max(...days.map((row) => Math.abs(Number(row.net))));
  const start = Number(days[0]?.equity ?? 0) - Number(days[0]?.net ?? 0);
  // It starts with the capital before the first day.
  const points = [
    { at: Date.parse(`${days[0]?.day}T00:00:00+05:30`), value: start },
    ...days.map((row) => ({
      at: Date.parse(`${row.day}T23:59:59+05:30`),
      value: Number(row.equity),
    })),
  ];
  // A small change of a large amount needs more digits, or the axis repeats itself.
  const values = points.map((point) => point.value);
  const highest = Math.max(...values);
  const spread = highest - Math.min(...values) || highest || 1;
  const digits = Math.min(4, Math.max(1, Math.ceil(Math.log10(highest / spread)) + 1));
  return (
    <>
      <section className="grid" aria-label="Main figures">
        <Tile icon={Wallet} hue="indigo"
          label="Result after charges"
          note={`${percent(summary.return_pct)}. Charges: ${formatMoney(summary.charges, currency)}`}
        >
          <Gain value={Number(summary.net)} currency={currency} />
        </Tile>
        <Tile icon={TrendingDown} hue="amber"
          label="Deepest fall"
          note={
            summary.deepest_fall > 0
              ? `${percent(summary.deepest_fall_pct)}, at the end of ${formatDate(summary.fell_until ?? "")}`
              : "It never ended a day lower"
          }
        >
          {money(summary.deepest_fall, currency)}
        </Tile>
        <Tile icon={CalendarCheck} hue="teal"
          label="Days with a gain"
          note={
            summary.worst_day
              ? `Worst: ${formatGain(summary.worst_day.net, currency)} on ${formatDate(summary.worst_day.day)}`
              : undefined
          }
        >
          {summary.days_gained} of {summary.days}
        </Tile>
        <Tile icon={Scale} hue="violet"
          label="Sharpe ratio"
          note={
            summary.sharpe === null
              ? "Needs at least 20 days with a result"
              : "Gain against how much it varies. Above 1 is good."
          }
        >
          {ratio(summary.sharpe)}
        </Tile>
      </section>
      <section>
        <h2>Account value at the end of each day</h2>
        <LineChart
          label="Account value"
          points={points}
          baseline={{ value: start, text: `Dashed: ${money(start, currency)} at the start` }}
          height={260}
          axis={(value) => formatShort(value, currency, digits)}
          describe={(index) =>
            index === 0
              ? { title: "Start", lines: [money(start, currency)] }
              : {
                  title: formatDate(days[index - 1]?.day ?? ""),
                  lines: [
                    formatMoney(days[index - 1]?.equity ?? "0", currency),
                    formatGain(days[index - 1]?.net ?? "0", currency),
                  ],
                }
          }
        />
      </section>
      {results.strategies.length > 0 && (
        <section>
          <h2>By strategy</h2>
          <div className="scroll">
            <table>
              <thead>
                <tr>
                  <th>Strategy</th>
                  <th className="number">Trades ended</th>
                  <th className="number">With a gain</th>
                  <th className="number">Average gain</th>
                  <th className="number">Average loss</th>
                  <th className="number">Charges</th>
                  <th className="number">After charges</th>
                </tr>
              </thead>
              <tbody>
                {results.strategies.map((row) => (
                  <tr key={row.name}>
                    <td>{row.name}</td>
                    <td className="number">{row.count}</td>
                    <td className="number">
                      {row.count ? percent((row.gained * 100) / row.count, 0) : "–"}
                    </td>
                    <td className="number">{money(row.average_gain, currency)}</td>
                    <td className="number">{money(row.average_loss, currency)}</td>
                    <td className="number">{formatMoney(row.charges, currency)}</td>
                    <td className="number">
                      <Gain value={Number(row.net)} currency={currency} />
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {trades.profit_factor !== null && (
            <p className="muted small">
              All {trades.count} trades together gained {ratio(trades.profit_factor)} for each 1.00
              lost.
            </p>
          )}
        </section>
      )}
      {results.months.length > 1 && (
        <section>
          <h2>By month</h2>
          <div className="scroll">
            <table>
              <tbody>
                {[...results.months].reverse().map((row) => (
                  <tr key={row.month}>
                    <td>
                      {monthName(Number(row.month.slice(5)))} {row.month.slice(0, 4)}
                    </td>
                    <td className="number">
                      <Gain value={Number(row.net)} currency={currency} />
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
      )}
      <section>
        <h2>Every day</h2>
        <div className="scroll">
          <table>
            <thead>
              <tr>
                <th>Day</th>
                <th className="number">Charges</th>
                <th className="number">After charges</th>
                <th style={{ width: "30%" }}>
                  <span className="unseen">Compared</span>
                </th>
                <th className="number">Account value</th>
              </tr>
            </thead>
            <tbody>
              {[...days].reverse().map((row) => (
                <tr key={row.day}>
                  <td className="time">
                    <Link to={`/risk/days?account=${account}&day=${row.day}`}>
                      {formatDate(row.day)}
                    </Link>
                  </td>
                  <td className="number">{formatMoney(row.charges, currency)}</td>
                  <td className="number">
                    <Gain value={Number(row.net)} currency={currency} />
                  </td>
                  <td>
                    <GainBar value={Number(row.net)} most={most} />
                  </td>
                  <td className="number">{formatMoney(row.equity, currency)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>
    </>
  );
}
