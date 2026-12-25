import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { type FormEvent, useState } from "react";
import { Link, useNavigate, useParams, useSearchParams } from "react-router";

import {
  api,
  type PastResult,
  type Scan,
  type ScanCatalog,
  type ScanDefinition,
  type ScanDraft,
  type TryResult,
} from "../api";
import { formatCount, formatTime } from "../format";
import { newOperand, newRule, toDefinition, withIds } from "../scan";
import { Back, Loading, Title } from "../ui";
import { RuleBuilder } from "./RuleBuilder";
import { Matches, PastResults } from "./ScanResults";

export function ScanEditor() {
  const { id = "new" } = useParams();
  const [search] = useSearchParams();
  const catalog = useQuery({
    queryKey: ["scan-catalog"],
    queryFn: api.scanCatalog,
    staleTime: Infinity,
  });
  const scans = useQuery({ queryKey: ["scans"], queryFn: api.scans, refetchInterval: 5_000 });
  const draftId = Number(search.get("draft")) || null;
  const draft = useQuery({
    queryKey: ["draft", draftId],
    queryFn: () => api.copilotDraft(draftId ?? 0),
    enabled: draftId !== null,
    staleTime: Infinity,
  });
  const problem = catalog.error ?? scans.error ?? draft.error;
  if (problem && !(catalog.data && scans.data && !draft.error)) {
    return <p className="notice bad">The scanner is unavailable. {problem.message}</p>;
  }
  if (!catalog.data || !scans.data || draft.isLoading) return <Loading />;

  const saved = scans.data.find((scan) => String(scan.id) === id);
  if (id !== "new" && !saved) {
    return (
      <p className="notice">
        This scan no longer exists. <Link to="/scanner">See all scans</Link>
      </p>
    );
  }
  const template = catalog.data.templates[Number(search.get("template") ?? -1)];
  const written = draft.data?.kind === "scan" ? draft.data.body : undefined;
  const start: ScanDraft = saved ?? {
    name: written?.name ?? template?.name ?? "",
    definition: written?.definition ?? template?.definition ?? blank(catalog.data),
    is_active: true,
    alerts: false,
  };
  return (
    <Editor
      key={`${id} ${search.get("template")} ${draftId}`}
      catalog={catalog.data}
      start={start}
      saved={saved}
    />
  );
}

const blank = (catalog: ScanCatalog): ScanDefinition => ({
  shares: "nse",
  symbols: [],
  early: false,
  rules: {
    type: "group",
    match: "all",
    items: catalog.indicators.slice(0, 1).map((first) => {
      const { id: _, ...rule } = newRule(first);
      return rule;
    }),
  },
});

function Editor({
  catalog,
  start,
  saved,
}: {
  catalog: ScanCatalog;
  start: ScanDraft;
  saved: Scan | undefined;
}) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [name, setName] = useState(start.name);
  const [shares, setShares] = useState(start.definition.shares);
  const [symbols, setSymbols] = useState(start.definition.symbols.join(", "));
  const [early, setEarly] = useState(start.definition.early);
  const [rules, setRules] = useState(() => withIds(start.definition.rules));
  const [bestFirst, setBestFirst] = useState(start.definition.best_first ?? null);
  const [isActive, setIsActive] = useState(start.is_active);
  const [alerts, setAlerts] = useState(start.alerts);
  const [run, setRun] = useState<Run | null>(null);

  const definition = toDefinition(
    {
      shares,
      symbols: shares === "custom" ? symbols.split(/[\s,]+/).filter(Boolean) : [],
      early,
      best_first: bestFirst,
    },
    rules,
  );
  // The prices of two shares say nothing about which is better.
  const sortable = catalog.indicators.filter(
    (item) =>
      item.timeframes.includes("day") && item.unit !== "yes/no" && item.unit !== "price",
  );
  const save = useMutation({
    mutationFn: async () => {
      const draft = { name, definition, is_active: isActive, alerts };
      if (!saved) return (await api.createScan(draft)).id;
      await api.changeScan(saved.id, draft);
      return saved.id;
    },
    onSuccess: async (id) => {
      setRun(null);
      await queryClient.invalidateQueries({ queryKey: ["scans"] });
      await queryClient.invalidateQueries({ queryKey: ["scan-matches", id] });
      if (!saved) await navigate(`/scanner/${id}`, { replace: true });
    },
  });
  const remove = useMutation({
    mutationFn: api.deleteScan,
    onSuccess: async () => {
      await navigate("/scanner");
      await queryClient.invalidateQueries({ queryKey: ["scans"] });
    },
  });
  const begin = useMutation({
    mutationFn: async (kind: "try" | "history") => ({
      id: (await api.startScanRun(kind, definition)).id,
      kind,
      sortedBy: sortedBy(catalog, definition),
    }),
    onSuccess: setRun,
  });

  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const button = (event.nativeEvent as SubmitEvent).submitter as HTMLButtonElement | null;
    if (button?.value === "try" || button?.value === "history") begin.mutate(button.value);
    else save.mutate();
  };
  const problem = save.error ?? remove.error ?? begin.error;
  return (
    <>
      <Back to="/scanner">All scans</Back>
      <Title>{saved ? saved.name : "New scan"}</Title>
      <form className="stack" onSubmit={submit}>
        <label>
          Name
          <input
            value={name}
            onChange={(event) => setName(event.target.value)}
            maxLength={80}
            placeholder="Needed only to save it"
          />
        </label>
        <label>
          Look in
          <select
            value={shares}
            onChange={(event) => setShares(event.target.value as ScanDefinition["shares"])}
          >
            <option value="nse">Every NSE share</option>
            <option value="fno">Shares with futures and options</option>
            <option value="watchlist">My watchlist</option>
            <option value="custom">My own list</option>
          </select>
        </label>
        {shares === "custom" && (
          <label>
            Symbols, separated by commas or spaces
            <textarea
              rows={3}
              value={symbols}
              onChange={(event) => setSymbols(event.target.value)}
              placeholder="INFY, TCS, RELIANCE"
            />
          </label>
        )}
        <RuleBuilder catalog={catalog} group={rules} onChange={setRules} />
        <label>
          Show first the shares with the highest
          <select
            value={bestFirst?.indicator ?? ""}
            onChange={(event) => {
              const chosen = catalog.indicators.find((item) => item.key === event.target.value);
              setBestFirst(chosen ? { ...newOperand(chosen), timeframe: "day" } : null);
            }}
          >
            <option value="">Nothing: sort by name</option>
            {[...new Set(sortable.map((item) => item.group))].map((group) => (
              <optgroup key={group} label={group}>
                {sortable
                  .filter((item) => item.group === group)
                  .map((item) => (
                    <option key={item.key} value={item.key}>
                      {item.label}
                    </option>
                  ))}
              </optgroup>
            ))}
          </select>
        </label>
        <label className="check">
          <input
            type="checkbox"
            checked={early}
            onChange={(event) => setEarly(event.target.checked)}
          />
          <span>
            Include bars that are still in progress. Matches come sooner, but can disappear before
            the bar ends.
          </span>
        </label>
        <label className="check">
          <input
            type="checkbox"
            checked={isActive}
            onChange={(event) => setIsActive(event.target.checked)}
          />
          <span>Once saved, run it whenever new prices arrive</span>
        </label>
        <label className="check">
          <input
            type="checkbox"
            checked={alerts}
            onChange={(event) => setAlerts(event.target.checked)}
          />
          <span>Alert me about new matches</span>
        </label>
        {problem && <p className="bad-text">That did not work. {problem.message}</p>}
        <div className="row">
          <button value="try" disabled={begin.isPending}>
            Try it now
          </button>
          <button value="history" disabled={begin.isPending}>
            Test on the past
          </button>
          <button value="save" className="quiet" disabled={save.isPending || !name.trim()}>
            {saved ? "Save changes" : "Save scan"}
          </button>
          {saved && (
            <button
              type="button"
              className="quiet"
              disabled={remove.isPending}
              onClick={() => {
                if (window.confirm(`Delete “${saved.name}”?`)) remove.mutate(saved.id);
              }}
            >
              Delete
            </button>
          )}
        </div>
      </form>
      <div style={{ marginTop: "2rem" }}>
        {run ? (
          <RunResult key={run.id} {...run} />
        ) : (
          saved && <SavedResult scan={saved} catalog={catalog} />
        )}
      </div>
    </>
  );
}

interface Run {
  id: number;
  kind: "try" | "history";
  sortedBy: string | undefined;
}

const sortedBy = (catalog: ScanCatalog, { best_first: best }: ScanDefinition) =>
  best ? catalog.indicators.find((item) => item.key === best.indicator)?.label : undefined;

function RunResult({ id, kind, sortedBy }: Run) {
  const [startedAt] = useState(Date.now);
  const run = useQuery({
    queryKey: ["scan-run", id],
    queryFn: () => api.scanRun(id),
    refetchInterval: (query) => (query.state.data?.status === "waiting" ? 500 : false),
  });
  const title = kind === "try" ? "Matches now" : "Results on past prices";
  if (run.isError) return <p className="notice bad">No result. {run.error.message}</p>;
  if (!run.data || run.data.status === "waiting") {
    return (
      <p className="notice">
        {Date.now() - startedAt > 20_000
          ? "Still waiting. Check that the scanner container is running."
          : "Working…"}
      </p>
    );
  }
  if (run.data.status === "failed") return <p className="notice bad">{run.data.error}</p>;
  if (kind === "history") {
    return (
      <section>
        <h2>{title}</h2>
        <PastResults result={run.data.result as PastResult} />
      </section>
    );
  }
  const result = run.data.result as TryResult;
  return (
    <section>
      <h2>{title}</h2>
      <Summary
        found={result.found}
        checked={result.checked}
        noData={result.no_data}
        pricesAt={result.prices_at}
      />
      {result.found > result.matches.length && (
        <p className="muted">Showing the first {result.matches.length}.</p>
      )}
      {result.matches.length > 0 && <Matches matches={result.matches} sortedBy={sortedBy} />}
    </section>
  );
}

function SavedResult({ scan, catalog }: { scan: Scan; catalog: ScanCatalog }) {
  const matches = useQuery({
    queryKey: ["scan-matches", scan.id],
    queryFn: () => api.scanMatches(scan.id),
    refetchInterval: 5_000,
  });
  return (
    <section>
      <h2>Current matches</h2>
      {scan.error && <p className="notice bad">{scan.error}</p>}
      {!scan.is_active && <p className="notice">This scan is off, so its matches do not change.</p>}
      {scan.run_at ? (
        <Summary
          found={scan.matches}
          checked={scan.checked ?? 0}
          noData={scan.no_data ?? 0}
          pricesAt={scan.prices_at}
        />
      ) : (
        scan.is_active && <p className="muted">Running for the first time…</p>
      )}
      {matches.isError && <p className="notice bad">No matches loaded. {matches.error.message}</p>}
      {matches.isSuccess && matches.data.length > 0 && (
        <Matches matches={matches.data} sortedBy={sortedBy(catalog, scan.definition)} />
      )}
    </section>
  );
}

function Summary({
  found,
  checked,
  noData,
  pricesAt,
}: {
  found: number;
  checked: number;
  noData: number;
  pricesAt: string | null;
}) {
  return (
    <p className="muted">
      {formatCount(found)} found. {formatCount(checked)} shares checked
      {pricesAt && `, using prices up to ${formatTime(pricesAt)}`}.
      {noData > 0 &&
        ` ${formatCount(noData)} could not be checked, because they have too little data or did not trade.`}
    </p>
  );
}
