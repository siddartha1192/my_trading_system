import { keepPreviousData, useQuery } from "@tanstack/react-query";
import {
  Bell,
  CandlestickChart,
  ChartNoAxesCombined,
  Database,
  FlaskConical,
  History,
  Landmark,
  type LucideIcon,
  Plus,
  ScanSearch,
  Wallet,
} from "lucide-react";
import { useState } from "react";
import { Link } from "react-router";

import { api, type Broker, type SystemStatus } from "../api";
import {
  BROKER_NAMES,
  formatClock,
  formatCount,
  formatGain,
  formatShort,
  formatTime,
  gainClass,
  MARKET_NAMES,
} from "../format";
import { Badge, Empty, type Hue, Loading, Title } from "../ui";
import { Gain, money, percent } from "./BacktestReport";
import { LineChart } from "./charts";
import { Brief } from "./Copilot";
import { FEED_LABELS } from "./MarketData";
import { useAccounts } from "./Trading";

const SYNC_LABELS: Record<SystemStatus["syncs"][number]["status"], [string, string]> = {
  ok: ["good", "Up to date"],
  running: ["", "Updating"],
  partial: ["warn", "Some brokers failed"],
  failed: ["bad", "Failed"],
};

const BROKER_HUES: Record<Broker, Hue> = {
  fyers: "blue",
  zerodha: "amber",
  kotak: "fuchsia",
  delta: "orange",
};

const SHORTCUTS: { to: string; name: string; icon: LucideIcon; hue: Hue }[] = [
  { to: "/trading/new", name: "New order", icon: Plus, hue: "sky" },
  { to: "/lab", name: "Write a strategy", icon: FlaskConical, hue: "violet" },
  { to: "/backtests", name: "Test options", icon: History, hue: "pink" },
  { to: "/scanner", name: "Find shares", icon: ScanSearch, hue: "teal" },
];

export function Overview() {
  return (
    <>
      <Title>Overview</Title>
      <Money />
      <nav className="shortcuts" aria-label="Shortcuts">
        {SHORTCUTS.map(({ to, name, icon, hue }) => (
          <Link key={to} to={to} className={`card hue-${hue}`}>
            <Badge icon={icon} />
            {name}
          </Link>
        ))}
      </nav>
      <div className="board">
        <div>
          <Brief />
          <OpenTrades />
        </div>
        <div>
          <Connections />
          <Alerts />
        </div>
      </div>
      <Contracts />
    </>
  );
}

/** What there is and how today goes, for one account or several of the same kind. */
function Money() {
  const [wanted, setWanted] = useState<string | null>(null);
  const risk = useQuery({
    queryKey: ["risk", wanted],
    queryFn: () => api.risk(wanted),
    refetchInterval: 5_000,
    placeholderData: keepPreviousData,
  });
  const scope = risk.data?.scope;
  const course = useQuery({
    queryKey: ["risk-course", scope],
    queryFn: () => api.riskCourse(scope ?? ""),
    enabled: Boolean(scope),
    refetchInterval: 30_000,
  });
  if (risk.isPending) return <Loading />;
  // Never show old numbers as if they were current.
  if (risk.isError) {
    return <p className="notice bad">Your accounts are unavailable. {risk.error.message}</p>;
  }
  const { report, scopes } = risk.data;
  if (!report) {
    return (
      <section>
        <Empty
          icon={Wallet}
          title="Start with a paper account"
          actions={
            <Link to="/trading/accounts" className="button">
              Add an account
            </Link>
          }
        >
          It trades at live prices with practice money, so nothing can be lost.
        </Empty>
      </section>
    );
  }
  const { currency } = report;
  const rows = course.data?.day_pnl ?? [];
  return (
    <section className="card hero" aria-label="Money">
      <div>
        {scopes.length > 1 ? (
          <select
            aria-label="Account"
            value={scope ?? ""}
            onChange={(event) => setWanted(event.target.value)}
          >
            {scopes.map((item) => (
              <option key={item.id} value={item.id}>
                {item.name}
                {item.is_live && !item.name.includes("real money") && " (real money)"}
              </option>
            ))}
          </select>
        ) : (
          <span className="muted">{scopes[0]?.name}</span>
        )}
        <div className="figure">{money(report.equity, currency)}</div>
        <p>
          <span className="result">
            <Gain value={report.day_pnl} currency={currency} />
          </span>{" "}
          <span className="muted">today, after charges</span>
        </p>
        <dl className="tiles">
          <div>
            <dt>Open trades</dt>
            <dd>
              <Gain value={report.unrealised} currency={currency} />
            </dd>
          </div>
          <div>
            <dt>Margin used</dt>
            <dd>{percent((report.margin * 100) / Math.max(report.equity, 1))}</dd>
          </div>
          <div>
            <dt>
              <Link to="/risk">Worst case, 5% move</Link>
            </dt>
            <dd>
              <Gain value={report.worst.result} currency={currency} />
            </dd>
          </div>
        </dl>
      </div>
      {rows.length > 1 ? (
        <LineChart
          label="Result today"
          points={rows.map((row) => ({ at: Date.parse(row.at), value: row.value }))}
          baseline={{ value: 0, text: "Result today, every 3 minutes" }}
          fill
          height={210}
          axis={(value) => formatShort(value, currency)}
          describe={(index) => ({
            title: formatClock(rows[index]?.at ?? ""),
            lines: [formatGain(String(rows[index]?.value ?? 0), currency)],
          })}
        />
      ) : (
        <Empty icon={ChartNoAxesCombined} title="Today's result is drawn here">
          It starts once a trade is open.
        </Empty>
      )}
    </section>
  );
}

function OpenTrades() {
  const accounts = useAccounts();
  const trades = useQuery({
    queryKey: ["trades", "open"],
    queryFn: () => api.trades(false),
    refetchInterval: 3_000,
  });
  const most = 6;
  return (
    <section className="card">
      <div className="heading">
        <h2>
          Open trades
          {trades.data && trades.data.length > 0 && (
            <span className="count">{trades.data.length}</span>
          )}
        </h2>
        <Link to="/trading">See all</Link>
      </div>
      {trades.isError ? (
        <p className="bad-text">Unavailable. {trades.error.message}</p>
      ) : trades.data?.length === 0 ? (
        <p className="muted">Nothing is open.</p>
      ) : (
        <ul className="list">
          {trades.data?.slice(0, most).map((trade) => {
            const account = accounts.data?.find((item) => item.id === trade.account_id);
            return (
              <li key={trade.id}>
                <Badge icon={CandlestickChart} hue="sky" />
                <div>
                  <strong>{trade.name}</strong>
                  <div className="muted small">
                    {account?.name} · {trade.strategy}
                  </div>
                </div>
                {account && (
                  <strong className={gainClass(trade.pnl)}>
                    {formatGain(trade.pnl, account.currency)}
                  </strong>
                )}
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}

function Connections() {
  const fyers = useQuery({ queryKey: ["fyers"], queryFn: api.fyers, refetchInterval: 15_000 });
  const data = useQuery({
    queryKey: ["data-status"],
    queryFn: api.dataStatus,
    refetchInterval: 5_000,
  });
  const [tone, label] = data.data ? FEED_LABELS[data.data.feed.state] : ["", ""];
  return (
    <section className="card">
      <div className="heading">
        <h2>Connections</h2>
        <Link to="/market-data">Market data</Link>
      </div>
      <ul className="list">
        <li>
          <Badge icon={Wallet} hue="blue" />
          <div>
            <strong>Fyers login</strong>
            <div className="muted small">
              {fyers.data?.connected_until
                ? `Until ${formatTime(fyers.data.connected_until)}`
                : "Needed every trading day, before 09:15"}
            </div>
          </div>
          {fyers.isError ? (
            <span className="tag bad">Unavailable</span>
          ) : (
            fyers.data && (
              <span className={`tag ${fyers.data.connected_until ? "good" : "warn"}`}>
                {fyers.data.connected_until ? "Connected" : "Not connected"}
              </span>
            )
          )}
        </li>
        <li>
          <Badge icon={Database} hue="violet" />
          <div>
            <strong>Live prices</strong>
            <div className="muted small">
              {data.data?.feed.last_data_at
                ? `Last price ${formatTime(data.data.feed.last_data_at)}`
                : "No prices yet"}
            </div>
          </div>
          {data.isError ? (
            <span className="tag bad">Unavailable</span>
          ) : (
            data.data && <span className={`tag ${tone}`}>{label}</span>
          )}
        </li>
      </ul>
    </section>
  );
}

function Alerts() {
  const alerts = useQuery({ queryKey: ["alerts"], queryFn: api.alerts, refetchInterval: 5_000 });
  return (
    <section className="card">
      <div className="heading">
        <h2>Latest alerts</h2>
        <Link to="/scanner">Scanner</Link>
      </div>
      {alerts.isError && <p className="bad-text">Unavailable. {alerts.error.message}</p>}
      {alerts.data?.length === 0 && (
        <p className="muted">None yet. Turn on alerts in a scan to be told about new matches.</p>
      )}
      <ul className="list">
        {alerts.data?.slice(0, 4).map((alert) => (
          <li key={alert.id}>
            <Badge icon={Bell} hue="fuchsia" />
            <div>
              <strong>{alert.title}</strong>
              <div className="muted small">{formatTime(alert.created_at)}</div>
            </div>
          </li>
        ))}
      </ul>
    </section>
  );
}

function Contracts() {
  const status = useQuery({ queryKey: ["status"], queryFn: api.status, refetchInterval: 15_000 });
  if (status.isPending) return <Loading />;
  // Never show old numbers as if they were current.
  if (status.isError) {
    return <p className="notice bad">Status is unavailable. {status.error.message}</p>;
  }
  const { active_instruments, brokers, syncs } = status.data;
  return (
    <>
      <section>
        <h2>Contracts matched by broker</h2>
        <p className="muted">
          Every contract is checked against each broker daily. If any detail disagrees, trading it
          at that broker is blocked.
        </p>
        <div className="grid">
          {brokers.map((item) => (
            <article className={`card tile hue-${BROKER_HUES[item.broker]}`} key={item.broker}>
              <h3>{BROKER_NAMES[item.broker]}</h3>
              <Badge icon={Landmark} />
              <p className="figure">{formatCount(item.linked)}</p>
              <p className={`note ${item.conflicts ? "bad-text" : "muted"}`}>
                {item.conflicts ? `${formatCount(item.conflicts)} blocked` : "None blocked"}
              </p>
              <p className="note muted small">
                {item.verified_at ? `Checked ${formatTime(item.verified_at)}` : "Not checked yet"}
              </p>
            </article>
          ))}
        </div>
      </section>
      <section>
        <h2>Daily contract update</h2>
        {syncs.length === 0 ? (
          <p className="notice">The first update has not started. It begins within a minute.</p>
        ) : (
          <div className="scroll">
            <table>
              <thead>
                <tr>
                  <th>Market</th>
                  <th>Status</th>
                  <th className="number">Active contracts</th>
                  <th>Last run</th>
                </tr>
              </thead>
              <tbody>
                {syncs.map((run) => {
                  const [tone, label] = SYNC_LABELS[run.status];
                  return (
                    <tr key={run.market}>
                      <td>{MARKET_NAMES[run.market]}</td>
                      <td>
                        <span className={`tag ${tone}`}>{label}</span>
                        {run.error && <div className="small bad-text">{run.error}</div>}
                      </td>
                      <td className="number">{formatCount(active_instruments[run.market])}</td>
                      <td>{formatTime(run.finished_at ?? run.started_at)}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </>
  );
}
