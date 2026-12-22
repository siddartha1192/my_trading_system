export type Broker = "fyers" | "zerodha" | "kotak" | "delta";
export type Kind = "EQ" | "INDEX" | "FUT" | "OPT" | "PERP";
export type Market = "india" | "crypto";

export interface Instrument {
  id: number;
  key: string;
  exchange: string;
  kind: Kind;
  underlying: string;
  name: string;
  expiry: string | null;
  // Prices and sizes arrive as text so that no digits are lost.
  strike: string | null;
  option_type: string | null;
}

export interface InstrumentDetail extends Instrument {
  expires_at: string | null;
  trading_session: string | null;
  specs: {
    valid_from: string;
    valid_to: string | null;
    lot_size: string;
    tick_size: string;
    contract_value: string;
  }[];
  brokers: {
    broker: Broker;
    symbol: string | null;
    token: string | null;
    tradable: boolean;
    reason: string | null;
  }[];
}

export interface SystemStatus {
  active_instruments: Record<Market, number>;
  brokers: { broker: Broker; linked: number; conflicts: number; verified_at: string | null }[];
  syncs: {
    market: Market;
    status: "running" | "ok" | "partial" | "failed";
    started_at: string;
    finished_at: string | null;
    error: string | null;
  }[];
}

export interface Limits {
  risk_per_trade_pct: string;
  strategy_day_loss_pct: string;
  day_loss_pct: string;
  drawdown_halve_pct: string;
  drawdown_stop_pct: string;
  margin_used_pct: string;
  max_slippage_pct: string;
  max_entries_per_minute: number;
  allow_naked_options: boolean;
}

export interface Account {
  id: number;
  name: string;
  kind: "paper" | "delta_testnet";
  market: Market;
  currency: "INR" | "USD";
  capital: string;
  is_active: boolean;
  worker_running: boolean;
  matched_at: string | null;
  broker_funds: string | null;
  problems: { code: string; message: string; since: string; accept_broker: boolean }[];
  limits: Limits;
  equity: string;
  day_pnl: string;
  pnl: string;
  fees: string;
  margin: string;
  drawdown_pct: string;
  is_stale: boolean;
}

export interface NewAccount {
  name: string;
  kind: Account["kind"];
  market: Market;
  capital: string;
  api_key?: string;
  api_secret?: string;
}

export interface AccountChange {
  capital?: string;
  limits?: Limits;
  is_active?: boolean;
  api_key?: string;
  api_secret?: string;
}

export interface OrderDraft {
  account_id: number;
  name: string;
  strategy: string;
  legs: {
    instrument_id: number;
    side: "buy" | "sell";
    quantity: string;
    limit_price: string | null;
  }[];
  stop_loss: string | null;
  on_incomplete: "unwind" | "keep";
  valid_minutes: number;
}

export interface Check {
  name: string;
  result: "ok" | "warn" | "fail";
  detail: string;
}

export interface OrderPreview {
  ok: boolean;
  checks: Check[];
  prices: Record<string, string>;
  margin: string | null;
  risk: string | null;
  worst: string | null;
}

export interface OrderGroup {
  id: number;
  account_id: number;
  trade_id: number;
  trade: string;
  strategy: string;
  purpose: "entry" | "exit";
  source: string;
  state:
    | "queued"
    | "working"
    | "filled"
    | "partial"
    | "rejected"
    | "expired"
    | "cancelled"
    | "failed";
  note: string | null;
  outcome: string | null;
  cancel_requested: boolean;
  created_at: string;
  finished_at: string | null;
  legs: {
    instrument: string;
    side: "buy" | "sell";
    quantity: string;
    filled: string;
    average_price: string | null;
    failure: string | null;
  }[];
}

export interface Trade {
  id: number;
  account_id: number;
  name: string;
  strategy: string;
  stop_loss: string | null;
  risk: string | null;
  margin: string;
  opened_at: string;
  closed_at: string | null;
  is_closing: boolean;
  pnl: string;
  fees: string;
  positions: {
    instrument_id: number;
    instrument: string;
    quantity: string;
    average_price: string;
    mark: string | null;
    mark_at: string | null;
    pnl: string;
  }[];
}

export interface Halt {
  id: number;
  level: 1 | 2 | 3;
  account_id: number | null;
  strategy: string | null;
  reason: string;
  rule: string | null;
  set_by: string;
  set_at: string;
  until: string | null;
}

export interface FyersConnection {
  app_id: string | null;
  plan: "standard" | "prime" | null;
  connected_until: string | null;
}

export interface MarketDataStatus {
  feed: {
    state: "live" | "connecting" | "needs_login" | "problem" | "stopped";
    detail: string | null;
    last_data_at: string | null;
    subscribed: number;
    left_out: number;
  };
  last_option_snapshot: string | null;
  downloads_waiting: number;
  downloads_failed: { name: string; from_day: string; to_day: string; error: string | null }[];
  last_check: {
    day: string;
    instruments: number;
    compared: number;
    price_differs: number;
    volume_differs: number;
    missing: number;
  } | null;
}

export interface WatchedInstrument extends Instrument {
  price: string | null;
  price_at: string | null;
}

export interface Candle {
  ts: string;
  open: string;
  high: string;
  low: string;
  close: string;
  volume: number;
  oi: number | null;
}

export type Timeframe = "3m" | "15m" | "30m" | "60m" | "day" | "week";
export type Unit = "price" | "volume" | "rupees" | "number" | "yes/no";

export interface Indicator {
  key: string;
  label: string;
  group: string;
  unit: Unit;
  params: {
    key: string;
    label: string;
    default: number;
    least: number;
    most: number;
    whole: boolean;
  }[];
  timeframes: Timeframe[];
}

export interface Operand {
  indicator: string;
  params: Record<string, number>;
  timeframe: Timeframe;
  ago: number;
}

export type Comparison =
  | "above"
  | "below"
  | "crosses_above"
  | "crosses_below"
  | "is_true"
  | "is_false";

export interface Rule {
  type: "rule";
  left: Operand;
  compare: Comparison;
  value: number | null;
  right: Operand | null;
  times: number;
}

export interface RuleGroup {
  type: "group";
  match: "all" | "any" | "none";
  items: (Rule | RuleGroup)[];
}

export interface ScanDefinition {
  shares: "nse" | "fno" | "watchlist" | "custom";
  symbols: string[];
  early: boolean;
  rules: RuleGroup;
}

export interface ScanCatalog {
  timeframes: Record<Timeframe, string>;
  indicators: Indicator[];
  templates: { name: string; about: string; definition: ScanDefinition }[];
}

export interface ScanDraft {
  name: string;
  definition: ScanDefinition;
  is_active: boolean;
  alerts: boolean;
}

export interface Scan extends ScanDraft {
  id: number;
  run_at: string | null;
  prices_at: string | null;
  checked: number | null;
  no_data: number | null;
  error: string | null;
  matches: number;
}

export interface ScanMatch {
  instrument_id: number;
  symbol: string;
  name: string;
  since?: string;
  price: string | number;
  change: number | null;
  values: { rule: string; unit: Unit; left: number | null; right: number | null }[];
}

export interface TryResult {
  prices_at: string | null;
  checked: number;
  no_data: number;
  found: number;
  matches: ScanMatch[];
}

export interface PastResult {
  from_day: string;
  to_day: string;
  shares: number;
  signals: number;
  results: {
    days: number;
    signals: number;
    average?: number;
    median?: number;
    won_percent?: number;
    worst?: number;
    best?: number;
    market_average?: number;
    beat_market_percent?: number;
  }[];
  examples: { symbol: string; day: string; close: number; gains: (number | null)[] }[];
}

export interface ScanRun {
  id: number;
  status: "waiting" | "done" | "failed";
  result: TryResult | PastResult | null;
  error: string | null;
}

export interface Alert {
  id: number;
  created_at: string;
  title: string;
  body: string;
  telegram: "off" | "waiting" | "sent" | "failed";
}

export interface TelegramLink {
  bot_name: string | null;
  code: string | null;
  connected: boolean;
}

export class ApiError extends Error {
  constructor(
    readonly status: number,
    message: string,
  ) {
    super(message);
  }
}

/** Find the message in an error reply. Refused fields arrive as a list. */
function explain(body: unknown): string | null {
  if (body === null || typeof body !== "object" || !("detail" in body)) return null;
  if (typeof body.detail === "string") return body.detail;
  const first: unknown = Array.isArray(body.detail) ? body.detail[0] : null;
  return first !== null && typeof first === "object" && "msg" in first
    ? String(first.msg).replace(/^Value error, /, "")
    : null;
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(`/api${path}`, init);
  if (!response.ok) {
    const body: unknown = await response.json().catch(() => null);
    throw new ApiError(
      response.status,
      explain(body) ?? `The server returned an error (${response.status})`,
    );
  }
  return response.status === 204 ? (undefined as T) : ((await response.json()) as T);
}

const send = <T,>(method: "POST" | "PUT" | "PATCH", path: string, body: unknown) =>
  request<T>(path, {
    method,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });

export const api = {
  me: () => request<{ email: string }>("/auth/me"),
  login: (credentials: { email: string; password: string; code: string }) =>
    send<{ email: string }>("POST", "/auth/login", credentials),
  logout: () => request<void>("/auth/logout", { method: "POST" }),
  status: () => request<SystemStatus>("/system/status"),
  search: (q: string, kind: Kind | "", exchange?: string) => {
    const params = new URLSearchParams({ q });
    if (kind) params.set("kind", kind);
    if (exchange) params.set("exchange", exchange);
    return request<Instrument[]>(`/instruments?${params}`);
  },
  instrument: (id: number) => request<InstrumentDetail>(`/instruments/${id}`),
  fyers: () => request<FyersConnection>("/fyers"),
  saveFyersApp: (app: { app_id: string; secret: string; plan: string }) =>
    send<void>("PUT", "/fyers/app", app),
  startFyersLogin: (redirectUri: string) =>
    send<{ url: string }>("POST", "/fyers/login", { redirect_uri: redirectUri }),
  completeFyersLogin: (reply: { auth_code: string; state: string }) =>
    send<void>("POST", "/fyers/login/complete", reply),
  dataStatus: () => request<MarketDataStatus>("/market-data/status"),
  watchlist: () => request<WatchedInstrument[]>("/market-data/watchlist"),
  watch: (instrumentId: number) =>
    send<void>("POST", "/market-data/watchlist", { instrument_id: instrumentId }),
  unwatch: (instrumentId: number) =>
    request<void>(`/market-data/watchlist/${instrumentId}`, { method: "DELETE" }),
  importHistory: (job: { instrument_id: number; from_day: string; to_day: string }) =>
    send<void>("POST", "/market-data/import", job),
  scanCatalog: () => request<ScanCatalog>("/scanner/catalog"),
  scanReadiness: () =>
    request<{
      shares: number;
      with_history: number;
      complete: number;
      last_prices_at: string | null;
    }>("/scanner/readiness"),
  scans: () => request<Scan[]>("/scanner/scans"),
  createScan: (scan: ScanDraft) => send<{ id: number }>("POST", "/scanner/scans", scan),
  changeScan: (id: number, scan: ScanDraft) => send<void>("PUT", `/scanner/scans/${id}`, scan),
  deleteScan: (id: number) => request<void>(`/scanner/scans/${id}`, { method: "DELETE" }),
  scanMatches: (id: number) => request<ScanMatch[]>(`/scanner/scans/${id}/matches`),
  startScanRun: (kind: "try" | "history", definition: ScanDefinition) =>
    send<ScanRun>("POST", "/scanner/runs", { kind, definition }),
  scanRun: (id: number) => request<ScanRun>(`/scanner/runs/${id}`),
  alerts: () => request<Alert[]>("/alerts"),
  telegram: () => request<TelegramLink>("/alerts/telegram"),
  saveTelegramBot: (token: string) => send<void>("PUT", "/alerts/telegram", { token }),
  linkTelegram: () => request<TelegramLink>("/alerts/telegram/link", { method: "POST" }),
  disconnectTelegram: () => request<void>("/alerts/telegram", { method: "DELETE" }),
  accounts: () => request<Account[]>("/accounts"),
  createAccount: (account: NewAccount) => send<Account>("POST", "/accounts", account),
  changeAccount: (id: number, change: AccountChange) =>
    send<Account>("PATCH", `/accounts/${id}`, change),
  acceptBroker: (id: number) => send<void>("POST", `/accounts/${id}/accept-broker`, {}),
  previewOrder: (order: OrderDraft) => send<OrderPreview>("POST", "/orders/preview", order),
  placeOrder: (order: OrderDraft & { key: string }) =>
    send<{ group_id: number; is_new: boolean }>("POST", "/orders", order),
  orders: () => request<OrderGroup[]>("/orders"),
  orderHistory: (id: number) =>
    request<{ events: { at: string; what: string; detail: string }[]; checks: Check[] }>(
      `/orders/${id}`,
    ),
  cancelOrder: (id: number) => send<void>("POST", `/orders/${id}/cancel`, {}),
  trades: (closed: boolean) => request<Trade[]>(`/trades?closed=${closed}`),
  closeTrade: (id: number) => send<void>("POST", `/trades/${id}/close`, {}),
  changeStop: (id: number, stopLoss: string) =>
    send<void>("PUT", `/trades/${id}/stop`, { stop_loss: stopLoss }),
  halts: () => request<Halt[]>("/halts"),
  setHalt: (halt: { level: number; account_id: number | null }) =>
    send<Halt>("POST", "/halts", halt),
  resume: (id: number) => request<void>(`/halts/${id}`, { method: "DELETE" }),
  candles: (id: number) => request<Candle[]>(`/market-data/candles/${id}`),
};
