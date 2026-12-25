import { useMutation, useQueryClient } from "@tanstack/react-query";
import { type FormEvent, useState } from "react";
import { Link } from "react-router";

import { type Account, api, type Limits, type NewAccount } from "../api";
import { formatMoney, formatTime, trimNumber } from "../format";
import { Title, TradingNav } from "../ui";
import { BrokerLogins } from "./Brokers";
import { LiveTag } from "./Signals";
import { ACCOUNT_KINDS, useAccounts } from "./Trading";

export function Accounts() {
  const accounts = useAccounts();
  return (
    <>
      <div className="heading">
        <Title>Accounts and limits</Title>
        <TradingNav />
      </div>
      {accounts.isError && (
        <p className="notice bad">Accounts are unavailable. {accounts.error.message}</p>
      )}
      <div className="stack" style={{ marginBottom: "2rem" }}>
        {accounts.data?.map((account) => (
          <AccountSettings key={account.id} account={account} />
        ))}
      </div>
      <BrokerLogins />
      <AddAccount />
    </>
  );
}

type Choice = "paper-india" | "paper-crypto" | "testnet" | "delta" | "fyers" | "zerodha" | "kotak";

const CHOICES: Record<Choice, Pick<NewAccount, "kind" | "market">> = {
  "paper-india": { kind: "paper", market: "india" },
  "paper-crypto": { kind: "paper", market: "crypto" },
  testnet: { kind: "delta_testnet", market: "crypto" },
  fyers: { kind: "fyers_live", market: "india" },
  zerodha: { kind: "zerodha_live", market: "india" },
  kotak: { kind: "kotak_live", market: "india" },
  delta: { kind: "delta_live", market: "crypto" },
};

function AddAccount() {
  const queryClient = useQueryClient();
  const [choice, setChoice] = useState<Choice>("paper-india");
  const create = useMutation({
    mutationFn: api.createAccount,
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["accounts"] }),
  });
  const { kind, market } = CHOICES[choice];
  const keys = kind === "delta_testnet" || kind === "delta_live";
  const live = kind.endsWith("_live");
  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const form = event.currentTarget;
    const values = new FormData(form);
    const account: NewAccount = {
      name: String(values.get("name")),
      capital: String(values.get("capital")),
      kind,
      market,
      ...(keys && {
        api_key: String(values.get("api_key")),
        api_secret: String(values.get("api_secret")),
      }),
    };
    create.mutate(account, { onSuccess: () => form.reset() });
  };
  return (
    <section>
      <h2>Add an account</h2>
      <form className="form" onSubmit={submit}>
        <label>
          Type
          <select value={choice} onChange={(event) => setChoice(event.target.value as Choice)}>
            <option value="paper-india">Paper, India at Fyers&apos; live prices</option>
            <option value="paper-crypto">Paper, crypto at Delta&apos;s live prices</option>
            <option value="testnet">Delta testnet</option>
            <option value="fyers">Fyers, real money</option>
            <option value="zerodha">Zerodha, real money</option>
            <option value="kotak">Kotak Neo, real money</option>
            <option value="delta">Delta, real money</option>
          </select>
        </label>
        {choice === "paper-india" && (
          <p className="muted small">
            Connect Fyers on the <Link to="/market-data">Market data</Link> page to get prices.
          </p>
        )}
        {live && (
          <p className="notice bad">
            This account trades real money. It starts switched off and with at most 1 lot per order.
            Run the same thing on paper first.
          </p>
        )}
        {choice === "fyers" && (
          <p className="muted small">
            It uses the login on the <Link to="/market-data">Market data</Link> page, which has to
            be renewed every trading day. The Fyers app must have order permission and this
            server&apos;s fixed IP address. Shares you already own there are left alone.
          </p>
        )}
        {choice === "zerodha" && (
          <p className="muted small">
            Connect Zerodha under Broker logins first. Live prices need its ₹500 a month Connect
            plan. Shares you already own there are left alone.
          </p>
        )}
        {choice === "kotak" && (
          <p className="muted small">
            Connect Kotak Neo under Broker logins first. Shares you already own there are left
            alone.
          </p>
        )}
        <label>
          Name
          <input name="name" required maxLength={60} autoComplete="off" />
        </label>
        <label>
          Capital it may use ({market === "india" ? "INR" : "USD"})
          <input name="capital" type="number" min="100" step="0.01" required />
        </label>
        {keys && (
          <>
            <p className="muted small">
              {live
                ? "Make an API key in your Delta Exchange India account with trading permission and no withdrawal permission."
                : "Open a Demo account with Delta Exchange India and make an API key there with trading permission. A key from your real account will not work here."}{" "}
              Allow the IP address of the computer this system runs on. Delta only accepts Indian
              addresses.
            </p>
            <label>
              API key
              <input name="api_key" required autoComplete="off" />
            </label>
            <label>
              API secret
              <input name="api_secret" type="password" required autoComplete="off" />
            </label>
            <p className="muted small">Both are stored encrypted and are never shown again.</p>
          </>
        )}
        <div className="row">
          <button disabled={create.isPending}>Add account</button>
        </div>
        {create.isError && <p className="bad-text">Not added. {create.error.message}</p>}
      </form>
    </section>
  );
}

const FIELDS: [key: Exclude<keyof Limits, "allow_naked_options" | "max_lots" | "stop_order_pct" | "prefers_intraday">, label: string][] = [
  ["risk_per_trade_pct", "Most to risk on one trade (%)"],
  ["day_loss_pct", "Daily loss that stops new trades (%)"],
  ["strategy_day_loss_pct", "The same for one strategy (%)"],
  ["drawdown_halve_pct", "Fall from the peak that halves trade risk (%)"],
  ["drawdown_stop_pct", "Fall from the peak that stops new trades (%)"],
  ["margin_used_pct", "Most margin in use (%)"],
  ["max_slippage_pct", "Most to give up on price when filling (%)"],
  ["max_entries_per_minute", "New trades per minute"],
];

function AccountSettings({ account }: { account: Account }) {
  const queryClient = useQueryClient();
  const change = useMutation({
    mutationFn: (update: Parameters<typeof api.changeAccount>[1]) =>
      api.changeAccount(account.id, update),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["accounts"] }),
  });
  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const values = new FormData(event.currentTarget);
    const limits = {
      ...Object.fromEntries(FIELDS.map(([key]) => [key, String(values.get(key))])),
      max_entries_per_minute: Number(values.get("max_entries_per_minute")),
      allow_naked_options: values.has("allow_naked_options"),
      max_lots: values.get("max_lots") ? Number(values.get("max_lots")) : null,
      prefers_intraday: values.get("prefers_intraday") === "intraday",
      stop_order_pct: values.get("stop_order_pct") ? String(values.get("stop_order_pct")) : null,
    } as Limits;
    const key = String(values.get("api_key") ?? "");
    const secret = String(values.get("api_secret") ?? "");
    change.mutate({
      capital: String(values.get("capital")),
      limits,
      ...((key || secret) && { api_key: key, api_secret: secret }),
    });
  };
  return (
    <article className="card">
      <div className="heading">
        <div>
          <h2>
            {account.name} {account.is_live && <LiveTag />}
          </h2>
          <p className="muted small">
            {ACCOUNT_KINDS[account.kind]} · {formatMoney(account.equity, account.currency)} now
            {account.matched_at && ` · matched the broker ${formatTime(account.matched_at)}`}
          </p>
        </div>
        {(account.is_active || !account.is_live) && (
          <button
            className="quiet"
            onClick={() => change.mutate({ is_active: !account.is_active })}
            disabled={change.isPending}
          >
            {account.is_active ? "Switch off" : "Switch on"}
          </button>
        )}
      </div>
      {account.is_live && !account.is_active && (
        <form
          className="row"
          style={{ marginTop: "0.75rem" }}
          onSubmit={(event) => {
            event.preventDefault();
            const values = new FormData(event.currentTarget);
            change.mutate({ is_active: true, confirm: String(values.get("confirm")) });
          }}
        >
          <label>
            Type “{account.name}” to let it trade real money
            <input name="confirm" required autoComplete="off" />
          </label>
          <button className="danger" disabled={change.isPending}>
            Switch on
          </button>
        </form>
      )}
      {account.is_active && (
        <details>
          <summary>Capital and limits</summary>
          <form onSubmit={submit}>
            <div className="fields">
              <label>
                Capital ({account.currency})
                <input
                  name="capital"
                  type="number"
                  min="100"
                  step="0.01"
                  required
                  defaultValue={trimNumber(account.capital)}
                />
              </label>
              {FIELDS.map(([key, label]) => (
                <label key={key}>
                  {label}
                  <input
                    name={key}
                    type="number"
                    required
                    min={key === "max_entries_per_minute" ? 1 : 0.001}
                    step={key === "max_entries_per_minute" ? 1 : 0.001}
                    defaultValue={trimNumber(String(account.limits[key]))}
                  />
                </label>
              ))}
              <label>
                Most lots of a future or option per order
                <input
                  name="max_lots"
                  type="number"
                  min="1"
                  step="1"
                  placeholder="No limit"
                  defaultValue={account.limits.max_lots ?? ""}
                />
              </label>
              {account.market === "india" && (
                <label>
                  New orders start as
                  <select
                    name="prefers_intraday"
                    defaultValue={account.limits.prefers_intraday ? "intraday" : "delivery"}
                  >
                    <option value="delivery">Delivery</option>
                    <option value="intraday">Intraday</option>
                  </select>
                </label>
              )}
              <label>
                Tick a stop-loss order for what you buy (% below the price)
                <input
                  name="stop_order_pct"
                  type="number"
                  min="0.1"
                  max="99"
                  step="0.1"
                  placeholder="Not ticked"
                  defaultValue={trimNumber(account.limits.stop_order_pct ?? "")}
                />
              </label>
              {(account.kind === "delta_testnet" || account.kind === "delta_live") && (
                <>
                  <label>
                    New API key
                    <input name="api_key" autoComplete="off" placeholder="Unchanged" />
                  </label>
                  <label>
                    New API secret
                    <input
                      name="api_secret"
                      type="password"
                      autoComplete="off"
                      placeholder="Unchanged"
                    />
                  </label>
                </>
              )}
            </div>
            <label className="check">
              <input
                type="checkbox"
                name="allow_naked_options"
                defaultChecked={account.limits.allow_naked_options}
              />
              Allow selling options without buying cover. Losses can be far larger than the premium.
            </label>
            <div className="row" style={{ marginTop: "0.75rem", alignItems: "center" }}>
              <button disabled={change.isPending}>Save</button>
              {change.isSuccess && <span className="muted">Saved</span>}
            </div>
          </form>
        </details>
      )}
      {change.isError && <p className="bad-text">Not changed. {change.error.message}</p>}
    </article>
  );
}
