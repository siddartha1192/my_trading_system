import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { type FormEvent, useState } from "react";
import { Link } from "react-router";

import { api, type Alert, type ScanCatalog } from "../api";
import { formatCount, formatTime } from "../format";
import { Title } from "../ui";
import { CompanyFigures } from "./CompanyFigures";

export function Scanner() {
  const scans = useQuery({ queryKey: ["scans"], queryFn: api.scans, refetchInterval: 5_000 });
  const catalog = useQuery({
    queryKey: ["scan-catalog"],
    queryFn: api.scanCatalog,
    staleTime: Infinity,
  });
  return (
    <>
      <div className="heading">
        <Title>Scanner</Title>
        <Link to="/scanner/new" className="button">New scan</Link>
      </div>
      <Readiness />
      <section>
        <h2>Your scans</h2>
        {scans.isError && <p className="notice bad">Scans are unavailable. {scans.error.message}</p>}
        {scans.isSuccess && scans.data.length === 0 && (
          <p className="muted">None yet. Start with a ready-made one below, or make your own.</p>
        )}
        {scans.isSuccess && scans.data.length > 0 && (
          <div className="scroll">
            <table>
              <thead>
                <tr>
                  <th>Name</th>
                  <th className="number">Matches</th>
                  <th>Prices up to</th>
                  <th>Status</th>
                  <th>Alerts</th>
                </tr>
              </thead>
              <tbody>
                {scans.data.map((scan) => (
                  <tr key={scan.id}>
                    <td>
                      <Link to={`/scanner/${scan.id}`}>{scan.name}</Link>
                    </td>
                    <td className="number">{scan.run_at ? formatCount(scan.matches) : "–"}</td>
                    <td className="time">{scan.prices_at ? formatTime(scan.prices_at) : "–"}</td>
                    <td>
                      {scan.error ? (
                        <span className="tag bad">Failed</span>
                      ) : scan.is_active ? (
                        <span className="tag good">On</span>
                      ) : (
                        <span className="tag">Off</span>
                      )}
                    </td>
                    <td>{scan.alerts ? "Yes" : "No"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
      <section>
        <h2>Ready-made scans</h2>
        <p className="muted">Starting points that you can change. They are not advice.</p>
        {catalog.isError && (
          <p className="notice bad">These are unavailable. {catalog.error.message}</p>
        )}
        {catalog.data && (
          <>
            <h3>From prices and company figures</h3>
            <Templates catalog={catalog.data} company />
            <h3 style={{ marginTop: "1.5rem" }}>From prices only</h3>
            <Templates catalog={catalog.data} company={false} />
          </>
        )}
      </section>
      <CompanyFigures />
      <Alerts />
      <Telegram />
    </>
  );
}

function Templates({ catalog, company }: { catalog: ScanCatalog; company: boolean }) {
  return (
    <div className="grid" style={{ marginTop: "0.75rem" }}>
      {catalog.templates.map(
        (template, index) =>
          template.needs_company === company && (
            <article className="card choice" key={template.name}>
              <h3>{template.name}</h3>
              <p className="muted small">{template.about}</p>
              <Link to={`/scanner/new?template=${index}`} aria-label={`Open ${template.name}`}>
                Open
              </Link>
            </article>
          ),
      )}
    </div>
  );
}

function Readiness() {
  const ready = useQuery({
    queryKey: ["scan-readiness"],
    queryFn: api.scanReadiness,
    refetchInterval: 30_000,
  });
  if (ready.isError) {
    return <p className="notice bad">Price status is unavailable. {ready.error.message}</p>;
  }
  if (!ready.data) return null;
  const { shares, with_history: started, complete, last_prices_at: last } = ready.data;
  return (
    <p
      className={complete < shares || shares === 0 ? "notice" : "muted"}
      style={{ marginBottom: "1.5rem" }}
    >
      {shares === 0
        ? "Waiting for the first contract update."
        : started === 0
          ? "There are no past prices yet. Connect Fyers on the Market data page to download them."
          : complete < shares
            ? `Past prices are still downloading. ${formatCount(started)} of ${formatCount(shares)} shares have the latest year, and ${formatCount(complete)} have everything.`
            : `Past prices are complete for ${formatCount(shares)} shares.`}
      {last && ` Today's prices were last read ${formatTime(last)}.`}
    </p>
  );
}

const DELIVERY: Record<Alert["telegram"], string> = {
  off: "Dashboard only",
  waiting: "Sending to Telegram",
  sent: "Sent to Telegram",
  failed: "Telegram failed",
};

function Alerts() {
  const alerts = useQuery({ queryKey: ["alerts"], queryFn: api.alerts, refetchInterval: 5_000 });
  return (
    <section>
      <h2>Latest alerts</h2>
      {alerts.isError && <p className="notice bad">Alerts are unavailable. {alerts.error.message}</p>}
      {alerts.data?.length === 0 && (
        <p className="muted">None yet. Turn on alerts in a scan to be told about new matches.</p>
      )}
      {alerts.data && alerts.data.length > 0 && (
        <div className="scroll">
          <table>
            <thead>
              <tr>
                <th>Time</th>
                <th>Alert</th>
                <th>Delivery</th>
              </tr>
            </thead>
            <tbody>
              {alerts.data.map((alert) => (
                <tr key={alert.id}>
                  <td className="time">{formatTime(alert.created_at)}</td>
                  <td>
                    {alert.title}
                    <div className="muted small" style={{ whiteSpace: "pre-line" }}>
                      {alert.body}
                    </div>
                  </td>
                  <td className={alert.telegram === "failed" ? "bad-text" : "muted"}>
                    {DELIVERY[alert.telegram]}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}

function Telegram() {
  const queryClient = useQueryClient();
  const [notFound, setNotFound] = useState(false);
  const link = useQuery({ queryKey: ["telegram"], queryFn: api.telegram });
  const refresh = () => queryClient.invalidateQueries({ queryKey: ["telegram"] });
  const save = useMutation({ mutationFn: api.saveTelegramBot, onSuccess: refresh });
  const check = useMutation({
    mutationFn: api.linkTelegram,
    onSuccess: async (result) => {
      setNotFound(!result.connected);
      await refresh();
    },
  });
  const disconnect = useMutation({ mutationFn: api.disconnectTelegram, onSuccess: refresh });
  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    save.mutate(String(new FormData(event.currentTarget).get("token")));
  };
  if (link.isError) {
    return <p className="notice bad">Telegram status is unavailable. {link.error.message}</p>;
  }
  if (!link.data) return null;
  const { bot_name: bot, code, connected } = link.data;
  const problem = save.error ?? check.error ?? disconnect.error;
  return (
    <section>
      <h2>Alerts on your phone</h2>
      {!bot && (
        <>
          <p>
            In Telegram, send <span className="code">/newbot</span> to @BotFather and follow its
            steps. Then paste the token it gives you here.
          </p>
          <form className="form" onSubmit={submit}>
            <label>
              Bot token
              <input name="token" type="password" required autoComplete="off" />
            </label>
            <p className="muted small">It is stored encrypted and is never shown again.</p>
            <div className="row">
              <button disabled={save.isPending}>Save</button>
            </div>
          </form>
        </>
      )}
      {bot && !connected && (
        <>
          <p>
            Send this code to @{bot} in Telegram, then press the button:{" "}
            <strong className="code">{code}</strong>
          </p>
          {notFound && <p className="bad-text">The code has not arrived yet. Try again.</p>}
          <button onClick={() => check.mutate()} disabled={check.isPending}>
            I have sent it
          </button>
        </>
      )}
      {connected && (
        <p>
          <span className="tag good">Connected</span> Alerts go to your chat with @{bot}.
        </p>
      )}
      {bot && (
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
      {problem && <p className="bad-text">That did not work. {problem.message}</p>}
    </section>
  );
}
