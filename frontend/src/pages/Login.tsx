import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Bot, CandlestickChart, FlaskConical, ShieldCheck } from "lucide-react";
import type { FormEvent } from "react";

import { api } from "../api";
import { Logo } from "../Shell";
import { Badge } from "../ui";

export function Login() {
  const queryClient = useQueryClient();
  const login = useMutation({
    mutationFn: api.login,
    onSuccess: (me) => queryClient.setQueryData(["me"], me),
  });

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    login.mutate({
      email: String(form.get("email")),
      password: String(form.get("password")),
      code: String(form.get("code")).trim(),
    });
  }

  return (
    <main className="login">
      <div className="login-about">
        <div className="brand">
          <Logo /> Trading System
        </div>
        <h2>Test it, trade it, and know what you can lose</h2>
        <ul>
          <li>
            <Badge icon={CandlestickChart} hue="sky" /> Fyers, Zerodha, Kotak Neo and Delta together
          </li>
          <li>
            <Badge icon={FlaskConical} hue="violet" /> Strategies tested on past prices, after costs
          </li>
          <li>
            <Badge icon={ShieldCheck} hue="amber" /> Loss limits and a kill switch on every account
          </li>
          <li>
            <Badge icon={Bot} hue="fuchsia" /> A co-pilot that explains, and never trades
          </li>
        </ul>
      </div>
      <div className="login-form">
        <form className="card" onSubmit={submit}>
          <h1>Sign in</h1>
          <label>
            Email
            <input name="email" type="email" autoComplete="username" required autoFocus />
          </label>
          <label>
            Password
            <input name="password" type="password" autoComplete="current-password" required />
          </label>
          <label>
            6-digit code from your authenticator app
            <input
              name="code"
              inputMode="numeric"
              autoComplete="one-time-code"
              pattern="[0-9]{6}"
              maxLength={6}
              required
            />
          </label>
          {login.isError && (
            <p className="notice bad" role="alert">
              {login.error.message}
            </p>
          )}
          <button disabled={login.isPending}>{login.isPending ? "Signing in…" : "Sign in"}</button>
        </form>
      </div>
    </main>
  );
}
