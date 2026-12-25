import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { type FormEvent } from "react";

import { api, type CompanyFigures as Figures } from "../api";
import { formatCount, formatDate } from "../format";

/** Where the figures for company filters come from, and how many shares have them. */
export function CompanyFigures() {
  const queryClient = useQueryClient();
  const state = useQuery({
    queryKey: ["company-figures"],
    queryFn: api.companyFigures,
    refetchInterval: 15_000,
  });
  const refresh = () => queryClient.invalidateQueries({ queryKey: ["company-figures"] });
  const save = useMutation({ mutationFn: api.saveUpstoxToken, onSuccess: refresh });
  const disconnect = useMutation({ mutationFn: api.disconnectUpstox, onSuccess: refresh });
  const add = useMutation({
    mutationFn: async (file: File) => api.addCompanyFile(await file.text()),
    onSuccess: refresh,
  });
  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    save.mutate(String(new FormData(event.currentTarget).get("token")));
  };
  if (state.isError) {
    return <p className="notice bad">Company figures are unavailable. {state.error.message}</p>;
  }
  if (!state.data) return null;
  const { connected, problem } = state.data;
  const failed = save.error ?? disconnect.error;
  return (
    <section>
      <h2>Company figures</h2>
      <Progress state={state.data} />
      {problem && <p className="notice bad">{problem}</p>}
      <h3>From Upstox</h3>
      {connected && !problem ? (
        <p>
          <span className="tag good">Connected</span> Every company is read again each week.
        </p>
      ) : (
        <>
          <p>
            This is free with an Upstox account. On Upstox's Developer Apps page, open the Analytics
            tab and press Generate Token. That token can read but cannot trade, and lasts a year.
          </p>
          <form className="form" onSubmit={submit}>
            <label>
              Analytics token
              <input name="token" type="password" required autoComplete="off" />
            </label>
            <p className="muted small">It is stored encrypted and is never shown again.</p>
            <div className="row">
              <button disabled={save.isPending}>Save</button>
            </div>
          </form>
        </>
      )}
      {connected && (
        <p style={{ marginTop: "0.75rem" }}>
          <button
            className="quiet"
            onClick={() => disconnect.mutate()}
            disabled={disconnect.isPending}
          >
            Disconnect
          </button>
        </p>
      )}
      {failed && <p className="bad-text">That did not work. {failed.message}</p>}
      <h3 style={{ marginTop: "1.5rem" }}>From a file</h3>
      <p>
        Add a CSV file that you exported yourself, such as a Screener.in result. It needs a column
        called NSE Code, Symbol or ISIN. It fills in what Upstox does not have, such as market value
        and pledged shares. A new file replaces the one from an earlier day.
      </p>
      <div className="stack">
        <label>
          CSV file
          <input
            type="file"
            accept=".csv,text/csv"
            disabled={add.isPending}
            onChange={(event) => {
              const file = event.target.files?.[0];
              if (file) add.mutate(file);
              event.target.value = "";
            }}
          />
        </label>
      </div>
      {add.error && <p className="bad-text">The file was not added. {add.error.message}</p>}
      {add.data && (
        <div className="notice" style={{ marginTop: "0.75rem" }}>
          <p>Added figures for {formatCount(add.data.companies)} companies.</p>
          <p className="small">Columns used: {add.data.used.join(", ")}.</p>
          {add.data.ignored.length > 0 && (
            <p className="small">Columns not used: {add.data.ignored.join(", ")}.</p>
          )}
          {add.data.unknown_count > 0 && (
            <p className="small">
              Not found on NSE: {formatCount(add.data.unknown_count)}, such as{" "}
              {add.data.unknown.join(", ")}.
            </p>
          )}
        </div>
      )}
      <Coverage state={state.data} />
    </section>
  );
}

function Progress({ state }: { state: Figures }) {
  const { connected, problem, shares, checked, found, first_day: first } = state;
  if (!connected && found === 0) {
    return (
      <p className="notice">
        There are none yet, so scans that use them find nothing. Add them in either way below.
      </p>
    );
  }
  return (
    <p className="muted">
      {formatCount(found)} shares have figures.
      {connected &&
        !problem &&
        checked < shares &&
        ` Upstox has been asked about ${formatCount(checked)} of ${formatCount(shares)}, which takes about 6 hours the first time. Until then, scores compare only the shares that are in.`}
      {first &&
        ` Tests on the past can use them from ${formatDate(first)}, the day they first arrived.`}
    </p>
  );
}

function Coverage({ state }: { state: Figures }) {
  if (state.found === 0) return null;
  return (
    <details style={{ marginTop: "1rem" }}>
      <summary>How many shares have each figure</summary>
      <div className="scroll">
        <table>
          <thead>
            <tr>
              <th>Figure</th>
              <th className="number">From Upstox</th>
              <th className="number">
                From a file{state.file_day && `, ${formatDate(state.file_day)}`}
              </th>
            </tr>
          </thead>
          <tbody>
            {state.figures.map((figure) => (
              <tr key={figure.label}>
                <td>{figure.label}</td>
                <td className="number">{figure.upstox ? formatCount(figure.upstox) : "–"}</td>
                <td className="number">{figure.file ? formatCount(figure.file) : "–"}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </details>
  );
}
