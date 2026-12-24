import { keepPreviousData, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { type FormEvent, useDeferredValue, useState } from "react";
import { Link, useNavigate } from "react-router";

import {
  api,
  type Instrument,
  type InputValues,
  type LabInput,
  type LabMarket,
  type LabRunRow,
  type LabSearch,
  type LabSettings,
  type LabVersion,
  type Market,
} from "../api";
import { todayInIndia } from "../format";

export interface Symbol {
  id: number;
  name: string;
  kind: "share" | "index" | "crypto";
}

const TIMEFRAMES = [
  ["3m", "3 minutes"],
  ["5m", "5 minutes"],
  ["15m", "15 minutes"],
  ["30m", "30 minutes"],
  ["1h", "1 hour"],
  ["2h", "2 hours"],
  ["4h", "4 hours"],
  ["1d", "1 day"],
] as const;
const COMMON = {
  india: ["Nifty", "Bank Nifty", "Reliance", "HDFC Bank", "SBIN", "TCS"],
  crypto: ["BTCUSD", "ETHUSD"],
};
const METHODS = [
  ["auto", "Automatic: several methods together"],
  ["bayes", "Bayesian (Optuna)"],
  ["genetic", "Genetic (Optuna)"],
  ["evolution", "Differential evolution (SciPy)"],
  ["random", "Random"],
  ["grid", "Every combination"],
] as const;
const GOALS = [
  ["balanced", "Profit for the risk taken"],
  ["net", "Highest profit"],
  ["sharpe", "Steadiest days (Sharpe ratio)"],
  ["profit_factor", "Gains against losses (profit factor)"],
] as const;

export const minutesOf = (clock: string) => {
  const [hour = 0, minute = 0] = clock.split(":").map(Number);
  return hour * 60 + minute;
};
export const clockOf = (minutes: number) =>
  `${String(Math.floor(minutes / 60)).padStart(2, "0")}:${String(minutes % 60).padStart(2, "0")}`;

const daysAgo = (days: number) => {
  const day = new Date(`${todayInIndia()}T00:00:00Z`);
  day.setUTCDate(day.getUTCDate() - days);
  return day.toISOString().slice(0, 10);
};

export const defaultsOf = (inputs: LabInput[]): InputValues =>
  Object.fromEntries(inputs.map((input) => [input.name, input.default]));

/** Keep the values that the inputs still allow. */
const keep = (inputs: LabInput[], values: InputValues | undefined): InputValues =>
  Object.fromEntries(
    inputs.map((input) => {
      const value = values?.[input.name];
      const fits =
        input.type === "bool"
          ? typeof value === "boolean"
          : input.type === "choice"
            ? input.options.includes(String(value))
            : typeof value === "number" && value >= input.min && value <= input.max;
      return [input.name, fits && value !== undefined ? value : input.default];
    }),
  );

interface RangeText {
  on: boolean;
  min: string;
  max: string;
  step: string;
}

const symbolOf = (run: LabRunRow | undefined): Symbol | null =>
  run
    ? {
        id: run.settings.instrument_id,
        name: run.symbol,
        kind:
          run.settings.trade_as === "perpetual"
            ? "crypto"
            : run.settings.trade_as === "shares"
              ? "share"
              : "index",
      }
    : null;

/** What to test on, the inputs, and the two buttons: test, or look for better inputs. */
export function LabForm({ version, last }: { version: LabVersion; last: LabRunRow | undefined }) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const before = last?.settings;
  const [symbol, setSymbol] = useState(() => symbolOf(last));
  const [timeframe, setTimeframe] = useState(before?.timeframe ?? "15m");
  const [tradeAs, setTradeAs] = useState<LabSettings["trade_as"]>(before?.trade_as ?? "shares");
  const [sizeBy, setSizeBy] = useState<LabSettings["size_by"]>(before?.size_by ?? "capital");
  const [direction, setDirection] = useState<LabSettings["direction"]>(before?.direction ?? "both");
  const fyers = useQuery({ queryKey: ["fyers"], queryFn: api.fyers });
  const [values, setValues] = useState(() => keep(version.inputs, before?.values));
  const [ranges, setRanges] = useState<Record<string, RangeText>>(() =>
    Object.fromEntries(
      version.inputs.map((input) => {
        const was = before?.ranges?.[input.name];
        const numbers =
          input.type === "int" || input.type === "float"
            ? {
                min: String(was?.min ?? input.min),
                max: String(was?.max ?? input.max),
                step: String(was?.step ?? input.step),
              }
            : { min: "", max: "", step: "" };
        return [input.name, { on: before?.ranges ? was !== undefined : true, ...numbers }];
      }),
    ),
  );
  const [searching, setSearching] = useState(false);

  const start = useMutation({
    mutationFn: ({ kind, body }: { kind: "test" | "search"; body: LabSettings }) =>
      api.startLab(version.id, kind, body),
    onSuccess: async ({ id }) => {
      await navigate(`/lab/runs/${id}`);
      await queryClient.invalidateQueries({ queryKey: ["lab"] });
    },
  });
  const crypto = symbol?.kind === "crypto";
  const loggedOut = symbol && !crypto && fyers.isSuccess && !fyers.data.connected_until;
  const trade = (as: LabSettings["trade_as"]) => {
    setTradeAs(as);
    // One lot is often worth more than the capital, because a future only needs a margin.
    setSizeBy(as === "futures" ? "lots" : "capital");
  };
  const choose = (next: Symbol | null) => {
    setSymbol(next);
    if (!next) return;
    trade(({ crypto: "perpetual", index: "futures", share: "shares" } as const)[next.kind]);
  };
  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!symbol) return;
    const form = new FormData(event.currentTarget);
    const close = String(form.get("close_at") ?? "");
    const settings: LabSettings = {
      instrument_id: symbol.id,
      timeframe,
      values,
      // Shares cannot be sold before they are bought.
      direction: tradeAs === "shares" ? "long" : direction,
      trade_as: tradeAs,
      close_at: close && timeframe !== "1d" ? minutesOf(close) : null,
      first: String(form.get("first")),
      last: String(form.get("last")),
      capital: Number(form.get("capital")),
      size_by: sizeBy,
      size: Number(form.get("size")),
      slippage_pct: Number(form.get("slippage_pct")),
    };
    if (!searching) {
      start.mutate({ kind: "test", body: settings });
      return;
    }
    const search: LabSearch = {
      ranges: Object.fromEntries(
        version.inputs
          .filter((input) => ranges[input.name]?.on)
          .map((input) => {
            const range = ranges[input.name];
            if (!range || input.type === "bool" || input.type === "choice") return [input.name, {}];
            return [
              input.name,
              { min: Number(range.min), max: Number(range.max), step: Number(range.step) },
            ];
          }),
      ),
      method: String(form.get("method")),
      goal: String(form.get("goal")),
      tries: Number(form.get("tries")),
    };
    start.mutate({ kind: "search", body: { ...settings, ...search } });
  };
  const nothingToSearch = searching && !version.inputs.some((input) => ranges[input.name]?.on);
  return (
    <form onSubmit={submit}>
      <SymbolPicker chosen={symbol} onChoose={choose} />
      <div className="fields">
        <label>
          Bars
          <select value={timeframe} onChange={(event) => setTimeframe(event.target.value)}>
            {TIMEFRAMES.map(([key, name]) => (
              <option key={key} value={key}>
                {name}
              </option>
            ))}
          </select>
        </label>
        <label>
          From
          <input
            type="date"
            name="first"
            required
            defaultValue={before?.first ?? daysAgo(365)}
            max={todayInIndia()}
          />
        </label>
        <label>
          To
          <input
            type="date"
            name="last"
            required
            defaultValue={before?.last ?? daysAgo(1)}
            max={todayInIndia()}
          />
        </label>
        <label>
          Trades
          <select
            value={tradeAs === "shares" ? "long" : direction}
            onChange={(event) => setDirection(event.target.value as LabSettings["direction"])}
          >
            <option value="both" disabled={tradeAs === "shares"}>
              Long and short
            </option>
            <option value="long">Long only</option>
            <option value="short" disabled={tradeAs === "shares"}>
              Short only
            </option>
          </select>
        </label>
        {symbol?.kind === "share" && (
          <label>
            Trade it as
            <select
              value={tradeAs}
              onChange={(event) => trade(event.target.value as LabSettings["trade_as"])}
            >
              <option value="shares">Shares</option>
              <option value="futures">Futures</option>
            </select>
          </label>
        )}
        <label>
          Capital ({crypto ? "USD" : "INR"})
          <input
            type="number"
            name="capital"
            required
            min="1"
            step="any"
            key={`capital-${crypto}`}
            defaultValue={before?.capital ?? (crypto ? 10_000 : 500_000)}
          />
        </label>
        <label>
          Size of each trade
          <select
            value={sizeBy}
            onChange={(event) => setSizeBy(event.target.value as LabSettings["size_by"])}
          >
            <option value="capital">% of the capital</option>
            <option value="lots">{tradeAs === "shares" ? "Number of shares" : "Lots"}</option>
          </select>
        </label>
        <label>
          {sizeBy === "capital" ? "%" : "Number"}
          <input
            type="number"
            name="size"
            required
            min="0.01"
            step="any"
            key={sizeBy}
            defaultValue={before?.size_by === sizeBy ? before.size : sizeBy === "capital" ? 100 : 1}
          />
        </label>
        <label>
          Slippage per order (%)
          <input
            type="number"
            name="slippage_pct"
            required
            min="0"
            max="5"
            step="any"
            defaultValue={before?.slippage_pct ?? 0.03}
          />
        </label>
        {timeframe !== "1d" && (
          <label>
            Close daily at (IST, optional)
            <input
              type="time"
              name="close_at"
              min="09:30"
              max="15:30"
              defaultValue={before?.close_at ? clockOf(before.close_at) : ""}
            />
          </label>
        )}
      </div>

      {tradeAs === "shares" && symbol && (
        <p className="muted small">
          Shares are bought first and sold later. To trade the short side too, choose Futures if the
          share has them.
        </p>
      )}

      {version.inputs.length > 0 && (
        <>
          <div className="heading">
            <h2>Inputs</h2>
            <button
              type="button"
              className="link"
              onClick={() => setValues(defaultsOf(version.inputs))}
            >
              Reset
            </button>
          </div>
          <div className="fields">
            {version.inputs.map((input) => (
              <InputField
                key={input.name}
                input={input}
                value={values[input.name] ?? input.default}
                onChange={(value) => setValues({ ...values, [input.name]: value })}
              />
            ))}
          </div>
          <label className="check" style={{ marginBottom: "0.75rem" }}>
            <input
              type="checkbox"
              checked={searching}
              onChange={(event) => setSearching(event.target.checked)}
            />
            Find the best inputs instead of testing these
          </label>
          {searching && (
            <Ranges inputs={version.inputs} ranges={ranges} onChange={setRanges} before={before} />
          )}
        </>
      )}
      <div className="row" style={{ alignItems: "center" }}>
        <button disabled={start.isPending || !symbol || !!loggedOut || nothingToSearch}>
          {searching ? "Find the best inputs" : "Run the test"}
        </button>
        {!symbol && <span className="muted">Choose a symbol first.</span>}
        {loggedOut && (
          <span className="muted">
            Indian prices need today&apos;s Fyers login. <Link to="/market-data">Connect Fyers</Link>
          </span>
        )}
        {nothingToSearch && <span className="muted">Tick at least one input to change.</span>}
      </div>
      {start.isError && <p className="bad-text">Not started. {start.error.message}</p>}
    </form>
  );
}

/** A symbol, bars and inputs to trade on paper, when there is no test to take them from. */
export function SetupFields({
  version,
  onChange,
}: {
  version: LabVersion;
  onChange: (chosen: { symbol: string; settings: LabMarket } | null) => void;
}) {
  const [symbol, setSymbol] = useState<Symbol | null>(null);
  const [rest, setRest] = useState<Omit<LabMarket, "instrument_id">>({
    timeframe: "15m",
    values: defaultsOf(version.inputs),
    direction: "both",
    trade_as: "shares",
    close_at: null,
  });
  const update = (part: Partial<typeof rest>, on = symbol) => {
    const next = { ...rest, ...part };
    // Shares cannot be sold before they are bought, and a day's bar ends after the close.
    if (next.trade_as === "shares") next.direction = "long";
    if (next.timeframe === "1d") next.close_at = null;
    setRest(next);
    const usable = Object.values(next.values).every((value) => !Number.isNaN(value));
    onChange(on && usable ? { symbol: on.name, settings: { ...next, instrument_id: on.id } } : null);
  };
  return (
    <>
      <SymbolPicker
        chosen={symbol}
        onChoose={(next) => {
          setSymbol(next);
          const as = next
            ? ({ crypto: "perpetual", index: "futures", share: "shares" } as const)[next.kind]
            : rest.trade_as;
          update({ trade_as: as, direction: as === "shares" ? "long" : "both" }, next);
        }}
      />
      <div className="fields">
        <label>
          Bars
          <select
            value={rest.timeframe}
            onChange={(event) => update({ timeframe: event.target.value })}
          >
            {TIMEFRAMES.map(([key, name]) => (
              <option key={key} value={key}>
                {name}
              </option>
            ))}
          </select>
        </label>
        {symbol?.kind === "share" && (
          <label>
            Trade it as
            <select
              value={rest.trade_as}
              onChange={(event) =>
                update({ trade_as: event.target.value as LabMarket["trade_as"] })
              }
            >
              <option value="shares">Shares</option>
              <option value="futures">Futures</option>
            </select>
          </label>
        )}
        <label>
          Trades
          <select
            value={rest.direction}
            disabled={rest.trade_as === "shares"}
            onChange={(event) =>
              update({ direction: event.target.value as LabMarket["direction"] })
            }
          >
            <option value="both">Long and short</option>
            <option value="long">Long only</option>
            <option value="short">Short only</option>
          </select>
        </label>
        {rest.timeframe !== "1d" && (
          <label>
            Close daily at (IST, optional)
            <input
              type="time"
              min="09:30"
              max="15:30"
              value={rest.close_at === null ? "" : clockOf(rest.close_at)}
              onChange={(event) =>
                update({ close_at: event.target.value ? minutesOf(event.target.value) : null })
              }
            />
          </label>
        )}
        {version.inputs.map((input) => (
          <InputField
            key={input.name}
            input={input}
            value={rest.values[input.name] ?? input.default}
            onChange={(value) => update({ values: { ...rest.values, [input.name]: value } })}
          />
        ))}
      </div>
      {!symbol && <p className="muted small">Choose a symbol first.</p>}
    </>
  );
}

function InputField({
  input,
  value,
  onChange,
}: {
  input: LabInput;
  value: InputValues[string];
  onChange: (value: InputValues[string]) => void;
}) {
  if (input.type === "bool") {
    return (
      <label className="check">
        <input
          type="checkbox"
          checked={value === true}
          onChange={(event) => onChange(event.target.checked)}
        />
        {input.title}
      </label>
    );
  }
  if (input.type === "choice") {
    return (
      <label>
        {input.title}
        <select value={String(value)} onChange={(event) => onChange(event.target.value)}>
          {input.options.map((option) => (
            <option key={option}>{option}</option>
          ))}
        </select>
      </label>
    );
  }
  return (
    <label>
      {input.title}
      <input
        type="number"
        required
        min={input.min}
        max={input.max}
        step={input.type === "int" ? 1 : "any"}
        value={Number.isNaN(value) ? "" : String(value)}
        onChange={(event) => onChange(event.target.valueAsNumber)}
      />
    </label>
  );
}

function Ranges({
  inputs,
  ranges,
  onChange,
  before,
}: {
  inputs: LabInput[];
  ranges: Record<string, RangeText>;
  onChange: (ranges: Record<string, RangeText>) => void;
  before: Partial<LabSearch> | undefined;
}) {
  const set = (name: string, change: Partial<RangeText>) => {
    const range = ranges[name];
    if (range) onChange({ ...ranges, [name]: { ...range, ...change } });
  };
  return (
    <fieldset className="card" style={{ margin: "0 0 0.75rem", minWidth: 0 }}>
      <legend>What to try</legend>
      <div className="scroll">
        <table className="ranges">
          <thead>
            <tr>
              <th>Change</th>
              <th>From</th>
              <th>To</th>
              <th>Step</th>
            </tr>
          </thead>
          <tbody>
            {inputs.map((input) => {
              const range = ranges[input.name];
              if (!range) return null;
              const numbers = input.type === "int" || input.type === "float";
              return (
                <tr key={input.name}>
                  <td>
                    <label className="check">
                      <input
                        type="checkbox"
                        checked={range.on}
                        onChange={(event) => set(input.name, { on: event.target.checked })}
                      />
                      {input.title}
                    </label>
                  </td>
                  {numbers ? (
                    (["min", "max", "step"] as const).map((part) => (
                      <td key={part}>
                        <input
                          type="number"
                          required
                          step="any"
                          disabled={!range.on}
                          aria-label={`${input.title}, ${part}`}
                          value={range[part]}
                          onChange={(event) => set(input.name, { [part]: event.target.value })}
                        />
                      </td>
                    ))
                  ) : (
                    <td colSpan={3} className="muted">
                      Every choice
                    </td>
                  )}
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      <div className="fields">
        <label>
          Best means
          <select name="goal" defaultValue={before?.goal ?? "balanced"}>
            {GOALS.map(([key, name]) => (
              <option key={key} value={key}>
                {name}
              </option>
            ))}
          </select>
        </label>
        <label>
          Method
          <select name="method" defaultValue={before?.method ?? "auto"}>
            {METHODS.map(([key, name]) => (
              <option key={key} value={key}>
                {name}
              </option>
            ))}
          </select>
        </label>
        <label>
          Tries
          <input
            type="number"
            name="tries"
            required
            min="20"
            max="2000"
            defaultValue={before?.tries ?? 200}
          />
        </label>
      </div>
      <p className="muted small">
        It learns from the first 70% of the period and then checks its choice on the last 30%.
      </p>
    </fieldset>
  );
}

function SymbolPicker({
  chosen,
  onChoose,
}: {
  chosen: Symbol | null;
  onChoose: (symbol: Symbol | null) => void;
}) {
  const [market, setMarket] = useState<Market>("india");
  const [text, setText] = useState("");
  const query = useDeferredValue(text.trim());
  const on = query.length >= 2 && !chosen;
  const results = useQuery({
    queryKey: ["lab-symbols", market, query],
    queryFn: async (): Promise<Instrument[]> => {
      if (market === "crypto") return api.search(query, "PERP", "DELTA");
      const [indexes, shares] = await Promise.all([
        api.search(query, "INDEX"),
        api.search(query, "EQ"),
      ]);
      return [...indexes.slice(0, 3), ...shares.slice(0, 7)];
    },
    enabled: on,
    placeholderData: keepPreviousData,
  });
  if (chosen) {
    return (
      <p>
        Symbol: <strong>{chosen.name}</strong>{" "}
        <button type="button" className="link" onClick={() => onChoose(null)}>
          Change
        </button>
      </p>
    );
  }
  const kinds = { INDEX: "index", PERP: "crypto" } as const;
  return (
    <div>
      <div className="row">
        <label>
          Market
          <select value={market} onChange={(event) => setMarket(event.target.value as Market)}>
            <option value="india">India, prices from Fyers</option>
            <option value="crypto">Crypto, prices from Delta</option>
          </select>
        </label>
        <label style={{ flex: "1 1 14rem" }}>
          Symbol
          <input
            type="search"
            placeholder={market === "crypto" ? "btcusd" : "nifty, or reliance"}
            value={text}
            maxLength={60}
            onChange={(event) => setText(event.target.value)}
          />
        </label>
      </div>
      {!text && (
        <p className="muted small">
          Often used:{" "}
          {COMMON[market].map((name) => (
            <button
              key={name}
              type="button"
              className="link"
              style={{ marginRight: "0.75rem" }}
              onClick={() => setText(name)}
            >
              {name}
            </button>
          ))}
        </p>
      )}
      {results.isError && <p className="bad-text">Search failed. {results.error.message}</p>}
      {on && results.isSuccess && results.data.length === 0 && (
        <p className="muted">Nothing matches “{query}”.</p>
      )}
      {on &&
        results.data?.map((row) => (
          <div key={row.id} style={{ marginTop: "0.35rem" }}>
            <button
              type="button"
              className="link"
              onClick={() =>
                onChoose({
                  id: row.id,
                  name: row.key.split(":")[1] ?? row.key,
                  kind: kinds[row.kind as keyof typeof kinds] ?? "share",
                })
              }
            >
              {row.key.split(":").slice(0, 2).join(":")}
            </button>{" "}
            <span className="muted small">{row.kind === "INDEX" ? "Index" : row.name}</span>
          </div>
        ))}
    </div>
  );
}
