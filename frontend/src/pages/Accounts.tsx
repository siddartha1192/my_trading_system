import { useMutation, useQueryClient } from "@tanstack/react-query";
import { type FormEvent, useState } from "react";
import { Link } from "react-router";

import { type Account, api, type Limits, type NewAccount } from "../api";
import { formatMoney, formatTime, trimNumber } from "../format";
import { ACCOUNT_KINDS, useAccounts } from "./Trading";

export function Accounts() {
  const accounts = useAccounts();
  return (
    <>
      <div className="heading">
        <h1>Accounts and limits</h1>
        <Link to="/trading">Trading</Link>
      </div>
      {accounts.isError && (
        <p className="notice bad">Accounts are unavailable. {accounts.error.message}</p>
      )}
      <div className="stack" style={{ marginBottom: "2rem" }}>
        {accounts.data?.map((account) => (
          <AccountSettings key={account.id} account={account} />
        ))}
      </div>
      <AddAccount />
    </>
  );
}

type Choice = "paper-india" | "paper-crypto" | "testnet";

function AddAccount() {
  const queryClient = useQueryClient();
  const [choice, setChoice] = useState<Choice>("paper-crypto");
  const create = useMutation({
    mutationFn: api.createAccount,
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["accounts"] }),
  });
  const testnet = choice === "testnet";
  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const form = event.currentTarget;
    const values = new FormData(form);
    const account: NewAccount = {
      name: String(values.get("name")),
      capital: String(values.get("capital")),
      kind: testnet ? "delta_testnet" : "paper",
      market: choice === "paper-india" ? "india" : "crypto",
      ...(testnet && {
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
            <option value="paper-crypto">Paper, crypto at Delta&apos;s live prices</option>
            <option value="paper-india">Paper, India at Fyers&apos; live prices</option>
            <option value="testnet">Delta testnet</option>
          </select>
        </label>
        {choice === "paper-india" && (
          <p className="muted small">
            Connect Fyers on the <Link to="/market-data">Market data</Link> page to get prices.
          </p>
        )}
        <label>
          Name
          <input name="name" required maxLength={60} autoComplete="off" />
        </label>
        <label>
          Capital it may use ({choice === "paper-india" ? "INR" : "USD"})
          <input name="capital" type="number" min="100" step="0.01" required />
        </label>
        {testnet && (
          <>
            <p className="muted small">
              Open a Demo account with Delta Exchange India and make an API key there with trading
              permission. Allow the IP address of the computer this system runs on. Delta only
              accepts Indian addresses, and a key from your real account will not work here.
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

const FIELDS: [key: Exclude<keyof Limits, "allow_naked_options">, label: string][] = [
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
          <h2>{account.name}</h2>
          <p className="muted small">
            {ACCOUNT_KINDS[account.kind]} · {formatMoney(account.equity, account.currency)} now
            {account.matched_at && ` · matched the broker ${formatTime(account.matched_at)}`}
          </p>
        </div>
        <button
          className="quiet"
          onClick={() => change.mutate({ is_active: !account.is_active })}
          disabled={change.isPending}
        >
          {account.is_active ? "Switch off" : "Switch on"}
        </button>
      </div>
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
              {account.kind === "delta_testnet" && (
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
