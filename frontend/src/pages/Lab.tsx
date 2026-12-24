import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { type FormEvent, useState } from "react";
import { Link, useNavigate } from "react-router";

import { api, type Currency, type LabLive, type LabRow } from "../api";
import { formatChange, formatGain, formatTime, gainClass } from "../format";
import { Back, Title } from "../ui";
import { TradeLinks } from "./Deploy";
import { LiveTag, PaperTag } from "./Signals";

const STATES: Record<NonNullable<LabRow["state"]>, string> = {
  writing: "The AI is writing",
  testing: "Testing",
  searching: "Looking for the best inputs",
};

export const useAi = () => useQuery({ queryKey: ["ai"], queryFn: api.ai });

export function Lab() {
  const rows = useQuery({
    queryKey: ["lab"],
    queryFn: api.labStrategies,
    refetchInterval: (query) => (query.state.data?.some((row) => row.state) ? 2_000 : 10_000),
  });
  return (
    <>
      <div className="heading">
        <Title>Strategy lab</Title>
        <Link to="/lab/ai" className="button quiet">
          AI settings
        </Link>
      </div>
      <p className="muted">
        Describe a strategy or paste one you have. Test it on past prices, find the inputs that fit
        best, paper trade it at live prices, then go live with real money.
      </p>
      <Describe />
      {rows.isError && !rows.data && (
        <p className="notice bad">Strategies are unavailable. {rows.error.message}</p>
      )}
      {rows.data && rows.data.length > 0 && <Strategies rows={rows.data} />}
      <LiveList />
      <OwnCode />
      <Examples />
    </>
  );
}

function Describe() {
  const ai = useAi();
  const navigate = useNavigate();
  const start = useMutation({
    mutationFn: api.describeStrategy,
    onSuccess: ({ id }) => navigate(`/lab/${id}`),
  });
  if (ai.isError) return <p className="notice bad">AI is unavailable. {ai.error.message}</p>;
  if (ai.data && !ai.data.model) {
    return (
      <p className="notice">
        To let the AI write or convert strategies, <Link to="/lab/ai">add a Claude API key</Link>.
        The examples and your own Python code work without one.
      </p>
    );
  }
  return (
    <section>
      <h2>New strategy with AI</h2>
      <AskForm
        label="Describe it in your own words"
        placeholder="Buy when the 9 EMA crosses above the 21 EMA and RSI is above 50. Sell on the opposite cross. Stop at 2 times ATR."
        button="Write the strategy"
        pending={start.isPending}
        onAsk={(body, reset) => start.mutate(body, { onSuccess: reset })}
      />
      {start.isError && <p className="bad-text">Not started. {start.error.message}</p>}
    </section>
  );
}

/** A request in words, with an optional script to convert. */
export function AskForm({
  label,
  placeholder,
  button,
  pending,
  onAsk,
}: {
  label: string;
  placeholder: string;
  button: string;
  pending: boolean;
  onAsk: (body: { text: string; source: string | null }, reset: () => void) => void;
}) {
  const [text, setText] = useState("");
  const [source, setSource] = useState("");
  const submit = (event: FormEvent) => {
    event.preventDefault();
    const words =
      text.trim() || "Convert this strategy exactly as it is, and tell me what you could not keep.";
    onAsk({ text: words, source: source.trim() || null }, () => {
      setText("");
      setSource("");
    });
  };
  return (
    <form onSubmit={submit} style={{ display: "grid", gap: "0.75rem", marginTop: "0.5rem" }}>
      <label style={{ display: "grid", gap: "0.25rem" }}>
        {label}
        <textarea
          className="words"
          maxLength={8000}
          placeholder={placeholder}
          value={text}
          onChange={(event) => setText(event.target.value)}
        />
      </label>
      <details>
        <summary>Paste a script to convert (Pine Script, Python, AFL or any other)</summary>
        <textarea
          aria-label="Script to convert"
          className="editor"
          style={{ minHeight: "12rem", marginTop: "0.5rem" }}
          maxLength={60_000}
          spellCheck={false}
          value={source}
          onChange={(event) => setSource(event.target.value)}
        />
      </details>
      <div className="row" style={{ alignItems: "center" }}>
        <button disabled={pending || !(text.trim() || source.trim())}>{button}</button>
        <span className="muted small">
          What you write here is sent to Anthropic, who run the AI.
        </span>
      </div>
    </form>
  );
}

export const useLives = (strategyId?: number) =>
  useQuery({
    queryKey: ["lab-live", strategyId ?? "all"],
    queryFn: () => api.labLive(strategyId),
    refetchInterval: 3_000,
  });

/** Where it trades: on paper, with real money, or both. */
export function Places({ lives }: { lives: LabLive[] }) {
  const accounts = lives.flatMap((row) => (row.signal.is_on ? row.signal.accounts : []));
  return (
    <>
      {accounts.some((account) => account.is_live) && <LiveTag />}{" "}
      {accounts.some((account) => !account.is_live) && <PaperTag />}
    </>
  );
}

function Strategies({ rows }: { rows: LabRow[] }) {
  const lives = useLives();
  const of = (id: number) => (lives.data ?? []).filter((live) => live.strategy_id === id);
  return (
    <section>
      <h2>Your strategies</h2>
      <div className="scroll">
        <table>
          <thead>
            <tr>
              <th>Strategy</th>
              <th>Now</th>
              <th>Last test</th>
              <th className="number">Result after costs</th>
              <th>Added</th>
              <th className="actions">Put it to work</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((row) => (
              <tr key={row.id}>
                <td>
                  <Link to={`/lab/${row.id}`}>{row.name}</Link>
                </td>
                <td>
                  {row.state && STATES[row.state]}
                  {!row.state && <Places lives={of(row.id)} />}
                  {!row.state && row.live === 0 && <span className="muted">Not trading</span>}
                </td>
                <td>{row.tested_on ?? <span className="muted">None yet</span>}</td>
                <td className="number">
                  {row.return_pct === null ? "–" : formatChange(row.return_pct)}
                </td>
                <td className="time">{formatTime(row.created_at)}</td>
                <td className="actions">
                  {row.versions > 0 ? (
                    <TradeLinks small to={(mode) => `/lab/${row.id}/trade?mode=${mode}`} />
                  ) : (
                    <span className="muted small">Not written yet</span>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}

const NOTHING = { trades: 0, won: 0, net: "0", open_net: "0", fees: "0" };

/** What it made on each account. An account without a trade so far is not in the answer. */
export const resultsOf = (row: LabLive) =>
  row.signal.accounts.map((account) => ({
    ...(row.results.find((item) => item.account_id === account.account_id) ?? NOTHING),
    account,
  }));

export const currencyOf = (row: LabLive): Currency =>
  row.settings.trade_as === "perpetual" ? "USD" : "INR";

const SIDES: Record<string, string> = { "1": "Long", "-1": "Short", "0": "Out of the market" };
export const sideName = (side: number | null) =>
  side === null ? "Not known yet" : (SIDES[String(side)] ?? "");

export function LiveList({ strategyId }: { strategyId?: number }) {
  const live = useLives(strategyId);
  if (live.isError && !live.data) {
    return <p className="notice bad">Trading strategies are unavailable. {live.error.message}</p>;
  }
  if (!live.data?.length) return null;
  return (
    <section>
      <div className="heading">
        <h2>Trading now</h2>
        <Link to="/trading/strategies">See all running strategies</Link>
      </div>
      <div className="scroll">
        <table>
          <thead>
            <tr>
              <th>Name</th>
              <th>Symbol</th>
              <th>Accounts</th>
              <th>The strategy wants</th>
              <th>It holds</th>
              <th className="number">Closed trades</th>
              <th className="number">Result after charges</th>
            </tr>
          </thead>
          <tbody>
            {live.data.map((row) => (
              <tr key={row.signal.id}>
                <td>
                  <Link to={`/lab/live/${row.signal.id}`}>{row.signal.name}</Link>
                  {!row.signal.is_on && <div className="muted small">Switched off</div>}
                  {row.problem && <div className="bad-text small">{row.problem}</div>}
                </td>
                <td>
                  {row.symbol}, {row.settings.timeframe}
                </td>
                <td>
                  {row.signal.accounts.map((account) => (
                    <div key={account.account_id}>
                      {account.account} {account.is_live ? <LiveTag /> : <PaperTag />}
                    </div>
                  ))}
                </td>
                <td>{sideName(row.wants)}</td>
                <td>{row.signal.held.length ? sideName(row.held?.side ?? null) : "Nothing"}</td>
                <td className="number">
                  {resultsOf(row).map((item) => (
                    <div key={item.account.account_id}>{item.trades}</div>
                  ))}
                </td>
                <td className="number">
                  {resultsOf(row).map((item) => (
                    <div key={item.account.account_id} className={gainClass(item.net)}>
                      {formatGain(item.net, currencyOf(row))}
                    </div>
                  ))}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}

function Examples() {
  const navigate = useNavigate();
  const examples = useQuery({
    queryKey: ["lab-examples"],
    queryFn: api.labExamples,
    staleTime: Infinity,
  });
  const add = useMutation({
    mutationFn: (example: string) => api.bringCode({ example }),
    onSuccess: ({ id }) => navigate(`/lab/${id}`),
  });
  return (
    <section>
      <h2>Start from an example</h2>
      <p className="muted small">
        They show how a strategy is written. They are not advice and may lose money.
      </p>
      {examples.isError && <p className="bad-text">Unavailable. {examples.error.message}</p>}
      <div className="grid">
        {examples.data?.map((item) => (
          <article key={item.key} className="card choice">
            <h3>{item.name}</h3>
            <p className="small">{item.about}</p>
            <button className="link" disabled={add.isPending} onClick={() => add.mutate(item.key)}>
              Use this
            </button>
          </article>
        ))}
      </div>
      {add.isError && <p className="bad-text">Not added. {add.error.message}</p>}
    </section>
  );
}

const EMPTY = `from lab import Int, ta

inputs = {
    "length": Int(20, 5, 200, 1, "Average length"),
}


def strategy(bars, p):
    average = ta.ema(bars.close, p.length)
    return ta.hold(
        long_entry=ta.crossover(bars.close, average),
        long_exit=ta.crossunder(bars.close, average),
    )
`;

function OwnCode() {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const save = useMutation({
    mutationFn: api.bringCode,
    onSuccess: async ({ id }) => {
      await queryClient.invalidateQueries({ queryKey: ["lab"] });
      await navigate(`/lab/${id}`);
    },
  });
  return (
    <details style={{ marginBottom: "2rem" }}>
      <summary>Write Python code yourself</summary>
      <form
        style={{ display: "grid", gap: "0.75rem", marginTop: "0.75rem" }}
        onSubmit={(event) => {
          event.preventDefault();
          const values = new FormData(event.currentTarget);
          save.mutate({ name: String(values.get("name")), code: String(values.get("code")) });
        }}
      >
        <label style={{ display: "grid", gap: "0.25rem", maxWidth: "26rem" }}>
          Name
          <input name="name" required maxLength={80} autoComplete="off" />
        </label>
        <textarea
          name="code"
          aria-label="Code"
          className="editor"
          spellCheck={false}
          defaultValue={EMPTY}
        />
        <div className="row">
          <button disabled={save.isPending}>
            {save.isPending ? "Checking…" : "Check and save"}
          </button>
        </div>
        {save.isError && <p className="bad-text">Not saved. {save.error.message}</p>}
      </form>
    </details>
  );
}

export function AiSettings() {
  const ai = useAi();
  const queryClient = useQueryClient();
  const refresh = () => queryClient.invalidateQueries({ queryKey: ["ai"] });
  const save = useMutation({ mutationFn: api.saveAi, onSuccess: refresh });
  const forget = useMutation({ mutationFn: api.forgetAi, onSuccess: refresh });
  const problem = ai.error ?? save.error ?? forget.error;
  const model = ai.data?.model;
  return (
    <>
      <Back to="/lab">Strategy lab</Back>
      <Title>AI settings</Title>
      <p>
        The AI is Claude, by Anthropic. Make an API key at platform.claude.com and add credit there.
        Each request is charged to that account.
      </p>
      <p className="muted">
        For the Strategy lab, the AI receives your descriptions, scripts, strategy code and
        summaries of its tests. It only sees balances, positions and orders if you also switch on
        the <Link to="/copilot">co-pilot</Link>, which uses the same key. It never receives broker
        keys, and it cannot place an order.
      </p>
      {model && (
        <section>
          <h2>Connected</h2>
          <p>
            Using {model.name}
            {ai.data?.saved_at && `, saved ${formatTime(ai.data.saved_at)}`}
          </p>
          <div className="row">
            {save.data && save.data.length > 1 ? (
              <label>
                Model
                <select
                  value={model.id}
                  disabled={save.isPending}
                  onChange={(event) => save.mutate({ model: event.target.value })}
                >
                  {save.data.map((item) => (
                    <option key={item.id} value={item.id}>
                      {item.name}
                    </option>
                  ))}
                </select>
              </label>
            ) : (
              <button className="quiet" disabled={save.isPending} onClick={() => save.mutate({})}>
                Choose another model
              </button>
            )}
            <button
              className="quiet"
              disabled={forget.isPending}
              onClick={() => {
                if (window.confirm("Remove the key? The AI stops working until you add one."))
                  forget.mutate();
              }}
            >
              Remove the key
            </button>
          </div>
        </section>
      )}
      <section>
        <h2>{model ? "Replace the key" : "Add a key"}</h2>
        <form
          className="form"
          onSubmit={(event) => {
            event.preventDefault();
            const form = event.currentTarget;
            const key = String(new FormData(form).get("key"));
            save.mutate({ key }, { onSuccess: () => form.reset() });
          }}
        >
          <label>
            Claude API key
            <input name="key" type="password" required autoComplete="new-password" />
          </label>
          <p className="muted small">It is stored encrypted and is never shown again.</p>
          <div className="row">
            <button disabled={save.isPending}>
              {save.isPending ? "Checking…" : "Check and save"}
            </button>
          </div>
        </form>
      </section>
      {problem && <p className="bad-text">That did not work. {problem.message}</p>}
    </>
  );
}
