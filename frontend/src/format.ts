import type { Broker, Kind, Market } from "./api";

export const BROKER_NAMES: Record<Broker, string> = {
  fyers: "Fyers",
  zerodha: "Zerodha",
  kotak: "Kotak Neo",
  delta: "Delta Exchange",
};
export const KIND_NAMES: Record<Kind, string> = {
  EQ: "Equity",
  INDEX: "Index",
  FUT: "Future",
  OPT: "Option",
  PERP: "Perpetual",
};
export const MARKET_NAMES: Record<Market, string> = { india: "India", crypto: "Crypto" };

/** Drop the padding zeros the database adds: "65.00000000" becomes "65". */
export const trimNumber = (value: string) =>
  value.includes(".") ? value.replace(/\.?0+$/, "") : value;

export const formatCount = (value: number) => value.toLocaleString("en-IN");

export const formatDate = (isoDate: string) =>
  new Date(`${isoDate}T00:00:00Z`).toLocaleDateString("en-IN", {
    day: "numeric",
    month: "short",
    year: "numeric",
    timeZone: "UTC",
  });

/** Always India time, wherever the browser is. */
export const formatTime = (iso: string) =>
  `${new Date(iso).toLocaleString("en-IN", {
    day: "numeric",
    month: "short",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
    timeZone: "Asia/Kolkata",
  })} IST`;

/** "0915-1545|1815-1916" becomes "09:15–15:45". The second range is not a trading session. */
export const formatSession = (session: string) => {
  const match = /^(\d\d)(\d\d)-(\d\d)(\d\d)/.exec(session);
  return match ? `${match[1]}:${match[2]}–${match[3]}:${match[4]} IST` : "24 hours";
};

/** Prices keep at least two decimals: "812.50000000" becomes "812.50". */
export const formatPrice = (value: string) => {
  const [whole = "0", fraction = ""] = trimNumber(value).split(".");
  return `${BigInt(whole).toLocaleString("en-IN")}.${fraction.padEnd(2, "0")}`;
};

/** Today in India, as the "2026-12-22" that date fields use. */
export const todayInIndia = () =>
  new Date().toLocaleDateString("en-CA", { timeZone: "Asia/Kolkata" });
