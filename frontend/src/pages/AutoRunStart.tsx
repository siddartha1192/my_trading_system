import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { type FormEvent, useState } from "react";
import { Link, useNavigate, useParams, useSearchParams } from "react-router";

import { type Account, api, type AutoPlan, type SavedStrategy } from "../api";
import { formatChange, formatDate, formatGain, formatMoney, formatPrice } from "../format";
import { Back, Loading, Title } from "../ui";
import { useAutoRuns, useBacktestOptions } from "./Backtests";
import { type Check, forwardTest, ModeSwitch, modeOf, NoAccount, Readiness } from "./Deploy";
import { LiveTag } from "./Signals";
import { useAccounts } from "./Trading";

/** Choose an account and a loss limit, look at what it would do now, and start it. */
export function AutoRunStart() {
  const id = Number(useParams().id);
  const [params, setParams] = useSearchParams();
  const mode = modeOf(params.get("mode"));
  const options = useBacktestOptions();
  const accounts = useAccounts();
  const saved = useQuery({ queryKey: ["strategy", String(id)], queryFn: () => api.strategy(id) });
  const problem = options.error ?? accounts.error ?? saved.error;
  if (problem && !(options.data && accounts.data && saved.data)) {
    return (
      <p className="notice bad">
        This strategy is unavailable. {problem.message}{" "}
        <Link to="/backtests">See all strategies</Link>
      </p>
    );
  }
  if (!options.data || !accounts.data || !saved.data) return <Loading />;
  const { underlying } = saved.data.definition;
  const market = options.data.underlyings.find((item) => item.key === underlying)?.market;
  const usable = accounts.data.filter(
    (account) =>
      account.kind !== "delta_testnet" &&
      account.is_active &&
      account.market === market &&
      account.is_live === (mode === "live"),
  );
  return (
    <>
      <Back to={`/backtests/${id}`}>{saved.data.name}</Back>
      <Title>
        {mode === "live" ? "Go live" : "Paper trade"}: {saved.data.name}
      </Title>
      <ModeSwitch mode={mode} onChange={(next) => setParams({ mode: next }, { replace: true })} />
      <p className="muted">
        {saved.data.definition.signal
          ? `It waits for its open interest signal from ${saved.data.definition.enter_at.slice(0, 5)} to ${saved.data.definition.signal.until.slice(0, 5)} India time, enters by itself when it comes,`
          : `It enters at ${saved.data.definition.enter_at.slice(0, 5)} India time by itself${saved.data.definition.cycle ? `, ${saved.data.definition.cycle.days_before} trading days before each monthly expiry, with one trade at a time` : ""}`}{" "}
        and follows the same rules as the backtest, at live prices. The next day, its result is shown beside a
        backtest of the same day.
      </p>
      {mode === "live" && <Ready strategy={saved.data} />}
      {usable.length === 0 ? (
        market && <NoAccount market={market} mode={mode} />
      ) : (
        <StartForm key={mode} strategy={saved.data} accounts={usable} india={market === "india"} />
      )}
    </>
  );
}

/** What the backtest and the paper trades say about going live. */
function Ready({ strategy }: { strategy: SavedStrategy }) {
  const autoRuns = useAutoRuns();
  if (!autoRuns.data) return null;
  const { last_run: run } = strategy;
  const summary = run?.status === "done" ? run.summary : null;
  const edited = run !== null && strategy.updated_at > run.created_at;
  const [best] = autoRuns.data
    .filter((item) => item.strategy_id === strategy.id && !item.is_live && !item.is_outdated)
    .sort((a, b) => b.trades - a.trades);
  const checks: Check[] = [
    summary && run
      ? {
          name: "Backtest",
          ok: summary.net > 0,
          detail: (
            <>
              {formatChange(summary.return_pct)} after costs in {summary.trades} trades,{" "}
              {formatDate(run.period.first_day)} to {formatDate(run.period.last_day)}.{" "}
              {edited && "The strategy was saved again after this test started. "}
              <Link to={`/backtests/runs/${run.id}`}>See the test</Link>
            </>
          ),
        }
      : {
          name: "Backtest",
          ok: null,
          detail: (
            <>
              There is no finished test. <Link to={`/backtests/${strategy.id}`}>Test it first</Link>
            </>
          ),
        },
    best
      ? forwardTest({
          since: best.started_at,
          trades: best.trades,
          net: Number(best.net),
          gain: formatGain(best.net, best.currency),
        })
      : {
          name: "Forward test on paper",
          ok: null,
          detail: (
            <>
              It has not traded on paper with these rules.{" "}
              <Link to="?mode=paper">Paper trade it first</Link>
            </>
          ),
        },
  ];
  return <Readiness checks={checks} />;
}

const allowedLoss = (account: Account) =>
  Math.floor(Number(account.equity) * Number(account.limits.risk_per_trade_pct)) / 100;

/** More options sold than bought of one kind, so that a large move has no limit to its loss. */
const sellsUncovered = ({ definition }: SavedStrategy) =>
  (["CE", "PE"] as const).some(
    (kind) =>
      definition.legs
        .filter((leg) => leg.option === kind)
        .reduce((sum, leg) => sum + (leg.side === "buy" ? leg.lots : -leg.lots), 0) < 0,
  );

function Uncovered({ account }: { account: Account }) {
  const queryClient = useQueryClient();
  const allow = useMutation({
    mutationFn: () =>
      api.changeAccount(account.id, { limits: { ...account.limits, allow_naked_options: true } }),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["accounts"] }),
  });
  return (
    <div className="notice">
      <p>
        This strategy sells options without buying others to cover them. A large move can then lose
        far more than was received, so {account.name} does not allow it.
      </p>
      <p className="row" style={{ marginTop: "0.5rem" }}>
        {!account.is_live && (
          <button type="button" disabled={allow.isPending} onClick={() => allow.mutate()}>
            Allow it on this paper account
          </button>
        )}
        <Link className="button quiet" to="/trading/accounts">
          Open its limits
        </Link>
      </p>
      {allow.isError && <p className="bad-text">Not changed. {allow.error.message}</p>}
    </div>
  );
}

function StartForm({
  strategy,
  accounts,
  india,
}: {
  strategy: SavedStrategy;
  accounts: Account[];
  india: boolean;
}) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [accountId, setAccountId] = useState(accounts[0]?.id ?? 0);
  const account = accounts.find((item) => item.id === accountId) ?? accounts[0];
  const [loss, setLoss] = useState(() => (account ? String(allowedLoss(account)) : ""));
  const [sure, setSure] = useState(false);
  const [slippage, setSlippage] = useState(String(strategy.last_run?.period.slippage_pct ?? 1));
  const body = {
    strategy_id: strategy.id,
    account_id: accountId,
    max_loss: loss,
    slippage_pct: Number(slippage),
    real_money: sure,
  };
  const check = useMutation({ mutationFn: () => api.checkAutoRun(body) });
  const start = useMutation({
    mutationFn: () => api.startAutoRun(body),
    onSuccess: async ({ id }) => {
      await queryClient.invalidateQueries({ queryKey: ["autoruns"] });
      await navigate(`/trading/strategies/${id}`);
    },
  });
  if (!account) return null;
  const refused = sellsUncovered(strategy) && !account.limits.allow_naked_options;
  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const button = (event.nativeEvent as SubmitEvent).submitter as HTMLButtonElement | null;
    if (button?.value === "check") {
      start.reset();
      check.mutate();
    } else start.mutate();
  };
  const problem = start.error ?? check.error;
  return (
    <form onSubmit={submit} style={{ marginTop: "1.5rem" }}>
      <div className="fields">
        <label>
          Account
          <select
            value={accountId}
            onChange={(event) => {
              const next = accounts.find((item) => item.id === Number(event.target.value));
              if (!next) return;
              setAccountId(next.id);
              setLoss(String(allowedLoss(next)));
              setSure(false);
              check.reset();
            }}
          >
            {accounts.map((item) => (
              <option key={item.id} value={item.id}>
                {item.name}
              </option>
            ))}
          </select>
        </label>
        <label>
          Most a trade may lose, in {account.currency}
          <input
            type="number"
            step="0.01"
            min="0.01"
            required
            value={loss}
            onChange={(event) => setLoss(event.target.value)}
          />
        </label>
        <label>
          Slippage in the comparison, %
          <input
            type="number"
            step="any"
            min="0"
            max="25"
            required
            value={slippage}
            onChange={(event) => setSlippage(event.target.value)}
          />
        </label>
      </div>
      <p className="muted small">
        The whole trade is closed if it loses that much, on top of the strategy&apos;s own stops. If
        the account has less later, the limit falls with it. {account.name} allows{" "}
        {formatMoney(String(allowedLoss(account)), account.currency)} per trade, which you can
        change under <Link to="/trading/accounts">Accounts and limits</Link>.
      </p>
      {account.is_live && (
        <label className="check notice bad" style={{ marginTop: "0.75rem" }}>
          <input
            type="checkbox"
            checked={sure}
            onChange={(event) => setSure(event.target.checked)}
          />
          <span>
            <LiveTag /> It will trade real money on {account.name} by itself, every day it is due,
            until I stop it.
          </span>
        </label>
      )}
      {refused && <Uncovered account={account} />}
      {problem && <p className="bad-text">That did not work. {problem.message}.</p>}
      <div className="row" style={{ marginTop: "1rem" }}>
        <button
          className={account.is_live ? "danger" : undefined}
          disabled={start.isPending || check.isPending || refused || (account.is_live && !sure)}
        >
          {account.is_live ? "Start with real money" : "Start paper trading"}
        </button>
        <button value="check" className="quiet" disabled={start.isPending || check.isPending || refused}>
          {check.isPending ? "Checking…" : "Check what it would do now"}
        </button>
      </div>
      {check.data && !check.isPending && <PlanView plan={check.data} india={india} />}
    </form>
  );
}

function PlanView({ plan, india }: { plan: AutoPlan; india: boolean }) {
  if (plan.problem) {
    return (
      <p className="notice" style={{ marginTop: "1.5rem" }}>
        Nothing could be chosen just now. {plan.problem}.
        {india && " Indian options only have live prices while the market is open."}
      </p>
    );
  }
  const failed = plan.checks.filter((item) => item.result === "fail");
  const warned = plan.checks.filter((item) => item.result === "warn");
  return (
    <section style={{ marginTop: "1.5rem" }}>
      <h2>If it entered now</h2>
      <div className="scroll">
        <table>
          <thead>
            <tr>
              <th>Option</th>
              <th>Side</th>
              <th className="number">Lots</th>
              <th className="number">Price</th>
            </tr>
          </thead>
          <tbody>
            {plan.legs.map((leg, index) => (
              <tr key={index}>
                <td className="time">{leg.symbol}</td>
                <td>{leg.side === "buy" ? "Buy" : "Sell"}</td>
                <td className="number">{leg.lots}</td>
                <td className="number">{leg.price ? formatPrice(leg.price) : "–"}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {failed.length > 0 ? (
        <div className="notice bad">
          <strong>The risk checks would refuse it:</strong>
          <ul>
            {failed.map((item, index) => (
              <li key={index}>
                {item.name}: {item.detail}
              </li>
            ))}
          </ul>
        </div>
      ) : (
        <p>All {plan.checks.length} risk checks would pass. They run again at every entry.</p>
      )}
      {warned.map((item, index) => (
        <p key={index} className="notice">
          {item.detail}
        </p>
      ))}
    </section>
  );
}
