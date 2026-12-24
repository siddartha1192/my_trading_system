import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Bell } from "lucide-react";
import { useState } from "react";
import { Link, useNavigate, useParams } from "react-router";

import {
  api,
  type Currency,
  type FullSignal,
  type Signal,
  type SignalEvent,
  type SignalSlot,
  type SignalTrade,
} from "../api";
import { formatGain, formatPrice, formatTime, gainClass, trimNumber } from "../format";
import { Back, Empty, Loading, Title } from "../ui";
import { Checks } from "./OrderHistory";

const TRADE_STATE: Record<SignalTrade["state"], string> = {
  opening: "Opening",
  open: "Open",
  closing: "Closing",
  closed: "Closed",
  refused: "Not opened",
};
const SIZE: Record<Signal["accounts"][number]["size_by"], (size: string) => string> = {
  lots: (size) => `${size} ${size === "1" ? "lot" : "lots"}`,
  capital: (size) => `${size}% of the capital`,
  risk: (size) => `risking ${size}% of the capital`,
};

export const LiveTag = () => <span className="tag bad">Real money</span>;
export const PaperTag = () => <span className="tag paper">Paper</span>;

const capital = (text: string) => text.charAt(0).toUpperCase() + text.slice(1);

function slotText(slot: SignalSlot | null) {
  if (!slot) return "nothing";
  if (slot.type === "strategy") return `the option strategy ${slot.name}`;
  return `${slot.side === "buy" ? "buy" : "sell"} ${slot.name}`;
}

const currencyOf = (signal: Signal, accountId: number): Currency =>
  signal.accounts.find((item) => item.account_id === accountId)?.currency ??
  (signal.market === "india" ? "INR" : "USD");

const useSignal = (id: number) =>
  useQuery({ queryKey: ["signals", id], queryFn: () => api.signal(id), refetchInterval: 2_000 });

export function Signals() {
  const signals = useQuery({ queryKey: ["signals"], queryFn: api.signals, refetchInterval: 3_000 });
  return (
    <>
      <div className="heading">
        <Title>TradingView</Title>
        <Link to="/signals/new" className="button">New signal</Link>
      </div>
      <p className="muted">
        A signal gives TradingView an address to send its alerts to, and says what each alert trades
        and on which accounts.
      </p>
      {signals.isError && !signals.data && (
        <p className="notice bad">Signals are unavailable. {signals.error.message}</p>
      )}
      {signals.data?.length === 0 && (
        <Empty
          icon={Bell}
          title="No signals yet"
          actions={
            <Link to="/signals/new" className="button">
              Create your first signal
            </Link>
          }
        >
          Use a paper account, and send it a test alert before you connect TradingView.
        </Empty>
      )}
      {signals.data && signals.data.length > 0 && (
        <div className="scroll">
          <table>
            <thead>
              <tr>
                <th>Signal</th>
                <th>Accounts</th>
                <th>Now</th>
                <th>Last alert</th>
              </tr>
            </thead>
            <tbody>
              {signals.data.map((signal) => (
                <tr key={signal.id}>
                  <td>
                    <Link to={`/signals/${signal.id}`}>{signal.name}</Link>
                  </td>
                  <td>
                    {signal.accounts.length === 0 && <span className="muted">None</span>}
                    {signal.accounts.map((account) => (
                      <div key={account.account_id}>
                        {account.account} {account.is_live && <LiveTag />}
                      </div>
                    ))}
                  </td>
                  <td>
                    {!signal.is_on && <div className="muted">Switched off</div>}
                    {signal.held.map((trade) => (
                      <TradeText
                        key={trade.id}
                        trade={trade}
                        currency={currencyOf(signal, trade.account_id)}
                      />
                    ))}
                    {signal.is_on && signal.held.length === 0 && (
                      <span className="muted">Waiting for an alert</span>
                    )}
                  </td>
                  <td className="time">
                    {signal.last_alert_at ? formatTime(signal.last_alert_at) : "–"}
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

function TradeText({ trade, currency }: { trade: SignalTrade; currency: Currency }) {
  return (
    <div>
      {TRADE_STATE[trade.state]}
      {trade.pnl !== null && (
        <>
          {" "}
          <span className={gainClass(trade.pnl)}>{formatGain(trade.pnl, currency)}</span>
        </>
      )}
    </div>
  );
}

export function SignalPage() {
  const id = Number(useParams().id);
  const signal = useSignal(id);
  if (signal.isError && !signal.data) {
    return (
      <p className="notice bad">
        This signal is unavailable. {signal.error.message}{" "}
        <Link to="/signals">See all signals</Link>
      </p>
    );
  }
  if (!signal.data) return <Loading />;
  return (
    <>
      <Back to="/signals">TradingView</Back>
      <Heading signal={signal.data} />
      <Settings signal={signal.data} />
      <Held signal={signal.data} />
      <Connect signal={signal.data} />
      <TryOut signal={signal.data} />
      <Log signal={signal.data} />
    </>
  );
}

function Heading({ signal }: { signal: FullSignal }) {
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const change = useMutation({
    mutationFn: ({ isOn, close }: { isOn: boolean; close: boolean }) =>
      api.switchSignal(signal.id, isOn, close),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["signals"] }),
  });
  const remove = useMutation({
    mutationFn: () => api.removeSignal(signal.id),
    onSuccess: async () => {
      await navigate("/signals");
      await queryClient.invalidateQueries({ queryKey: ["signals"] });
    },
  });
  const busy = change.isPending || remove.isPending;
  const holds = signal.held.length > 0;
  const problem = change.error ?? remove.error;
  return (
    <>
      <div className="heading">
        <Title>{signal.name}</Title>
        <span className={`tag ${signal.is_on ? "good" : ""}`}>{signal.is_on ? "On" : "Off"}</span>
      </div>
      <div className="row" style={{ marginBottom: "0.75rem" }}>
        <button
          className="quiet"
          disabled={busy}
          onClick={() => change.mutate({ isOn: !signal.is_on, close: false })}
        >
          {signal.is_on ? "Switch off" : "Switch on"}
        </button>
        {holds && (
          <button
            className="quiet"
            disabled={busy}
            onClick={() => {
              if (window.confirm("Close everything this signal holds, and switch it off?"))
                change.mutate({ isOn: false, close: true });
            }}
          >
            Close and switch off
          </button>
        )}
        <Link className="button quiet" to={`/signals/${signal.id}/edit`}>
          Edit
        </Link>
        {!holds && (
          <button
            className="quiet"
            disabled={busy}
            onClick={() => {
              if (window.confirm(`Remove ${signal.name}? Its address stops working.`))
                remove.mutate();
            }}
          >
            Remove
          </button>
        )}
      </div>
      {problem && <p className="bad-text">That did not work. {problem.message}</p>}
      {!signal.is_on && (
        <p className="notice">
          Switched off: alerts open nothing new. An alert to close is still followed.
        </p>
      )}
    </>
  );
}

export function Settings({ signal, who = "Chart" }: { signal: FullSignal; who?: string }) {
  return (
    <section>
      <dl>
        {signal.mode === "position" ? (
          <>
            <dt>{who} is long</dt>
            <dd>{capital(slotText(signal.on_long))}</dd>
            <dt>{who} is short</dt>
            <dd>{capital(slotText(signal.on_short))}</dd>
          </>
        ) : (
          <>
            <dt>Trades</dt>
            <dd>The contracts each alert names</dd>
          </>
        )}
        <dt>Stop loss</dt>
        <dd>
          {signal.stop_pct
            ? `When a contract moves ${trimNumber(signal.stop_pct)}% against it`
            : "The strategy's own, and the account's limit for one trade"}
        </dd>
        <dt>New trades</dt>
        <dd>
          {signal.entries_from} to {signal.entries_until} India time, at most{" "}
          {signal.max_trades_per_day} a day for each account
          {signal.close_at && `. Everything is closed at ${signal.close_at}`}
        </dd>
        <dt>Accounts</dt>
        <dd>
          {signal.accounts.length === 0 && "None, so alerts trade nothing"}
          {signal.accounts.map((account) => (
            <div key={account.account_id}>
              {account.account}, {SIZE[account.size_by](trimNumber(account.size))}{" "}
              {account.is_live && <LiveTag />}
              {!account.is_active && <span className="bad-text"> The account is switched off</span>}
            </div>
          ))}
        </dd>
      </dl>
    </section>
  );
}

export function Held({ signal }: { signal: FullSignal }) {
  if (signal.held.length === 0) return null;
  return (
    <section>
      <h2>What it holds</h2>
      <div className="scroll">
        <table>
          <thead>
            <tr>
              <th>Trade</th>
              <th>Account</th>
              <th>Since</th>
              <th className="number">Result so far</th>
              <th>State</th>
            </tr>
          </thead>
          <tbody>
            {signal.held.map((trade) => {
              const currency = currencyOf(signal, trade.account_id);
              return (
                <tr key={trade.id}>
                  <td>
                    {trade.run_id ? (
                      <Link to={`/trading/strategies/${trade.run_id}`}>{trade.name}</Link>
                    ) : (
                      trade.name
                    )}
                  </td>
                  <td>
                    {signal.accounts.find((item) => item.account_id === trade.account_id)?.account}
                  </td>
                  <td className="time">{formatTime(trade.started_at)}</td>
                  <td className="number">
                    {trade.pnl === null ? (
                      "–"
                    ) : (
                      <span className={gainClass(trade.pnl)}>
                        {formatGain(trade.pnl, currency)}
                      </span>
                    )}
                  </td>
                  <td>
                    {TRADE_STATE[trade.state]}
                    {trade.detail && <div className="muted small">{trade.detail}</div>}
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

// Connecting TradingView

const STRATEGY_MESSAGE =
  '{"position": "{{strategy.market_position}}", "before": "{{strategy.prev_market_position}}", "sent": "{{timenow}}"}';

const PINE = `//@version=6
//@strategy_alert_message ${STRATEGY_MESSAGE}
strategy("Supertrend alerts", overlay = true, process_orders_on_close = true)

length = input.int(10, "ATR length")
factor = input.float(3.0, "Factor")
[line, direction] = ta.supertrend(factor, length)
turned = ta.change(direction)

if turned < 0
    strategy.entry("Long", strategy.long)
if turned > 0
    strategy.entry("Short", strategy.short)

plot(line, "Supertrend", direction < 0 ? color.teal : color.red)`;

function Copy({ text, label, rows }: { text: string; label: string; rows?: number }) {
  const [copied, setCopied] = useState(false);
  const copy = async () => {
    // Browsers only allow this on https and localhost. Elsewhere the text can be selected.
    await navigator.clipboard?.writeText(text);
    setCopied(true);
    window.setTimeout(() => setCopied(false), 2_000);
  };
  return (
    <div className="copy">
      {rows ? (
        <textarea
          readOnly
          className="code"
          aria-label={label}
          rows={rows}
          value={text}
          onFocus={(event) => event.target.select()}
        />
      ) : (
        <input
          readOnly
          className="code"
          aria-label={label}
          value={text}
          onFocus={(event) => event.target.select()}
        />
      )}
      {"clipboard" in navigator && (
        <button className="quiet" onClick={() => void copy()}>
          {copied ? "Copied" : "Copy"}
        </button>
      )}
    </div>
  );
}

function Connect({ signal }: { signal: FullSignal }) {
  const queryClient = useQueryClient();
  const renew = useMutation({
    mutationFn: () => api.newSignalAddress(signal.id),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["signals"] }),
  });
  const { protocol, port, origin } = window.location;
  const reachable = protocol === "https:" && port === "";
  const orders =
    signal.market === "india"
      ? "NIFTY1! buy 1\nSBIN sell 10\nclose all"
      : "BTCUSD buy 10\nclose all";
  return (
    <section>
      <h2>Connect TradingView</h2>
      {!reachable && (
        <p className="notice">
          TradingView cannot reach this address yet. It only sends alerts to a public site on the
          standard ports, and yours is open at <span className="code">{origin}</span>. The README
          shows how to put the system on a domain with https.
        </p>
      )}
      <ol className="steps">
        <li>
          In TradingView, add an alert to your chart. Under Notifications, turn on Webhook URL and
          paste this address. It needs a paid TradingView plan with two-factor sign-in switched on.
          <Copy label="Webhook address" text={`${origin}${signal.path}`} />
          <p className="muted small">
            Keep the address secret: whoever knows it could send alerts.
            {!signal.any_sender && " Alerts are only accepted from TradingView's own servers."}{" "}
            <button
              className="link"
              disabled={renew.isPending}
              onClick={() => {
                if (window.confirm("Make a new address? The old one stops working at once."))
                  renew.mutate();
              }}
            >
              Make a new address
            </button>
          </p>
          {renew.isError && <p className="bad-text">Not changed. {renew.error.message}</p>}
        </li>
        {signal.mode === "position" ? (
          <li>
            Replace the alert&apos;s message.
            <p className="muted">
              For a strategy script, use one alert with this message. Set it to “Order fills only”.
            </p>
            <Copy label="Message for a strategy script" rows={3} text={STRATEGY_MESSAGE} />
            <p className="muted">
              For an indicator, make one alert for each event, with one of these words as the whole
              message. Set it to trigger once per bar close.
            </p>
            <div className="row">
              {["buy", "sell", "exit"].map((word) => (
                <Copy key={word} label={`Message to ${word}`} text={word} />
              ))}
            </div>
          </li>
        ) : (
          <li>
            Replace the alert&apos;s message with one order per line: a symbol, buy or sell, and the
            number of lots. An order against what it holds closes that first.
            <Copy label="Example orders" rows={3} text={orders} />
            <p className="muted small">
              Symbols can be written as TradingView, {signal.market === "india" ? "Fyers" : "Delta"}{" "}
              or this system writes them. The lots are multiplied by the size of each account.
            </p>
          </li>
        )}
        <li>Create the alert. What it did appears at the bottom of this page.</li>
      </ol>
      {signal.mode === "position" && (
        <details>
          <summary>Example strategy script</summary>
          <p className="muted small">
            Paste it into the Pine Editor and add it to a chart. It fills in the message by itself.
            It shows how alerts work and is not advice to trade it.
          </p>
          <Copy label="Example strategy script" rows={17} text={PINE} />
        </details>
      )}
    </section>
  );
}

// Trying it

function TryOut({ signal }: { signal: FullSignal }) {
  const queryClient = useQueryClient();
  const [message, setMessage] = useState("");
  const live = signal.accounts.filter((account) => account.is_live);
  const check = useMutation({ mutationFn: () => api.trySignal(signal.id, message) });
  const send = useMutation({
    mutationFn: () => api.sendSignal(signal.id, message, live.length > 0),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["signals"] }),
  });
  const examples =
    signal.mode === "position"
      ? ["buy", "sell", "exit"]
      : signal.market === "india"
        ? ["NIFTY1! buy 1", "close all"]
        : ["BTCUSD buy 1", "close all"];
  const problem = check.error ?? send.error;
  const result = check.data;
  return (
    <section>
      <h2>Try an alert</h2>
      <p className="muted">
        Checking places nothing. Sending does exactly what the same alert from TradingView would.
      </p>
      <div className="stack">
        <label>
          Message
          <textarea
            className="code"
            rows={2}
            maxLength={8000}
            value={message}
            onChange={(event) => {
              setMessage(event.target.value);
              check.reset();
              send.reset();
            }}
          />
        </label>
        <div className="row" style={{ alignItems: "center" }}>
          <span className="muted small">Fill in:</span>
          {examples.map((example) => (
            <button
              key={example}
              className="quiet"
              onClick={() => {
                setMessage(example);
                check.reset();
                send.reset();
              }}
            >
              {example}
            </button>
          ))}
        </div>
        <div className="row">
          <button disabled={!message.trim() || check.isPending} onClick={() => check.mutate()}>
            {check.isPending ? "Checking…" : "Check"}
          </button>
          <button
            className={live.length ? "danger" : "quiet"}
            disabled={!message.trim() || send.isPending}
            onClick={() => {
              const names = live.map((account) => account.account).join(", ");
              if (live.length && !window.confirm(`This trades real money on ${names}. Send it?`))
                return;
              send.mutate();
            }}
          >
            {live.length ? "Send with real money" : "Send now"}
          </button>
        </div>
      </div>
      {problem && <p className="bad-text">That did not work. {problem.message}</p>}
      {send.isSuccess && <p>Sent. See what it did below.</p>}
      {result?.problem && <p className="notice bad">{result.problem}.</p>}
      {result?.meaning && (
        <div className="stack" style={{ marginTop: "1rem" }}>
          <p>
            <strong>{result.meaning}.</strong> For an account that holds nothing yet:
          </p>
          {result.accounts.length === 0 && (
            <p className="muted">No account is chosen, so nothing would happen.</p>
          )}
          {result.accounts.map((account) => (
            <article className="card" key={account.account_id}>
              <div className="heading">
                <h3>{account.account}</h3>
                <span className={`tag ${account.ok ? "good" : "bad"}`}>
                  {account.ok ? "Would go through" : "Would be refused"}
                </span>
              </div>
              <p>{account.detail}.</p>
              {account.legs.map((leg) => (
                <div key={leg.symbol}>
                  {leg.side === "buy" ? "Buy" : "Sell"} {trimNumber(leg.lots)}{" "}
                  <span className="code">{leg.symbol}</span>
                  {leg.price && ` at about ${formatPrice(leg.price)}`}
                </div>
              ))}
              {account.checks.length > 0 && <Checks checks={account.checks} />}
            </article>
          ))}
        </div>
      )}
    </section>
  );
}

// What alerts did

const EVENT_STATE: Record<SignalEvent["state"], [label: string, tone: string]> = {
  new: ["Being handled", "warn"],
  handled: ["Handled", "good"],
  ignored: ["Ignored", ""],
  refused: ["Not usable", "bad"],
};
const RESULT: Record<SignalEvent["results"][number]["state"], string> = {
  waiting: "Waiting",
  opened: "Opened",
  closed: "Closed",
  nothing: "No change",
  refused: "No trade",
};

export function Log({ signal, title = "Alerts" }: { signal: FullSignal; title?: string }) {
  const events = useInfiniteQuery({
    queryKey: ["signals", signal.id, "events"],
    queryFn: ({ pageParam }) => api.signalEvents(signal.id, pageParam),
    initialPageParam: null as number | null,
    getNextPageParam: (page) => (page.length === 30 ? (page.at(-1)?.id ?? null) : null),
    refetchInterval: 2_000,
  });
  const rows = events.data?.pages.flat() ?? [];
  return (
    <section>
      <h2>{title}</h2>
      {events.isError && <p className="notice bad">Unavailable. {events.error.message}</p>}
      {events.isSuccess && rows.length === 0 && <p className="muted">None yet.</p>}
      {rows.length > 0 && (
        <div className="scroll">
          <table>
            <thead>
              <tr>
                <th>Arrived</th>
                <th>Alert</th>
                <th>What it did</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((event) => (
                <EventRow key={event.id} event={event} signal={signal} />
              ))}
            </tbody>
          </table>
        </div>
      )}
      {events.hasNextPage && (
        <button
          className="quiet"
          style={{ marginTop: "0.75rem" }}
          disabled={events.isFetchingNextPage}
          onClick={() => void events.fetchNextPage()}
        >
          Show older alerts
        </button>
      )}
    </section>
  );
}

function EventRow({ event, signal }: { event: SignalEvent; signal: FullSignal }) {
  const [label, tone] = EVENT_STATE[event.state];
  return (
    <tr>
      <td className="time">
        {formatTime(event.received_at)}
        <div className="muted small">
          {event.source === "dashboard" ? "Sent from this page" : `From ${event.sender}`}
        </div>
      </td>
      <td>
        {event.meaning ?? "Not understood"}
        <details>
          <summary className="muted small">Message</summary>
          <div className="code">{event.body || "(empty)"}</div>
        </details>
      </td>
      <td>
        {event.results.length === 0 && (
          <>
            <span className={`tag ${tone}`}>{label}</span> {event.outcome}
          </>
        )}
        {event.results.map((result) => (
          <div key={result.account_id}>
            {result.account}:{" "}
            {result.state === "opened" && result.trade?.state === "refused" ? (
              <>
                <strong>{RESULT.refused}.</strong>{" "}
                <span className="bad-text">{result.trade.detail}</span>
              </>
            ) : (
              <>
                <strong>{RESULT[result.state]}.</strong> {result.detail}
              </>
            )}
            {result.trade && result.state === "opened" && result.trade.state !== "refused" && (
              <>
                {". "}
                {TRADE_STATE[result.trade.state]}
                {result.trade.pnl !== null && (
                  <>
                    {" "}
                    <span className={gainClass(result.trade.pnl)}>
                      {formatGain(result.trade.pnl, currencyOf(signal, result.account_id))}
                    </span>
                  </>
                )}
              </>
            )}
          </div>
        ))}
      </td>
    </tr>
  );
}
