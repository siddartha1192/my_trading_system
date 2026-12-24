import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { type FormEvent, useState } from "react";
import { Link } from "react-router";

import { api, type FyersConnection, type MarketDataStatus, type WatchedInstrument } from "../api";
import { formatCount, formatDate, formatPrice, formatTime, todayInIndia } from "../format";
import { Loading, Title } from "../ui";

export const FEED_LABELS: Record<MarketDataStatus["feed"]["state"], [string, string]> = {
  live: ["good", "Connected"],
  connecting: ["warn", "Connecting"],
  needs_login: ["warn", "Waiting for login"],
  problem: ["bad", "Problem"],
  stopped: ["bad", "Not running"],
};

const redirectUri = `${window.location.origin}/fyers`;

export function MarketData() {
  const fyers = useQuery({ queryKey: ["fyers"], queryFn: api.fyers, refetchInterval: 15_000 });
  return (
    <>
      <Title>Market data</Title>
      {fyers.isError && (
        <p className="notice bad">Fyers status is unavailable. {fyers.error.message}</p>
      )}
      {fyers.isSuccess && <Connection connection={fyers.data} />}
      <Status />
      <Watchlist />
    </>
  );
}

function Connection({ connection }: { connection: FyersConnection }) {
  const [editing, setEditing] = useState(false);
  const login = useMutation({
    mutationFn: () => api.startFyersLogin(redirectUri),
    onSuccess: ({ url }) => window.location.assign(url),
  });
  if (!connection.app_id || editing) {
    return <AppForm connection={connection} onDone={() => setEditing(false)} />;
  }
  return (
    <section>
      <h2>Fyers</h2>
      <p>
        {connection.connected_until ? (
          <>
            <span className="tag good">Connected</span> until{" "}
            {formatTime(connection.connected_until)}
          </>
        ) : (
          <>
            <span className="tag warn">Not connected</span> Fyers asks for a login every day. Do it
            before 09:15.
          </>
        )}
      </p>
      <div className="row">
        <button onClick={() => login.mutate()} disabled={login.isPending || login.isSuccess}>
          {connection.connected_until ? "Log in again" : "Connect Fyers"}
        </button>
        <button className="quiet" onClick={() => setEditing(true)}>
          Change app details
        </button>
      </div>
      {login.isError && <p className="bad-text">Could not start. {login.error.message}</p>}
    </section>
  );
}

function AppForm({ connection, onDone }: { connection: FyersConnection; onDone: () => void }) {
  const queryClient = useQueryClient();
  const save = useMutation({
    mutationFn: api.saveFyersApp,
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: ["fyers"] });
      onDone();
    },
  });
  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    save.mutate({
      app_id: String(form.get("app_id")).trim(),
      secret: String(form.get("secret")).trim(),
      plan: String(form.get("plan")),
    });
  };
  return (
    <section>
      <h2>Set up Fyers</h2>
      <p>
        Create an app at myapi.fyers.in and give it this redirect address:{" "}
        <span className="code">{redirectUri}</span>
      </p>
      <p className="muted">
        For prices and paper trading, allow it historical data and quotes. To trade real money, it
        also needs order permission and the fixed IP address of the server this system runs on.
      </p>
      <form className="form" onSubmit={submit}>
        <label>
          App ID
          <input
            name="app_id"
            required
            autoComplete="off"
            placeholder="ABCD1234-100"
            pattern="[A-Z0-9]+-[0-9]+"
            title="Capital letters and digits, then a dash and a number"
            defaultValue={connection.app_id ?? ""}
          />
        </label>
        <label>
          Secret ID
          <input name="secret" type="password" required autoComplete="new-password" />
        </label>
        <label>
          Plan
          <select name="plan" defaultValue={connection.plan ?? "standard"}>
            <option value="standard">Standard (up to 100 live instruments)</option>
            <option value="prime">Prime (up to 5,000, including every NSE share)</option>
          </select>
        </label>
        <p className="muted small">
          The secret is stored encrypted and is never shown again. Saving ends the current login.
        </p>
        {save.isError && <p className="bad-text">Not saved. {save.error.message}</p>}
        <div className="row">
          <button disabled={save.isPending}>Save</button>
          {connection.app_id && (
            <button type="button" className="quiet" onClick={onDone}>
              Cancel
            </button>
          )}
        </div>
      </form>
    </section>
  );
}

function Status() {
  const status = useQuery({
    queryKey: ["data-status"],
    queryFn: api.dataStatus,
    refetchInterval: 5_000,
  });
  if (status.isPending) return <Loading />;
  // Never show old numbers as if they were current.
  if (status.isError) {
    return <p className="notice bad">Data status is unavailable. {status.error.message}</p>;
  }
  const { feed, last_check: check, downloads_failed: failed } = status.data;
  const [tone, label] = FEED_LABELS[feed.state];
  return (
    <section>
      <h2>Status</h2>
      <div className="grid">
        <article className="card">
          <h3>Live prices</h3>
          <p>
            <span className={`tag ${tone}`}>{label}</span>
          </p>
          {feed.state === "live" && <p>{formatCount(feed.subscribed)} instruments</p>}
          {feed.for_trades > 0 && (
            <p className="small">{formatCount(feed.for_trades)} of them for open trades</p>
          )}
          {feed.detail && <p className="small">{feed.detail}</p>}
          {feed.left_out > 0 && (
            <p className="small bad-text">
              {formatCount(feed.left_out)} left out, because your plan has no more room
            </p>
          )}
          <p className="muted small">
            {feed.last_data_at ? `Last price ${formatTime(feed.last_data_at)}` : "No prices yet"}
          </p>
        </article>
        <article className="card">
          <h3>Option chains</h3>
          <p>Saved every 3 minutes</p>
          <p className="muted small">
            {status.data.last_option_snapshot
              ? `Last saved ${formatTime(status.data.last_option_snapshot)}`
              : "None saved yet"}
          </p>
        </article>
        <article className="card">
          <h3>Past data</h3>
          {status.data.calls && (
            <p className={status.data.calls.today >= 0.9 * status.data.calls.limit ? "bad-text" : ""}>
              {formatCount(status.data.calls.today)} of {formatCount(status.data.calls.limit)} Fyers
              calls used today
            </p>
          )}
          <p>
            {status.data.downloads_waiting
              ? `${formatCount(status.data.downloads_waiting)} downloads waiting`
              : "Nothing waiting"}
          </p>
          {failed.length > 0 && (
            <details className="small">
              <summary className="bad-text">Failed downloads</summary>
              {failed.map((item) => (
                <p key={`${item.name} ${item.from_day} ${item.to_day}`}>
                  {item.name}, {formatDate(item.from_day)} to {formatDate(item.to_day)}: {item.error}
                </p>
              ))}
            </details>
          )}
        </article>
        <article className="card">
          <h3>Daily accuracy check</h3>
          {check ? (
            <>
              <p>
                {formatCount(check.price_differs)} of {formatCount(check.compared)} candles had a
                different price
              </p>
              <p className="small">
                {formatCount(check.missing)} were missing,{" "}
                {formatCount(check.volume_differs)} had a different volume. All were corrected.
              </p>
              <p className="muted small">{formatDate(check.day)}, against the Fyers record</p>
            </>
          ) : (
            <p className="muted">Runs after 16:05 on trading days</p>
          )}
        </article>
      </div>
    </section>
  );
}

function Watchlist() {
  const queryClient = useQueryClient();
  const [selected, setSelected] = useState<WatchedInstrument | null>(null);
  const list = useQuery({
    queryKey: ["watchlist"],
    queryFn: api.watchlist,
    refetchInterval: 15_000,
  });
  const remove = useMutation({
    mutationFn: api.unwatch,
    onSuccess: (_, id) => {
      setSelected((current) => (current?.id === id ? null : current));
      return queryClient.invalidateQueries({ queryKey: ["watchlist"] });
    },
  });
  return (
    <section>
      <h2>Watchlist</h2>
      <p className="muted">
        The main indices are always recorded. Add shares, futures or options from{" "}
        <Link to="/instruments">Instruments</Link>.
      </p>
      {list.isError && <p className="notice bad">Watchlist is unavailable. {list.error.message}</p>}
      {remove.isError && <p className="notice bad">Not removed. {remove.error.message}</p>}
      {list.isSuccess && list.data.length === 0 && <p className="muted">Your watchlist is empty.</p>}
      {list.isSuccess && list.data.length > 0 && (
        <div className="scroll">
          <table>
            <thead>
              <tr>
                <th>Instrument</th>
                <th>Exchange</th>
                <th className="number">Last price</th>
                <th>At</th>
                <th aria-label="Actions" />
              </tr>
            </thead>
            <tbody>
              {list.data.map((row) => (
                <tr key={row.id}>
                  <td>
                    <button className="link" onClick={() => setSelected(row)}>
                      {row.name}
                    </button>
                  </td>
                  <td>{row.exchange}</td>
                  <td className="number">{row.price ? formatPrice(row.price) : "—"}</td>
                  <td className="time">{row.price_at ? formatTime(row.price_at) : "—"}</td>
                  <td className="actions">
                    <button
                      className="quiet"
                      onClick={() => remove.mutate(row.id)}
                      disabled={remove.isPending}
                    >
                      Remove
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {selected && <History key={selected.id} instrument={selected} />}
    </section>
  );
}

function History({ instrument }: { instrument: WatchedInstrument }) {
  const queryClient = useQueryClient();
  const candles = useQuery({
    queryKey: ["candles", instrument.id],
    queryFn: () => api.candles(instrument.id),
    refetchInterval: 15_000,
  });
  const download = useMutation({
    mutationFn: api.importHistory,
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["data-status"] }),
  });
  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    download.mutate({
      instrument_id: instrument.id,
      from_day: String(form.get("from")),
      to_day: String(form.get("to")),
    });
  };
  const today = todayInIndia();
  return (
    <article className="card">
      <h3>{instrument.name}</h3>
      <form className="row" onSubmit={submit}>
        <label>
          Download from
          <input type="date" name="from" required min="2017-07-03" max={today} />
        </label>
        <label>
          to
          <input type="date" name="to" required min="2017-07-03" max={today} defaultValue={today} />
        </label>
        <button disabled={download.isPending}>Download past data</button>
      </form>
      {download.isSuccess && <p className="muted">Added to the downloads.</p>}
      {download.isError && <p className="bad-text">Not started. {download.error.message}</p>}
      {candles.isError && <p className="bad-text">No candles. {candles.error.message}</p>}
      {candles.isSuccess && candles.data.length === 0 && <p className="muted">No candles yet.</p>}
      {candles.isSuccess && candles.data.length > 0 && (
        <div className="scroll">
          <table>
            <caption className="muted small">Latest 3-minute candles</caption>
            <thead>
              <tr>
                <th>Start</th>
                <th className="number">Open</th>
                <th className="number">High</th>
                <th className="number">Low</th>
                <th className="number">Close</th>
                <th className="number">Volume</th>
              </tr>
            </thead>
            <tbody>
              {candles.data.map((candle) => (
                <tr key={candle.ts}>
                  <td className="time">{formatTime(candle.ts)}</td>
                  <td className="number">{formatPrice(candle.open)}</td>
                  <td className="number">{formatPrice(candle.high)}</td>
                  <td className="number">{formatPrice(candle.low)}</td>
                  <td className="number">{formatPrice(candle.close)}</td>
                  <td className="number">
                    {instrument.kind === "INDEX" ? "—" : formatCount(candle.volume)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </article>
  );
}
