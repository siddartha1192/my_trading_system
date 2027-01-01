import { useLayoutEffect, useRef, useState } from "react";

import type {
  Currency,
  OptionKind,
  Outlook,
  SimulatorChain,
  SimulatorPosition,
  SimulatorView,
  StrategyLeg,
} from "../api";
import {
  formatChange,
  formatClock,
  formatDate,
  formatGain,
  formatMoney,
  formatPastTime,
  formatShort,
  gainClass,
} from "../format";
import { LineChart } from "./charts";
import type { NewLeg } from "./oneClick";
import { InterestChart, PayoffChart } from "./SimulatorCharts";

// The option chain and the results. The simulator shows them for the past, and the strategy
// builder for this moment.

const MINUTE = 60_000;

export const price = (value: number) =>
  value.toLocaleString("en-IN", {
    minimumFractionDigits: value < 1000 ? 2 : 1,
    maximumFractionDigits: value < 1000 ? 2 : 1,
  });
const compact = (value: number) =>
  value.toLocaleString("en-IN", { notation: "compact", maximumFractionDigits: 1 });
export const percent = (value: number | null | undefined, digits = 1) =>
  value == null ? "–" : `${(value * 100).toFixed(digits)}%`;
/** Crypto positions are small, so what counts is the first few digits. */
export const greek = (value: number | undefined) =>
  value === undefined
    ? "–"
    : value.toLocaleString("en-IN", { maximumSignificantDigits: Math.abs(value) < 1000 ? 3 : 6 });

/** What the chain as a whole says. */
export function ChainFacts({ chain, currency }: { chain: SimulatorChain; currency: Currency }) {
  const money = (value: number) => formatMoney(String(value), currency);
  const ratio = chain.call_oi && chain.put_oi ? chain.put_oi / chain.call_oi : null;
  return (
    <>
      <span>
        <span>Synthetic future</span> {money(chain.forward)}
      </span>
      <span>
        <span>Volatility</span> {percent(chain.vol)}
      </span>
      {chain.straddle !== null && (
        <span>
          <span>Straddle</span> {money(chain.straddle)}
        </span>
      )}
      {ratio !== null && (
        <span>
          <span>Put/call ratio</span> {ratio.toFixed(2)}
        </span>
      )}
      {chain.max_pain !== null && (
        <span>
          <span>Max pain</span> {chain.max_pain}
        </span>
      )}
    </>
  );
}

/** What the strategy editor is given: legs by rule, and what the rules could not keep. */
export interface GivenStrategy {
  name: string;
  legs: StrategyLeg[];
  notes: string[];
}

const DAY = 24 * 60 * MINUTE;
const plusDays = (day: string, days: number) =>
  new Date(new Date(`${day}T00:00:00Z`).getTime() + days * DAY).toISOString().slice(0, 10);
const WEEKDAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
/** "Tue 1 Dec": the day of the week shows at once which expiry it is. */
const dayName = (day: string) =>
  `${WEEKDAYS[weekday(day)]} ${formatDate(day).replace(/ \d{4}$/, "")}`;
const weekday = (day: string) => new Date(`${day}T00:00:00Z`).getUTCDay();

/** The rule that would have chosen each expiry, looking from the first one on. */
function expiryRules(expiries: string[], crypto: boolean): [string, StrategyLeg["expiry"]][] {
  const first = expiries[0];
  if (!first) return [];
  if (!crypto) {
    const month = expiries.filter((day) => day.slice(0, 7) === first.slice(0, 7));
    return [
      [first, "nearest"],
      [expiries[1] ?? "", "next"],
      [month[month.length - 1] ?? "", "monthly"],
    ];
  }
  const friday = plusDays(first, (5 - weekday(first) + 7) % 7);
  const isLast = (day: string) => plusDays(day, 7).slice(0, 7) !== day.slice(0, 7);
  let last = friday;
  while (!isLast(last)) last = plusDays(last, 7);
  return [
    [first, "nearest"],
    [plusDays(first, 1), "next"],
    [friday, "weekly"],
    [last, "monthly"],
  ];
}

/** Say by a rule what these contracts are, so that the same can be opened on any day. */
export function asStrategy(
  underlying: string,
  view: SimulatorView,
  legs: NewLeg[],
): GivenStrategy | null {
  const { chain, spot } = view;
  if (!chain || legs.length === 0 || legs.length > 8) return null;
  const rules = expiryRules(view.expiries, underlying === "BTC" || underlying === "ETH");
  const middle = chain.rows.findIndex((row) => row.strike === chain.at_the_money);
  const notes = new Set<string>();
  const made = legs.map((leg): StrategyLeg => {
    let rule = rules.find(([day]) => day === leg.expiry)?.[1];
    if (!rule) {
      rule = "monthly";
      notes.add(
        `A strategy cannot name the expiry ${formatDate(leg.expiry)}, so the monthly one is used.`,
      );
    }
    const out = leg.kind === "CE" ? 1 : -1;
    const row = chain.rows.findIndex((item) => item.strike === leg.strike);
    const steps = out * (row - middle);
    // Strikes of another expiry are not on the screen, so they are given by their distance.
    const strike =
      leg.expiry === chain.expiry && row >= 0 && middle >= 0 && Math.abs(steps) <= 50
        ? { by: "steps" as const, value: steps }
        : { by: "percent" as const, value: Number((out * (leg.strike / spot - 1) * 100).toFixed(2)) };
    return {
      side: leg.side,
      option: leg.kind,
      lots: leg.lots,
      expiry: rule,
      strike,
      stop_pct: null,
      target_pct: null,
      trail: false,
      reentries: 0,
      reenter: "at_cost",
    };
  });
  if (made.some((leg) => leg.strike.by === "percent" && Math.abs(leg.strike.value) > 50)) return null;
  return { name: `${underlying} ${made.length} legs`, legs: made, notes: [...notes] };
}

/** Well-known sets of options, by how many strikes from the money each leg is. */
const READY: { name: string; legs: [SimulatorPosition["side"], OptionKind, number][] }[] = [
  { name: "Short straddle", legs: [["sell", "CE", 0], ["sell", "PE", 0]] },
  { name: "Short strangle", legs: [["sell", "CE", 4], ["sell", "PE", -4]] },
  {
    name: "Iron condor",
    legs: [["buy", "CE", 7], ["buy", "PE", -7], ["sell", "CE", 4], ["sell", "PE", -4]],
  },
  {
    name: "Iron butterfly",
    legs: [["buy", "CE", 5], ["buy", "PE", -5], ["sell", "CE", 0], ["sell", "PE", 0]],
  },
  { name: "Bull put spread", legs: [["buy", "PE", -4], ["sell", "PE", 0]] },
  { name: "Bear call spread", legs: [["buy", "CE", 4], ["sell", "CE", 0]] },
  { name: "Bull call spread", legs: [["buy", "CE", 0], ["sell", "CE", 4]] },
  { name: "Bear put spread", legs: [["buy", "PE", 0], ["sell", "PE", -4]] },
  { name: "Long straddle", legs: [["buy", "CE", 0], ["buy", "PE", 0]] },
  { name: "Long strangle", legs: [["buy", "CE", 4], ["buy", "PE", -4]] },
];

function ready(name: string, chain: SimulatorChain, lots: number): NewLeg[] | null {
  const middle = chain.rows.findIndex((row) => row.strike === chain.at_the_money);
  const legs = READY.find((item) => item.name === name)?.legs ?? [];
  const found = legs.map(([side, kind, steps]) => {
    const row = chain.rows[middle + steps];
    return row && (kind === "CE" ? row.call : row.put)
      ? { expiry: chain.expiry, strike: row.strike, kind, side, lots }
      : null;
  });
  return found.every((leg) => leg !== null) ? found : null;
}

/** Prices of all strikes of one expiry, with buttons to buy and sell each. */
export function Chain({
  view,
  underlying,
  held,
  lots,
  onLots,
  onExpiry,
  onAdd,
  onClick,
  undo,
  onUndo,
  onMore,
  busy,
}: {
  view: SimulatorView;
  underlying: string;
  held: NewLeg[]; // what is open now
  lots: number;
  onLots: (lots: number) => void;
  onExpiry: (expiry: string) => void;
  onAdd: (legs: NewLeg[], name: string) => void;
  onClick: (leg: NewLeg) => void; // opens it, or leaves it if it is open
  undo: string | null; // what the last click did
  onUndo: () => void;
  onMore: () => void;
  busy: boolean; // these prices are of another time than the clock
}) {
  const { chain } = view;
  const box = useRef<HTMLDivElement>(null);
  const [problem, setProblem] = useState("");
  // Start in the middle, and stay where the user scrolled to while the clock moves.
  const place = `${underlying} ${view.day} ${chain?.expiry} ${chain?.rows.length}`;
  useLayoutEffect(() => {
    const row = box.current?.querySelector<HTMLElement>("tr[data-money]");
    if (box.current && row)
      box.current.scrollTop = row.offsetTop - box.current.clientHeight / 2 + row.offsetHeight / 2;
  }, [place]);
  const interest = chain?.call_oi || chain?.put_oi;
  // Delta does not say live how it changed since the day began.
  const changes = chain?.rows.some((row) => (row.call?.oi_change ?? row.put?.oi_change) != null);
  const heldLots = (strike: number, kind: OptionKind, side: SimulatorPosition["side"]) =>
    held
      .filter(
        (item) =>
          item.expiry === chain?.expiry &&
          item.strike === strike &&
          item.kind === kind &&
          item.side === side,
      )
      .reduce((sum, item) => sum + item.lots, 0);
  const buttons = (strike: number, kind: OptionKind, known: boolean) => (
    <td className="trade">
      {known &&
        chain &&
        (["buy", "sell"] as const).map((side) => {
          const open = heldLots(strike, kind, side);
          const other = heldLots(strike, kind, side === "buy" ? "sell" : "buy");
          const verb = side === "buy" ? "Buy" : "Sell";
          const leg = { expiry: chain.expiry, strike, kind, side, lots };
          return (
            <button
              key={side}
              disabled={busy}
              className={side === "buy" ? "buys" : "sells"}
              data-held={open > 0 || undefined}
              aria-pressed={open > 0}
              aria-label={`${verb} ${strike} ${kind}`}
              title={
                open > 0
                  ? `${side === "buy" ? "Bought" : "Sold"}, lots: ${open}. Click to cancel, Shift + click to add ${lots} more.`
                  : other > 0
                    ? `Switch to ${side}`
                    : `${verb} ${strike} ${kind}, lots: ${lots}`
              }
              onClick={(event) =>
                event.shiftKey && open > 0 ? onAdd([leg], `${strike} ${kind}`) : onClick(leg)
              }
            >
              <span>{side === "buy" ? "B" : "S"}</span>
            </button>
          );
        })}
    </td>
  );
  return (
    <section className="card">
      <div className="tabs" role="group" aria-label="Expiry">
        {view.expiries.map((expiry) => {
          const note = view.expiry_notes.find((item) => item.expiry === expiry);
          const kind = note?.monthly == null ? "" : note.monthly ? "Monthly" : "Weekly";
          return (
            <button
              key={expiry}
              className="expiry"
              aria-pressed={expiry === chain?.expiry}
              title={
                note?.moved_from
                  ? `${kind} expiry. Moved from ${dayName(note.moved_from)}, because the exchange is closed that day.`
                  : undefined
              }
              onClick={() => onExpiry(expiry)}
            >
              {dayName(expiry)}
              {kind && (
                <span className="muted small">
                  {kind}
                  {note?.moved_from && ", holiday"}
                </span>
              )}
            </button>
          );
        })}
      </div>
      <div className="what-if">
        <label>
          Lots
          <input
            type="number"
            min={1}
            max={1_000_000}
            value={lots}
            style={{ width: "6rem", padding: "0.25rem 0.5rem" }}
            onChange={(event) => onLots(Math.max(1, Math.round(Number(event.target.value)) || 1))}
          />
        </label>
        {chain && (
          <select
            aria-label="Add a ready-made strategy"
            disabled={busy}
            style={{ padding: "0.25rem 0.5rem" }}
            value=""
            onChange={(event) => {
              const legs = ready(event.target.value, chain, lots);
              setProblem(legs ? "" : "Not all of its strikes are shown. Show more strikes first.");
              if (legs) onAdd(legs, event.target.value);
            }}
          >
            <option value="">Add a ready-made strategy…</option>
            {READY.map((item) => (
              <option key={item.name}>{item.name}</option>
            ))}
          </select>
        )}
        {chain && <span className="muted small">1 lot is {chain.lot}</span>}
      </div>
      {problem && <p className="bad-text small">{problem}</p>}
      {/* It keeps its height, so that the buttons do not move under the pointer. */}
      <p className="undo small" role="status">
        {undo ? (
          <>
            <span>{undo}</span>
            <button className="link" disabled={busy} onClick={onUndo}>
              Undo
            </button>
          </>
        ) : (
          <span className="muted">Click B or S to open. Click it again to cancel.</span>
        )}
      </p>
      {!chain || chain.rows.length === 0 ? (
        <p className="muted">No options of this expiry were listed at this time.</p>
      ) : (
        <>
          <div className="chain" data-interest={interest ? "" : undefined} ref={box} tabIndex={0} aria-label="Option chain">
            <table>
              <thead>
                <tr>
                  <th aria-label="Trade the call" />
                  {interest && <th>{changes ? "OI (change)" : "OI"}</th>}
                  <th>Call (Δ)</th>
                  <th className="iv">IV</th>
                  <th className="strike">Strike</th>
                  <th className="iv">IV</th>
                  <th>Put (Δ)</th>
                  {interest && <th>{changes ? "OI (change)" : "OI"}</th>}
                  <th aria-label="Trade the put" />
                </tr>
              </thead>
              <tbody>
                {chain.rows.map((row) => (
                  <tr
                    key={row.strike}
                    data-money={row.strike === chain.at_the_money || undefined}
                  >
                    {buttons(row.strike, "CE", row.call !== null)}
                    {interest && <Interest option={row.call} />}
                    <Quote option={row.call} inside={row.strike < view.spot} />
                    <td className="muted iv">{percent(row.call?.vol)}</td>
                    <td className="strike">{row.strike}</td>
                    <td className="muted iv">{percent(row.put?.vol)}</td>
                    <Quote option={row.put} inside={row.strike > view.spot} />
                    {interest && <Interest option={row.put} />}
                    {buttons(row.strike, "PE", row.put !== null)}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {chain.more && (
            <button className="link small" onClick={onMore}>
              Show more strikes
            </button>
          )}
        </>
      )}
    </section>
  );
}

function Quote({
  option,
  inside,
}: {
  option: SimulatorChain["rows"][number]["call"];
  inside: boolean;
}) {
  if (!option) return <td className="muted">–</td>;
  return (
    <td className={inside ? "inside" : ""}>
      {price(option.price)}{" "}
      <span className="muted small">
        ({option.delta === null ? "–" : option.delta.toFixed(2)})
        {option.old && (
          <>
            <br />
            at {formatClock(option.old)}
          </>
        )}
        {option.bid !== undefined && (
          <>
            <br />
            {option.bid == null ? "–" : price(option.bid)} /{" "}
            {option.ask == null ? "–" : price(option.ask)}
          </>
        )}
      </span>
    </td>
  );
}

function Interest({ option }: { option: SimulatorChain["rows"][number]["call"] }) {
  if (option?.oi == null) return <td className="muted">–</td>;
  const change = option.oi_change;
  return (
    <td>
      {compact(option.oi)}
      {change !== null && (
        <span className={`small ${change < 0 ? "down" : "up"}`}>
          {" "}
          ({change > 0 ? "+" : ""}
          {compact(change)})
        </span>
      )}
    </td>
  );
}

const TABS = ["Payoff", "Profit over time", "Straddle", "Open interest"] as const;
const LIVE_TABS = ["Payoff", "Open interest"] as const;

/** What the open positions could become, and how it went so far. */
export function Results({
  view,
  currency,
  shift,
  onShift,
  target,
  onTarget,
  live = false,
}: {
  view: SimulatorView;
  currency: Currency;
  shift: number;
  onShift: (shift: number) => void;
  target: string | null;
  onTarget: (target: string | null) => void;
  live?: boolean; // there is only this moment, and nothing before it
}) {
  const [tab, setTab] = useState<(typeof TABS)[number]>("Payoff");
  const { totals, chain } = view;
  const outlook = totals?.outlook;
  const money = (value: number) => formatMoney(String(value), currency);
  const now = new Date(view.at).getTime();
  const end = outlook ? new Date(outlook.expires_at).getTime() : now;
  const limit = (value: number | null) => (value === null ? "No limit" : money(value));
  const net = totals ? totals.pnl - totals.fees : 0;
  // The most a bought put can gain is with the price at zero. Such a share says nothing.
  const ofMargin = (value: number | null) =>
    outlook && outlook.margin > 0 && value !== null && value < 10 * outlook.margin
      ? `${formatChange((value / outlook.margin) * 100)} of margin`
      : null;
  return (
    <section className="card">
      {totals && (
        <dl className="tiles">
          <Tile name={live ? "Since you added it" : "Profit now"} note={ofMargin(totals.pnl)}>
            <span className={gainClass(String(totals.pnl))}>
              {formatGain(String(totals.pnl), currency)}
            </span>
          </Tile>
          <Tile name="After charges" note={ofMargin(net)}>
            <span className={gainClass(String(net))}>{formatGain(String(net), currency)}</span>
          </Tile>
          {outlook && (
            <>
              <Tile name="Most profit" note={ofMargin(outlook.best)}>
                <span className="up">{limit(outlook.best)}</span>
              </Tile>
              <Tile name="Most loss" note={ofMargin(outlook.worst)}>
                <span className="down">{limit(outlook.worst)}</span>
              </Tile>
              <Tile name="Reward : risk">
                {outlook.best !== null && outlook.worst !== null && outlook.worst < 0
                  ? `${Math.max(outlook.best / -outlook.worst, 0).toFixed(2)} : 1`
                  : "–"}
              </Tile>
              <Tile name="Chance of profit">{percent(outlook.chance, 0)}</Tile>
              <Tile name={totals.premium >= 0 ? "Net credit" : "Net debit"}>
                {money(Math.abs(totals.premium))}
              </Tile>
              <MarginTile outlook={outlook} premium={totals.premium} currency={currency} />
              <Range outlook={outlook} spot={view.spot} />
              {outlook.spread > 0 && (
                <Tile
                  name="Usual range (1σ)"
                  note={`±${percent(outlook.spread / view.spot)} until ${formatPastTime(
                    outlook.expires_at,
                  )}`}
                >
                  {level(view.spot - outlook.spread)} – {level(view.spot + outlook.spread)}
                </Tile>
              )}
            </>
          )}
        </dl>
      )}
      {totals && totals.missing > 0 && (
        <p className="notice warn small">
          {totals.missing} position{totals.missing > 1 ? "s have" : " has"} no price at this time
          and {totals.missing > 1 ? "are" : "is"} left out.
        </p>
      )}
      <div className="tabs" role="group" aria-label="Chart">
        {(live ? LIVE_TABS : TABS).map((name) => (
          <button key={name} aria-pressed={name === tab} onClick={() => setTab(name)}>
            {name}
          </button>
        ))}
      </div>
      {tab === "Payoff" &&
        (outlook ? (
          <>
            <PayoffChart
              outlook={outlook}
              spot={view.spot}
              currency={currency}
              targetName={
                target || shift
                  ? `If it were ${formatPastTime(outlook.target_at)}${
                      shift ? `, volatility ${shift > 0 ? "+" : "−"}${Math.abs(shift * 100).toFixed(0)}%` : ""
                    }`
                  : "Now"
              }
            />
            <div className="what-if">
              <label>
                Date
                <input
                  type="range"
                  min={now}
                  max={end}
                  step={Math.max(MINUTE, Math.round((end - now) / 60 / MINUTE) * MINUTE)}
                  value={target ? new Date(target).getTime() : now}
                  aria-valuetext={formatPastTime(outlook.target_at)}
                  onChange={(event) => onTarget(new Date(Number(event.target.value)).toISOString())}
                />
                <span className="small">{formatPastTime(outlook.target_at)}</span>
              </label>
              <label>
                Volatility
                <input
                  type="range"
                  min={-50}
                  max={100}
                  step={5}
                  value={Math.round(shift * 100)}
                  onChange={(event) => onShift(Number(event.target.value) / 100)}
                />
                <span className="small">{formatChange(shift * 100).replace(".00", "")}</span>
              </label>
              {(target || shift !== 0) && (
                <button
                  className="quiet"
                  onClick={() => {
                    onShift(0);
                    onTarget(null);
                  }}
                >
                  Reset
                </button>
              )}
            </div>
          </>
        ) : (
          <p className="muted">
            {totals && !live
              ? "Everything is closed. Profit over time shows how it went."
              : "Press B or S in the option chain, or add a ready-made strategy."}
          </p>
        ))}
      {tab === "Profit over time" &&
        (totals && totals.course.length > 1 ? (
          <LineChart
            label="Profit since the first position was opened"
            height={320}
            fill
            points={totals.course.map((item) => ({
              at: new Date(item.at).getTime(),
              value: item.pnl,
            }))}
            baseline={{ value: 0, text: "Before charges. Nothing after the time shown is used." }}
            axis={(value) => formatShort(value, currency)}
            describe={(index) => ({
              title: formatPastTime(totals.course[index]?.at ?? view.at),
              lines: [formatGain(String(totals.course[index]?.pnl ?? 0), currency)],
            })}
          />
        ) : (
          <p className="muted">Open a position, then move the clock forward.</p>
        ))}
      {tab === "Straddle" &&
        (view.straddle.length > 1 ? (
          <LineChart
            label="Price of the call and put at the money"
            height={320}
            points={view.straddle.map((item) => ({
              at: new Date(item.at).getTime(),
              value: item.price,
            }))}
            caption={`The call and put at the money for ${formatDate(chain?.expiry ?? view.day)}, at the strike that was at the money at each moment.`}
            axis={(value) => price(value)}
            describe={(index) => ({
              title: formatPastTime(view.straddle[index]?.at ?? view.at),
              lines: [
                price(view.straddle[index]?.price ?? 0),
                `Strike ${view.straddle[index]?.strike ?? ""}`,
              ],
            })}
          />
        ) : (
          <p className="muted">Not enough prices yet at this time.</p>
        ))}
      {tab === "Open interest" &&
        (chain && (chain.call_oi || chain.put_oi) ? (
          <InterestChart chain={chain} />
        ) : (
          <p className="muted">
            Open interest is known only for Indian indices, on days that this system recorded.
          </p>
        ))}
    </section>
  );
}

function Tile({
  name,
  note,
  children,
}: {
  name: string;
  note?: string | null;
  children: React.ReactNode;
}) {
  return (
    <div>
      <dt>{name}</dt>
      <dd>
        {children}
        {note && <span className="muted small">{note}</span>}
      </dd>
    </div>
  );
}

const level = (value: number) => value.toLocaleString("en-IN", { maximumFractionDigits: 0 });
/** How far a price is from the price of now. */
const away = (at: number, spot: number) => formatChange((at / spot - 1) * 100);

function MarginTile({
  outlook,
  premium,
  currency,
}: {
  outlook: Outlook;
  premium: number; // below zero if it was paid
  currency: Currency;
}) {
  const money = (value: number) => formatMoney(String(value), currency);
  const { price_risk: risk, exposure } = outlook.margin_parts;
  const parts = [
    premium < 0 && `${money(-premium)} premium paid`,
    risk > 0 && `${money(risk)} price risk`,
    exposure > 0 && `${money(exposure)} exposure`,
  ].filter(Boolean);
  return (
    <Tile
      name="Margin needed, about"
      note={currency === "USD" ? "A rough figure. Delta may ask for more" : parts.join(" + ")}
    >
      {money(outlook.margin)}
      {currency === "INR" && premium > 0 && (
        <span className="muted small">
          {money(Math.max(outlook.margin - premium, 0))} after the premium you receive
        </span>
      )}
    </Tile>
  );
}

/** Where the trade gains at the first expiry, and how far that is from the price of now. */
function Range({ outlook, spot }: { outlook: Outlook; spot: number }) {
  const { breakevens, spots, at_expiry: ends } = outlook;
  const [low, high] = breakevens;
  const middle = low !== undefined && high !== undefined ? (low + high) / 2 : 0;
  const nearest = spots.reduce(
    (best, at, n) => (Math.abs(at - middle) < Math.abs((spots[best] ?? 0) - middle) ? n : best),
    0,
  );
  const width = low !== undefined && high !== undefined ? high - low : 0;
  const inside = (ends[nearest] ?? 0) > 0;
  return (
    <Tile
      name={breakevens.length > 1 ? "Breakevens" : "Breakeven"}
      note={
        breakevens.length === 2
          ? `${inside ? "Gains" : "Loses"} between them: ${level(width)} points, ${percent(width / spot)}`
          : null
      }
    >
      {breakevens.length
        ? breakevens.map((at) => (
            <span key={at}>
              {level(at)} <span className="muted">({away(at, spot)})</span>
            </span>
          ))
        : "–"}
    </Tile>
  );
}
