import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ChartNoAxesCombined, OctagonX, Plus, Wallet } from "lucide-react";
import { type FormEvent, useState } from "react";
import { Link } from "react-router";

import { type Account, api, type Halt, type StopOrder, type Trade } from "../api";
import {
  formatGain,
  formatMoney,
  formatPrice,
  formatShort,
  formatTime,
  gainClass,
  trimNumber,
} from "../format";
import { Badge, Empty, type Hue, Meter, Title, TradingNav } from "../ui";

export const ACCOUNT_KINDS: Record<Account["kind"], string> = {
  paper: "Paper",
  delta_testnet: "Delta testnet",
  delta_live: "Delta, real money",
  fyers_live: "Fyers, real money",
  zerodha_live: "Zerodha, real money",
  kotak_live: "Kotak Neo, real money",
};

const BROKER_HUES: Record<Account["kind"], Hue> = {
  paper: "sky",
  delta_testnet: "teal",
  delta_live: "orange",
  fyers_live: "blue",
  zerodha_live: "amber",
  kotak_live: "fuchsia",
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
        <Title>Trading</Title>
        <TradingNav />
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
      )}
      {accounts.data && accounts.data.length > 0 && (
        <>
          <KillSwitch accounts={accounts.data} />
          <section className="grid accounts" aria-label="Accounts">
            {accounts.data
              .filter((account) => account.is_active)
              .map((account) => (
                <AccountCard key={account.id} account={account} />
              ))}
            <Link to="/trading/accounts" className="add-card">
              <Badge icon={Plus} />
              Add an account
            </Link>
          </section>
          <section>
            <h2>
              Open trades
              {open.data && open.data.length > 0 && (
                <span className="count">{open.data.length}</span>
              )}
            </h2>
            {open.isError && (
              <p className="notice bad">Trades are unavailable. {open.error.message}</p>
            )}
            {open.data?.length === 0 && (
              <Empty
                icon={ChartNoAxesCombined}
                title="Nothing is open"
                actions={
                  <>
                    <Link to="/trading/new" className="button">
                      New order
                    </Link>
                    <Link to="/lab" className="button quiet">
                      Write a strategy
                    </Link>
                    <Link to="/signals" className="button quiet">
                      Connect TradingView
                    </Link>
                  </>
                }
              >
                Trades appear here as soon as they fill, with their result and stop loss.
              </Empty>
            )}
            <div className="stack" style={{ marginTop: "0.75rem" }}>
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
    <section className="card kill-switch">
      <Badge icon={OctagonX} />
      <div>
        <h2>Kill switch</h2>
        <p className="muted small">Stops trading at once, by hand.</p>
      </div>
      {halts.data?.map((halt) => (
        <div className="notice bad kill" key={halt.id}>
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
  const lost = Math.max(0, -Number(account.day_pnl));
  const drawdown = Number(account.drawdown_pct);
  const dayLimit = (Number(account.equity) * Number(limits.day_loss_pct)) / 100;
  const marginShare = (Number(account.margin) * 100) / Math.max(Number(account.equity), 1);
  return (
    <article className={`card account-card hue-${BROKER_HUES[account.kind]} ${account.is_live ? "real" : ""}`}>
      <div className="heading">
        <div>
          <Badge icon={Wallet} />
          <div>
            <h3>{account.name}</h3>
            <p className={`small ${account.is_live ? "bad-text" : "muted"}`}>
              {ACCOUNT_KINDS[account.kind]}
            </p>
          </div>
        </div>
        {account.problems.length > 0 ? (
          <span className="tag bad">Paused</span>
        ) : account.worker_running ? (
          <span className="tag good">Ready</span>
        ) : (
          <span className="tag warn">Starting</span>
        )}
      </div>
      <div className="figure">{formatMoney(account.equity, money)}</div>
      <p>
        <strong className={gainClass(account.day_pnl)}>
          {formatGain(account.day_pnl, money)}
        </strong>{" "}
        <span className="muted">today</span>
        {account.is_stale && <span className="bad-text small"> (some prices are old)</span>}
      </p>
      {account.problems.map((problem) => (
        <p className="bad-text small" key={problem.code}>
          {problem.message}
          {problem.code === "difference" && <AcceptBroker account={account} />}
        </p>
      ))}
      <div className="uses">
        <div>
          <span className="muted">Stops at</span>
          <strong>{formatShort(-dayLimit, money)} today</strong>
          <Meter share={lost / Math.max(dayLimit, 0.01)} />
        </div>
        <div>
          <span className="muted">Margin</span>
          <strong>
            {marginShare.toFixed(1)}% of {trimNumber(limits.margin_used_pct)}%
          </strong>
          <Meter share={marginShare / Number(limits.margin_used_pct)} />
        </div>
        <div>
          <span className="muted">Drawdown</span>
          <strong>
            {drawdown.toFixed(1)}% of {trimNumber(limits.drawdown_stop_pct)}%
          </strong>
          <Meter share={drawdown / Number(limits.drawdown_stop_pct)} />
        </div>
      </div>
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

function Holding({ quantity }: { quantity: string }) {
  const text = trimNumber(quantity);
  if (text === "0") return <span className="muted">Closed</span>;
  const isSold = text.startsWith("-");
  return (
    <>
      <span className={`side ${isSold ? "sell" : "buy"}`}>{isSold ? "Sold" : "Bought"}</span>
      {isSold ? text.slice(1) : text}
    </>
  );
}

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
            {trade.is_intraday &&
              ` · Intraday${trade.closes_at ? `, closed by itself at ${trade.closes_at.slice(0, 5)}` : ""}`}
          </p>
        </div>
        <div style={{ textAlign: "right" }}>
          <span className={`result ${gainClass(trade.pnl)}`}>{formatGain(trade.pnl, money)}</span>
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
                  <td className="time">
                    <Holding quantity={position.quantity} />
                  </td>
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
                : `No stop loss for the whole trade. It can lose ${trade.risk ? formatMoney(trade.risk, money) : "an unknown amount"}`}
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
      {trade.can_have_stop_order && !trade.is_closing && <StopOrders trade={trade} />}
      {problem && <p className="bad-text">That did not work. {problem.message}</p>}
    </article>
  );
}

const describe = (stop: StopOrder) => {
  const price = formatPrice(stop.price);
  if (stop.state === "waiting")
    return `At the broker: sells ${trimNumber(stop.quantity ?? "0")} if the price falls to ${price}`;
  if (stop.state === "placing") return `On its way to the broker: sells if the price falls to ${price}`;
  return `Only watched by this system: sells if the price falls to ${price}`;
};

/** The orders that wait at the broker to sell what was bought. */
function StopOrders({ trade }: { trade: Trade }) {
  const queryClient = useQueryClient();
  const [moving, setMoving] = useState<number | null>(null);
  const change = useMutation({
    mutationFn: (body: Parameters<typeof api.changeStopOrder>[1]) =>
      api.changeStopOrder(trade.id, body),
    onSuccess: () => {
      setMoving(null);
      return queryClient.invalidateQueries({ queryKey: ["trades"] });
    },
  });
  const having = trade.positions.filter((position) => position.stop_order);
  const failed = trade.stop_order_on && having.some((position) => position.stop_order?.problem);
  const value = (event: FormEvent<HTMLFormElement>, name: string) => {
    event.preventDefault();
    return String(new FormData(event.currentTarget).get(name));
  };
  return (
    <div className="stack" style={{ marginTop: "0.75rem", gap: "0.5rem" }}>
      {having.length === 0 ? (
        <form
          className="row"
          style={{ alignItems: "center" }}
          onSubmit={(event) => change.mutate({ on: true, percent: value(event, "percent") })}
        >
          <label className="row" style={{ alignItems: "center" }}>
            Stop order at the broker, % below the buying price
            <input
              name="percent"
              type="number"
              min="0.1"
              max="99"
              step="0.1"
              required
              defaultValue="10"
              style={{ width: "6rem" }}
            />
          </label>
          <button className="quiet" disabled={change.isPending}>
            Place it
          </button>
        </form>
      ) : (
        <>
          <label className="check">
            <input
              type="checkbox"
              checked={trade.stop_order_on}
              disabled={change.isPending}
              onChange={(event) => change.mutate({ on: event.target.checked })}
            />
            Keep a stop-loss order at the broker
          </label>
          {having.map(({ instrument_id, instrument, stop_order: stop }) =>
            stop === null ? null : moving === instrument_id ? (
              <form
                key={instrument_id}
                className="row"
                style={{ alignItems: "center" }}
                onSubmit={(event) =>
                  change.mutate({
                    on: trade.stop_order_on,
                    instrument_id,
                    price: value(event, "price"),
                  })
                }
              >
                <input
                  name="price"
                  type="number"
                  min={trimNumber(stop.price)}
                  step="any"
                  required
                  aria-label={`New stop price for ${instrument}`}
                  defaultValue={trimNumber(stop.price)}
                  style={{ width: "9rem" }}
                />
                <button disabled={change.isPending}>Save</button>
                <button type="button" className="quiet" onClick={() => setMoving(null)}>
                  Go back
                </button>
              </form>
            ) : (
              <div key={instrument_id} className="row" style={{ alignItems: "center" }}>
                <span className="muted">
                  {having.length > 1 && <span className="code">{instrument} </span>}
                  {describe(stop)}
                  {stop.problem && <span className="bad-text">. {stop.problem}</span>}
                </span>
                <button className="quiet" onClick={() => setMoving(instrument_id)}>
                  Move closer
                </button>
              </div>
            ),
          )}
          {failed && (
            <div>
              <button
                className="quiet"
                onClick={() => change.mutate({ on: true })}
                disabled={change.isPending}
              >
                Place it again
              </button>
            </div>
          )}
        </>
      )}
      {change.isError && <p className="bad-text">That did not work. {change.error.message}</p>}
    </div>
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
