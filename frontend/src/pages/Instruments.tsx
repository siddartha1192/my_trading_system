import { keepPreviousData, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useDeferredValue, useEffect, useState } from "react";

import { api, type Kind } from "../api";
import { BROKER_NAMES, formatDate, formatSession, KIND_NAMES, trimNumber } from "../format";
import { Title } from "../ui";

function useDebounced(value: string, delayMs: number) {
  const [settled, setSettled] = useState(value);
  useEffect(() => {
    const timer = setTimeout(() => setSettled(value), delayMs);
    return () => clearTimeout(timer);
  }, [value, delayMs]);
  return settled;
}

export function Instruments() {
  const [text, setText] = useState("NIFTY");
  const [kind, setKind] = useState<Kind | "">("");
  const [selected, setSelected] = useState<number | null>(null);
  const query = useDebounced(text.trim(), 250);
  const results = useQuery({
    queryKey: ["instruments", query, kind],
    queryFn: () => api.search(query, kind),
    enabled: query.length >= 2,
    placeholderData: keepPreviousData,
  });
  const rows = useDeferredValue(query.length >= 2 ? (results.data ?? []) : []);

  return (
    <>
      <Title>Instruments</Title>
      <div className="filters">
        <input
          type="search"
          aria-label="Search instruments"
          placeholder="Try: nifty 24000 ce"
          value={text}
          maxLength={60}
          onChange={(event) => setText(event.target.value)}
        />
        <select
          aria-label="Type"
          value={kind}
          onChange={(event) => setKind(event.target.value as Kind | "")}
        >
          <option value="">All types</option>
          {Object.entries(KIND_NAMES).map(([value, label]) => (
            <option key={value} value={value}>
              {label}
            </option>
          ))}
        </select>
      </div>
      {results.isError && <p className="notice bad">Search failed. {results.error.message}</p>}
      {query.length < 2 && <p className="muted">Type at least two characters.</p>}
      {query.length >= 2 && results.isSuccess && rows.length === 0 && (
        <p className="muted">Nothing matches “{query}”.</p>
      )}
      <div className={selected === null ? "" : "split"}>
        {rows.length > 0 && (
          <div className="scroll">
            <table className="pick">
              <thead>
                <tr>
                  <th>Underlying</th>
                  <th>Type</th>
                  <th>Expiry</th>
                  <th className="number">Strike</th>
                  <th>Exchange</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((row) => (
                  <tr key={row.id} aria-selected={row.id === selected}>
                    <td>
                      <button className="link" onClick={() => setSelected(row.id)}>
                        {row.underlying}
                      </button>
                    </td>
                    <td>{row.option_type ?? KIND_NAMES[row.kind]}</td>
                    <td>{row.expiry ? formatDate(row.expiry) : "—"}</td>
                    <td className="number">{row.strike ? trimNumber(row.strike) : "—"}</td>
                    <td>{row.exchange}</td>
                  </tr>
                ))}
              </tbody>
            </table>
            {rows.length === 50 && (
              <p className="muted small">Showing the first 50. Add a word to narrow it down.</p>
            )}
          </div>
        )}
        {selected !== null && <Detail id={selected} onClose={() => setSelected(null)} />}
      </div>
    </>
  );
}

function Detail({ id, onClose }: { id: number; onClose: () => void }) {
  const detail = useQuery({ queryKey: ["instrument", id], queryFn: () => api.instrument(id) });
  const queryClient = useQueryClient();
  const watch = useMutation({
    mutationFn: () => api.watch(id),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["watchlist"] }),
  });
  const watchlist = useQuery({ queryKey: ["watchlist"], queryFn: api.watchlist });
  if (detail.isPending) return <aside className="card muted">Loading…</aside>;
  if (detail.isError) {
    return <aside className="card notice bad">Could not load it. {detail.error.message}</aside>;
  }
  const item = detail.data;
  const spec = item.specs[0];
  const watched = watchlist.data?.some((row) => row.id === id) ?? false;
  const atFyers = item.brokers.some((broker) => broker.broker === "fyers" && broker.symbol);
  return (
    <aside className="card">
      <div className="heading">
        <h2>{item.name}</h2>
        <button className="quiet" onClick={onClose}>
          Close
        </button>
      </div>
      {atFyers && watchlist.isSuccess && (
        <button className="quiet" onClick={() => watch.mutate()} disabled={watched || watch.isPending}>
          {watched ? "In your watchlist" : "Add to watchlist"}
        </button>
      )}
      {watch.isError && <p className="bad-text small">Not added. {watch.error.message}</p>}
      <dl>
        {item.kind !== "INDEX" && spec && (
          <>
            <dt>Lot size</dt>
            <dd>{trimNumber(spec.lot_size)}</dd>
            {trimNumber(spec.contract_value) !== "1" && (
              <>
                <dt>Contract value</dt>
                <dd>
                  {trimNumber(spec.contract_value)} {item.underlying}
                </dd>
              </>
            )}
            <dt>Tick size</dt>
            <dd>{trimNumber(spec.tick_size)}</dd>
          </>
        )}
        {item.trading_session && (
          <>
            <dt>Trading hours</dt>
            <dd>{formatSession(item.trading_session)}</dd>
          </>
        )}
      </dl>
      <table>
        <thead>
          <tr>
            <th>Broker</th>
            <th>Symbol</th>
            <th>Contract check</th>
          </tr>
        </thead>
        <tbody>
          {item.brokers.map((broker) => (
            <tr key={broker.broker}>
              <td>{BROKER_NAMES[broker.broker]}</td>
              <td className="code">{broker.symbol ?? "—"}</td>
              <td>
                {broker.tradable ? (
                  <span className="tag good">Verified</span>
                ) : (
                  <>
                    <span className="tag warn">Blocked</span>
                    <div className="small muted">{broker.reason}</div>
                  </>
                )}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </aside>
  );
}
