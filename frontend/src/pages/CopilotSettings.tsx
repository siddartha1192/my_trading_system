import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { Link } from "react-router";

import { api, type CopilotSettings as Settings } from "../api";
import { formatCount, formatTime } from "../format";
import { Title } from "../ui";
import { useCopilot } from "./Copilot";

export function CopilotSettings() {
  const settings = useCopilot();
  return (
    <>
      <Title>Co-pilot</Title>
      <p style={{ maxWidth: "46rem" }}>
        Ask it about your accounts, risk, orders, tests and shares, on any page. It looks up the
        figures that this system has worked out, explains them, and can prepare an order or a scan
        for you to check.
      </p>
      <div className="grid" style={{ marginBottom: "1.5rem" }}>
        <section className="card" style={{ margin: 0 }}>
          <h2>It can never</h2>
          <ul>
            <li>place, change or cancel an order</li>
            <li>change a limit or a stop, or resume trading after a stop</li>
            <li>change anything else in this system</li>
          </ul>
        </section>
        <section className="card" style={{ margin: 0 }}>
          <h2>Sent to the AI service</h2>
          <ul>
            <li>your questions, and the names you gave to accounts, trades and strategies</li>
            <li>balances, positions, orders, results and limits, when a question needs them</li>
            <li>strategy rules, test results, scans and prices</li>
          </ul>
        </section>
        <section className="card" style={{ margin: 0 }}>
          <h2>Never sent</h2>
          <ul>
            <li>passwords, broker keys and logins</li>
            <li>e-mail addresses</li>
            <li>your account number at a broker</li>
          </ul>
        </section>
      </div>
      {settings.isError && <p className="notice bad">Not available. {settings.error.message}</p>}
      {settings.data && !settings.data.has_key && (
        <p className="notice">
          First <Link to="/lab/ai">add an AI key</Link>.
        </p>
      )}
      {settings.data?.has_key && (
        <Form key={String(settings.data.is_on)} settings={settings.data} />
      )}
    </>
  );
}

function Form({ settings }: { settings: Settings }) {
  const queryClient = useQueryClient();
  const [agrees, setAgrees] = useState(false);
  const [brief, setBrief] = useState(settings.brief_on);
  const [limit, setLimit] = useState(String(settings.daily_tokens));
  const save = useMutation({
    mutationFn: (isOn: boolean) =>
      api.changeCopilot({
        is_on: isOn,
        agrees,
        brief_on: isOn && brief,
        daily_tokens: Number(limit),
      }),
    onSuccess: (found) => queryClient.setQueryData(["copilot"], found),
  });
  const isOn = settings.is_on;
  return (
    <form
      className="stack"
      onSubmit={(event) => {
        event.preventDefault();
        save.mutate(true);
      }}
    >
      {isOn && (
        <p>
          <span className="tag good">On</span> Using {settings.model}.{" "}
          <span className="muted">
            Agreed to by {settings.agreed_by}
            {settings.agreed_at && ` on ${formatTime(settings.agreed_at)}`}.
          </span>
        </p>
      )}
      <label>
        Most tokens a day
        <input
          type="number"
          required
          min={50_000}
          max={50_000_000}
          step="any"
          value={limit}
          onChange={(event) => setLimit(event.target.value)}
        />
        <span className="muted small">
          {formatCount(settings.used_today)} used today. Anthropic charges your key for them, at
          the prices on its website. Most of them are read again from its cache, which costs less.
        </span>
      </label>
      <label className="check">
        <input
          type="checkbox"
          checked={brief}
          onChange={(event) => setBrief(event.target.checked)}
        />
        Write a morning brief at 08:40 on trading days. It is also sent as an alert, and to Telegram
        if that is connected.
      </label>
      {!isOn && (
        <label className="check notice">
          <input
            type="checkbox"
            required
            checked={agrees}
            onChange={(event) => setAgrees(event.target.checked)}
          />
          I agree that the data listed above is sent to Anthropic, the company behind the AI.
        </label>
      )}
      <div className="row">
        <button disabled={save.isPending}>{isOn ? "Save" : "Switch on"}</button>
        {isOn && (
          <button
            type="button"
            className="quiet"
            disabled={save.isPending}
            onClick={() => save.mutate(false)}
          >
            Switch off
          </button>
        )}
      </div>
      {save.isError && <p className="bad-text">Not saved. {save.error.message}</p>}
      {save.isSuccess && isOn && <p className="muted">Saved.</p>}
    </form>
  );
}
