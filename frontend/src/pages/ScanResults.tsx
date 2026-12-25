import type { PastResult, ScanMatch } from "../api";
import { formatChange, formatCount, formatDate, formatTime, formatValue } from "../format";
import { Ask } from "./Copilot";

const tone = (value: number) => (value >= 0.005 ? "up" : value <= -0.005 ? "down" : undefined);

/** TradingView writes "M&M" as M_M and "BAJAJ-AUTO" as BAJAJ_AUTO. */
const chartUrl = (symbol: string) =>
  `https://in.tradingview.com/chart/?symbol=NSE:${encodeURIComponent(symbol.replace(/[&-]/g, "_"))}`;

export function Matches({
  matches,
  sortedBy,
}: {
  matches: ScanMatch[];
  sortedBy?: string | undefined;
}) {
  const dated = matches.some((match) => match.since);
  return (
    <div className="scroll">
      <table>
        <thead>
          <tr>
            <th>Share</th>
            <th className="number">Price</th>
            <th className="number">Change</th>
            {sortedBy && <th className="number">{sortedBy}</th>}
            {dated && <th>Matching since</th>}
            <th>Why it matched</th>
          </tr>
        </thead>
        <tbody>
          {matches.map((match) => (
            <tr key={match.instrument_id}>
              <td>
                <a href={chartUrl(match.symbol)} target="_blank" rel="noreferrer">
                  {match.symbol}
                </a>
                <div className="muted small">{match.name}</div>
                <Ask text={`How does ${match.symbol} look technically?`}>Explain</Ask>
              </td>
              <td className="number">{formatValue(Number(match.price), "price")}</td>
              <td className={`number ${tone(match.change ?? 0) ?? ""}`}>
                {match.change === null ? "–" : formatChange(match.change)}
              </td>
              {sortedBy && (
                <td className="number">
                  {match.score === null || match.score === undefined
                    ? "–"
                    : formatValue(match.score, "number")}
                </td>
              )}
              {dated && <td className="time">{match.since && formatTime(match.since)}</td>}
              <td className="small">
                {match.values.map((item) => (
                  <div key={item.rule}>
                    {item.rule}
                    {item.unit !== "yes/no" && (
                      <span className="muted">
                        {" "}
                        ({item.left === null ? "no data" : formatValue(item.left, item.unit)}
                        {item.right !== null && ` against ${formatValue(item.right, item.unit)}`})
                      </span>
                    )}
                  </div>
                ))}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

const percent = (value: number | null | undefined) =>
  value === null || value === undefined ? (
    "–"
  ) : (
    <span className={tone(value)}>{formatChange(value)}</span>
  );

export function PastResults({ result }: { result: PastResult }) {
  return (
    <>
      <p>
        {formatCount(result.signals)} signals in {formatCount(result.shares)} shares, from{" "}
        {formatDate(result.from_day)} to {formatDate(result.to_day)}.
      </p>
      <div className="scroll">
        <table>
          <thead>
            <tr>
              <th>Held for</th>
              <th className="number">Signals</th>
              <th className="number">Average result</th>
              <th className="number">Average share in the list</th>
              <th className="number">Middle result</th>
              <th className="number">Made money</th>
              <th className="number">Beat the average share</th>
              <th className="number">Worst</th>
              <th className="number">Best</th>
            </tr>
          </thead>
          <tbody>
            {result.results.map((row) => (
              <tr key={row.days}>
                <td>
                  {row.days} trading day{row.days > 1 && "s"}
                </td>
                <td className="number">{formatCount(row.signals)}</td>
                <td className="number">{percent(row.average)}</td>
                <td className="number">{percent(row.market_average)}</td>
                <td className="number">{percent(row.median)}</td>
                <td className="number">{row.won_percent?.toFixed(0) ?? "–"}%</td>
                <td className="number">{row.beat_market_percent?.toFixed(0) ?? "–"}%</td>
                <td className="number">{percent(row.worst)}</td>
                <td className="number">{percent(row.best)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="muted small">
        Buys at the next day's opening price and sells at the close. Brokerage, taxes and slippage
        are not included. Shares that left the exchange before you started collecting data are
        missing, so real results would have been worse.
      </p>
      {result.examples.length > 0 && (
        <details>
          <summary>Latest signals</summary>
          <div className="scroll">
            <table>
              <thead>
                <tr>
                  <th>Share</th>
                  <th>Signal on</th>
                  <th className="number">Close</th>
                  {result.results.map((row) => (
                    <th key={row.days} className="number">
                      After {row.days} day{row.days > 1 && "s"}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {result.examples.map((item) => (
                  <tr key={`${item.symbol} ${item.day}`}>
                    <td>
                      <a href={chartUrl(item.symbol)} target="_blank" rel="noreferrer">
                        {item.symbol}
                      </a>
                    </td>
                    <td className="time">{formatDate(item.day)}</td>
                    <td className="number">{formatValue(item.close, "price")}</td>
                    {item.gains.map((gain, index) => (
                      <td key={result.results[index]?.days ?? index} className="number">
                        {percent(gain)}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </details>
      )}
    </>
  );
}
