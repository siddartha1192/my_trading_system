import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { type FormEvent, useState } from "react";
import { Link } from "react-router";

import { type Account, api, type Halt, type Trade } from "../api";
import { formatGain, formatMoney, formatPrice, formatTime, gainClass, trimNumber } from "../format";

export const ACCOUNT_KINDS: Record<Account["kind"], string> = {
  paper: "Paper",
  delta_testnet: "Delta testnet",
  delta_live: "Delta, real money",
  fyers_live: "Fyers, real money",
  zerodha_live: "Zerodha, real money",
  kotak_live: "Kotak Neo, real money",
};

export const useAccounts = () =>
  useQuery({ queryKey: ["accounts"], queryFn: api.accounts, refetchInterval: 3_000 });

export function Trading() {
  const accounts = useAccounts();
  const open = useQuery({
    queryKey: ["trades", "open"],
    queryFn: () => api.trades(false),
    refetchInterval: 3_000,
  });
  const closed = useQuery({
    queryKey: ["trades", "closed"],
    queryFn: () => api.trades(true),
    refetchInterval: 15_000,
  });
  const live = accounts.data?.filter((account) => account.is_live && account.is_active) ?? [];
  return (
    <>
      <div className="heading">
        <h1>Trading</h1>
        <nav className="subnav" aria-label="Trading">
          <Link to="/trading/new">New order</Link>
          <Link to="/signals">TradingView</Link>
          <Link to="/trading/strategies">Running strategies</Link>
          <Link to="/trading/orders">Orders</Link>
          <Link to="/trading/accounts">Accounts and limits</Link>
        </nav>
      </div>
      {accounts.data &&
        (live.length === 0 ? (
          <p className="muted">
            No real money is used here. Orders go to paper accounts or to Delta&apos;s testnet.
          </p>
        ) : (
          <p className="notice bad">
            Real money is traded on {live.map((account) => account.name).join(", ")}.
          </p>
        ))}
      {accounts.isError && (
        <p className="notice bad">Accounts are unavailable. {accounts.error.message}</p>
      )}
      {accounts.data?.length === 0 && (
        <p className="notice">
          Start by <Link to="/trading/accounts">adding a paper account</Link>.
        </p>
      )}
      {accounts.data && accounts.data.length > 0 && (
        <>
          <KillSwitch accounts={accounts.data} />
          <section className="grid" aria-label="Accounts">
            {accounts.data
              .filter((account) => account.is_active)
              .map((account) => (
                <AccountCard key={account.id} account={account} />
              ))}
          </section>
          <section>
            <h2>Open trades</h2>
            {open.isError && (
              <p className="notice bad">Trades are unavailable. {open.error.message}</p>
            )}
            {open.data?.length === 0 && <p className="muted">Nothing is open.</p>}
            <div className="stack">
              {open.data?.map((trade) => (
                <OpenTrade key={trade.id} trade={trade} accounts={accounts.data} />
              ))}
            </div>
          </section>
          {closed.data && closed.data.length > 0 && (
            <ClosedTrades trades={closed.data} accounts={accounts.data} />
          )}
        </>
      )}
    </>
  );
}

const LEVELS: Record<Halt["level"], string> = {
  1: "New trades are blocked",
  2: "New trades are blocked and entries are cancelled",
  3: "Everything is being closed and new trades are blocked",
};

function KillSwitch({ accounts }: { accounts: Account[] }) {
  const queryClient = useQueryClient();
  const [scope, setScope] = useState("");
  const [confirming, setConfirming] = useState(false);
  const halts = useQuery({ queryKey: ["halts"], queryFn: api.halts, refetchInterval: 3_000 });
  const refresh = () => {
    setConfirming(false);
    return queryClient.invalidateQueries({ queryKey: ["halts"] });
  };
  const stop = useMutation({
    mutationFn: (level: number) =>
      api.setHalt({ level, account_id: scope ? Number(scope) : null }),
    onSuccess: refresh,
  });
  const resume = useMutation({ mutationFn: api.resume, onSuccess: refresh });
  const nameOf = (id: number) => accounts.find((account) => account.id === id)?.name ?? "";
  const target = scope ? nameOf(Number(scope)) : "every account";
  const problem = stop.error ?? resume.error ?? halts.error;
  return (
    <section className="card">
      <h2>Kill switch</h2>
      {halts.data?.map((halt) => (
        <div className="notice bad kill" key={halt.id} style={{ marginBottom: "0.5rem" }}>
          <div style={{ flex: "1 1 20rem" }}>
            <strong>{LEVELS[halt.level]}</strong> for{" "}
            {halt.strategy ?? (halt.account_id ? nameOf(halt.account_id) : "every account")}
            <div className="small">
              {halt.reason}, {formatTime(halt.set_at)}
              {halt.until && `. Ends ${formatTime(halt.until)}`}
            </div>
          </div>
          {!halt.rule?.includes("day_loss") && (
            <button
              className="quiet"
              onClick={() => resume.mutate(halt.id)}
              disabled={resume.isPending}
            >
              Resume
            </button>
          )}
        </div>
      ))}
      {confirming ? (
        <div className="kill" role="alertdialog" aria-label="Confirm closing everything">
          <span>Close every open trade in {target} at the market price?</span>
          <button className="danger" onClick={() => stop.mutate(3)} disabled={stop.isPending}>
            Yes, close everything
          </button>
          <button className="quiet" onClick={() => setConfirming(false)}>
            Go back
          </button>
        </div>
      ) : (
        <div className="kill">
          <select
            aria-label="What to stop"
            value={scope}
            onChange={(event) => setScope(event.target.value)}
          >
            <option value="">Every account</option>
            {accounts
              .filter((account) => account.is_active)
              .map((account) => (
                <option key={account.id} value={account.id}>
                  {account.name}
                </option>
              ))}
          </select>
          <button className="quiet" onClick={() => stop.mutate(1)} disabled={stop.isPending}>
            Block new trades
          </button>
          <button className="quiet" onClick={() => stop.mutate(2)} disabled={stop.isPending}>
            Also cancel entries
          </button>
          <button className="danger" onClick={() => setConfirming(true)}>
            Close everything
          </button>
        </div>
      )}
      {problem && <p className="bad-text">That did not work. {problem.message}</p>}
    </section>
  );
}

function AccountCard({ account }: { account: Account }) {
  const money = account.currency;
  const { limits } = account;
  const dayLimit = (Number(account.equity) * Number(limits.day_loss_pct)) / 100;
  const marginShare = (Number(account.margin) * 100) / Math.max(Number(account.equity), 1);
  return (
    <article className="card">
      <div className="heading">
        <h3>{account.name}</h3>
        {account.problems.length > 0 ? (
          <span className="tag bad">Paused</span>
        ) : account.worker_running ? (
          <span className="tag good">Ready</span>
        ) : (
          <span className="tag warn">Starting</span>
        )}
      </div>
      <p className={`small ${account.is_live ? "bad-text" : "muted"}`}>
        {ACCOUNT_KINDS[account.kind]}
      </p>
      <div className="figure">{formatMoney(account.equity, money)}</div>
      <p>
        <span className={gainClass(account.day_pnl)}>{formatGain(account.day_pnl, money)}</span>{" "}
        <span className="muted">today</span>
        {account.is_stale && <span className="bad-text small"> (some prices are old)</span>}
      </p>
      <dl className="small">
        <dt>Stops at</dt>
        <dd>{formatMoney(String(-dayLimit), money)} today</dd>
        <dt>Margin</dt>
        <dd>
          {marginShare.toFixed(1)}% of {trimNumber(limits.margin_used_pct)}%
        </dd>
        <dt>Drawdown</dt>
        <dd>
          {Number(account.drawdown_pct).toFixed(1)}% of {trimNumber(limits.drawdown_stop_pct)}%
        </dd>
      </dl>
      {account.problems.map((problem) => (
        <p className="bad-text small" key={problem.code}>
          {problem.message}
          {problem.code === "difference" && <AcceptBroker account={account} />}
        </p>
      ))}
    </article>
  );
}

function AcceptBroker({ account }: { account: Account }) {
  const queryClient = useQueryClient();
  const accept = useMutation({
    mutationFn: () => api.acceptBroker(account.id),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["accounts"] }),
  });
  const asked = account.problems.some((problem) => problem.accept_broker);
  return (
    <>
      <br />
      <button className="link" onClick={() => accept.mutate()} disabled={asked || accept.isPending}>
        {asked ? "Matching the broker…" : "Change our record to match the broker"}
      </button>
    </>
  );
}

const quantity = (value: string) => {
  const text = trimNumber(value);
  return text.startsWith("-") ? `Sold ${text.slice(1)}` : text === "0" ? "Closed" : `Bought ${text}`;
};

function OpenTrade({ trade, accounts }: { trade: Trade; accounts: Account[] }) {
  const queryClient = useQueryClient();
  const [editing, setEditing] = useState(false);
  const account = accounts.find((item) => item.id === trade.account_id);
  const refresh = () => {
    setEditing(false);
    return queryClient.invalidateQueries({ queryKey: ["trades"] });
  };
  const close = useMutation({ mutationFn: () => api.closeTrade(trade.id), onSuccess: refresh });
  const move = useMutation({
    mutationFn: (stop: string) => api.changeStop(trade.id, stop),
    onSuccess: refresh,
  });
  const money = account?.currency ?? "INR";
  const problem = close.error ?? move.error;
  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    move.mutate(String(new FormData(event.currentTarget).get("stop")));
  };
  return (
    <article className="card">
      <div className="heading">
        <div>
          <h3>{trade.name}</h3>
          <p className="muted small">
            {account?.name} · {trade.strategy} · {formatTime(trade.opened_at)}
          </p>
        </div>
        <div style={{ textAlign: "right" }}>
          <strong className={gainClass(trade.pnl)}>{formatGain(trade.pnl, money)}</strong>
          <p className="muted small">after {formatMoney(trade.fees, money)} fees</p>
        </div>
      </div>
      {trade.positions.length === 0 ? (
        <p className="muted">Nothing filled yet.</p>
      ) : (
        <div className="scroll">
          <table>
            <thead>
              <tr>
                <th>Contract</th>
                <th>Holding</th>
                <th className="number">Average</th>
                <th className="number">Now</th>
                <th className="number">Profit or loss</th>
              </tr>
            </thead>
            <tbody>
              {trade.positions.map((position) => (
                <tr key={position.instrument_id}>
                  <td className="code">{position.instrument}</td>
                  <td>{quantity(position.quantity)}</td>
                  <td className="number">{formatPrice(position.average_price)}</td>
                  <td className="number">{position.mark ? formatPrice(position.mark) : "–"}</td>
                  <td className={`number ${gainClass(position.pnl)}`}>
                    {formatGain(position.pnl, money)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      <div className="row" style={{ marginTop: "0.75rem", alignItems: "center" }}>
        {editing ? (
          <form className="row" onSubmit={submit} style={{ alignItems: "center" }}>
            <input
              name="stop"
              type="number"
              step="any"
              min="0"
              required
              aria-label="New stop loss"
              defaultValue={trade.stop_loss ? trimNumber(trade.stop_loss) : ""}
              style={{ width: "9rem" }}
            />
            <button disabled={move.isPending}>Save</button>
            <button type="button" className="quiet" onClick={() => setEditing(false)}>
              Go back
            </button>
          </form>
        ) : (
          <>
            <span className="muted">
              {trade.stop_loss
                ? `Closes if it loses ${formatMoney(trade.stop_loss, money)}`
                : `No stop loss. It can lose ${trade.risk ? formatMoney(trade.risk, money) : "an unknown amount"}`}
            </span>
            <button className="quiet" onClick={() => setEditing(true)}>
              {trade.stop_loss ? "Move closer" : "Add a stop loss"}
            </button>
          </>
        )}
        <button
          className="quiet"
          style={{ marginLeft: "auto" }}
          onClick={() => close.mutate()}
          disabled={trade.is_closing || close.isPending}
        >
          {trade.is_closing ? "Closing…" : "Close trade"}
        </button>
      </div>
      {problem && <p className="bad-text">That did not work. {problem.message}</p>}
    </article>
  );
}

function ClosedTrades({ trades, accounts }: { trades: Trade[]; accounts: Account[] }) {
  return (
    <section>
      <h2>Closed trades</h2>
      <div className="scroll">
        <table>
          <thead>
            <tr>
              <th>Trade</th>
              <th>Account</th>
              <th>Closed</th>
              <th className="number">Fees</th>
              <th className="number">Profit or loss</th>
            </tr>
          </thead>
          <tbody>
            {trades.map((trade) => {
              const account = accounts.find((item) => item.id === trade.account_id);
              const money = account?.currency ?? "INR";
              return (
                <tr key={trade.id}>
                  <td>
                    {trade.name}
                    <div className="muted small">{trade.strategy}</div>
                  </td>
                  <td>{account?.name}</td>
                  <td className="time">{trade.closed_at && formatTime(trade.closed_at)}</td>
                  <td className="number">{formatMoney(trade.fees, money)}</td>
                  <td className={`number ${gainClass(trade.pnl)}`}>
                    {formatGain(trade.pnl, money)}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </section>
  );
}
