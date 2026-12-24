import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { Link, useLocation, useNavigate, useParams } from "react-router";

import {
  api,
  type LabMessage,
  type LabRunRow,
  type LabStrategy as Strategy,
  type LabVersion,
} from "../api";
import { formatChange, formatCount, formatDate, formatTime } from "../format";
import { Back, Loading, Title } from "../ui";
import { Stages, TradeLinks, tradingStages } from "./Deploy";
import { AskForm, LiveList, useAi, useLives } from "./Lab";
import { LabForm } from "./LabForm";

const ORIGINS: Record<LabVersion["origin"], string> = {
  ai: "written by the AI",
  user: "your code",
  example: "example",
};
const RUN_STATE: Record<LabRunRow["status"], string> = {
  waiting: "Waiting",
  running: "Running",
  done: "Done",
  failed: "Failed",
  cancelled: "Stopped",
};

const isBusy = (message: LabMessage) => message.state === "waiting" || message.state === "working";

export function LabStrategy() {
  const id = Number(useParams().id);
  const strategy = useQuery({
    queryKey: ["lab", id],
    queryFn: () => api.labStrategy(id),
    refetchInterval: (query) => (query.state.data?.messages.some(isBusy) ? 1_000 : false),
  });
  const runs = useQuery({
    queryKey: ["lab", id, "runs"],
    queryFn: () => api.labRuns(id),
    refetchInterval: 5_000,
  });
  const lives = useLives(id);
  const [chosen, setChosen] = useState<number | null>(null);
  // The page is empty at first, so the browser cannot follow a link to the test by itself.
  const { hash } = useLocation();
  const loaded = strategy.isSuccess && runs.isSuccess;
  useEffect(() => {
    if (loaded && hash === "#test") document.getElementById("test")?.scrollIntoView();
  }, [loaded, hash]);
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
  const { versions } = strategy.data;
  const tested = runs.data.find((run) => run.kind === "test" && run.status === "done");
  // The newest, unless an older one was picked.
  const version = versions.find((item) => item.id === chosen) ?? versions[0];
  return (
    <>
      <Back to="/lab">Strategy lab</Back>
      <Heading strategy={strategy.data} />
      <Stages
        stages={[
          {
            name: "Written",
            detail: versions[0] ? `Version ${versions[0].number}` : "No code yet",
            done: versions.length > 0,
          },
          {
            name: "Backtest",
            detail: tested
              ? `${formatChange(tested.summary?.return_pct ?? 0)} on ${tested.symbol}`
              : "Not tested yet",
            to: tested ? `/lab/runs/${tested.id}` : "#test",
            done: tested !== undefined,
          },
          ...tradingStages(
            (lives.data ?? []).flatMap((row) =>
              row.signal.accounts.map((account) => ({
                is_live: account.is_live,
                is_on: row.signal.is_on,
                to: `/lab/live/${row.signal.id}`,
              })),
            ),
            (mode) => `/lab/${id}/trade?mode=${mode}`,
          ),
        ]}
      />
      {versions.length > 0 && (
        <p className="row">
          <TradeLinks to={(mode) => `/lab/${id}/trade?mode=${mode}`} />
        </p>
      )}
      <LiveList strategyId={id} />
      <Talk strategy={strategy.data} />
      {version && (
        <>
          {versions.length > 1 && (
            <div className="row" style={{ marginBottom: "1rem" }}>
              <label>
                Version
                <select
                  value={version.id}
                  onChange={(event) => setChosen(Number(event.target.value))}
                >
                  {versions.map((item) => (
                    <option key={item.id} value={item.id}>
                      {item.number}, {ORIGINS[item.origin]}, {formatTime(item.created_at)}
                    </option>
                  ))}
                </select>
              </label>
            </div>
          )}
          <Explained version={version} />
          <Code key={`code-${version.id}`} strategyId={id} version={version} onSaved={setChosen} />
          <section id="test">
            <h2>Test it</h2>
            <LabForm
              key={`${version.id}-${runs.data[0]?.id ?? 0}`}
              version={version}
              last={runs.data[0]}
            />
          </section>
        </>
      )}
      {runs.data.length > 0 && <Runs runs={runs.data} />}
    </>
  );
}

function Heading({ strategy }: { strategy: Strategy }) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const refresh = () => queryClient.invalidateQueries({ queryKey: ["lab"] });
  const rename = useMutation({
    mutationFn: (name: string) => api.renameLab(strategy.id, name),
    onSuccess: refresh,
  });
  const remove = useMutation({
    mutationFn: () => api.removeLab(strategy.id),
    onSuccess: async () => {
      await navigate("/lab");
      await refresh();
    },
  });
  const problem = rename.error ?? remove.error;
  return (
    <>
      <div className="heading">
        <Title>{strategy.name}</Title>
        <div className="actions">
          <button
            className="quiet"
            onClick={() => {
              const name = window.prompt("New name", strategy.name)?.trim();
              if (name) rename.mutate(name);
            }}
          >
            Rename
          </button>
          <button
            className="quiet"
            onClick={() => {
              if (window.confirm(`Remove ${strategy.name} and its tests?`)) remove.mutate();
            }}
          >
            Remove
          </button>
        </div>
      </div>
      {problem && <p className="bad-text">That did not work. {problem.message}</p>}
    </>
  );
}

function Talk({ strategy }: { strategy: Strategy }) {
  const ai = useAi();
  const queryClient = useQueryClient();
  const refresh = () => queryClient.invalidateQueries({ queryKey: ["lab", strategy.id] });
  const ask = useMutation({
    mutationFn: (body: { text: string; source: string | null }) => api.askLab(strategy.id, body),
    onSuccess: refresh,
  });
  const cancel = useMutation({ mutationFn: api.cancelMessage, onSuccess: refresh });
  const busy = strategy.messages.find(isBusy);
  const recent = strategy.messages.slice(-4);
  const older = strategy.messages.slice(0, -4);
  return (
    <section>
      {strategy.messages.length > 0 && (
        <>
          {older.length > 0 && (
            <details>
              <summary>Show {older.length} earlier messages</summary>
              <Messages messages={older} />
            </details>
          )}
          <Messages messages={recent} />
        </>
      )}
      {busy && (
        <div className="card" aria-live="polite">
          <p>{busy.doing ?? "Waiting for the AI to start"}…</p>
          <button
            className="quiet"
            disabled={cancel.isPending}
            onClick={() => cancel.mutate(busy.id)}
          >
            Stop
          </button>
        </div>
      )}
      {!busy && ai.data?.model && (
        <details open={strategy.versions.length === 0}>
          <summary>Ask the AI to change or explain it</summary>
          <AskForm
            label="What should change?"
            placeholder="Add a trailing stop, and do not enter after 14:30."
            button="Send"
            pending={ask.isPending}
            onAsk={(body, reset) => ask.mutate(body, { onSuccess: reset })}
          />
        </details>
      )}
      {!busy && ai.data && !ai.data.model && (
        <p className="muted small">
          <Link to="/lab/ai">Add an AI key</Link> to change or explain this strategy in words.
        </p>
      )}
      {(ask.error ?? cancel.error) && (
        <p className="bad-text">That did not work. {(ask.error ?? cancel.error)?.message}</p>
      )}
    </section>
  );
}

function Messages({ messages }: { messages: LabMessage[] }) {
  return (
    <div className="talk">
      {messages.map((message) => (
        <div key={message.id} className={message.role}>
          {message.text}
          {message.source && (
            <details>
              <summary className="muted small">The script you gave</summary>
              <div className="code">{message.source}</div>
            </details>
          )}
          {message.option_strategy_id && (
            <Back to={`/backtests/${message.option_strategy_id}`}>
                Test this option strategy under Backtests
              </Back>
          )}
          {message.state === "failed" && <p className="bad-text">{message.error}</p>}
          {message.state === "cancelled" && <p className="muted small">Stopped</p>}
          <div className="muted small">
            {message.role === "ai" ? "AI" : "You"}, {formatTime(message.created_at)}
            {message.version !== null && ` · made version ${message.version}`}
            {message.tokens_out > 0 &&
              ` · ${formatCount(message.tokens_in + message.tokens_out)} tokens`}
          </div>
        </div>
      ))}
    </div>
  );
}

function Explained({ version }: { version: LabVersion }) {
  const { summary, rules, assumptions, unsupported, questions } = version.notes;
  const lists: [string, string[] | undefined][] = [
    ["Rules", rules],
    ["Assumed, because you did not say", assumptions],
    ["Could not be kept", unsupported],
    ["For you to decide", questions],
  ];
  if (!summary && !lists.some(([, items]) => items?.length)) return null;
  return (
    <section>
      <h2>What it does</h2>
      {summary && <p>{summary}</p>}
      {lists.map(
        ([title, items]) =>
          items &&
          items.length > 0 && (
            <div key={title} style={{ marginTop: "0.75rem" }}>
              <h3>{title}</h3>
              <ul style={{ margin: "0.25rem 0", paddingLeft: "1.25rem" }}>
                {items.map((item) => (
                  <li key={item}>{item}</li>
                ))}
              </ul>
            </div>
          ),
      )}
    </section>
  );
}

function Code({
  strategyId,
  version,
  onSaved,
}: {
  strategyId: number;
  version: LabVersion;
  onSaved: (id: number) => void;
}) {
  const queryClient = useQueryClient();
  const [code, setCode] = useState(version.code);
  const save = useMutation({
    mutationFn: () => api.saveLabCode(strategyId, code),
    onSuccess: async ({ id }) => {
      await queryClient.invalidateQueries({ queryKey: ["lab", strategyId] });
      onSaved(id);
    },
  });
  const changed = code !== version.code;
  return (
    <details style={{ marginBottom: "2rem" }}>
      <summary>Python code</summary>
      <textarea
        aria-label="Python code"
        className="editor"
        style={{ marginTop: "0.5rem" }}
        spellCheck={false}
        value={code}
        onChange={(event) => setCode(event.target.value)}
      />
      {changed && (
        <div className="row" style={{ marginTop: "0.5rem" }}>
          <button disabled={save.isPending} onClick={() => save.mutate()}>
            {save.isPending ? "Checking…" : "Check and save as a new version"}
          </button>
          <button className="quiet" onClick={() => setCode(version.code)}>
            Undo changes
          </button>
        </div>
      )}
      {save.isError && <p className="bad-text">Not saved. {save.error.message}</p>}
    </details>
  );
}

function Runs({ runs }: { runs: LabRunRow[] }) {
  return (
    <section>
      <h2>Tests so far</h2>
      <div className="scroll">
        <table>
          <thead>
            <tr>
              <th>Started</th>
              <th>What</th>
              <th>On</th>
              <th>Version</th>
              <th className="number">Trades</th>
              <th className="number">Result after costs</th>
            </tr>
          </thead>
          <tbody>
            {runs.map((run) => (
              <tr key={run.id}>
                <td className="time">
                  <Link to={`/lab/runs/${run.id}`}>{formatTime(run.created_at)}</Link>
                </td>
                <td>{run.kind === "test" ? "Test" : "Best inputs"}</td>
                <td>
                  {run.symbol}, {run.settings.timeframe}
                  <div className="muted small">
                    {formatDate(run.settings.first)} to {formatDate(run.settings.last)}
                  </div>
                </td>
                <td>{run.version}</td>
                <td className="number">
                  {run.summary?.trades ?? run.summary?.unseen?.trades ?? "–"}
                </td>
                <td className="number">
                  {run.status !== "done"
                    ? RUN_STATE[run.status]
                    : formatChange(run.summary?.return_pct ?? run.summary?.unseen?.return_pct ?? 0)}
                  {run.kind === "search" && run.status === "done" && (
                    <div className="muted small">on unseen days</div>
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
