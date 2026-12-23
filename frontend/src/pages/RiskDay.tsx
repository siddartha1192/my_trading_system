import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { Receipt, ShieldAlert, TrendingDown, Wallet } from "lucide-react";
import { Link, useSearchParams } from "react-router";

import { type Account, api, type DayReport } from "../api";
import {
  formatClock,
  formatDate,
  formatMoney,
  formatTime,
  todayInIndia,
  trimNumber,
} from "../format";
import { Title } from "../ui";
import { Ask } from "./Copilot";
import { Gain, Tile } from "./BacktestReport";
import { DayChart, RiskNav } from "./Risk";
import { useAccounts } from "./Trading";

/** The account in the address, or the first one with real money. */
export function chooseAccount(accounts: Account[] | undefined, wanted: string | null) {
  return (
    accounts?.find((account) => String(account.id) === wanted) ??
    accounts?.find((account) => account.is_active && account.is_live) ??
    accounts?.find((account) => account.is_active) ??
    accounts?.[0]
  );
}

export function AccountPicker({
  accounts,
  value,
  onChange,
}: {
  accounts: Account[];
  value: number;
  onChange: (id: string) => void;
}) {
  return (
    <label>
      Account
      <select value={value} onChange={(event) => onChange(event.target.value)}>
        {accounts.map((account) => (
          <option key={account.id} value={account.id}>
            {account.name}
            {account.is_live && " (real money)"}
            {!account.is_active && " (switched off)"}
          </option>
        ))}
      </select>
    </label>
  );
}

const shift = (day: string, by: number) => {
  const date = new Date(`${day}T00:00:00Z`);
  date.setUTCDate(date.getUTCDate() + by);
  return date.toISOString().slice(0, 10);
};

export function RiskDay() {
  const [params, setParams] = useSearchParams();
  const accounts = useAccounts();
  const account = chooseAccount(accounts.data, params.get("account"));
  const today = todayInIndia();
  const day = params.get("day") ?? today;
  const choose = (change: Record<string, string>) =>
    setParams({ account: String(account?.id ?? ""), day, ...change }, { replace: true });
  const report = useQuery({
    queryKey: ["risk-day", account?.id, day],
    queryFn: () => api.dayReport(account?.id ?? 0, day),
    enabled: account !== undefined,
    refetchInterval: day === today ? 15_000 : false,
    placeholderData: keepPreviousData,
  });
  return (
    <>
      <div className="heading">
        <Title>Daily report</Title>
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
            Day
            <input
              type="date"
              value={day}
              max={today}
              onChange={(event) => event.target.value && choose({ day: event.target.value })}
            />
          </label>
          <button className="quiet" onClick={() => choose({ day: shift(day, -1) })}>
            Day before
          </button>
          <button
            className="quiet"
            onClick={() => choose({ day: shift(day, 1) })}
            disabled={day >= today}
          >
            Day after
          </button>
          <Ask text={`Explain the result of account ${account.id} (${account.name}) on ${day}.`}>
            Explain this day
          </Ask>
        </div>
      )}
      {report.isError && (
        <p className="notice bad">This day is unavailable. {report.error.message}</p>
      )}
      {report.data && !report.isPlaceholderData && (
        <Day report={report.data} isToday={day === today} />
      )}
    </>
  );
}

function Day({ report, isToday }: { report: DayReport; isToday: boolean }) {
  const { currency } = report;
  if (!report.is_recorded && report.fills === 0 && report.orders === 0) {
    return (
      <p className="notice">
        Nothing is recorded for {formatDate(report.day)}. The account was not in use, or the system
        was not running.
      </p>
    );
  }
  const amount = (value: string) => formatMoney(value, currency);
  return (
    <>
      <p className="muted">
        {formatDate(report.day)}, midnight to midnight in India.
        {isToday && " The day is not over, so this still changes."}
        {!isToday && report.is_estimate && " Some prices at the end of the day were old."}
      </p>
      {!report.is_recorded && (
        <p className="notice bad">
          The system did not save results on this day, so the result below is not complete. The
          orders and fills are.
        </p>
      )}
      <section className="grid" aria-label="Main figures">
        <Tile icon={Wallet} hue="indigo"
          label="Result after charges"
          note={`${amount(report.opening_equity)} became ${amount(report.closing_equity)}`}
        >
          <Gain value={Number(report.net)} currency={currency} />
        </Tile>
        <Tile icon={Receipt} hue="sky"
          label="Charges and taxes"
          note={
            <>
              Before them: <Gain value={Number(report.gross)} currency={currency} />
            </>
          }
        >
          {amount(report.charges)}
        </Tile>
        <Tile icon={TrendingDown} hue="amber"
          label="Lowest point"
          note={
            <>
              Highest: <Gain value={Number(report.highest)} currency={currency} />
            </>
          }
        >
          <Gain value={Number(report.lowest)} currency={currency} />
        </Tile>
        <Tile icon={ShieldAlert} hue="orange"
          label="Most at risk"
          note={`For a market move of up to 5%. Most margin: ${amount(report.most_margin)}`}
        >
          {report.worst_exposure === null ? (
            "–"
          ) : (
            <Gain value={Number(report.worst_exposure)} currency={currency} />
          )}
        </Tile>
      </section>
      {report.course.length > 1 && (
        <section>
          <DayChart label="Result through the day" rows={report.course} currency={currency} />
        </section>
      )}
      {report.stops.length > 0 && (
        <section>
          <h2>Trading was stopped</h2>
          <ul>
            {report.stops.map((stop) => (
              <li key={stop.at + stop.reason}>
                {formatClock(stop.at)}: {stop.reason}
              </li>
            ))}
          </ul>
        </section>
      )}
      {report.strategies.length > 0 && (
        <section>
          <h2>By strategy</h2>
          <div className="scroll">
            <table>
              <thead>
                <tr>
                  <th>Strategy</th>
                  <th className="number">Charges</th>
                  <th className="number">After charges</th>
                </tr>
              </thead>
              <tbody>
                {report.strategies.map((row) => (
                  <tr key={row.name}>
                    <td>{row.name}</td>
                    <td className="number">{amount(row.charges)}</td>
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
      {report.trades.length > 0 && (
        <section>
          <h2>Trades that ended</h2>
          <div className="scroll">
            <table>
              <thead>
                <tr>
                  <th>Trade</th>
                  <th>Opened</th>
                  <th>Closed</th>
                  <th className="number">Charges</th>
                  <th className="number">Whole result</th>
                </tr>
              </thead>
              <tbody>
                {report.trades.map((row) => (
                  <tr key={row.id}>
                    <td>
                      {row.name}
                      <div className="muted small">{row.strategy}</div>
                    </td>
                    <td className="time">{formatTime(row.opened_at)}</td>
                    <td className="time">{formatTime(row.closed_at)}</td>
                    <td className="number">{amount(row.charges)}</td>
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
      <section className="split">
        <div>
          <h2>Orders</h2>
          <dl>
            <dt>Filled completely</dt>
            <dd>
              {report.orders_filled} of {report.orders}
            </dd>
            <dt>Closed by a stop loss</dt>
            <dd>{report.stops_reached}</dd>
            <dt>Slippage</dt>
            <dd>
              {Math.abs(Number(report.slippage)) < 0.005
                ? "None"
                : Number(report.slippage) > 0
                ? `Cost ${amount(report.slippage)}`
                : `Gained ${amount(String(-Number(report.slippage)))}`}
            </dd>
          </dl>
          {report.refused.length > 0 && (
            <>
              <h3>Not filled</h3>
              <ul>
                {report.refused.map((row) => (
                  <li key={row.at + row.trade}>
                    {formatClock(row.at)}, {row.trade}: {row.reason}
                  </li>
                ))}
              </ul>
            </>
          )}
        </div>
        <div>
          <h2>Compare with your broker</h2>
          <dl>
            <dt>Fills</dt>
            <dd>{report.fills}</dd>
            <dt>Bought</dt>
            <dd>{amount(report.bought)}</dd>
            <dt>Sold</dt>
            <dd>{amount(report.sold)}</dd>
            <dt>Charges on them</dt>
            <dd>{amount(report.fill_charges)}</dd>
          </dl>
          <p className="muted small">
            {report.is_live
              ? "Quantities and prices should equal the broker's contract note. Charges are worked out by this system, so small differences are normal."
              : "This account does not use real money, so there is no contract note."}
          </p>
          {report.fills > 0 && (
            <a href={`/api/risk/accounts/${report.account_id}/days/${report.day}/fills.csv`}>
              Download all fills (CSV)
            </a>
          )}
        </div>
      </section>
      <section>
        <h2>{isToday ? "Held now" : "Held overnight"}</h2>
        {report.held.length === 0 ? (
          <p className="muted">Nothing.</p>
        ) : (
          <ul className="card list">
            {report.held.map((row) => (
              <li key={row.trade + row.instrument}>
                <span className={`side ${Number(row.quantity) < 0 ? "sell" : "buy"}`}>
                  {Number(row.quantity) < 0 ? "Sold" : "Bought"}
                </span>
                <div>
                  {trimNumber(row.quantity).replace("-", "")} of{" "}
                  <span className="code">{row.instrument}</span>
                  <div className="muted small">{row.trade}</div>
                </div>
              </li>
            ))}
          </ul>
        )}
      </section>
    </>
  );
}
