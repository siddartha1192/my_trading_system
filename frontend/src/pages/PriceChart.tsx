import { type KeyboardEvent, type PointerEvent, useMemo, useRef, useState } from "react";

import type { OiCandles } from "../api";
import { formatChange, formatDate } from "../format";
import { ticks } from "./charts";
import { anchor, BOTTOM, clockOf, LEFT, RIGHT, TOP } from "./OiCharts";

/** Minutes that one candle can cover. */
export const STEPS = [1, 3, 5, 15, 30, 60];
/** Pixels that a candle needs, with its gap, to be read. */
const ROOM = 6;
const SNAP = 8; // pixels
const DRAG = 6;

interface Candle {
  from: number;
  to: number;
  open: number;
  high: number;
  low: number;
  close: number;
}

interface Spot {
  minute: number;
  price: number;
}

/** Longer candles, counted from the opening of the market as every other chart does. */
export function join(day: OiCandles, step: number): Candle[] {
  const found: Candle[] = [];
  day.minutes.forEach((minute, n) => {
    const from = day.opens + Math.floor((minute - day.opens) / step) * step;
    const [open, high, low, close] = [day.open[n], day.high[n], day.low[n], day.close[n]];
    if (open === undefined || high === undefined || low === undefined || close === undefined) return;
    const last = found[found.length - 1];
    if (last?.from === from) {
      last.high = Math.max(last.high, high);
      last.low = Math.min(last.low, low);
      last.close = close;
    } else found.push({ from, to: Math.min(from + step, day.closes), open, high, low, close });
  });
  return found;
}

/** The shortest candles that still have room. */
export const stepFor = (width: number, minutes: number) =>
  STEPS.find((step) => ((width - LEFT - RIGHT) * step) / minutes >= ROOM) ?? 60;

const exact = (value: number) =>
  value.toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const change = (from: number, to: number) => {
  const points = Number((to - from).toFixed(2)) || 0;
  return `${points > 0 ? "+" : ""}${exact(points)} (${formatChange((to / from - 1) * 100)})`;
};
const tone = (from: number, to: number) => (to > from ? "up" : to < from ? "down" : "");
const lasting = (minutes: number) =>
  minutes < 60 ? `${minutes} min` : `${Math.floor(minutes / 60)} h ${minutes % 60} min`;

/** The price through the day, as candles or as a line of every minute. */
export function PricePanel({
  day,
  step,
  asLine,
  width,
  span,
  x,
  hours,
  minute,
  mark,
  onOver,
  onPick,
  onKey,
}: {
  day: OiCandles;
  step: number;
  asLine: boolean;
  width: number;
  span: [number, number]; // the minutes that are shown
  x: (minute: number) => number;
  hours: number[];
  minute: number; // under the pointer, or the chosen one
  mark: number | null;
  onOver: (event: PointerEvent<SVGSVGElement> | null) => number;
  onPick: (event: PointerEvent<SVGSVGElement>) => void;
  onKey: (event: KeyboardEvent) => void;
}) {
  const [pointed, setPointed] = useState<number | null>(null); // a price
  const [measured, setMeasured] = useState<[Spot, Spot] | null>(null);
  const start = useRef<{ x: number; y: number; at: Spot; moved: boolean } | null>(null);
  const [first, last] = span;
  const all = useMemo(() => join(day, step), [day, step]);
  const candles = all.filter((item) => item.to > first && item.from < last);

  const bottom = hours.length ? BOTTOM : 8;
  const height = (width < 500 ? 230 : 310) + bottom;
  const highest = candles.reduce<Candle | null>((a, b) => (a && a.high >= b.high ? a : b), null);
  const lowest = candles.reduce<Candle | null>((a, b) => (a && a.low <= b.low ? a : b), null);
  const top = highest?.high ?? 1;
  const floor = lowest?.low ?? 0;
  const reach = top - floor || top * 0.001;
  // Far away, it would press the candles flat. Then only its figure is shown.
  const near = (value: number) => value > floor - reach * 0.35 && value < top + reach * 0.35;
  const before = day.before !== null && near(day.before) ? day.before : null;
  const low = Math.min(floor, before ?? floor) - reach * 0.1;
  const high = Math.max(top, before ?? top) + reach * 0.1;
  const y = (value: number) => TOP + ((high - value) / (high - low)) * (height - TOP - bottom);
  const steps = ticks(low, high, 6);
  const digits = (steps[1] ?? 1) - (steps[0] ?? 0) < 1 ? 2 : 0;
  const axis = (value: number) =>
    value.toLocaleString("en-IN", { minimumFractionDigits: digits, maximumFractionDigits: digits });

  const slot = x(step) - x(0);
  const body = Math.max(1, Math.min(slot >= 3 ? slot - Math.max(1, slot * 0.28) : slot, 16));
  /** The middle and the width of what is shown of a candle. The newest one is still growing. */
  const placed = (item: Candle) => {
    const [from, to] = [x(Math.max(item.from, first)), x(Math.min(item.to, last))];
    return [(from + to) / 2, Math.max(1, Math.min(body, to - from))] as const;
  };
  const drawn = { up: ["", ""], down: ["", ""] };
  for (const item of asLine ? [] : candles) {
    const [middle, wide] = placed(item);
    const [above, below] = [y(Math.max(item.open, item.close)), y(Math.min(item.open, item.close))];
    const size = Math.max(below - above, 1);
    const part = item.close >= item.open ? drawn.up : drawn.down;
    // In two pieces, so that the wick does not show through the body.
    part[0] +=
      `M${middle.toFixed(1)} ${y(item.high).toFixed(1)}V${above.toFixed(1)}` +
      `M${middle.toFixed(1)} ${(above + size).toFixed(1)}V${Math.max(y(item.low), above + size).toFixed(1)}`;
    part[1] += `M${(middle - wide / 2).toFixed(1)} ${above.toFixed(1)}h${wide.toFixed(1)}v${size.toFixed(1)}h${(-wide).toFixed(1)}Z`;
  }
  let gap = true;
  const line = asLine
    ? candles
        .map((item, n) => {
          gap = n === 0 || candles[n - 1]?.to !== item.from;
          return `${gap ? "M" : "L"}${x(Math.min(item.to, last)).toFixed(1)} ${y(item.close).toFixed(1)}`;
        })
        .join("")
    : "";

  const newest = all[all.length - 1];
  // At the close, and in a minute whose candle is still to come, the last one counts.
  const isEnd = newest && minute >= newest.to && minute <= newest.to + 3;
  const chosen = isEnd
    ? newest
    : (all.find((item) => item.from <= minute && minute < item.to) ?? null);
  const opening = all[0]?.open;
  const most = Math.max(...all.map((item) => item.high));
  const least = Math.min(...all.map((item) => item.low));

  const spotAt = (event: PointerEvent<SVGSVGElement>, at: number): Spot => {
    const box = event.currentTarget.getBoundingClientRect();
    const place = ((event.clientY - box.top) / box.height) * height;
    const price = high - ((place - TOP) / (height - TOP - bottom)) * (high - low);
    const under = candles.find((item) => item.from <= at && at < item.to);
    const known = under ? (asLine ? [under.close] : [under.high, under.low, under.open, under.close]) : [];
    const closest = known.sort((a, b) => Math.abs(y(a) - place) - Math.abs(y(b) - place))[0];
    const snaps = closest !== undefined && Math.abs(y(closest) - place) <= SNAP;
    return { minute: at, price: snaps ? closest : Math.max(low, Math.min(high, price)) };
  };
  const move = (event: PointerEvent<SVGSVGElement>) => {
    const spot = spotAt(event, onOver(event));
    setPointed(spot.price);
    const from = start.current;
    if (!from) return;
    from.moved ||= Math.hypot(event.clientX - from.x, event.clientY - from.y) > DRAG;
    if (from.moved) setMeasured([from.at, spot]);
  };
  const press = (event: PointerEvent<SVGSVGElement>) => {
    if (event.button !== 0) return;
    event.currentTarget.setPointerCapture(event.pointerId);
    const at = spotAt(event, onOver(event));
    start.current = { x: event.clientX, y: event.clientY, at, moved: false };
  };
  const release = (event: PointerEvent<SVGSVGElement>) => {
    if (start.current && !start.current.moved) {
      setMeasured(null);
      onPick(event);
    }
    start.current = null;
  };

  const pill = (value: number, kind: string) => (
    <g className="pill" data-kind={kind}>
      <rect x={0} y={y(value) - 10} width={LEFT - 3} height={20} rx={4} />
      <text x={LEFT - 8} y={y(value) + 4} textAnchor="end">
        {value.toLocaleString("en-IN", { maximumFractionDigits: value < 10_000 ? 2 : 0 })}
      </text>
    </g>
  );
  const extreme = (item: Candle | null, up: boolean) => {
    if (!item) return null;
    const [place] = placed(item);
    const side = place < LEFT + 60 ? "start" : anchor(place, width, 70);
    return (
      <text className="note" x={place} y={up ? y(item.high) - 7 : y(item.low) + 16} textAnchor={side}>
        {up ? "High" : "Low"} {exact(up ? item.high : item.low)}
      </text>
    );
  };
  // From the earlier to the later, whichever way the pointer went.
  const [a, b] = [...(measured ?? [])].sort((one, other) => one.minute - other.minute);
  const label = asLine ? "every minute" : `${step}-minute candles`;
  return (
    <figure className="chart price-chart">
      <div className="price-now">
        <span className="strong">Price</span>
        {newest && opening !== undefined && (
          <>
            <span className="latest">{exact(newest.close)}</span>
            <span>
              <span className={tone(opening, newest.close)}>{change(opening, newest.close)}</span> since{" "}
              {clockOf(all[0]?.from ?? 0)}
            </span>
            {day.before !== null && day.before_day && (
              <span>
                <span className={tone(day.before, newest.close)}>{change(day.before, newest.close)}</span>{" "}
                since the last price of {formatDate(day.before_day)}
              </span>
            )}
            <span>
              High <span className="value">{exact(most)}</span>
            </span>
            <span>
              Low <span className="value">{exact(least)}</span>
            </span>
            <span>
              Range <span className="value">{exact(most - least)}</span> (
              {((most / least - 1) * 100).toFixed(2)}%)
            </span>
          </>
        )}
      </div>
      <div className="legend readout">
        {chosen ? (
          <>
            <span className="strong">
              {asLine ? clockOf(chosen.from) : `${clockOf(chosen.from)}–${clockOf(chosen.to)}`}
            </span>
            {(["open", "high", "low", "close"] as const).map((name) => (
              <span key={name}>
                {name[0]?.toUpperCase() + name.slice(1)} <span className="value">{exact(chosen[name])}</span>
              </span>
            ))}
            <span className={tone(chosen.open, chosen.close)}>{change(chosen.open, chosen.close)}</span>
          </>
        ) : (
          <span>{clockOf(Math.round(minute))}, no price in this minute</span>
        )}
      </div>
      <div className="plot">
        <svg
          viewBox={`0 0 ${width} ${height}`}
          role="img"
          aria-label={`Price through the day, ${label}. The arrow keys move the time.`}
          tabIndex={0}
          onPointerMove={move}
          onPointerDown={press}
          onPointerUp={release}
          onPointerCancel={() => {
            start.current = null;
            setMeasured(null);
          }}
          onPointerLeave={() => {
            onOver(null);
            setPointed(null);
          }}
          onKeyDown={(event) => (event.key === "Escape" ? setMeasured(null) : onKey(event))}
        >
          {chosen && !asLine && (
            <rect
              className="slot"
              data-chosen
              x={x(Math.max(chosen.from, first))}
              y={TOP}
              width={Math.max(0, x(Math.min(chosen.to, last)) - x(Math.max(chosen.from, first)))}
              height={height - TOP - bottom}
            />
          )}
          {steps.map((value) => (
            <g key={value}>
              <line className="gridline" x1={LEFT} x2={width - RIGHT} y1={y(value)} y2={y(value)} />
              <text x={LEFT - 8} y={y(value) + 4} textAnchor="end">
                {axis(value)}
              </text>
            </g>
          ))}
          {hours.map((hour) => (
            <text key={hour} x={x(hour)} y={height - 6} textAnchor={anchor(x(hour), width)}>
              {clockOf(hour)}
            </text>
          ))}
          {before !== null && day.before_day && (
            <>
              <line className="baseline start" x1={LEFT} x2={width - RIGHT} y1={y(before)} y2={y(before)} />
              <text className="note" x={width - RIGHT} y={y(before) - 6} textAnchor="end">
                Last price of {formatDate(day.before_day)}
              </text>
            </>
          )}
          {mark !== null && mark >= first && mark <= last && (
            <line className="signal-line" x1={x(mark)} x2={x(mark)} y1={TOP} y2={height - bottom} />
          )}
          <path className="wick gains" d={drawn.up[0]} />
          <path className="wick losses" d={drawn.down[0]} />
          <path className="body gains" d={drawn.up[1]} />
          <path className="body losses" d={drawn.down[1]} />
          {asLine && <path className="price-line" d={line} />}
          {extreme(highest, true)}
          {extreme(lowest, false)}
          {newest && newest.from < last && newest.to > first && (
            <>
              <line
                className="latest-line"
                x1={LEFT}
                x2={width - RIGHT}
                y1={y(newest.close)}
                y2={y(newest.close)}
              />
              {pill(newest.close, tone(opening ?? newest.close, newest.close))}
            </>
          )}
          {minute >= first && minute <= last && (
            <line className="cross" x1={x(minute)} x2={x(minute)} y1={TOP} y2={height - bottom} />
          )}
          {pointed !== null && (
            <>
              <line className="cross" x1={LEFT} x2={width - RIGHT} y1={y(pointed)} y2={y(pointed)} />
              {pill(pointed, "pointer")}
            </>
          )}
          {a && b && (
            <g className="measure" data-tone={tone(a.price, b.price)}>
              <rect
                x={Math.min(x(a.minute), x(b.minute))}
                y={Math.min(y(a.price), y(b.price))}
                width={Math.abs(x(a.minute) - x(b.minute))}
                height={Math.abs(y(a.price) - y(b.price))}
              />
              <line x1={x(a.minute)} x2={x(b.minute)} y1={y(a.price)} y2={y(a.price)} />
              <line x1={x(a.minute)} x2={x(b.minute)} y1={y(b.price)} y2={y(b.price)} />
              <circle cx={x(a.minute)} cy={y(a.price)} r={4} />
              <circle cx={x(b.minute)} cy={y(b.price)} r={4} />
            </g>
          )}
        </svg>
        {a && b && (
          <div
            className="tip"
            role="status"
            style={{
              top: `${Math.max(2, Math.min(78, (y(b.price) / height) * 100 - 8))}%`,
              ...(x(b.minute) > width / 2
                ? { right: `${((width - x(b.minute)) / width) * 100 + 1.5}%` }
                : { left: `${(x(b.minute) / width) * 100 + 1.5}%` }),
            }}
          >
            <div className={`strong ${tone(a.price, b.price)}`}>{change(a.price, b.price)}</div>
            <div className="small">
              {exact(a.price)} to {exact(b.price)}
            </div>
            <div className="muted small">
              {clockOf(a.minute)} to {clockOf(b.minute)}, {lasting(Math.abs(b.minute - a.minute))}
            </div>
          </div>
        )}
      </div>
    </figure>
  );
}
