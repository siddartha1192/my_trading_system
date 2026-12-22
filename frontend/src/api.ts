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

export interface Strike {
  by: "steps" | "percent" | "premium" | "delta";
  value: number;
}

export interface StrategyLeg {
  side: "buy" | "sell";
  option: "CE" | "PE";
  lots: number;
  expiry: "nearest" | "next" | "weekly" | "monthly";
  strike: Strike;
  stop_pct: number | null;
  target_pct: number | null;
  trail: boolean;
  reentries: number;
  reenter: "now" | "at_cost";
}

export interface StrategyDefinition {
  underlying: string;
  legs: StrategyLeg[];
  enter_at: string;
  exit_at: string;
  exit_after_days: number;
  hold_to_expiry: boolean;
  weekdays: number[]; // 0 is Monday
  days_to_expiry: number[];
  stop: number | null;
  target: number | null;
  limit_unit: "money" | "premium";
  trail: boolean;
  move_to_cost: boolean;
}

export type Currency = "INR" | "USD";

export interface BacktestOptions {
  underlyings: {
    key: string;
    market: Market;
    currency: Currency;
    first_day: string;
    templates: { name: string; about: string; definition: StrategyDefinition }[];
  }[];
  fyers: "none" | "standard" | "prime";
}

export interface BacktestPeriod {
  first_day: string;
  last_day: string;
  capital: number;
  slippage_pct: number;
}

export interface BacktestSummary {
  trades: number;
  net: number;
  gross: number;
  fees: number;
  slippage: number;
  net_if_slippage_doubled: number;
  return_pct: number;
  yearly_pct: number | null;
  yearly_on_margin_pct: number | null;
  highest_margin: number;
  win_rate: number | null;
  average: number | null;
  average_win: number | null;
  average_loss: number | null;
  best: number | null;
  worst: number | null;
  profit_factor: number | null;
  losing_streak: number;
  max_drawdown: number;
  max_drawdown_pct: number;
  sharpe: number | null;
  sortino: number | null;
  calmar: number | null;
}

export interface BacktestRun {
  id: number;
  strategy_id: number;
  kind: "test" | "robustness";
  status: "waiting" | "running" | "done" | "failed" | "cancelled";
  progress: number;
  doing: string | null;
  error: string | null;
  period: BacktestPeriod;
  created_at: string;
  summary: BacktestSummary | null;
}

export interface ResultGroup {
  name: string | number;
  trades: number;
  net: number;
  average: number;
  win_rate: number;
}

export interface BacktestReport {
  currency: Currency;
  capital: number;
  summary: BacktestSummary;
  curve: { at: string; money: number; low: number }[];
  drawdown: {
    amount: number;
    percent: number;
    from: string | null;
    to: string | null;
    recovered: string | null;
  };
  months: { year: number; month: number; net: number }[];
  weekdays: ResultGroup[];
  days_to_expiry: ResultGroup[];
  reasons: ResultGroup[];
  halves: {
    first_day: string;
    last_day: string;
    trades: number;
    net: number;
    average: number | null;
    win_rate: number | null;
  }[];
  chance: {
    draws: number;
    net: [number, number, number];
    drawdown: [number, number];
    lost_money_pct: number;
  } | null;
  days: number;
  skipped: { day: string; reason: string }[];
  skipped_count: number;
  versions_tried: number;
  warnings: string[];
}

export interface RobustnessReport {
  currency: Currency;
  capital: number;
  versions: ({ name: string } & Pick<
    BacktestSummary,
    "trades" | "net" | "average" | "win_rate" | "profit_factor" | "max_drawdown" | "sharpe"
  >)[];
  profitable: number;
  compared: number;
  walk_forward: {
    steps: { first_day: string; version: string; net: number }[];
    net: number;
    net_unchanged: number;
  } | null;
}

export interface FullBacktestRun extends BacktestRun {
  strategy_name: string;
  definition: StrategyDefinition;
  result: BacktestReport | RobustnessReport | null;
}

export interface SavedStrategy {
  id: number;
  name: string;
  definition: StrategyDefinition;
  updated_at: string;
  last_run: BacktestRun | null;
}

export interface BacktestTrade {
  number: number;
  entered_at: string;
  exited_at: string;
  expiry: string;
  reason: string;
  gross: number;
  slippage: number;
  fees: number;
  net: number;
  worst: number;
  margin: number;
  legs: {
    leg: number;
    side: "buy" | "sell";
    kind: "CE" | "PE";
    strike: number;
    expiry: string;
    lots: number;
    units: number;
    opened_at: string;
    opened_price: number;
    closed_at: string;
    closed_price: number;
    reason: string;
    fees: number;
    net: number;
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
  max_lots: number | null;
}

export interface Account {
  id: number;
  name: string;
  kind: "paper" | "delta_testnet" | "delta_live" | "fyers_live";
  market: Market;
  currency: "INR" | "USD";
  capital: string;
  is_active: boolean;
  is_live: boolean;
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
  confirm?: string;
  api_key?: string;
  api_secret?: string;
}

export interface AutoLeg {
  leg: number;
  symbol: string;
  side: "buy" | "sell";
  kind: "CE" | "PE";
  strike: number;
  expiry: string;
  lots: number;
  state: "opening" | "open" | "closing" | "closed" | "failed";
  opened_at: string | null;
  opened_price: number | null;
  stop: number | null;
  target: number | null;
  last: number | null;
  closed_at: string | null;
  closed_price: number | null;
  reason: string | null;
  fees: number;
  net: number;
  waits: boolean;
}

/** A backtest of the same day. */
export type AutoComparison =
  | { status: "skipped" | "failed"; reason: string }
  | ({ status: "traded" } & Omit<BacktestTrade, "number">);

export interface AutoDay {
  id: number;
  day: string;
  state: "entering" | "open" | "leaving" | "done" | "skipped";
  reason: string | null;
  entered_at: string | null;
  exited_at: string | null;
  ends_at: string | null;
  stop: number | null;
  target: number | null;
  worst: number;
  net: string;
  fees: string;
  legs: AutoLeg[];
  comparison: AutoComparison | null;
}

/** A strategy that trades by itself on one account. */
export interface AutoRun {
  id: number;
  strategy_id: number;
  account_id: number;
  account: string;
  is_live: boolean;
  signal_id: number | null;
  currency: Currency;
  name: string;
  underlying: string;
  enter_at: string;
  is_on: boolean;
  is_running: boolean;
  is_outdated: boolean;
  problem: string | null;
  max_loss: string;
  slippage_pct: number;
  started_at: string;
  stopped_at: string | null;
  trades: number;
  net: string;
  today: AutoDay | null;
}

export interface AutoRunStart {
  strategy_id: number;
  account_id: number;
  max_loss: string;
  slippage_pct: number;
  real_money: boolean;
}

export interface AutoPlan {
  ok: boolean;
  problem: string | null;
  spot: number | null;
  days_to_expiry: number | null;
  legs: { symbol: string; side: "buy" | "sell"; lots: number; price: string | null }[];
  checks: Check[];
}

/** What a TradingView alert trades on one side of the chart. */
export interface SignalSlot {
  type: "contract" | "strategy";
  name: string;
  side: "buy" | "sell" | null;
  instrument_id: number | null;
  strategy_id: number | null;
}

export interface SignalTrade {
  id: number;
  account_id: number;
  side: "long" | "short" | "orders";
  name: string;
  state: "opening" | "open" | "closing" | "closed" | "refused";
  detail: string | null;
  pnl: string | null;
  trade_id: number | null;
  run_id: number | null;
  started_at: string;
  ended_at: string | null;
}

export interface Signal {
  id: number;
  name: string;
  market: Market;
  mode: "position" | "orders";
  on_long: SignalSlot | null;
  on_short: SignalSlot | null;
  stop_pct: string | null;
  entries_from: string;
  entries_until: string;
  close_at: string | null;
  max_age_seconds: number;
  max_trades_per_day: number;
  any_sender: boolean;
  is_on: boolean;
  chart: "long" | "short" | "flat" | null;
  accounts: {
    account_id: number;
    account: string;
    kind: Account["kind"];
    currency: Currency;
    is_live: boolean;
    is_active: boolean;
    size_by: "lots" | "capital" | "risk";
    size: string;
  }[];
  held: SignalTrade[];
  last_alert_at: string | null;
}

export interface FullSignal extends Signal {
  path: string;
}

type SignalSlotDraft =
  | { type: "contract"; instrument_id: number; side: "buy" | "sell" }
  | { type: "strategy"; strategy_id: number }
  | null;

export interface SignalDraft {
  name: string;
  market: Market;
  mode: Signal["mode"];
  on_long: SignalSlotDraft;
  on_short: SignalSlotDraft;
  stop_pct: string | null;
  entries_from: string;
  entries_until: string;
  close_at: string | null;
  max_age_seconds: number;
  max_trades_per_day: number;
  any_sender: boolean;
  accounts: { account_id: number; size_by: "lots" | "capital" | "risk"; size: string }[];
  real_money: boolean;
}

export interface SignalEvent {
  id: number;
  received_at: string;
  sender: string;
  source: "webhook" | "dashboard";
  body: string;
  state: "new" | "handled" | "ignored" | "refused";
  meaning: string | null;
  outcome: string | null;
  results: {
    account_id: number;
    account: string;
    state: "waiting" | "opened" | "closed" | "nothing" | "refused";
    detail: string;
    trade: SignalTrade | null;
  }[];
}

export interface SignalTryResult {
  meaning: string | null;
  problem: string | null;
  accounts: {
    account_id: number;
    account: string;
    ok: boolean;
    detail: string;
    legs: { symbol: string; side: "buy" | "sell"; lots: string; price: string | null }[];
    checks: Check[];
  }[];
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
  backtestOptions: () => request<BacktestOptions>("/backtests/options"),
  strategies: () => request<SavedStrategy[]>("/backtests/strategies"),
  strategy: (id: number) =>
    request<SavedStrategy & { runs: BacktestRun[] }>(`/backtests/strategies/${id}`),
  createStrategy: (name: string, definition: StrategyDefinition) =>
    send<{ id: number }>("POST", "/backtests/strategies", { name, definition }),
  changeStrategy: (id: number, name: string, definition: StrategyDefinition) =>
    send<void>("PUT", `/backtests/strategies/${id}`, { name, definition }),
  deleteStrategy: (id: number) =>
    request<void>(`/backtests/strategies/${id}`, { method: "DELETE" }),
  startBacktest: (
    strategyId: number,
    kind: BacktestRun["kind"],
    definition: StrategyDefinition,
    period: BacktestPeriod,
  ) =>
    send<BacktestRun>("POST", `/backtests/strategies/${strategyId}/runs`, {
      kind,
      definition,
      period,
    }),
  autoRuns: () => request<AutoRun[]>("/autoruns"),
  autoRun: (id: number) =>
    request<AutoRun & { definition: StrategyDefinition; days: AutoDay[] }>(`/autoruns/${id}`),
  checkAutoRun: (body: AutoRunStart) => send<AutoPlan>("POST", "/autoruns/check", body),
  startAutoRun: (body: AutoRunStart) => send<{ id: number }>("POST", "/autoruns", body),
  stopAutoRun: (id: number, close: boolean) =>
    send<void>("POST", `/autoruns/${id}/stop`, { close }),
  signals: () => request<Signal[]>("/signals"),
  signal: (id: number) => request<FullSignal>(`/signals/${id}`),
  signalEvents: (id: number, before: number | null) =>
    request<SignalEvent[]>(`/signals/${id}/events${before === null ? "" : `?before=${before}`}`),
  createSignal: (draft: SignalDraft) => send<{ id: number }>("POST", "/signals", draft),
  changeSignal: (id: number, draft: SignalDraft) => send<void>("PUT", `/signals/${id}`, draft),
  switchSignal: (id: number, isOn: boolean, close: boolean) =>
    send<void>("POST", `/signals/${id}/switch`, { is_on: isOn, close }),
  newSignalAddress: (id: number) => send<void>("POST", `/signals/${id}/new-address`, {}),
  removeSignal: (id: number) => request<void>(`/signals/${id}`, { method: "DELETE" }),
  trySignal: (id: number, message: string) =>
    send<SignalTryResult>("POST", `/signals/${id}/try`, { message }),
  sendSignal: (id: number, message: string, realMoney: boolean) =>
    send<{ id: number }>("POST", `/signals/${id}/send`, { message, real_money: realMoney }),
  backtest: (id: number) => request<FullBacktestRun>(`/backtests/runs/${id}`),
  cancelBacktest: (id: number) => request<void>(`/backtests/runs/${id}/cancel`, { method: "POST" }),
  backtestTrades: (id: number, offset: number) =>
    request<{ total: number; trades: BacktestTrade[] }>(
      `/backtests/runs/${id}/trades?offset=${offset}`,
    ),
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
