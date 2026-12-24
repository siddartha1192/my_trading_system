import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { type FormEvent, useState } from "react";
import { Link, Navigate, useNavigate, useParams, useSearchParams } from "react-router";

import {
  type Account,
  api,
  type GoLive as Body,
  type InputValues,
  type LabLive,
  type LabMarket,
  type LabReport,
  type LabRunRow,
  type Market,
  type SavedStrategy,
  type SignalDraft,
} from "../api";
import { formatChange, formatDate, formatGain, formatTime, todayInIndia } from "../format";
import { Back, Loading, Title } from "../ui";
import { useBacktestOptions } from "./Backtests";
import {
  type Check,
  forwardTest,
  type Mode,
  ModeSwitch,
  modeOf,
  NoAccount,
  Readiness,
} from "./Deploy";
import { SetupFields } from "./LabForm";
import { valuesText } from "./LabRun";
import { Member, type SizeBy, type Slot, SlotPicker } from "./SignalEditor";
import { useAccounts } from "./Trading";

/** What is going to trade: a version of the code, a symbol and the inputs. */
export interface Setup {
  strategy: string;
  versionId: number;
  version: number;
  symbol: string;
  settings: LabMarket;
}

const marketOnly = (settings: LabMarket): LabMarket => {
  const { instrument_id, timeframe, values, direction, trade_as, close_at } = settings;
  return { instrument_id, timeframe, values, direction, trade_as, close_at };
};
const inOrder = (values: InputValues) => Object.entries(values).sort(([a], [b]) => (a < b ? -1 : 1));
export const sameMarket = (one: LabMarket, two: LabMarket) =>
  JSON.stringify([{ ...marketOnly(one), values: 0 }, inOrder(one.values)]) ===
  JSON.stringify([{ ...marketOnly(two), values: 0 }, inOrder(two.values)]);

const describe = (run: LabRunRow) =>
  `${run.symbol}, ${run.settings.timeframe}, ${run.summary?.return_pct === undefined ? "no result" : formatChange(run.summary.return_pct)}, version ${run.version}, tested ${formatTime(run.created_at)}`;

/** Links from before paper and real money had one page */
export function TradeOfRun() {
  const id = Number(useParams().id);
  const run = useQuery({ queryKey: ["lab-run", id], queryFn: () => api.labRun(id) });
  if (run.isError) return <p className="notice bad">This test is unavailable. {run.error.message}</p>;
  if (!run.data) return <Loading />;
  return <Navigate replace to={`/lab/${run.data.strategy_id}/trade?run=${id}`} />;
}

const OWN = "own";

/** Put a strategy to work, on paper or with real money. */
export function LabTrade() {
  const id = Number(useParams().id);
  const [params, setParams] = useSearchParams();
  const mode = modeOf(params.get("mode"));
  const strategy = useQuery({ queryKey: ["lab", id], queryFn: () => api.labStrategy(id) });
  const runs = useQuery({ queryKey: ["lab", id, "runs"], queryFn: () => api.labRuns(id) });
  const [own, setOwn] = useState<Setup | null>(null);
  const change = (part: Record<string, string>) =>
    setParams({ ...Object.fromEntries(params), ...part }, { replace: true });

  const problem = strategy.error ?? runs.error;
  if (!strategy.data || !runs.data) {
    return problem ? (
      <p className="notice bad">
        This strategy is unavailable. {problem.message} <Link to="/lab">See all strategies</Link>
      </p>
    ) : (
      <Loading />
    );
  }
  const { name, versions } = strategy.data;
  const newest = versions[0];
  const tests = runs.data.filter((run) => run.kind === "test" && run.status === "done");
  const asked = params.get("run");
  const run =
    asked === OWN && mode === "paper"
      ? undefined
      : (tests.find((item) => String(item.id) === asked) ?? tests[0]);
  const setup: Setup | null = run
    ? {
        strategy: name,
        versionId: run.version_id,
        version: run.version,
        symbol: run.symbol,
        settings: marketOnly(run.settings),
      }
    : mode === "paper"
      ? own
      : null;
  return (
    <>
      <Back to={`/lab/${id}`}>{name}</Back>
      <Title>{mode === "live" ? "Go live" : "Paper trade"}: {name}</Title>
      <ModeSwitch mode={mode} onChange={(next) => change({ mode: next })} />
      {!newest ? (
        <p className="notice">There is no code yet. It can trade once the strategy is written.</p>
      ) : mode === "live" && tests.length === 0 ? (
        <p className="notice">
          Real money needs a finished backtest first.{" "}
          <Link to={`/lab/${id}#test`}>Test this strategy</Link>, or paper trade it now, which needs
          no test.
        </p>
      ) : (
        <>
          <section className="card">
            <h2>What it trades</h2>
            {tests.length > 0 && (
              <label className="stacked">
                Use the settings of
                <select
                  value={run ? run.id : OWN}
                  onChange={(event) => change({ run: event.target.value })}
                >
                  {tests.map((item) => (
                    <option key={item.id} value={item.id}>
                      {describe(item)}
                    </option>
                  ))}
                  {mode === "paper" && <option value={OWN}>Other settings, without a test</option>}
                </select>
              </label>
            )}
            {run ? (
              <p className="muted small">
                {run.settings.direction === "both"
                  ? "Long and short"
                  : run.settings.direction === "long"
                    ? "Long only"
                    : "Short only"}
                . Inputs: {valuesText(run.settings.values, newest.inputs) || "none"}.{" "}
                <Link to={`/lab/runs/${run.id}`}>See the test</Link>
              </p>
            ) : (
              <SetupFields
                version={newest}
                onChange={(chosen) =>
                  setOwn(
                    chosen && {
                      strategy: name,
                      versionId: newest.id,
                      version: newest.number,
                      ...chosen,
                    },
                  )
                }
              />
            )}
            {run && run.version_id !== newest.id && (
              <p className="notice">
                This test used version {run.version}. The newest is version {newest.number}, which
                would need its own test.
              </p>
            )}
          </section>
          {mode === "live" && run && setup && <Ready run={run} setup={setup} strategyId={id} />}
          {setup && <Order key={`${mode}-${formKey(setup)}`} setup={setup} mode={mode} />}
        </>
      )}
    </>
  );
}

/** The form starts anew when something else is traded, because the contracts change with it. */
const formKey = ({ settings }: Setup) => `${settings.instrument_id}-${settings.trade_as}`;

/** The accounts on which it trades with exactly these settings, on paper. */
const onPaper = (lives: LabLive[], setup: Setup) =>
  lives
    .filter((row) => row.version_id === setup.versionId && sameMarket(row.settings, setup.settings))
    .flatMap((row) =>
      row.signal.accounts
        .filter((account) => !account.is_live)
        .map((account) => ({
          row,
          account,
          result: row.results.find((item) => item.account_id === account.account_id),
        })),
    );

function Ready({ run, setup, strategyId }: { run: LabRunRow; setup: Setup; strategyId: number }) {
  const full = useQuery({ queryKey: ["lab-run", run.id], queryFn: () => api.labRun(run.id) });
  const lives = useQuery({
    queryKey: ["lab-live", strategyId],
    queryFn: () => api.labLive(strategyId),
  });
  if (!full.data || !lives.data) return null;
  const report = full.data.result as LabReport;
  const failed = report.checks.filter((item) => item.ok === false);
  // The one that says most, if there are several
  const [best] = onPaper(lives.data, setup).sort(
    (a, b) => (b.result?.trades ?? 0) - (a.result?.trades ?? 0),
  );
  const checks: Check[] = [
    {
      name: "Backtest with these settings",
      ok: report.summary.net > 0,
      detail: `${formatChange(report.summary.return_pct)} after costs in ${report.summary.trades} trades, ${formatDate(report.first_day)} to ${formatDate(report.last_day)}.`,
    },
    {
      name: "Checks of the backtest",
      ok: failed.length === 0,
      detail: failed.length
        ? `${failed.length} of ${report.checks.length} failed: ${failed.map((item) => item.name.toLowerCase()).join(", ")}.`
        : `None of ${report.checks.length} failed.`,
    },
    best
      ? forwardTest({
          since: best.row.started_at,
          trades: best.result?.trades ?? 0,
          net: Number(best.result?.net ?? 0),
          gain: formatGain(best.result?.net ?? "0", best.account.currency),
        })
      : {
          name: "Forward test on paper",
          ok: null,
          detail: (
            <>
              It has not traded on paper with these settings.{" "}
              <Link to={`?mode=paper&run=${run.id}`}>Paper trade it first</Link>
            </>
          ),
        },
  ];
  return <Readiness checks={checks} />;
}

function Order({ setup, mode }: { setup: Setup; mode: Mode }) {
  const accounts = useAccounts();
  const strategies = useQuery({ queryKey: ["strategies"], queryFn: api.strategies });
  const options = useBacktestOptions();
  const { instrument_id: instrument, trade_as: tradeAs } = setup.settings;
  const choices = useQuery({
    queryKey: ["lab-choices", instrument],
    queryFn: () => api.labChoices(instrument),
  });
  const problem = accounts.error ?? strategies.error ?? options.error ?? choices.error;
  if (!accounts.data || !strategies.data || !options.data || !choices.data) {
    return problem ? (
      <p className="notice bad">Its contracts are unavailable. {problem.message}</p>
    ) : (
      <Loading />
    );
  }
  const wanted = choices.data.find((item) => (item.kind === "FUT") === (tradeAs === "futures"));
  const market: Market = tradeAs === "perpetual" ? "crypto" : "india";
  const marketOf = (strategy: SavedStrategy) =>
    options.data.underlyings.find((item) => item.key === strategy.definition.underlying)?.market;
  const usable = accounts.data.filter(
    (item) => item.market === market && item.is_active && item.is_live === (mode === "live"),
  );
  return (
    <Form
      // Once there is a first account, it is chosen
      key={usable.length === 0 ? "none" : "some"}
      setup={setup}
      mode={mode}
      market={market}
      instrument={wanted ? { id: wanted.instrument_id, name: wanted.name } : null}
      accounts={usable}
      strategies={strategies.data.filter((item) => marketOf(item) === market)}
    />
  );
}

function Form({
  setup,
  mode,
  market,
  instrument,
  accounts,
  strategies,
}: {
  setup: Setup;
  mode: Mode;
  market: Market;
  instrument: Slot["instrument"];
  accounts: Account[];
  strategies: SavedStrategy[];
}) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const { settings, symbol } = setup;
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
  const [members, setMembers] = useState<Record<number, { by: SizeBy; size: string }>>(
    // Invented money needs no second thought. An account with real money is always chosen by hand.
    () => (mode === "paper" && accounts[0] ? { [accounts[0].id]: { by: "lots", size: "1" } } : {}),
  );
  const [sure, setSure] = useState(false);
  const start = useMutation({
    mutationFn: (body: Body) => api.goLive(setup.versionId, body),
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
        It follows {symbol} on {settings.timeframe} bars. When a bar ends and the strategy changes
        side, it places the order at once.
      </p>
      <label>
        Name
        <input
          name="name"
          required
          maxLength={60}
          autoComplete="off"
          defaultValue={`${setup.strategy}, ${symbol}`.slice(0, 60)}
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
        {accounts.length === 0 && <NoAccount market={market} mode={mode} />}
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
        <button
          className={mode === "live" ? "danger" : undefined}
          disabled={start.isPending || incomplete || chosen.length === 0}
        >
          {mode === "live" ? "Start with real money" : "Start paper trading"}
        </button>
        {chosen.length === 0 && <span className="muted">Choose an account.</span>}
      </div>
      {start.isError && <p className="bad-text">Not started. {start.error.message}</p>}
    </form>
  );
}


/** Test exactly what is trading, so that real money can follow. */
export function useQuickTest(versionId: number, settings: LabMarket) {
  const navigate = useNavigate();
  return useMutation({
    mutationFn: () => {
      const today = Date.parse(`${todayInIndia()}T00:00:00Z`);
      const ago = (days: number) => new Date(today - days * 86_400_000).toISOString().slice(0, 10);
      return api.startLab(versionId, "test", {
        ...marketOnly(settings),
        first: ago(365),
        last: ago(1),
        capital: settings.trade_as === "perpetual" ? 10_000 : 500_000,
        size_by: settings.trade_as === "futures" ? "lots" : "capital",
        size: settings.trade_as === "futures" ? 1 : 100,
        slippage_pct: 0.03,
      });
    },
    onSuccess: ({ id }) => navigate(`/lab/runs/${id}`),
  });
}
