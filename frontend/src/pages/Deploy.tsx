import { useMutation, useQueryClient } from "@tanstack/react-query";
import { CircleDollarSign, FlaskConical } from "lucide-react";
import type { ReactNode } from "react";
import { Link } from "react-router";

import { api, type Market } from "../api";

// From a tested idea to real money: the parts that code strategies, option strategies and the
// strategy builder share.

/** Paper is a forward test: live prices and invented money. */
export type Mode = "paper" | "live";

export const modeOf = (text: string | null): Mode => (text === "live" ? "live" : "paper");

const MODES: Record<Mode, { name: string; about: string }> = {
  paper: {
    name: "Paper trade",
    about: "A forward test: it trades by itself at live prices, with invented money.",
  },
  live: {
    name: "Real money",
    about: "It places real orders at your broker by itself, until you stop it.",
  },
};

export function ModeSwitch({ mode, onChange }: { mode: Mode; onChange: (mode: Mode) => void }) {
  return (
    <div className="modes" role="group" aria-label="Paper or real money">
      {(["paper", "live"] as const).map((key) => (
        <button
          type="button"
          key={key}
          data-mode={key}
          aria-pressed={key === mode}
          onClick={() => onChange(key)}
        >
          {key === "paper" ? <FlaskConical aria-hidden /> : <CircleDollarSign aria-hidden />}
          <span>
            <strong>{MODES[key].name}</strong>
            <span className="small">{MODES[key].about}</span>
          </span>
        </button>
      ))}
    </div>
  );
}

/** The two ways to put a strategy to work. */
export function TradeLinks({ to, small = false }: { to: (mode: Mode) => string; small?: boolean }) {
  return (
    <span className={small ? "trade-links small" : "trade-links"}>
      <Link className={small ? "button quiet" : "button"} to={to("paper")}>
        Paper trade
      </Link>
      <Link className="button quiet" to={to("live")}>
        Go live
      </Link>
    </span>
  );
}

const PAPER: Record<Market, { name: string; capital: string; shown: string }> = {
  india: { name: "Paper India", capital: "500000", shown: "₹5,00,000" },
  crypto: { name: "Paper crypto", capital: "10000", shown: "$10,000" },
};

/** Shown where an account is needed and there is none. */
export function NoAccount({ market, mode }: { market: Market; mode: Mode }) {
  const queryClient = useQueryClient();
  const create = useMutation({
    mutationFn: () =>
      api.createAccount({
        name: PAPER[market].name,
        kind: "paper",
        market,
        capital: PAPER[market].capital,
      }),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["accounts"] }),
  });
  const where = market === "india" ? "Indian markets" : "crypto";
  if (mode === "live") {
    return (
      <div className="notice">
        <p>
          No account for {where} trades real money yet, or it is switched off.{" "}
          <Link to="/trading/accounts">Connect your broker</Link>, then come back. You can paper
          trade meanwhile.
        </p>
      </div>
    );
  }
  return (
    <div className="notice">
      <p>
        You need a paper account for {where}. It starts with {PAPER[market].shown} of invented money
        and follows the same risk limits as a real one.
      </p>
      <p className="row" style={{ marginTop: "0.5rem" }}>
        <button type="button" disabled={create.isPending} onClick={() => create.mutate()}>
          {create.isPending ? "Creating…" : "Create a paper account"}
        </button>
        <Link className="button quiet" to="/trading/accounts">
          Choose its settings
        </Link>
      </p>
      {create.isError && <p className="bad-text">Not created. {create.error.message}</p>}
    </div>
  );
}

export interface Check {
  name: string;
  ok: boolean | null; // null: not known yet
  detail: ReactNode;
}

const LEAST_DAYS = 7;
const LEAST_TRADES = 5;

/** What a strategy did on paper, and whether that is enough to say anything. */
export function forwardTest({
  since,
  trades,
  net,
  gain,
}: {
  since: string;
  trades: number;
  net: number;
  gain: string;
}): Check {
  const days = Math.floor((Date.now() - Date.parse(since)) / 86_400_000);
  const enough = days >= LEAST_DAYS && trades >= LEAST_TRADES;
  const so = `${trades} closed ${trades === 1 ? "trade" : "trades"} in ${days} ${days === 1 ? "day" : "days"}, ${gain} after charges.`;
  return {
    name: "Forward test on paper",
    ok: enough ? net > 0 : null,
    detail: enough
      ? net > 0
        ? so
        : `${so} It did not earn its costs at live prices.`
      : `${so} A week with ${LEAST_TRADES} trades is a sensible minimum.`,
  };
}

const TONES = { true: ["good", "Done"], false: ["bad", "Look"], null: ["warn", "Not yet"] };

/** What speaks for and against real money. It advises, and the server decides what it refuses. */
export function Readiness({ checks }: { checks: Check[] }) {
  return (
    <section className="card" aria-label="Before real money">
      <h2>Before you use real money</h2>
      <ul className="checks">
        {checks.map((item) => {
          const [tone, label] = TONES[String(item.ok) as keyof typeof TONES];
          return (
            <li key={item.name}>
              <span className={`tag ${tone}`}>{label}</span>
              <span>
                {item.name}
                <span className="muted small" style={{ display: "block" }}>
                  {item.detail}
                </span>
              </span>
            </li>
          );
        })}
      </ul>
    </section>
  );
}

export interface Stage {
  name: string;
  detail: string;
  to?: string;
  done: boolean;
}

/** The last two stages, from what is trading. */
export function tradingStages(
  places: { is_live: boolean; is_on: boolean; to: string }[],
  start: (mode: Mode) => string,
): Stage[] {
  return (["paper", "live"] as const).map((mode) => {
    const mine = places.filter((item) => item.is_live === (mode === "live"));
    const on = mine.filter((item) => item.is_on);
    return {
      name: mode === "paper" ? "Paper trading" : "Real money",
      detail: on.length > 0 ? "Running now" : mine.length > 0 ? "Stopped" : "Not started",
      to: (on[0] ?? mine[0])?.to ?? start(mode),
      done: mine.length > 0,
    };
  });
}

/** How far a strategy has come: written, tested, on paper, with real money. */
export function Stages({ stages }: { stages: Stage[] }) {
  const next = stages.findIndex((item) => !item.done);
  return (
    <ol className="stages" aria-label="How far this strategy has come">
      {stages.map((item, index) => (
        <li key={item.name} data-done={item.done || undefined} data-next={index === next || undefined}>
          <span className="dot" aria-hidden="true">
            {item.done ? "✓" : index + 1}
          </span>
          <span>
            {item.to ? <Link to={item.to}>{item.name}</Link> : <strong>{item.name}</strong>}
            <span className="muted small">{item.detail}</span>
          </span>
        </li>
      ))}
    </ol>
  );
}
