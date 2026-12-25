import { type KeyboardEvent, type PointerEvent, useEffect, useId, useRef, useState } from "react";

import type { OiCandles } from "../api";
import { ticks } from "./charts";
import { PricePanel, stepFor } from "./PriceChart";

export const LEFT = 64;
export const RIGHT = 14;
export const TOP = 12;
export const BOTTOM = 24;

type Values = (number | null)[];

export interface Series {
  name: string;
  color: string;
  values: Values;
  dashed?: boolean;
}

export interface Panel {
  title: string;
  series: Series[];
  height: number;
  show: (value: number) => string;
  /** Lines to compare with, such as zero */
  lines?: number[];
}

/** The price as candles, above the other charts. */
export interface PriceView {
  day: OiCandles;
  step: number | null; // minutes in a candle. null: as many as there is room for
  asLine: boolean;
}

export const clockOf = (minute: number) =>
  `${String(Math.floor(minute / 60)).padStart(2, "0")}:${String(minute % 60).padStart(2, "0")}`;

/** Open interest and other large numbers: "1.2Cr", "45.3L". */
export const compact = (value: number) =>
  Math.abs(value) >= 1e10 // "2,000Cr" instead of "2KCr"
    ? `${Math.round(value / 1e7).toLocaleString("en-IN")}Cr`
    : value.toLocaleString("en-IN", {
        notation: "compact",
        maximumFractionDigits: Math.abs(value) < 100 ? 2 : 1,
      });
export const signed = (value: number) => (value > 0 ? "+" : "") + compact(value);

/** The drawing's real width, so that the text stays readable on a phone. */
function useWidth<T extends Element>() {
  const element = useRef<T>(null);
  const [width, setWidth] = useState(800);
  useEffect(() => {
    if (!element.current) return;
    const watch = new ResizeObserver(([entry]) => {
      if (entry) setWidth(Math.max(260, Math.round(entry.contentRect.width)));
    });
    watch.observe(element.current);
    return () => watch.disconnect();
  }, []);
  return { element, width };
}

/** Several charts under each other with one time axis. Each has a scale of its own, because
 * prices and open interest on one chart would look related wherever the lines happen to cross. */
export function Panels({
  minutes,
  panels,
  at,
  mark,
  onAt,
  price,
  shown,
}: {
  minutes: number[];
  panels: Panel[];
  price?: PriceView;
  shown?: [number, number]; // the first and the last minute. Without it, all
  at: number; // the chosen moment
  mark: number | null; // where the signal came
  onAt: (index: number) => void;
}) {
  const { element, width } = useWidth<HTMLDivElement>();
  const [over, setOver] = useState<number | null>(null); // the minute under the pointer
  const first = shown?.[0] ?? minutes[0] ?? 0;
  const last = Math.max(shown?.[1] ?? minutes[minutes.length - 1] ?? 1, first + 1);
  const x = (minute: number) => LEFT + ((minute - first) / (last - first)) * (width - LEFT - RIGHT);
  const rowAt = (wanted: number) =>
    minutes.reduce(
      (best, item, n) =>
        Math.abs(item - wanted) < Math.abs((minutes[best] ?? 0) - wanted) ? n : best,
      0,
    );
  // What lies outside is left out, so that each chart uses its height for what is shown.
  const rows = minutes.map((_, n) => n).filter((n) => within(minutes[n] ?? 0, first, last));
  const latest = rows[rows.length - 1] ?? 0;
  // If the chosen moment is not on the charts, they tell the last one that is.
  const seen = over !== null ? rowAt(over) : rows.includes(at) ? at : latest;
  const minute = over ?? minutes[seen] ?? first;
  const pick = <T,>(values: T[]) => rows.map((n) => values[n] as T);

  const minuteAt = (event: PointerEvent<SVGSVGElement>) => {
    const box = event.currentTarget.getBoundingClientRect();
    const place = ((event.clientX - box.left) / box.width) * width;
    const wanted = first + ((place - LEFT) / (width - LEFT - RIGHT)) * (last - first);
    return Math.max(first, Math.min(last, Math.floor(wanted)));
  };
  const press = (event: KeyboardEvent) => {
    const step = { ArrowLeft: -1, ArrowRight: 1, PageUp: -20, PageDown: 20 }[event.key];
    if (step === undefined) return;
    event.preventDefault();
    onAt(Math.max(0, Math.min(minutes.length - 1, at + step)));
  };
  const step = [30, 60, 120, 180, 240].find((n) => (last - first) / n <= width / 80) ?? 360;
  const hours: number[] = [];
  for (let n = Math.ceil(first / step) * step; n <= last; n += step) hours.push(n);

  return (
    <div className="panels" ref={element}>
      {price && (
        <PricePanel
          key={price.day.day}
          day={price.day}
          step={price.asLine ? 1 : (price.step ?? stepFor(width, last - first))}
          asLine={price.asLine}
          width={width}
          span={[first, last]}
          x={x}
          hours={hours}
          minute={minute}
          mark={mark}
          onOver={(event) => {
            const found = event && minuteAt(event);
            setOver(found);
            return found ?? minute;
          }}
          onPick={(event) => onAt(rowAt(minuteAt(event)))}
          onKey={press}
        />
      )}
      {panels.map((panel, index) => (
        <OnePanel
          key={panel.title}
          panel={{
            ...panel,
            series: panel.series.map((item) => ({ ...item, values: pick(item.values) })),
          }}
          minutes={pick(minutes)}
          width={width}
          x={x}
          hours={index === panels.length - 1 ? hours : []}
          seen={rows.indexOf(seen)}
          minute={within(minute, first, last) ? minute : null}
          mark={mark !== null && within(mark, first, last) ? mark : null}
          onMove={(event) => setOver(minuteAt(event))}
          onLeave={() => setOver(null)}
          onPick={(event) => onAt(rowAt(minuteAt(event)))}
          onKey={press}
        />
      ))}
    </div>
  );
}

/** Text near an edge goes inwards, so that it is not cut off. */
export const anchor = (place: number, width: number, half = 20) =>
  place < LEFT + half - 20 ? "start" : place > width - RIGHT - half + 12 ? "end" : "middle";

const within = (value: number, first: number, last: number) => value >= first && value <= last;

function OnePanel({
  panel,
  minutes,
  width,
  x,
  hours,
  seen,
  minute,
  mark,
  onMove,
  onLeave,
  onPick,
  onKey,
}: {
  panel: Panel;
  minutes: number[];
  width: number;
  x: (minute: number) => number;
  hours: number[];
  seen: number;
  minute: number | null;
  mark: number | null;
  onMove: (event: PointerEvent<SVGSVGElement>) => void;
  onLeave: () => void;
  onPick: (event: PointerEvent<SVGSVGElement>) => void;
  onKey: (event: KeyboardEvent) => void;
}) {
  const { series, show, lines = [] } = panel;
  const bottom = hours.length ? BOTTOM : 8;
  const height = panel.height + bottom;
  const known = series.flatMap((item) => item.values.filter((value) => value !== null));
  const all = [...known, ...lines];
  const least = all.length ? Math.min(...all) : 0;
  const most = all.length ? Math.max(...all) : 1;
  const spare = (most - least || Math.abs(most) || 1) * 0.06;
  const low = least - spare;
  const high = most + spare;
  const y = (value: number) => TOP + ((high - value) / (high - low)) * (height - TOP - bottom);
  const path = (values: Values) => {
    let open = false;
    return values
      .map((value, n) => {
        if (value === null) {
          open = false;
          return "";
        }
        const part = `${open ? "L" : "M"}${x(minutes[n] ?? 0).toFixed(1)} ${y(value).toFixed(1)}`;
        open = true;
        return part;
      })
      .join("");
  };
  return (
    <figure className="chart">
      <div className="legend">
        <span className="strong">{panel.title}</span>
        {series.map((item) => {
          const value = item.values[seen];
          return (
            <span key={item.name}>
              <svg viewBox="0 0 24 10" aria-hidden="true">
                <path
                  d="M0 5H24"
                  stroke={item.color}
                  strokeWidth={3}
                  strokeDasharray={item.dashed ? "6 4" : undefined}
                />
              </svg>
              {item.name}{" "}
              <span className="value">
                {value === null || value === undefined ? "–" : show(value)}
              </span>
            </span>
          );
        })}
      </div>
      <svg
        viewBox={`0 0 ${width} ${height}`}
        role="img"
        aria-label={`${panel.title} through the day. The arrow keys move the time.`}
        tabIndex={0}
        onPointerMove={onMove}
        onPointerLeave={onLeave}
        onPointerDown={onPick}
        onKeyDown={onKey}
      >
        {ticks(low, high, Math.max(2, Math.round(panel.height / 45))).map((value) => (
          <g key={value}>
            <line className="gridline" x1={LEFT} x2={width - RIGHT} y1={y(value)} y2={y(value)} />
            <text x={LEFT - 8} y={y(value) + 4} textAnchor="end">
              {show(value)}
            </text>
          </g>
        ))}
        {lines.map((value) => (
          <line
            key={value}
            className={value ? "baseline start" : "baseline"}
            x1={LEFT}
            x2={width - RIGHT}
            y1={y(value)}
            y2={y(value)}
          />
        ))}
        {hours.map((hour) => (
          <text key={hour} x={x(hour)} y={height - 6} textAnchor={anchor(x(hour), width)}>
            {clockOf(hour)}
          </text>
        ))}
        {mark !== null && (
          <line className="signal-line" x1={x(mark)} x2={x(mark)} y1={TOP} y2={height - bottom} />
        )}
        {minute !== null && (
          <line className="cross" x1={x(minute)} x2={x(minute)} y1={TOP} y2={height - bottom} />
        )}
        {series.map((item) => (
          <path
            key={item.name}
            d={path(item.values)}
            fill="none"
            stroke={item.color}
            strokeWidth={2}
            strokeLinejoin="round"
            strokeDasharray={item.dashed ? "6 4" : undefined}
          />
        ))}
        {series.map((item) => {
          const value = item.values[seen];
          return value === null || value === undefined ? null : (
            <circle
              key={item.name}
              cx={x(minutes[seen] ?? 0)}
              cy={y(value)}
              r={4.5}
              fill={item.color}
              stroke="var(--surface)"
              strokeWidth={2}
            />
          );
        })}
      </svg>
    </figure>
  );
}

export interface Bars {
  name: string;
  color: string;
  values: Values;
}

/** One or two bars for each strike, up for more and down for less. */
export function StrikeBars({
  label,
  strikes,
  bars,
  spot,
  note,
  show,
}: {
  label: string;
  strikes: number[];
  bars: Bars[];
  spot: number;
  note: string;
  show: (value: number) => string;
}) {
  const { element, width } = useWidth<HTMLElement>();
  const [chosen, setChosen] = useState<number | null>(null);
  const hint = useId();
  const height = 330;
  const all = bars.flatMap((item) => item.values.map((value) => value ?? 0));
  const most = Math.max(0, ...all) || (Math.min(0, ...all) ? 0 : 1);
  const least = Math.min(0, ...all);
  const spare = (most - least) * 0.04;
  const high = most + (most ? spare : 0);
  const low = least - (least ? spare : 0);
  const top = 30;
  const y = (value: number) => top + ((high - value) / (high - low)) * (height - top - BOTTOM);
  const slot = (width - LEFT - RIGHT) / Math.max(strikes.length, 1);
  const thick = Math.max(2, Math.min(18, (slot - 5) / bars.length));
  const every = Math.max(1, Math.ceil(58 / slot));
  // Where the price is between two strikes
  const above = strikes.findIndex((strike) => strike > spot);
  const next = strikes[above];
  const before = strikes[above - 1];
  const place =
    next !== undefined && before !== undefined
      ? LEFT + slot * (above - 0.5 + (spot - before) / (next - before))
      : null;
  const strike = chosen === null ? undefined : strikes[chosen];
  return (
    <figure className="chart" ref={element}>
      <div className="legend">
        {bars.map((item) => (
          <span key={item.name}>
            <svg viewBox="0 0 24 10" aria-hidden="true">
              <rect fill={item.color} width={24} height={10} rx={2} />
            </svg>
            {item.name}
          </span>
        ))}
      </div>
      <svg
        viewBox={`0 0 ${width} ${height}`}
        role="img"
        aria-label={`${label} by strike. The table has the same figures.`}
        aria-describedby={hint}
        onPointerLeave={() => setChosen(null)}
      >
        {ticks(low, high, 5).map((value) => (
          <g key={value}>
            <line className="gridline" x1={LEFT} x2={width - RIGHT} y1={y(value)} y2={y(value)} />
            <text x={LEFT - 8} y={y(value) + 4} textAnchor="end">
              {show(value)}
            </text>
          </g>
        ))}
        {strikes.map((item, n) => {
          const middle = LEFT + slot * (n + 0.5);
          return (
            <g key={item} onPointerEnter={() => setChosen(n)}>
              <rect
                x={middle - slot / 2}
                y={top}
                width={slot}
                height={height - top - BOTTOM}
                className="slot"
                data-chosen={chosen === n || undefined}
              />
              {bars.map((bar, side) => {
                const value = bar.values[n] ?? 0;
                const start = middle - (thick * bars.length + (bars.length - 1) * 2) / 2;
                return (
                  <rect
                    key={bar.name}
                    fill={bar.color}
                    x={start + side * (thick + 2)}
                    y={Math.min(y(value), y(0))}
                    width={thick}
                    height={Math.abs(y(value) - y(0))}
                    rx={Math.min(3, thick / 2)}
                  />
                );
              })}
              {n % every === 0 && (
                <text x={middle} y={height - 6} textAnchor="middle">
                  {item.toLocaleString("en-IN")}
                </text>
              )}
            </g>
          );
        })}
        <line className="baseline" x1={LEFT} x2={width - RIGHT} y1={y(0)} y2={y(0)} />
        {place !== null && (
          <>
            <line className="cross" x1={place} x2={place} y1={top - 6} y2={height - BOTTOM} />
            <text x={place} y={top - 12} textAnchor="middle">
              Price {spot.toLocaleString("en-IN", { maximumFractionDigits: 0 })}
            </text>
          </>
        )}
      </svg>
      {strike !== undefined && chosen !== null && (
        <div
          className="tip"
          style={
            chosen > strikes.length / 2 ? { left: "5rem", top: "4rem" } : { right: "1rem", top: "4rem" }
          }
        >
          <div className="strong">{strike.toLocaleString("en-IN")}</div>
          {bars.map((bar) => (
            <div key={bar.name} className="small">
              {bar.name} {show(bar.values[chosen] ?? 0)}
            </div>
          ))}
        </div>
      )}
      <figcaption id={hint} className="muted small">
        {note}
      </figcaption>
    </figure>
  );
}
