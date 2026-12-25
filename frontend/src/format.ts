import type { Broker, Kind, Market, Unit } from "./api";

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
  // Very small numbers, zero among them, can arrive as "0E-8".
  /e/i.test(value) ? String(Number(value)) : value.includes(".") ? value.replace(/\.?0+$/, "") : value;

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

/** The same with the year, for lists that can span several. */
export const formatPastTime = (iso: string) =>
  new Date(iso).toLocaleString("en-IN", {
    day: "numeric",
    month: "short",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
    timeZone: "Asia/Kolkata",
  });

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

/** A signed percentage, such as "+2.35%". */
export const formatChange = (value: number) => {
  const rounded = Number(value.toFixed(2)) || 0; // turns -0 into 0
  return `${rounded > 0 ? "+" : ""}${rounded.toFixed(2)}%`;
};

export const formatValue = (value: number, unit: Unit) => {
  const digits = unit === "volume" || unit === "rupees" || unit === "crore" ? 0 : 2;
  return value.toLocaleString("en-IN", {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
};

/** Money for reading, such as "₹1,25,000.00" or "$1,250.00". */
export const formatMoney = (value: string, currency: "INR" | "USD") =>
  Number(value).toLocaleString("en-IN", { style: "currency", currency });

/** The same with a plus sign on gains. */
export const formatGain = (value: string, currency: "INR" | "USD") =>
  Number(value).toLocaleString("en-IN", {
    style: "currency",
    currency,
    signDisplay: "exceptZero",
  });

/** No colour for an amount that is shown as zero. */
export const gainClass = (value: string) =>
  Number(value) >= 0.005 ? "up" : Number(value) <= -0.005 ? "down" : "";

const MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split(" ");
export const WEEKDAYS = "Mon Tue Wed Thu Fri Sat Sun".split(" ");
export const monthName = (month: number) => MONTHS[month - 1] ?? "";

/** A time of day in India, such as "14:05". */
export const formatClock = (iso: string) =>
  new Date(iso).toLocaleTimeString("en-IN", {
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
    timeZone: "Asia/Kolkata",
  });

/** Short money for axes and small cells, such as "₹1.2L" or "$1.2K". */
export const formatShort = (
  value: number,
  currency: "INR" | "USD",
  digits = Math.abs(value) < 100 ? 2 : 1,
) =>
  value.toLocaleString(currency === "INR" ? "en-IN" : "en-US", {
    style: "currency",
    currency,
    notation: "compact",
    maximumFractionDigits: digits,
  });
