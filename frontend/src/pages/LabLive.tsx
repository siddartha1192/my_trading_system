import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { type FormEvent, useState } from "react";
import { Link, useNavigate, useParams } from "react-router";

import {
  api,
  type GoLive as Body,
  type LabReport,
  type LabRun,
  type SavedStrategy,
  type SignalDraft,
} from "../api";
import { formatPrice, formatTime } from "../format";
import { useBacktestOptions } from "./Backtests";
import { sideName } from "./Lab";
import { clockOf } from "./LabForm";
import { valuesText } from "./LabRun";
import { Member, type SizeBy, type Slot, SlotPicker } from "./SignalEditor";
import { Held, LiveTag, Log, Settings } from "./Signals";
import { useAccounts } from "./Trading";

/** Put a tested strategy to work, with the settings of that test. */
export function GoLive() {
  const id = Number(useParams().id);
  const run = useQuery({ queryKey: ["lab-run", id], queryFn: () => api.labRun(id) });
  const accounts = useAccounts();
  const strategies = useQuery({ queryKey: ["strategies"], queryFn: api.strategies });
  const options = useBacktestOptions();
  const instrument = run.data?.settings.instrument_id;
  const choices = useQuery({
    queryKey: ["lab-choices", instrument],
    queryFn: () => api.labChoices(instrument ?? 0),
    enabled: instrument !== undefined,
  });
  const problem = run.error ?? accounts.error ?? strategies.error ?? options.error ?? choices.error;
  if (!run.data || !accounts.data || !strategies.data || !options.data || !choices.data) {
    return problem ? (
      <p className="notice bad">This page is unavailable. {problem.message}</p>
    ) : (
      <p className="muted">Loading…</p>
    );
  }
  if (run.data.status !== "done" || run.data.kind !== "test") {
    return <p className="notice">Only a finished test can be traded.</p>;
  }
  const { trade_as: tradeAs } = run.data.settings;
  const wanted = choices.data.find((item) => (item.kind === "FUT") === (tradeAs === "futures"));
  const market = tradeAs === "perpetual" ? "crypto" : "india";
  const marketOf = (strategy: SavedStrategy) =>
    options.data.underlyings.find((item) => item.key === strategy.definition.underlying)?.market;
  return (
    <>
      <p>
        <Link to={`/lab/runs/${id}`}>Back to the test</Link>
      </p>
      <h1>Trade {run.data.strategy_name}</h1>
      <Form
        run={run.data}
        market={market}
        instrument={wanted ? { id: wanted.instrument_id, name: wanted.name } : null}
        accounts={accounts.data.filter((item) => item.market === market && item.is_active)}
        strategies={strategies.data.filter((item) => marketOf(item) === market)}
      />
    </>
  );
}

function Form({
  run,
  market,
  instrument,
  accounts,
  strategies,
}: {
  run: LabRun;
  market: "india" | "crypto";
  instrument: Slot["instrument"];
  accounts: ReturnType<typeof useAccounts>["data"] & object;
  strategies: SavedStrategy[];
}) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const report = run.result as LabReport;
  const { settings } = run;
  const failed = report.checks.filter((item) => item.ok === false);
  // Shares cannot be sold short overnight, so going short is left out until it is chosen.
  const canShort = settings.trade_as !== "shares";
  const slot = (side: "buy" | "sell", on: boolean): Slot => ({
    type: on ? "contract" : "none",
    side,
    instrument,
    strategyId: "",
  });
  const [long, setLong] = useState(() => slot("buy", true));
  const [short, setShort] = useState(() => slot("sell", canShort));
  const [members, setMembers] = useState<Record<number, { by: SizeBy; size: string }>>({});
  const [sure, setSure] = useState(false);
  const start = useMutation({
    mutationFn: (body: Body) => api.goLive(run.version_id, body),
    onSuccess: async ({ id }) => {
      await queryClient.invalidateQueries({ queryKey: ["lab-live"] });
      await navigate(`/lab/live/${id}`);
    },
  });
  const slots = [
    ...(settings.direction === "short" ? [] : [long]),
    ...(settings.direction === "long" ? [] : [short]),
  ];
  const usesStrategy = slots.some((item) => item.type === "strategy");
  const chosen = accounts.filter((account) => account.id in members);
  const live = chosen.filter((account) => account.is_live);
  const incomplete =
    slots.every((item) => item.type === "none") ||
    slots.some(
      (item) =>
        (item.type === "contract" && !item.instrument) ||
        (item.type === "strategy" && !item.strategyId),
    );
  const toSlot = (item: Slot): SignalDraft["on_long"] => {
    if (item.type === "none") return null;
    if (item.type === "strategy") return { type: "strategy", strategy_id: Number(item.strategyId) };
    return { type: "contract", instrument_id: item.instrument?.id ?? 0, side: item.side };
  };
  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const { instrument_id, timeframe, values, direction, trade_as, close_at } = settings;
    start.mutate({
      name: String(form.get("name")),
      settings: { instrument_id, timeframe, values, direction, trade_as, close_at },
      on_long: toSlot(long),
      on_short: toSlot(short),
      stop_pct: String(form.get("stop_pct") ?? "") || null,
      max_trades_per_day: Number(form.get("max_trades_per_day")),
      accounts: chosen.map((account) => ({
        account_id: account.id,
        size_by: usesStrategy ? "lots" : (members[account.id]?.by ?? "lots"),
        size: members[account.id]?.size ?? "1",
      })),
      real_money: sure,
    });
  };
  return (
    <form className="stack" onSubmit={submit}>
      <p className="muted" style={{ margin: 0 }}>
        It follows {run.symbol} on {settings.timeframe} bars with the inputs of this test:{" "}
        {valuesText(report.values, []) || "none"}. When a bar ends and the strategy changes side, it
        places the order at once.
      </p>
      {failed.length > 0 && (
        <div className="notice bad">
          This test failed {failed.length} of its checks:{" "}
          {failed.map((item) => item.name.toLowerCase()).join(", ")}. Use paper money until they
          pass.
        </div>
      )}
      <label>
        Name
        <input
          name="name"
          required
          maxLength={60}
          autoComplete="off"
          defaultValue={`${run.strategy_name}, ${run.symbol}`.slice(0, 60)}
        />
      </label>
      {settings.direction !== "short" && (
        <SlotPicker
          title="When the strategy goes long"
          slot={long}
          onChange={setLong}
          market={market}
          strategies={strategies}
        />
      )}
      {settings.direction !== "long" && (
        <SlotPicker
          title="When the strategy goes short"
          slot={short}
          onChange={setShort}
          market={market}
          strategies={strategies}
        />
      )}
      {!canShort && settings.direction !== "long" && (
        <p className="muted small" style={{ margin: 0 }}>
          Shares are held until the strategy sells them, so they cannot be sold short here. To trade
          the short side, choose its future or a put option.
        </p>
      )}
      <section style={{ margin: 0 }}>
        <h2>Accounts</h2>
        {accounts.length === 0 && (
          <p className="notice">
            There is no account for {market === "india" ? "India" : "crypto"} yet.{" "}
            <Link to="/trading/accounts">Add a paper account</Link>, then come back.
          </p>
        )}
        {accounts.map((account) => (
          <Member
            key={account.id}
            account={account}
            value={members[account.id]}
            lotsOnly={usesStrategy}
            orders={false}
            onChange={(value) => {
              const next = { ...members };
              if (value) next[account.id] = value;
              else delete next[account.id];
              setMembers(next);
            }}
          />
        ))}
        {live.length > 0 && (
          <label className="check notice bad" style={{ marginTop: "0.75rem" }}>
            <input
              type="checkbox"
              required
              checked={sure}
              onChange={(event) => setSure(event.target.checked)}
            />
            <span>
              This strategy will place orders with real money on{" "}
              {live.map((account) => account.name).join(", ")}, without asking me again.
            </span>
          </label>
        )}
      </section>
      <div className="fields">
        <label>
          Safety stop: close when the price moves against it by (%)
          <input
            type="number"
            name="stop_pct"
            min="0.001"
            max="1000"
            step="any"
            placeholder="The account's limit for one trade"
            defaultValue="5"
          />
        </label>
        <label>
          New trades a day, for each account
          <input
            type="number"
            name="max_trades_per_day"
            min="1"
            max="500"
            required
            defaultValue={10}
          />
        </label>
      </div>
      <p className="muted small" style={{ margin: 0 }}>
        The strategy&apos;s own stops and targets are followed too. All stops are watched by this
        system and not placed at the broker, so they only work while it is running.
      </p>
      <div className="row" style={{ alignItems: "center" }}>
        <button disabled={start.isPending || incomplete || chosen.length === 0}>
          Start trading
        </button>
        {chosen.length === 0 && <span className="muted">Choose an account.</span>}
      </div>
      {start.isError && <p className="bad-text">Not started. {start.error.message}</p>}
    </form>
  );
}

export function LabLivePage() {
  const id = Number(useParams().id);
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const live = useQuery({
    queryKey: ["lab-live", "all"],
    queryFn: () => api.labLive(),
    refetchInterval: 2_000,
  });
  const signal = useQuery({
    queryKey: ["signals", id],
    queryFn: () => api.signal(id),
    refetchInterval: 2_000,
  });
  const change = useMutation({
    mutationFn: ({ isOn, close }: { isOn: boolean; close: boolean }) =>
      api.switchSignal(id, isOn, close),
    onSuccess: () => queryClient.invalidateQueries(),
  });
  const remove = useMutation({
    mutationFn: () => api.removeSignal(id),
    onSuccess: () => navigate("/lab"),
  });
  const row = live.data?.find((item) => item.signal.id === id);
  const problem = live.error ?? signal.error;
  if (!row || !signal.data) {
    if (problem || live.data) {
      return (
        <p className="notice bad">
          This is unavailable. {problem?.message} <Link to="/lab">See all strategies</Link>
        </p>
      );
    }
    return <p className="muted">Loading…</p>;
  }
  const busy = change.isPending || remove.isPending;
  const holds = signal.data.held.length > 0;
  const { settings } = row;
  return (
    <>
      <p>
        <Link to={`/lab/${row.strategy_id}`}>The strategy and its tests</Link>
      </p>
      <div className="heading">
        <h1>
          {signal.data.name} {signal.data.accounts.some((item) => item.is_live) && <LiveTag />}
        </h1>
        <span className={`tag ${signal.data.is_on ? "good" : ""}`}>
          {signal.data.is_on ? "On" : "Off"}
        </span>
      </div>
      <div className="row" style={{ marginBottom: "0.75rem" }}>
        <button
          className="quiet"
          disabled={busy}
          onClick={() => change.mutate({ isOn: !signal.data.is_on, close: false })}
        >
          {signal.data.is_on ? "Switch off" : "Switch on"}
        </button>
        {holds ? (
          <button
            className="quiet"
            disabled={busy}
            onClick={() => {
              if (window.confirm("Close everything it holds, and switch it off?"))
                change.mutate({ isOn: false, close: true });
            }}
          >
            Close and switch off
          </button>
        ) : (
          <button
            className="quiet"
            disabled={busy}
            onClick={() => {
              if (window.confirm(`Stop trading ${signal.data.name} and remove it from this list?`))
                remove.mutate();
            }}
          >
            Remove
          </button>
        )}
      </div>
      {(change.error ?? remove.error) && (
        <p className="bad-text">That did not work. {(change.error ?? remove.error)?.message}</p>
      )}
      {row.problem && <p className="notice bad">{row.problem}</p>}
      {!signal.data.is_on && (
        <p className="notice">
          Switched off: it opens nothing new. If it holds a trade, that trade is still followed to
          its end.
        </p>
      )}
      <section>
        <dl>
          <dt>Follows</dt>
          <dd>
            {row.symbol}, {settings.timeframe} bars, version {row.version}
          </dd>
          <dt>Inputs</dt>
          <dd>{valuesText(settings.values, []) || "None"}</dd>
          <dt>The strategy wants</dt>
          <dd>
            {sideName(row.wants)}
            {row.wants !== null && !row.held && row.wants !== 0 && (
              <span className="muted"> · waiting for its next new signal before it enters</span>
            )}
          </dd>
          <dt>Last bar it looked at</dt>
          <dd>{row.last_bar ? `Ended ${formatTime(row.last_bar)}` : "None yet"}</dd>
          {row.held && (
            <>
              <dt>Entered</dt>
              <dd>
                {sideName(row.held.side)} near {formatPrice(row.held.price.toFixed(2))},{" "}
                {formatTime(row.held.since)}
              </dd>
            </>
          )}
          {row.waiting && signal.data.is_on && (
            <>
              <dt>Waiting to enter</dt>
              <dd>
                {[
                  row.waiting.long_at && `long at ${formatPrice(row.waiting.long_at.toFixed(2))}`,
                  row.waiting.short_at &&
                    `short at ${formatPrice(row.waiting.short_at.toFixed(2))}`,
                ]
                  .filter(Boolean)
                  .join(", or ")}
                <span className="muted"> · until this bar ends</span>
              </dd>
            </>
          )}
          {settings.close_at !== null && (
            <>
              <dt>Closes daily at</dt>
              <dd>{clockOf(settings.close_at)} IST</dd>
            </>
          )}
        </dl>
      </section>
      <Settings signal={signal.data} who="Strategy" />
      <Held signal={signal.data} />
      <Log signal={signal.data} title="What it asked for" />
    </>
  );
}
