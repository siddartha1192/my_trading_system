import { type KeyboardEvent, type PointerEvent, useEffect, useId, useRef, useState } from "react";

import type { Currency, Outlook, SimulatorChain } from "../api";
import { formatChange, formatGain, formatShort } from "../format";
import { ticks } from "./charts";

const LEFT = 64;
const RIGHT = 14;
const TOP = 26;
const BOTTOM = 26;

const level = (value: number) => value.toLocaleString("en-IN", { maximumFractionDigits: 0 });

/** The drawing's real width, so that the text stays readable on a phone. */
function useWidth() {
  const svg = useRef<SVGSVGElement>(null);
  const [width, setWidth] = useState(800);
  useEffect(() => {
    if (!svg.current) return;
    const watch = new ResizeObserver(([entry]) => {
      if (entry) setWidth(Math.max(260, Math.round(entry.contentRect.width)));
    });
    watch.observe(svg.current);
    return () => watch.disconnect();
  }, []);
  return { svg, width };
}

/** Profit or loss at each price of the underlying: at the first expiry, and at a chosen time. */
export function PayoffChart({
  outlook,
  spot,
  currency,
  targetName,
}: {
  outlook: Outlook;
  spot: number;
  currency: Currency;
  targetName: string;
}) {
  const { svg, width } = useWidth();
  const [chosen, setChosen] = useState<number | null>(null);
  const hint = useId();
  const height = 340;
  const share = (value: number) =>
    outlook.margin > 0 ? ` (${formatChange((value / outlook.margin) * 100)} of margin)` : "";
  const { spots, at_expiry: ends, at_target: now } = outlook;
  const first = spots[0] ?? 0;
  const last = spots[spots.length - 1] ?? 1;
  const all = [...ends, ...now, 0];
  const spare = (Math.max(...all) - Math.min(...all) || 1) * 0.07;
  const low = Math.min(...all) - spare;
  const high = Math.max(...all) + spare;
  const x = (at: number) => LEFT + ((at - first) / (last - first)) * (width - LEFT - RIGHT);
  const y = (value: number) => TOP + ((high - value) / (high - low)) * (height - TOP - BOTTOM);
  const path = (values: number[]) =>
    values
      .map((value, n) => `${n ? "L" : "M"}${x(spots[n] ?? 0).toFixed(1)} ${y(value).toFixed(1)}`)
      .join("");
  const zero = y(0);
  const line = path(ends);
  const area = `${line}L${x(last).toFixed(1)} ${zero}L${x(first).toFixed(1)} ${zero}Z`;
  const bands = [-2, -1, 1, 2]
    .map((n) => ({ n, at: spot + n * outlook.spread }))
    .filter(({ at }) => at > first && at < last && outlook.spread > 0);
  // On a narrow screen the names would run into each other.
  const roomy = x(first + outlook.spread) - LEFT > 84;

  const nearest = (at: number) =>
    spots.reduce((best, item, n) => {
      return Math.abs(item - at) < Math.abs((spots[best] ?? 0) - at) ? n : best;
    }, 0);
  const move = (event: PointerEvent) => {
    const box = svg.current?.getBoundingClientRect();
    if (!box) return;
    const at = ((event.clientX - box.left) / box.width) * width;
    setChosen(nearest(first + ((at - LEFT) / (width - LEFT - RIGHT)) * (last - first)));
  };
  const press = (event: KeyboardEvent) => {
    const step = { ArrowLeft: -1, ArrowRight: 1, PageUp: -20, PageDown: 20 }[event.key];
    if (step === undefined) return;
    event.preventDefault();
    const from = chosen ?? nearest(spot);
    setChosen(Math.max(0, Math.min(spots.length - 1, from + step)));
  };
  const at = chosen === null ? undefined : spots[chosen];
  const told =
    chosen === null || at === undefined
      ? null
      : {
          title: `${level(at)}, ${((at / spot - 1) * 100).toFixed(1)}% from now`,
          end: formatGain(String(ends[chosen] ?? 0), currency),
          share: share(ends[chosen] ?? 0),
          now: formatGain(String(now[chosen] ?? 0), currency),
        };
  return (
    <figure className="chart">
      <div className="legend">
        <span>
          <svg viewBox="0 0 24 10" aria-hidden="true">
            <path className="edge gains" d="M0 5H12" />
            <path className="edge losses" d="M12 5H24" />
          </svg>
          At the first expiry
        </span>
        <span>
          <svg viewBox="0 0 24 10" aria-hidden="true">
            <path className="today" d="M0 5H24" />
          </svg>
          {targetName}
        </span>
      </div>
      <svg
        ref={svg}
        viewBox={`0 0 ${width} ${height}`}
        role="img"
        aria-label="Profit or loss at each price of the underlying"
        aria-describedby={hint}
        tabIndex={0}
        onPointerMove={move}
        onPointerLeave={() => setChosen(null)}
        onKeyDown={press}
        onBlur={() => setChosen(null)}
      >
        <defs>
          <clipPath id={`${hint}up`}>
            <rect x={0} y={0} width={width} height={Math.max(zero, 0)} />
          </clipPath>
          <clipPath id={`${hint}down`}>
            <rect x={0} y={zero} width={width} height={Math.max(height - zero, 0)} />
          </clipPath>
        </defs>
        {ticks(low, high, 6).map((value) => (
          <g key={value}>
            <line className="gridline" x1={LEFT} x2={width - RIGHT} y1={y(value)} y2={y(value)} />
            <text x={LEFT - 8} y={y(value) + 4} textAnchor="end">
              {formatShort(value, currency)}
            </text>
          </g>
        ))}
        {ticks(first, last, Math.max(3, Math.floor(width / 95)))
          .filter((value) => x(value) < width - 20)
          .map((value) => (
          <text key={value} x={x(value)} y={height - 6} textAnchor="middle">
            {level(value)}
          </text>
        ))}
        {bands.map(({ n, at: place }) => (
          <g key={n}>
            <line className="band" x1={x(place)} x2={x(place)} y1={TOP} y2={height - BOTTOM} />
            <text x={x(place)} y={TOP - 6} textAnchor="middle">
              {(roomy || Math.abs(n) === 2) && `${n > 0 ? "+" : "−"}${Math.abs(n)}σ (${Math.abs((place / spot - 1) * 100).toFixed(1)}%)`}
            </text>
          </g>
        ))}
        <path className="area gains" d={area} clipPath={`url(#${hint}up)`} />
        <path className="area losses" d={area} clipPath={`url(#${hint}down)`} />
        <line className="baseline" x1={LEFT} x2={width - RIGHT} y1={zero} y2={zero} />
        <path className="edge gains" d={line} clipPath={`url(#${hint}up)`} />
        <path className="edge losses" d={line} clipPath={`url(#${hint}down)`} />
        <path className="today" d={path(now)} />
        <line className="cross" x1={x(spot)} x2={x(spot)} y1={TOP} y2={height - BOTTOM} />
        <text x={x(spot)} y={TOP - 6} textAnchor="middle">
          {level(spot)}
        </text>
        {at !== undefined && chosen !== null && (
          <>
            <line className="cross" x1={x(at)} x2={x(at)} y1={TOP} y2={height - BOTTOM} />
            <circle
              className={`dot ${(ends[chosen] ?? 0) < 0 ? "losses" : "gains"}`}
              cx={x(at)}
              cy={y(ends[chosen] ?? 0)}
              r={5}
            />
          </>
        )}
      </svg>
      {told && at !== undefined && (
        <div
          className="tip"
          style={
            x(at) > width / 2
              ? { right: `${((width - x(at)) / width) * 100 + 1.5}%`, top: "3.5rem" }
              : { left: `${(x(at) / width) * 100 + 1.5}%`, top: "3.5rem" }
          }
        >
          <div className="strong">{told.end} at expiry{told.share}</div>
          <div className="small">
            {told.now}, {targetName.toLowerCase()}
          </div>
          <div className="muted small">{told.title}</div>
        </div>
      )}
      <figcaption id={hint} className="muted small">
        Before charges. σ is one standard deviation until the first expiry, from the volatility at
        the money.
      </figcaption>
      <div className="unseen" aria-live="polite">
        {told && `${told.title}: ${told.end} at expiry, ${told.now} ${targetName}`}
      </div>
    </figure>
  );
}

/** Open interest of calls and puts at each strike. */
export function InterestChart({ chain }: { chain: SimulatorChain }) {
  const { svg, width } = useWidth();
  const [chosen, setChosen] = useState<number | null>(null);
  const height = 300;
  const most = Math.max(1, ...chain.rows.flatMap((row) => [row.call?.oi ?? 0, row.put?.oi ?? 0]));
  const slot = (width - LEFT - RIGHT) / Math.max(chain.rows.length, 1);
  const bar = Math.max(2, Math.min(14, (slot - 4) / 2));
  const y = (value: number) => TOP + (1 - value / most) * (height - TOP - BOTTOM);
  const short = (value: number) =>
    value.toLocaleString("en-IN", { notation: "compact", maximumFractionDigits: 1 });
  const every = Math.max(1, Math.ceil(55 / slot));
  const row = chosen === null ? undefined : chain.rows[chosen];
  return (
    <figure className="chart">
      <div className="legend">
        {(["calls", "puts"] as const).map((name) => (
          <span key={name}>
            <svg viewBox="0 0 24 10" aria-hidden="true">
              <rect className={name} width={24} height={10} rx={2} />
            </svg>
            {name === "calls" ? "Calls" : "Puts"}
          </span>
        ))}
      </div>
      <svg
        ref={svg}
        viewBox={`0 0 ${width} ${height}`}
        role="img"
        aria-label="Open interest by strike. The option chain has the same figures."
        onPointerLeave={() => setChosen(null)}
      >
        {ticks(0, most, 5).map((value) => (
          <g key={value}>
            <line className="gridline" x1={LEFT} x2={width - RIGHT} y1={y(value)} y2={y(value)} />
            <text x={LEFT - 8} y={y(value) + 4} textAnchor="end">
              {short(value)}
            </text>
          </g>
        ))}
        {chain.rows.map((item, n) => {
          const middle = LEFT + slot * (n + 0.5);
          return (
            <g key={item.strike} onPointerEnter={() => setChosen(n)}>
              <rect
                x={middle - slot / 2}
                y={TOP}
                width={slot}
                height={height - TOP - BOTTOM}
                fill="transparent"
              />
              {([item.call, item.put] as const).map((option, side) => (
                <rect
                  key={side}
                  className={side ? "puts" : "calls"}
                  x={side ? middle + 1 : middle - 1 - bar}
                  y={y(option?.oi ?? 0)}
                  width={bar}
                  height={Math.max(y(0) - y(option?.oi ?? 0), 0)}
                  rx={2}
                />
              ))}
              {n % every === 0 && (
                <text x={middle} y={height - 6} textAnchor="middle">
                  {item.strike}
                </text>
              )}
            </g>
          );
        })}
      </svg>
      {row && chosen !== null && (
        <div
          className="tip"
          style={
            chosen > chain.rows.length / 2
              ? { left: "5rem", top: "3rem" }
              : { right: "1rem", top: "3rem" }
          }
        >
          <div className="strong">{row.strike}</div>
          <div className="small">Calls {short(row.call?.oi ?? 0)}</div>
          <div className="small">Puts {short(row.put?.oi ?? 0)}</div>
        </div>
      )}
      <figcaption className="muted small">In units of the underlying, as recorded.</figcaption>
    </figure>
  );
}
