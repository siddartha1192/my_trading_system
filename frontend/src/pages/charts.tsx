import { type KeyboardEvent, type PointerEvent, useEffect, useId, useRef, useState } from "react";

const LEFT = 64;
const RIGHT = 12;
const TOP = 10;
const BOTTOM = 26;

export interface Point {
  at: number; // milliseconds
  value: number;
}

/** Something that happened at a point: an arrow up for a purchase, down for a sale. */
export interface Mark extends Point {
  up: boolean;
}

/** Round steps that people can read: 1, 2 or 5 times a power of ten. */
export function ticks(low: number, high: number, count: number) {
  const rough = (high - low || 1) / count;
  const power = 10 ** Math.floor(Math.log10(rough));
  const step = [1, 2, 5, 10].map((n) => n * power).find((n) => n >= rough) ?? rough;
  const found = [];
  for (let value = Math.ceil(low / step) * step; value <= high + step / 1e6; value += step)
    found.push(Number(value.toPrecision(12)));
  return found;
}

function dateTicks(first: number, last: number, most: number) {
  const days = (last - first) / 86_400_000;
  if (days < 1) {
    const steps = Math.max(1, Math.min(most, Math.floor(days * 1440)));
    return Array.from({ length: steps + 1 }, (_, n) => {
      const at = first + ((last - first) * n) / steps;
      const text = new Date(at).toLocaleTimeString("en-IN", {
        hour: "2-digit",
        minute: "2-digit",
        hour12: false,
        timeZone: "Asia/Kolkata",
      });
      return { at, text };
    });
  }
  const options: Intl.DateTimeFormatOptions =
    days > 300 ? { month: "short", year: "2-digit" } : { day: "numeric", month: "short" };
  const count = Math.min(most, Math.max(1, Math.floor(days)));
  return Array.from({ length: count + 1 }, (_, n) => {
    const at = first + ((last - first) * n) / count;
    return {
      at,
      text: new Date(at).toLocaleDateString("en-IN", { ...options, timeZone: "Asia/Kolkata" }),
    };
  });
}

/** One value over time. `baseline` draws a line to compare with, and `fill` shades to it. */
export function LineChart({
  label,
  points,
  baseline,
  marks = [],
  caption,
  fill = false,
  height,
  axis,
  describe,
}: {
  label: string;
  points: Point[];
  baseline?: { value: number; text: string };
  marks?: Mark[];
  caption?: string;
  fill?: boolean;
  height: number;
  axis: (value: number) => string;
  describe: (index: number) => { title: string; lines: string[] };
}) {
  const [chosen, setChosen] = useState<number | null>(null);
  const svg = useRef<SVGSVGElement>(null);
  const hint = useId();
  // Drawn at its real width, so that the text stays readable on a phone.
  const [width, setWidth] = useState(1000);
  useEffect(() => {
    if (!svg.current) return;
    const watch = new ResizeObserver(([entry]) => {
      if (entry) setWidth(Math.max(240, Math.round(entry.contentRect.width)));
    });
    watch.observe(svg.current);
    return () => watch.disconnect();
  }, []);
  const first = points[0];
  const last = points[points.length - 1];
  if (!first || !last) return null;

  const start = baseline?.value ?? first.value;
  const values = [...points, ...marks].map((point) => point.value).concat(start);
  const least = Math.min(...values);
  const most = Math.max(...values);
  const spare = (most - least || Math.abs(most) || 1) * 0.06;
  const low = fill && start === least ? least : least - spare;
  const high = fill && start === most ? most : most + spare;
  const span = last.at - first.at || 1;
  const x = (at: number) => LEFT + ((at - first.at) / span) * (width - LEFT - RIGHT);
  const y = (value: number) => TOP + ((high - value) / (high - low)) * (height - TOP - BOTTOM);
  const line = points.map(
    (p, n) => `${n ? "L" : "M"}${x(p.at).toFixed(1)} ${y(p.value).toFixed(1)}`,
  );
  const zero = y(start);

  const move = (event: PointerEvent) => {
    const box = svg.current?.getBoundingClientRect();
    if (!box) return;
    const at =
      first.at +
      (((event.clientX - box.left) / box.width) * width - LEFT) * (span / (width - LEFT - RIGHT));
    let from = 0;
    let to = points.length - 1;
    while (to - from > 1) {
      const middle = (from + to) >> 1;
      if ((points[middle]?.at ?? 0) <= at) from = middle;
      else to = middle;
    }
    setChosen(at - (points[from]?.at ?? 0) < (points[to]?.at ?? 0) - at ? from : to);
  };
  const press = (event: KeyboardEvent) => {
    const steps: Record<string, number> = {
      ArrowLeft: -1,
      ArrowRight: 1,
      PageUp: -20,
      PageDown: 20,
    };
    const step = steps[event.key];
    if (step === undefined) return;
    event.preventDefault();
    const now = chosen ?? (step > 0 ? -1 : points.length);
    setChosen(Math.max(0, Math.min(points.length - 1, now + step)));
  };
  const point = chosen === null ? undefined : points[chosen];
  const told = chosen === null || !point ? undefined : describe(chosen);
  return (
    <figure className="chart">
      <svg
        ref={svg}
        viewBox={`0 0 ${width} ${height}`}
        role="img"
        aria-label={label}
        aria-describedby={hint}
        tabIndex={0}
        onPointerMove={move}
        onPointerLeave={() => setChosen(null)}
        onKeyDown={press}
        onBlur={() => setChosen(null)}
      >
        {ticks(low, high, height > 200 ? 5 : 3).map((value) => (
          <g key={value}>
            <line className="gridline" x1={LEFT} x2={width - RIGHT} y1={y(value)} y2={y(value)} />
            <text x={LEFT - 8} y={y(value) + 4} textAnchor="end">
              {axis(value)}
            </text>
          </g>
        ))}
        {dateTicks(first.at, last.at, Math.max(2, Math.min(6, Math.floor(width / 110)))).map(
          (tick, index, all) => (
            <text
              key={tick.at}
              x={x(tick.at)}
              y={height - 6}
              textAnchor={index === 0 ? "start" : index === all.length - 1 ? "end" : "middle"}
            >
              {tick.text}
            </text>
          ),
        )}
        {fill && (
          <path
            className="wash"
            d={`${line.join("")}L${x(last.at).toFixed(1)} ${zero}L${x(first.at)} ${zero}Z`}
          />
        )}
        {baseline && (
          <line
            className={fill ? "baseline" : "baseline start"}
            x1={LEFT}
            x2={width - RIGHT}
            y1={zero}
            y2={zero}
          />
        )}
        <path className="line" d={line.join("")} />
        {marks.map((mark, index) => {
          // The tip of the arrow is at the price.
          const [left, top, way] = [x(mark.at), y(mark.value), mark.up ? 1 : -1];
          return (
            <path
              key={index}
              className="mark"
              d={`M${left} ${top}l6 ${11 * way}h-12Z`}
              data-up={mark.up}
            />
          );
        })}
        {point && (
          <>
            <line
              className="cross"
              x1={x(point.at)}
              x2={x(point.at)}
              y1={TOP}
              y2={height - BOTTOM}
            />
            <circle className="dot" cx={x(point.at)} cy={y(point.value)} r={5} />
          </>
        )}
      </svg>
      {point && told && (
        <div
          className="tip"
          style={
            x(point.at) > width / 2
              ? { right: `${((width - x(point.at)) / width) * 100 + 1.5}%` }
              : { left: `${(x(point.at) / width) * 100 + 1.5}%` }
          }
        >
          {told.lines.map((text, index) => (
            <div key={text} className={index ? "small" : "strong"}>
              {text}
            </div>
          ))}
          <div className="muted small">{told.title}</div>
        </div>
      )}
      <figcaption id={hint} className="muted small">
        {caption ?? baseline?.text}
      </figcaption>
      <div className="unseen" aria-live="polite">
        {told && `${told.title}: ${told.lines.join(", ")}`}
      </div>
    </figure>
  );
}

/** A bar to the left or right of the middle, for tables of gains and losses. */
export function GainBar({ value, most }: { value: number; most: number }) {
  const width = most ? (Math.abs(value) / most) * 50 : 0;
  return (
    <div className="gainbar" aria-hidden="true">
      <span
        className={value < 0 ? "loss" : "gain"}
        style={
          value < 0 ? { right: "50%", width: `${width}%` } : { left: "50%", width: `${width}%` }
        }
      />
    </div>
  );
}
