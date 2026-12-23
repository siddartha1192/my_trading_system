import { keepPreviousData, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { type FormEvent, useDeferredValue, useState } from "react";
import { Link, useNavigate, useParams } from "react-router";

import {
  type Account,
  api,
  type FullSignal,
  type Market,
  type SavedStrategy,
  type SignalDraft,
  type SignalSlot,
} from "../api";
import { trimNumber } from "../format";
import { Back, Loading, Title } from "../ui";
import { useBacktestOptions } from "./Backtests";
import { LiveTag } from "./Signals";
import { useAccounts } from "./Trading";

/** What to hold on one side of the chart, while it is being chosen. */
export interface Slot {
  type: "none" | "contract" | "strategy";
  side: "buy" | "sell";
  instrument: { id: number; name: string } | null;
  strategyId: string;
}
export type SizeBy = SignalDraft["accounts"][number]["size_by"];

const HOURS: Record<Market, { from: string; until: string; close: string }> = {
  india: { from: "09:20", until: "15:00", close: "15:15" },
  crypto: { from: "00:00", until: "23:59", close: "" },
};

export function SignalEditor() {
  const id = useParams().id;
  const signal = useQuery({
    queryKey: ["signals", Number(id), "edit"],
    queryFn: () => api.signal(Number(id)),
    enabled: id !== undefined,
    staleTime: Infinity, // so that typing is not overwritten
    gcTime: 0,
  });
  const accounts = useAccounts();
  const strategies = useQuery({ queryKey: ["strategies"], queryFn: api.strategies });
  const options = useBacktestOptions();
  const problem = signal.error ?? accounts.error ?? strategies.error ?? options.error;
  const ready =
    accounts.data && strategies.data && options.data && (id === undefined || signal.data);
  if (!ready) {
    return problem ? (
      <p className="notice bad">
        This page is unavailable. {problem.message} <Link to="/signals">See all signals</Link>
      </p>
    ) : (
      <Loading />
    );
  }
  const marketOf = (strategy: SavedStrategy) =>
    options.data.underlyings.find((item) => item.key === strategy.definition.underlying)?.market;
  return (
    <>
      <Back to="/signals">TradingView</Back>
      <Title>{signal.data ? `Edit ${signal.data.name}` : "New signal"}</Title>
      <Editor
        signal={signal.data ?? null}
        accounts={accounts.data}
        strategiesFor={(market) => strategies.data.filter((item) => marketOf(item) === market)}
      />
    </>
  );
}

const slotFrom = (slot: SignalSlot | null | undefined, side: "buy" | "sell"): Slot => ({
  type: slot?.type ?? "none",
  side: slot?.side ?? side,
  instrument: slot?.instrument_id ? { id: slot.instrument_id, name: slot.name } : null,
  strategyId: slot?.strategy_id ? String(slot.strategy_id) : "",
});

function Editor({
  signal,
  accounts,
  strategiesFor,
}: {
  signal: FullSignal | null;
  accounts: Account[];
  strategiesFor: (market: Market) => SavedStrategy[];
}) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [market, setMarket] = useState<Market>(signal?.market ?? "india");
  const [mode, setMode] = useState(signal?.mode ?? "position");
  const [long, setLong] = useState(() =>
    signal
      ? slotFrom(signal.on_long, "buy")
      : { ...slotFrom(null, "buy"), type: "contract" as const },
  );
  const [short, setShort] = useState(() => slotFrom(signal?.on_short, "sell"));
  const [stop, setStop] = useState(signal ? trimNumber(signal.stop_pct ?? "") : "1");
  const [hours, setHours] = useState(
    signal
      ? { from: signal.entries_from, until: signal.entries_until, close: signal.close_at ?? "" }
      : HOURS.india,
  );
  const [members, setMembers] = useState<Record<number, { by: SizeBy; size: string }>>(() =>
    Object.fromEntries(
      (signal?.accounts ?? []).map((item) => [
        item.account_id,
        { by: item.size_by, size: trimNumber(item.size) },
      ]),
    ),
  );
  const [sure, setSure] = useState(false);

  const usable = accounts.filter(
    (account) => account.market === market && (account.is_active || account.id in members),
  );
  const chosen = usable.filter((account) => account.id in members);
  const before = new Set(signal?.accounts.map((item) => item.account_id));
  const newlyLive = chosen.filter((account) => account.is_live && !before.has(account.id));
  const slots = mode === "position" ? [long, short] : [];
  const usesStrategy = slots.some((slot) => slot.type === "strategy");
  const usesStop = mode === "orders" || slots.some((slot) => slot.type === "contract");
  const lotsOnly = usesStrategy || mode === "orders";

  const save = useMutation({
    mutationFn: async (draft: SignalDraft) => {
      if (signal) await api.changeSignal(signal.id, draft);
      return signal ? signal.id : (await api.createSignal(draft)).id;
    },
    onSuccess: async (id) => {
      await queryClient.invalidateQueries({ queryKey: ["signals"] });
      await navigate(`/signals/${id}`);
    },
  });
  const toSlot = (slot: Slot): SignalDraft["on_long"] => {
    if (mode === "orders" || slot.type === "none") return null;
    if (slot.type === "strategy") return { type: "strategy", strategy_id: Number(slot.strategyId) };
    return { type: "contract", instrument_id: slot.instrument?.id ?? 0, side: slot.side };
  };
  const incomplete = slots.some(
    (slot) =>
      (slot.type === "contract" && !slot.instrument) ||
      (slot.type === "strategy" && !slot.strategyId),
  );
  const empty = mode === "position" && slots.every((slot) => slot.type === "none");
  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const values = new FormData(event.currentTarget);
    save.mutate({
      name: String(values.get("name")),
      market,
      mode,
      on_long: toSlot(long),
      on_short: toSlot(short),
      stop_pct: usesStop && stop ? stop : null,
      entries_from: hours.from,
      entries_until: hours.until,
      close_at: hours.close || null,
      max_age_seconds: Number(values.get("max_age_seconds")),
      max_trades_per_day: Number(values.get("max_trades_per_day")),
      any_sender: values.has("any_sender"),
      accounts: chosen.map((account) => {
        const member = members[account.id];
        return {
          account_id: account.id,
          size_by: lotsOnly ? "lots" : (member?.by ?? "lots"),
          size: member?.size ?? "1",
        };
      }),
      real_money: sure,
    });
  };
  const changeMarket = (next: Market) => {
    setMarket(next);
    setHours(HOURS[next]);
    setMembers({});
    setLong({ ...long, instrument: null, strategyId: "" });
    setShort({ ...short, instrument: null, strategyId: "" });
  };
  return (
    <form className="stack" onSubmit={submit}>
      <label>
        Name
        <input
          name="name"
          required
          maxLength={60}
          autoComplete="off"
          placeholder="Nifty Supertrend, 15 minutes"
          defaultValue={signal?.name}
        />
      </label>
      <label>
        Market
        <select value={market} onChange={(event) => changeMarket(event.target.value as Market)}>
          <option value="india">India, through Fyers</option>
          <option value="crypto">Crypto, through Delta Exchange</option>
        </select>
      </label>
      <label>
        What the alerts say
        <select value={mode} onChange={(event) => setMode(event.target.value as typeof mode)}>
          <option value="position">Which side the chart is on: long, short or flat</option>
          <option value="orders">Which contracts to buy or sell</option>
        </select>
      </label>
      {mode === "position" && (
        <>
          <SlotPicker
            title="When the chart goes long"
            slot={long}
            onChange={setLong}
            market={market}
            strategies={strategiesFor(market)}
          />
          <SlotPicker
            title="When the chart goes short"
            slot={short}
            onChange={setShort}
            market={market}
            strategies={strategiesFor(market)}
          />
          <p className="muted small">
            When the chart changes side or goes flat, what is held is closed first. An option
            strategy enters when the alert arrives, whatever its entry time, and keeps its own stops
            and exit time.
          </p>
        </>
      )}
      {usesStop && (
        <label>
          Stop loss: close when the price moves against it by (%)
          <input
            type="number"
            min="0.001"
            max="1000"
            step="any"
            placeholder="The account's limit for one trade"
            value={stop}
            onChange={(event) => setStop(event.target.value)}
          />
        </label>
      )}

      <section style={{ margin: 0 }}>
        <h2>Accounts</h2>
        {usable.length === 0 ? (
          <p className="notice">
            There is no account for {market === "india" ? "India" : "crypto"} yet.{" "}
            <Link to="/trading/accounts">Add a paper account</Link>, then come back.
          </p>
        ) : (
          usable.map((account) => (
            <Member
              key={account.id}
              account={account}
              value={members[account.id]}
              lotsOnly={lotsOnly}
              orders={mode === "orders"}
              onChange={(value) => {
                const next = { ...members };
                if (value) next[account.id] = value;
                else delete next[account.id];
                setMembers(next);
              }}
            />
          ))
        )}
        {newlyLive.length > 0 && (
          <label className="check notice bad" style={{ marginTop: "0.75rem" }}>
            <input
              type="checkbox"
              required
              checked={sure}
              onChange={(event) => setSure(event.target.checked)}
            />
            <span>
              Every alert will place orders with real money on{" "}
              {newlyLive.map((account) => account.name).join(", ")}, without asking me again.
            </span>
          </label>
        )}
      </section>

      <section style={{ margin: 0 }}>
        <h2>Limits</h2>
        <div className="fields">
          <label>
            New trades from (India time)
            <input
              type="time"
              required
              value={hours.from}
              onChange={(event) => setHours({ ...hours, from: event.target.value })}
            />
          </label>
          <label>
            until
            <input
              type="time"
              required
              value={hours.until}
              onChange={(event) => setHours({ ...hours, until: event.target.value })}
            />
          </label>
          <label>
            Close everything daily at (optional)
            <input
              type="time"
              value={hours.close}
              onChange={(event) => setHours({ ...hours, close: event.target.value })}
            />
          </label>
          <label>
            New trades a day, for each account
            <input
              name="max_trades_per_day"
              type="number"
              min="1"
              max="500"
              required
              defaultValue={signal?.max_trades_per_day ?? 10}
            />
          </label>
          <label>
            Open nothing for alerts older than (seconds)
            <input
              name="max_age_seconds"
              type="number"
              min="10"
              max="600"
              required
              defaultValue={signal?.max_age_seconds ?? 60}
            />
          </label>
        </div>
        <label className="check">
          <input type="checkbox" name="any_sender" defaultChecked={signal?.any_sender} />
          <span>
            Accept alerts from any address on the internet, not only TradingView&apos;s servers.
            Then the secret in the address is the only protection.
          </span>
        </label>
      </section>

      <div className="row" style={{ alignItems: "center" }}>
        <button disabled={save.isPending || incomplete || empty}>
          {save.isPending ? "Saving…" : signal ? "Save" : "Create signal"}
        </button>
        {(incomplete || empty) && (
          <span className="muted">
            Choose what to trade when the chart is long, short, or both.
          </span>
        )}
      </div>
      {save.isError && <p className="bad-text">Not saved. {save.error.message}.</p>}
    </form>
  );
}

export function Member({
  account,
  value,
  lotsOnly,
  orders,
  onChange,
}: {
  account: Account;
  value: { by: SizeBy; size: string } | undefined;
  lotsOnly: boolean;
  orders: boolean;
  onChange: (value: { by: SizeBy; size: string } | null) => void;
}) {
  const by = lotsOnly ? "lots" : (value?.by ?? "lots");
  return (
    <div className="leg" style={{ padding: "0.5rem 0", minHeight: "3.5rem", maxWidth: "46rem" }}>
      <label className="check what" style={{ display: "flex", color: "inherit", fontSize: "1rem" }}>
        <input
          type="checkbox"
          style={{ width: "auto", height: "auto" }}
          checked={value !== undefined}
          onChange={(event) => onChange(event.target.checked ? { by: "lots", size: "1" } : null)}
        />
        <span>
          {account.name} {account.is_live && <LiveTag />}
        </span>
      </label>
      {value && (
        <>
          <label>
            Size
            <select
              value={by}
              disabled={lotsOnly}
              onChange={(event) =>
                onChange({
                  by: event.target.value as SizeBy,
                  size: { lots: "1", capital: "20", risk: "1" }[event.target.value as SizeBy],
                })
              }
            >
              <option value="lots">{orders ? "Multiply the lots by" : "Lots"}</option>
              <option value="capital">% of the capital</option>
              <option value="risk">% of the capital at risk</option>
            </select>
          </label>
          <label>
            {by === "lots" ? "Number" : "%"}
            <input
              type="number"
              required
              min={by === "lots" ? 1 : 0.001}
              step={by === "lots" ? 1 : 0.001}
              max={by === "lots" ? undefined : 100}
              value={value.size}
              onChange={(event) => onChange({ by, size: event.target.value })}
            />
          </label>
        </>
      )}
    </div>
  );
}

export function SlotPicker({
  title,
  slot,
  onChange,
  market,
  strategies,
}: {
  title: string;
  slot: Slot;
  onChange: (slot: Slot) => void;
  market: Market;
  strategies: SavedStrategy[];
}) {
  return (
    <fieldset className="card" style={{ margin: 0, minWidth: 0 }}>
      <legend>{title}</legend>
      <div className="row">
        <label>
          Trade
          <select
            value={slot.type}
            onChange={(event) => onChange({ ...slot, type: event.target.value as Slot["type"] })}
          >
            <option value="none">Nothing, only close</option>
            <option value="contract">A share, future or option</option>
            <option value="strategy">A saved option strategy</option>
          </select>
        </label>
        {slot.type === "contract" && (
          <label>
            Side
            <select
              value={slot.side}
              onChange={(event) => onChange({ ...slot, side: event.target.value as Slot["side"] })}
            >
              <option value="buy">Buy it</option>
              <option value="sell">Sell it</option>
            </select>
          </label>
        )}
        {slot.type === "strategy" && strategies.length > 0 && (
          <label>
            Strategy
            <select
              value={slot.strategyId}
              onChange={(event) => onChange({ ...slot, strategyId: event.target.value })}
            >
              <option value="">Choose one</option>
              {strategies.map((strategy) => (
                <option key={strategy.id} value={strategy.id}>
                  {strategy.name} ({strategy.definition.underlying})
                </option>
              ))}
            </select>
          </label>
        )}
      </div>
      {slot.type === "strategy" && strategies.length === 0 && (
        <p className="notice" style={{ marginTop: "0.75rem" }}>
          There is no saved strategy for {market === "india" ? "Indian options" : "crypto"} yet.{" "}
          <Link to="/backtests">Build one under Backtests</Link>, then come back.
        </p>
      )}
      {slot.type === "contract" && (
        <ContractPicker
          market={market}
          chosen={slot.instrument}
          onChoose={(instrument) => onChange({ ...slot, instrument })}
        />
      )}
    </fieldset>
  );
}

function ContractPicker({
  market,
  chosen,
  onChoose,
}: {
  market: Market;
  chosen: Slot["instrument"];
  onChoose: (instrument: Slot["instrument"]) => void;
}) {
  const [text, setText] = useState("");
  const query = useDeferredValue(text.trim());
  const crypto = market === "crypto";
  const results = useQuery({
    queryKey: ["instruments", query, "", market],
    queryFn: () => api.search(query, "", crypto ? "DELTA" : undefined),
    enabled: query.length >= 2 && !chosen,
    placeholderData: keepPreviousData,
  });
  if (chosen) {
    return (
      <p style={{ marginTop: "0.75rem" }}>
        <span className="code">{chosen.name}</span>{" "}
        <button type="button" className="link" onClick={() => onChoose(null)}>
          Choose another
        </button>
      </p>
    );
  }
  const seen = new Set<string>();
  const rows = (query.length >= 2 ? (results.data ?? []) : [])
    .filter((row) => row.kind !== "INDEX" && (crypto || row.exchange !== "DELTA"))
    // The nearest future is traded, whichever month is chosen, so one of them is enough.
    .filter((row) => {
      if (row.kind !== "FUT") return true;
      const key = `${row.exchange}:${row.underlying}`;
      return !seen.has(key) && Boolean(seen.add(key));
    })
    .slice(0, 8);
  return (
    <div style={{ marginTop: "0.75rem" }}>
      <input
        type="search"
        aria-label="Find a contract"
        placeholder={crypto ? "Search, such as: btcusd" : "Search, such as: nifty fut, or sbin"}
        value={text}
        maxLength={60}
        onChange={(event) => setText(event.target.value)}
        style={{ width: "min(100%, 26rem)" }}
      />
      {results.isError && <p className="bad-text">Search failed. {results.error.message}</p>}
      {query.length >= 2 && results.isSuccess && rows.length === 0 && (
        <p className="muted">Nothing that can be traded matches “{query}”.</p>
      )}
      {rows.map((row) => {
        const name = row.kind === "FUT" ? `${row.underlying} future, nearest expiry` : row.key;
        return (
          <div key={row.id} style={{ marginTop: "0.35rem" }}>
            <button type="button" className="link" onClick={() => onChoose({ id: row.id, name })}>
              {name}
            </button>
          </div>
        );
      })}
    </div>
  );
}
