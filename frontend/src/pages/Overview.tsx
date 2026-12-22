import { useQuery } from "@tanstack/react-query";

import { api, type SystemStatus } from "../api";
import { BROKER_NAMES, formatCount, formatTime, MARKET_NAMES } from "../format";
import { Brief } from "./Copilot";

const SYNC_LABELS: Record<SystemStatus["syncs"][number]["status"], [string, string]> = {
  ok: ["good", "Up to date"],
  running: ["", "Updating"],
  partial: ["warn", "Some brokers failed"],
  failed: ["bad", "Failed"],
};

export function Overview() {
  const status = useQuery({ queryKey: ["status"], queryFn: api.status, refetchInterval: 15_000 });

  if (status.isPending) return <p className="muted">Loading…</p>;
  // Never show old numbers as if they were current.
  if (status.isError) {
    return <p className="notice bad">Status is unavailable. {status.error.message}</p>;
  }
  const { active_instruments, brokers, syncs } = status.data;
  return (
    <>
      <h1>Overview</h1>
      <Brief />
      <section>
        <h2>Contracts matched by broker</h2>
        <p className="muted">
          Every contract is checked against each broker daily. If any detail disagrees, trading it
          at that broker is blocked.
        </p>
        <div className="grid">
          {brokers.map((item) => (
            <article className="card" key={item.broker}>
              <h3>{BROKER_NAMES[item.broker]}</h3>
              <p className="figure">{formatCount(item.linked)}</p>
              <p className={item.conflicts ? "bad-text" : "muted"}>
                {item.conflicts ? `${formatCount(item.conflicts)} blocked` : "None blocked"}
              </p>
              <p className="muted small">
                {item.verified_at ? `Checked ${formatTime(item.verified_at)}` : "Not checked yet"}
              </p>
            </article>
          ))}
        </div>
      </section>
      <section>
        <h2>Daily contract update</h2>
        {syncs.length === 0 ? (
          <p className="notice">The first update has not started. It begins within a minute.</p>
        ) : (
          <div className="scroll">
            <table>
              <thead>
                <tr>
                  <th>Market</th>
                  <th>Status</th>
                  <th className="number">Active contracts</th>
                  <th>Last run</th>
                </tr>
              </thead>
              <tbody>
                {syncs.map((run) => {
                  const [tone, label] = SYNC_LABELS[run.status];
                  return (
                    <tr key={run.market}>
                      <td>{MARKET_NAMES[run.market]}</td>
                      <td>
                        <span className={`tag ${tone}`}>{label}</span>
                        {run.error && <div className="small bad-text">{run.error}</div>}
                      </td>
                      <td className="number">{formatCount(active_instruments[run.market])}</td>
                      <td>{formatTime(run.finished_at ?? run.started_at)}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </>
  );
}
