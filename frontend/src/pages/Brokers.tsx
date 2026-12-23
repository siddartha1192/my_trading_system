import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { type FormEvent, type ReactNode, useEffect, useRef, useState } from "react";
import { Link, useNavigate } from "react-router";

import { api, type BrokerLogin } from "../api";
import { BROKER_NAMES, formatTime } from "../format";
import { Back, Title } from "../ui";

const zerodhaAddress = `${window.location.origin}/zerodha`;
const text = (form: FormData, name: string) => String(form.get(name)).trim();

/** The logins that Zerodha and Kotak ask for each day. */
export function BrokerLogins() {
  const brokers = useQuery({
    queryKey: ["brokers"],
    queryFn: api.brokers,
    refetchInterval: 15_000,
  });
  return (
    <section>
      <h2>Broker logins</h2>
      <p className="muted small">
        Fyers is on the <Link to="/market-data">Market data</Link> page. Delta needs no login, only
        a key for each account.
      </p>
      {brokers.isError && <p className="notice bad">Unavailable. {brokers.error.message}</p>}
      <div className="grid" style={{ gridTemplateColumns: "repeat(auto-fit, minmax(18rem, 1fr))" }}>
        {brokers.data?.map((item) => (
          <Broker key={item.broker} login={item} />
        ))}
      </div>
    </section>
  );
}

function Broker({ login }: { login: BrokerLogin }) {
  const [editing, setEditing] = useState(false);
  const setup = !login.app_id || editing;
  const Setup = login.broker === "zerodha" ? ZerodhaApp : KotakApp;
  const Login = login.broker === "zerodha" ? ZerodhaLogin : KotakLogin;
  return (
    <article className="card">
      <h3>{BROKER_NAMES[login.broker]}</h3>
      {login.app_id && (
        <p>
          {login.connected_until ? (
            <>
              <span className="tag good">Connected</span> until {formatTime(login.connected_until)}
            </>
          ) : (
            <span className="tag warn">Not connected</span>
          )}
        </p>
      )}
      {setup ? (
        <Setup login={login} onDone={() => setEditing(false)} />
      ) : (
        <>
          <Login login={login} />
          <button className="link" onClick={() => setEditing(true)}>
            Change app details
          </button>
        </>
      )}
    </article>
  );
}

/** A small form whose values are sent once and never kept in the page. */
function SecretForm<T>({
  send,
  read,
  button,
  onDone,
  onCancel,
  children,
}: {
  send: (values: T) => Promise<void>;
  read: (form: FormData) => T;
  button: string;
  onDone?: () => void;
  onCancel?: (() => void) | undefined;
  children: ReactNode;
}) {
  const queryClient = useQueryClient();
  const save = useMutation({
    mutationFn: send,
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: ["brokers"] });
      onDone?.();
    },
  });
  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const form = event.currentTarget;
    save.mutate(read(new FormData(form)), { onSuccess: () => form.reset() });
  };
  return (
    <form className="form" onSubmit={submit}>
      {children}
      {save.isError && <p className="bad-text">That did not work. {save.error.message}</p>}
      <div className="row">
        <button disabled={save.isPending}>{button}</button>
        {onCancel && (
          <button type="button" className="quiet" onClick={onCancel}>
            Cancel
          </button>
        )}
      </div>
    </form>
  );
}

interface Part {
  login: BrokerLogin;
  onDone: () => void;
}

function ZerodhaApp({ login, onDone }: Part) {
  return (
    <>
      <p className="small">
        Create a Kite Connect app at developers.kite.trade. Give it this server&apos;s fixed IP
        address and this redirect address: <span className="code">{zerodhaAddress}</span>
      </p>
      <SecretForm
        send={api.saveZerodhaApp}
        read={(form) => ({ api_key: text(form, "api_key"), secret: text(form, "secret") })}
        button="Save"
        onDone={onDone}
        onCancel={login.app_id ? onDone : undefined}
      >
        <label>
          API key
          <input name="api_key" required autoComplete="off" defaultValue={login.app_id ?? ""} />
        </label>
        <label>
          API secret
          <input name="secret" type="password" required autoComplete="new-password" />
        </label>
      </SecretForm>
    </>
  );
}

function ZerodhaLogin({ login }: { login: BrokerLogin }) {
  const start = useMutation({
    mutationFn: api.startZerodhaLogin,
    onSuccess: ({ url }) => window.location.assign(url),
  });
  return (
    <>
      <p className="muted small">Zerodha ends every login at 06:00 the next morning.</p>
      <button disabled={start.isPending || start.isSuccess} onClick={() => start.mutate()}>
        {login.connected_until ? "Log in again" : "Connect Zerodha"}
      </button>
      {start.isError && <p className="bad-text">Could not start. {start.error.message}</p>}
    </>
  );
}

function KotakApp({ login, onDone }: Part) {
  return (
    <>
      <p className="small">
        In the Kotak Neo app, open Invest, then TradeAPI. Create an app there, register for TOTP and
        add this server&apos;s fixed IP address.
      </p>
      <SecretForm
        send={api.saveKotakApp}
        read={(form) => ({
          client_code: text(form, "client_code"),
          mobile: text(form, "mobile"),
          access_token: text(form, "access_token"),
        })}
        button="Save"
        onDone={onDone}
        onCancel={login.app_id ? onDone : undefined}
      >
        <label>
          Client code (UCC)
          <input name="client_code" required autoComplete="off" defaultValue={login.app_id ?? ""} />
        </label>
        <label>
          Mobile number
          <input
            name="mobile"
            type="tel"
            required
            autoComplete="off"
            placeholder="+919876543210"
            pattern="\+91[0-9]{10}"
            title="+91 and ten digits"
          />
        </label>
        <label>
          Access token of the app
          <input name="access_token" type="password" required autoComplete="new-password" />
        </label>
      </SecretForm>
    </>
  );
}

function KotakLogin({ login }: { login: BrokerLogin }) {
  return (
    <>
      <p className="muted small">
        Kotak asks for a login every day. The code and MPIN are used once and not stored.
      </p>
      <SecretForm
        send={api.loginKotak}
        read={(form) => ({ code: text(form, "code"), mpin: text(form, "mpin") })}
        button={login.connected_until ? "Log in again" : "Connect Kotak"}
      >
        <label>
          6-digit code from your authenticator app
          <input
            name="code"
            inputMode="numeric"
            pattern="[0-9]{6}"
            required
            autoComplete="one-time-code"
          />
        </label>
        <label>
          MPIN
          <input
            name="mpin"
            type="password"
            inputMode="numeric"
            pattern="[0-9]{4,6}"
            required
            autoComplete="off"
          />
        </label>
      </SecretForm>
    </>
  );
}

/** Zerodha sends the browser here after its login page. */
export function ZerodhaReturn() {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const sent = useRef(false);
  const [reply] = useState(() => new URLSearchParams(window.location.search));
  const token = reply.get("request_token");
  const state = reply.get("state");
  const complete = useMutation({
    mutationFn: api.completeZerodhaLogin,
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: ["brokers"] });
      void navigate("/trading/accounts", { replace: true });
    },
  });
  const { mutate } = complete;
  useEffect(() => {
    // The token works once, so never send it twice or leave it in the address bar.
    if (sent.current || !token || !state) return;
    sent.current = true;
    window.history.replaceState(null, "", "/zerodha");
    mutate({ request_token: token, state });
  }, [token, state, mutate]);
  if (token && state && !complete.isError) return <p className="muted">Connecting to Zerodha…</p>;
  return (
    <>
      <Title>Zerodha is not connected</Title>
      <p className="notice bad">
        {complete.error?.message ?? "Zerodha did not complete the login."}
      </p>
      <Back to="/trading/accounts">Go back and try again</Back>
    </>
  );
}
