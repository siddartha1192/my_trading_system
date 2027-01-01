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
  cycle?: MonthlyCycle; // one trade for each monthly expiry, in India
  signal?: OiSignal; // it waits for open interest instead of entering at a fixed time
}

/** Trading days before the expiry at which its trade is opened, at first and at the latest */
export interface MonthlyCycle {
  days_before: number;
  at_least: number;
  after_limit: "next_month" | "schedule"; // once a stop or target has closed the last trade
}

/** When open interest says that an option is worth buying */
export interface OiSignal {
  setup: "wall" | "flow" | "rsi";
  until: string;
  lookback: number; // minutes
  strikes: number; // on each side of the money
  min_score: number;
  rsi?: OiRsi; // only for the setup "rsi", which needs it
}

export interface OiRsi {
  min_push_pct: number; // change of puts minus calls, in % of open interest
  length: number; // steps of 3 minutes
  start: number; // a call needs RSI above this, a put below 100 minus this
  stretched: number;
  fresh: number; // minutes since RSI crossed
}

export interface OiRule {
  start: string;
  signal: OiSignal;
}

export interface OiReason {
  minute: number;
  spot: number;
  score: number;
  direction: "up" | "down";
  parts: { name: string; points: number; text: string }[];
}

export interface OiWatch extends OiRule {
  underlying: string;
  rule: OiSignal;
  decided_on: string | null;
  outcome: OiReason | null;
  problem: string | null;
  is_running: boolean;
}

export interface OiSetup {
  template: number;
  name: string;
  about: string;
  definition: StrategyDefinition & { signal: OiSignal };
}

export interface OiIndex {
  key: string;
  market: Market;
  currency: Currency;
  first_day: string;
  last_day: string;
  setups: OiSetup[];
}

export interface OiOptions {
  underlyings: OiIndex[];
  today: string;
  fyers: "none" | "standard" | "prime";
  watches: OiWatch[];
}

export interface OiAsk {
  underlying: string;
  day: string | null; // null: today so far
  expiry: string | null; // null: the nearest
  rule: OiRule;
}

type Row = (number | null)[];

export interface OiDay {
  day: string;
  expiry: string;
  minutes: number[]; // since midnight in India
  strikes: number[];
  spot: number[];
  calls: Row[]; // by moment, then by strike
  puts: Row[];
  pcr: Row;
  max_pain: Row;
  scores: Row;
  signal:
    | (OiReason & {
        after: {
          strike: number;
          kind: OptionKind;
          price: number;
          highest: number;
          lowest: number;
          last: number;
          last_minute: number;
        } | null;
      })
    | null;
}

/** Real minutes of the index itself. Minutes count from midnight in India. */
export interface OiCandles {
  day: string;
  opens: number;
  closes: number;
  is_open: boolean;
  minutes: number[];
  open: number[];
  high: number[];
  low: number[];
  close: number[];
  missing: number; // minutes that are over and have no price
  before_day: string | null;
  before: number | null; // the last price of the trading day before
  instrument_id: number | null; // with this, missing minutes can be downloaded
  problem: string | null;
}

export interface OiContract {
  instrument_id: number;
  symbol: string;
  strike: number;
  units: number;
  price: number;
  spread_pct: number | null;
}

export interface OiReading {
  minute: number;
  score: number;
  direction: "up" | "down" | null;
  fires: boolean;
  parts: { key: string; name: string; points: number; most: number; text: string }[];
  gates: { key: string; name: string; ok: boolean; text: string }[];
  at_the_money: number;
  call_wall: number | null;
  put_wall: number | null;
  next_wall: number | null;
  straddle: number | null;
  move: number | null;
}

export interface OiRow {
  strike: number;
  call: number | null;
  put: number | null;
  call_today: number | null;
  put_today: number | null;
  call_now: number | null;
  put_now: number | null;
  call_price: number | null;
  put_price: number | null;
  volatility: number | null;
  gamma: number | null;
}

export interface OiMoment {
  minute: number;
  at: string;
  spot: number;
  minutes_left: number;
  days_to_expiry: number;
  pcr: number | null;
  max_pain: number | null;
  gamma: number | null;
  in_window: boolean;
  reading: OiReading | null;
  rows: OiRow[];
  contracts?: { spot: number; CE: OiContract; PE: OiContract } | null; // only for now
}

export type OiAnswer<T> =
  | { state: "ready"; live: boolean; partly: boolean; expiries: string[]; view: T }
  | {
      state: "loading" | "failed";
      progress: number;
      doing: string | null;
      error: string | null;
      last_day: string | null;
    };

export interface OiGoal {
  average: number;
  low: number;
  high: number;
  losing_months_pct: number;
  reached_pct: number;
  losing_year_pct: number;
  trades: number;
  times: number | null;
  capital: number | null;
  worst_fall: number;
  currency: Currency | null;
  tested: number | null;
}

export interface OiGoalAsk {
  target: number;
  risk_pct: number;
  run_id?: number;
  win_pct?: number;
  win?: number;
  loss?: number;
  trades?: number;
}

export type Currency = "INR" | "USD";

export interface SimulatorOptions {
  underlyings: {
    key: string;
    market: Market;
    currency: Currency;
    first_day: string;
    last_day: string; // the latest day that is over
  }[];
  last_day: string;
  fyers: "none" | "standard" | "prime";
}

export type OptionKind = "CE" | "PE";

export interface SimulatorPosition {
  id: string;
  expiry: string;
  strike: number;
  kind: OptionKind;
  side: "buy" | "sell";
  lots: number;
  opened_at: string;
  closed_at: string | null;
  counts: boolean;
}

export interface SimulatorSetup {
  underlying: string;
  at: string;
  expiry: string | null; // null: the nearest
  positions: SimulatorPosition[];
}

export interface SimulatorAsk {
  setup: SimulatorSetup;
  step: 1 | -1;
  around: number;
  vol_shift: number;
  target_at: string | null;
}

export interface ChainOption {
  price: number;
  old: string | null; // the time of the price, if it is not a recent one
  vol: number | null;
  delta: number | null;
  oi: number | null;
  oi_change: number | null;
  // Only on live chains
  instrument_id?: number;
  bid?: number | null;
  ask?: number | null;
}

export interface SimulatorChain {
  expiry: string;
  expires_at: string;
  lot: number;
  more: boolean;
  forward: number;
  vol: number | null;
  at_the_money: number | null;
  straddle: number | null;
  call_oi: number | null;
  put_oi: number | null;
  max_pain: number | null;
  rows: { strike: number; call: ChainOption | null; put: ChainOption | null }[];
}

export interface PositionGreeks {
  position_delta: number;
  gamma: number;
  theta: number;
  vega: number;
}

export interface SeenPosition extends Partial<PositionGreeks> {
  id: string;
  strike: number; // the one these figures are for
  lot: number;
  state: "open" | "closed" | "expired" | "waiting" | "no price";
  units?: number;
  entry?: number;
  price?: number;
  pnl?: number;
  fees?: number;
  vol?: number;
  delta?: number;
}

export interface Outlook {
  expires_at: string;
  target_at: string;
  best: number | null; // null: no limit
  worst: number | null;
  breakevens: number[];
  chance: number | null;
  margin: number;
  margin_parts: { price_risk: number; exposure: number };
  spread: number;
  greeks: PositionGreeks;
  spots: number[];
  at_expiry: number[];
  at_target: number[];
}

export interface SimulatorView {
  at: string;
  day: string;
  first: string;
  last: string;
  recorded: boolean;
  spot: number;
  day_open: number;
  previous_close: number | null;
  expiries: string[];
  expiry_notes: {
    expiry: string;
    monthly: boolean | null; // null: not known
    moved_from: string | null; // the usual day, which was a holiday
  }[];
  strikes: Record<string, Record<OptionKind, number[]>>; // of each expiry that is held
  chain: SimulatorChain | null;
  straddle: { at: string; price: number; strike: number }[];
  positions: SeenPosition[];
  totals: {
    pnl: number;
    fees: number;
    booked: number;
    premium: number;
    missing: number;
    outlook: Outlook | null;
    course: { at: string; pnl: number }[];
  } | null;
}

export type SimulatorAnswer =
  | { state: "ready"; view: SimulatorView }
  | { state: "loading" | "failed"; progress: number; doing: string | null; error: string | null };

export interface PreparedDays {
  days: { day: string; state: "ready" | "loading" | "failed" | "skipped"; progress: number }[];
  last: boolean; // there is no day after these
}

/** The strategy builder: the same screen, at this moment */
export interface PlannedLeg {
  id: string;
  expiry: string;
  strike: number;
  kind: OptionKind;
  side: "buy" | "sell";
  lots: number;
  entry: number | null; // null: what an order would pay or get now
  counts: boolean;
}

export interface BuilderAsk {
  underlying: string;
  expiry: string | null;
  legs: PlannedLeg[];
  around: number;
  vol_shift: number;
  target_at: string | null;
}

export interface LiveView extends SimulatorView {
  positions: (SeenPosition & {
    instrument_id?: number;
    bid?: number | null;
    ask?: number | null;
  })[];
  change_pct: number | null;
  is_open: boolean;
  refresh_seconds: number;
}

export type BuilderAnswer = { state: "ready"; view: LiveView } | { state: "failed"; error: string };

export interface SavedSimulation {
  id: number;
  name: string;
  setup: SimulatorSetup;
  updated_at: string;
}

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
  requests?: number; // for data that was not saved yet
  quiet?: number; // days on which its open interest signal did not come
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
  // How far below the buying price a new order's stop order starts. None: no tick.
  stop_order_pct: string | null;
  prefers_intraday: boolean;
}

export interface Account {
  id: number;
  name: string;
  kind: "paper" | "delta_testnet" | "delta_live" | "fyers_live" | "zerodha_live" | "kotak_live";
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
  signal: OiReason | null; // the open interest behind it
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
  enter_until: string | null; // it waits for a signal between the two
  days_before: number | null; // it trades each monthly expiry once, this many days ahead
  is_on: boolean;
  is_running: boolean;
  is_outdated: boolean;
  problem: string | null;
  max_loss: string;
  slippage_pct: number;
  started_at: string;
  stopped_at: string | null;
  trades: number;
  won: number;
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
  // Waits at the broker as a separate order
  stop_order: { percent: string } | { price: string } | null;
  is_intraday: boolean;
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
  account_worst: number | null;
  account_worst_after: number | null;
}

export interface Greeks {
  delta: number;
  gamma: number;
  theta: number;
  vega: number;
}

export interface WorstCase {
  result: number;
  move: number;
  volatility_change: number;
}

export interface RiskReport extends Greeks {
  at: string;
  currency: Currency;
  equity: number;
  day_pnl: number;
  unrealised: number;
  margin: number;
  gross: number;
  positions: number;
  moves: number[];
  volatility_changes: number[];
  /** By volatility change, then by market move. */
  grid: number[][];
  worst: WorstCase;
  value_at_risk: {
    days: number;
    first: string;
    last: string;
    loss_95: number;
    loss_99: number;
    beyond_95: number;
    worst: number;
    worst_day: string;
  } | null;
  no_value_at_risk: string | null;
  underlyings: (Greeks & {
    name: string;
    price: number | null;
    grid: number[][];
    worst: WorstCase;
    gross: number;
    unrealised: number;
  })[];
  accounts: {
    name: string;
    kind: Account["kind"];
    equity: number;
    day_pnl: number;
    margin: number;
    broker_funds: number | null;
    worst: WorstCase;
  }[];
  expiries: (Greeks & { underlying: string; expiry: string; days: number; gross: number })[];
  holdings: (Greeks & {
    account_id: number;
    trade_id: number;
    trade: string;
    instrument: string;
    quantity: number;
    price: number;
    volatility: number | null;
  })[];
  limits: {
    account_id: number;
    account: string;
    name: string;
    used: number;
    limit: number;
    is_percent: boolean;
    share: number;
  }[];
  stops: { total: number; trades: number; without: string[] };
  warnings: string[];
}

export interface LiveRisk {
  scopes: { id: string; name: string; is_live: boolean }[];
  scope: string | null;
  report: RiskReport | null;
}

export interface CoursePoint {
  at: string;
  value: number;
}

export interface DayReport {
  day: string;
  account_id: number;
  account: string;
  currency: Currency;
  is_live: boolean;
  matched_at: string | null;
  is_recorded: boolean;
  is_estimate: boolean;
  opening_equity: string;
  closing_equity: string;
  net: string;
  charges: string;
  gross: string;
  lowest: string;
  highest: string;
  most_margin: string;
  worst_exposure: string | null;
  most_at_risk: string | null;
  course: CoursePoint[];
  strategies: { name: string; net: string; charges: string }[];
  fills: number;
  bought: string;
  sold: string;
  fill_charges: string;
  orders: number;
  orders_filled: number;
  stops_reached: number;
  refused: { at: string; trade: string; reason: string }[];
  slippage: string;
  trades: {
    id: number;
    name: string;
    strategy: string;
    opened_at: string;
    closed_at: string;
    net: string;
    charges: string;
  }[];
  held: { trade: string; instrument: string; quantity: string }[];
  stops: { at: string; reason: string; by: string }[];
}

export interface TradeFigures {
  count: number;
  gained: number;
  average_gain: number | null;
  average_loss: number | null;
  profit_factor: number | null;
}

export interface PastResults {
  currency: Currency;
  capital: string;
  days: { day: string; net: string; charges: string; equity: string }[];
  summary: {
    net: string;
    charges: string;
    return_pct: number | null;
    days: number;
    days_gained: number;
    average_day: number;
    best_day: { day: string; net: string } | null;
    worst_day: { day: string; net: string } | null;
    deepest_fall: number;
    deepest_fall_pct: number;
    fell_from: string | null;
    fell_until: string | null;
    sharpe: number | null;
  } | null;
  months: { month: string; net: string; days: number }[];
  strategies: (TradeFigures & { name: string; net: string; charges: string })[];
  trades: TradeFigures;
}

export interface OrderGroup {
  id: number;
  account_id: number;
  trade_id: number;
  trade: string;
  strategy: string;
  purpose: "entry" | "exit" | "stop";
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

export interface StopOrder {
  price: string;
  state: "waiting" | "placing" | "watched";
  quantity: string | null;
  problem: string | null;
}

export interface Trade {
  id: number;
  account_id: number;
  name: string;
  strategy: string;
  stop_loss: string | null;
  stop_order_on: boolean;
  can_have_stop_order: boolean;
  is_intraday: boolean;
  closes_at: string | null; // in India's time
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
    stop_order: StopOrder | null;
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
    for_trades: number;
  };
  calls: { today: number; limit: number } | null;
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
export type Unit = "price" | "volume" | "rupees" | "number" | "crore" | "yes/no";

export interface Indicator {
  key: string;
  label: string;
  group: string;
  unit: Unit;
  needs_company: boolean;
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
  /** Matches with the highest value of this come first. */
  best_first?: Operand | null;
}

export interface ScanCatalog {
  timeframes: Record<Timeframe, string>;
  indicators: Indicator[];
  templates: {
    name: string;
    about: string;
    needs_company: boolean;
    definition: ScanDefinition;
  }[];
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
  score: number | null;
}

export interface CompanyFigures {
  connected: boolean;
  problem: string | null;
  shares: number;
  checked: number;
  found: number;
  first_day: string | null;
  file_day: string | null;
  figures: { label: string; upstox: number; file: number }[];
}

export interface CompanyFileResult {
  companies: number;
  unknown: string[];
  unknown_count: number;
  used: string[];
  ignored: string[];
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

export interface BrokerLogin {
  broker: "zerodha" | "kotak";
  app_id: string | null;
  connected_until: string | null;
}

// Strategy lab

export type InputValue = number | boolean | string;
export type InputValues = Record<string, InputValue>;

export type LabInput = { name: string; title: string } & (
  | { type: "int" | "float"; default: number; min: number; max: number; step: number }
  | { type: "bool"; default: boolean }
  | { type: "choice"; default: string; options: string[] }
);

export interface AiModel {
  id: string;
  name: string;
}

export interface AiState {
  model: AiModel | null;
  saved_by: string | null;
  saved_at: string | null;
}

export interface LabRow {
  id: number;
  name: string;
  versions: number;
  state: "writing" | "testing" | "searching" | null;
  return_pct: number | null;
  tested_on: string | null;
  live: number;
  created_at: string;
}

export interface LabVersion {
  id: number;
  number: number;
  origin: "ai" | "user" | "example";
  code: string;
  inputs: LabInput[];
  notes: {
    summary?: string;
    rules?: string[];
    assumptions?: string[];
    unsupported?: string[];
    questions?: string[];
  };
  created_at: string;
}

export interface LabMessage {
  id: number;
  role: "user" | "ai";
  text: string;
  source: string | null;
  state: "waiting" | "working" | "done" | "failed" | "cancelled";
  doing: string | null;
  error: string | null;
  version: number | null;
  option_strategy_id: number | null;
  tokens_in: number;
  tokens_out: number;
  created_at: string;
}

export interface LabStrategy {
  id: number;
  name: string;
  versions: LabVersion[];
  messages: LabMessage[];
}

export interface LabMarket {
  instrument_id: number;
  timeframe: string;
  values: InputValues;
  direction: "both" | "long" | "short";
  trade_as: "shares" | "futures" | "perpetual";
  close_at: number | null;
}

export interface LabSettings extends LabMarket {
  first: string;
  last: string;
  capital: number;
  size_by: "lots" | "capital";
  size: number;
  slippage_pct: number;
}

export interface LabSearch {
  ranges: Record<string, { min?: number; max?: number; step?: number }>;
  method: string;
  goal: string;
  tries: number;
}

export interface LabPart {
  first_day: string;
  last_day: string;
  net: number;
  return_pct: number;
  trades: number;
  win_rate: number | null;
  max_drawdown_pct: number;
  sharpe: number | null;
}

export interface LabRunRow {
  id: number;
  kind: "test" | "search";
  version: number;
  version_id: number;
  strategy_id: number;
  strategy_name: string;
  status: BacktestRun["status"];
  progress: number;
  doing: string | null;
  error: string | null;
  settings: LabSettings & Partial<LabSearch>;
  symbol: string;
  summary: { return_pct?: number; trades?: number; unseen?: LabPart } | null;
  created_at: string;
}

export interface LabCheck {
  name: string;
  ok: boolean | null;
  detail: string;
}

export interface LabTrade {
  side: "long" | "short";
  entered_at: string;
  exited_at: string;
  entry_price: number;
  exit_price: number;
  units: number;
  gross: number;
  slippage: number;
  fees: number;
  net: number;
  worst: number;
  reason: string;
}

export interface LabReport {
  name: string;
  currency: Currency;
  is_india: boolean;
  capital: number;
  bars: number;
  first_day: string;
  last_day: string;
  values: InputValues;
  notes: string[];
  checks: LabCheck[];
  summary: {
    trades: number;
    net: number;
    gross: number;
    fees: number;
    slippage: number;
    net_if_slippage_doubled: number;
    return_pct: number;
    yearly_pct: number | null;
    hold_pct: number;
    in_market_pct: number;
    win_rate: number | null;
    average: number | null;
    average_win: number | null;
    average_loss: number | null;
    best: number | null;
    worst: number | null;
    profit_factor: number | null;
    max_drawdown: number;
    max_drawdown_pct: number;
    sharpe: number | null;
    sortino: number | null;
    calmar: number | null;
  };
  curve: { day: string; money: number; held: number }[];
  months: { year: number; month: number; net: number }[];
  sides: ResultGroup[];
  reasons: ResultGroup[];
  chance: {
    net: [number, number, number];
    drawdown: [number, number];
    lost_money_pct: number;
  } | null;
  recent: [number, number, number, number, number][];
  trades: LabTrade[];
}

export interface LabSearchReport {
  name: string;
  currency: Currency;
  capital: number;
  inputs: { name: string; title: string; count: number }[];
  combinations: number;
  tried: number;
  failed: number;
  methods: { name: string; tried: number; best: number | null }[];
  split_day: string;
  best: InputValues;
  start: InputValues;
  parts: { best: [LabPart, LabPart]; start: [LabPart, LabPart] };
  top: {
    values: InputValues;
    score: number;
    net: number;
    trades: number;
    is_best: boolean;
  }[];
  profiles: {
    name: string;
    title: string;
    points: { from: InputValue; to: InputValue; best: number; typical: number; tried: number }[];
  }[];
  checks: LabCheck[];
}

export interface LabRun extends LabRunRow {
  result: LabReport | LabSearchReport | null;
}

export interface LabChoice {
  instrument_id: number;
  name: string;
  kind: Kind;
}

export interface GoLive {
  name: string;
  settings: LabMarket;
  on_long: SignalDraft["on_long"];
  on_short: SignalDraft["on_short"];
  stop_pct: string | null;
  max_trades_per_day: number;
  accounts: SignalDraft["accounts"];
  real_money: boolean;
}

export interface LabLive {
  signal: Signal;
  strategy_id: number;
  version: number;
  symbol: string;
  settings: LabMarket;
  wants: number | null;
  last_bar: string | null;
  held: { side: number; price: number; since: string } | null;
  waiting: { long_at?: number; short_at?: number } | null;
  problem: string | null;
  version_id: number;
  started_at: string;
  /** What it made on each account since it was started, after charges */
  results: {
    account_id: number;
    trades: number;
    won: number;
    net: string;
    open_net: string;
    fees: string;
  }[];
  /** The backtest of exactly this version and these settings */
  test: {
    run_id: number;
    trades: number;
    win_rate: number | null;
    return_pct: number | null;
  } | null;
}

/** The AI co-pilot */
export interface CopilotSettings {
  has_key: boolean;
  model: string | null;
  is_on: boolean;
  agreed_by: string | null;
  agreed_at: string | null;
  brief_on: boolean;
  daily_tokens: number;
  used_today: number;
}

interface DraftBase {
  id: number;
  created_at: string;
  group_id: number | null; // the order that was placed from it
}

export interface CopilotOrderDraft extends DraftBase {
  kind: "order";
  body: {
    account_id: number;
    name: string;
    stop_loss: string | null;
    limit_price: string | null;
    legs: { contract_id: number; side: "buy" | "sell"; lots: number }[];
  };
  preview: {
    account: string;
    is_live: boolean;
    currency: Currency;
    legs: { contract: string; side: "buy" | "sell"; lots: number; price: string | null }[];
    ok: boolean;
    failed: string[];
    margin: string | null;
    worst: string | null;
  };
}

export interface CopilotScanDraft extends DraftBase {
  kind: "scan";
  body: { name: string; definition: ScanDefinition };
  preview: { shares: string; match: "all" | "any"; rules: string[] };
}

export type CopilotDraft = CopilotOrderDraft | CopilotScanDraft;

export interface CopilotQuestion {
  id: number;
  text: string;
  state: "waiting" | "working" | "done" | "failed" | "cancelled";
  doing: string | null;
  answer: string | null;
  error: string | null;
  looked_at: { label: string; ok: boolean }[];
  unchecked: string[];
  drafts: CopilotDraft[];
  tokens: number;
  created_at: string;
  is_stuck: boolean;
}

export interface CopilotChatRow {
  id: number;
  title: string;
  brief_day: string | null;
  created_at: string;
}

export interface CopilotChat extends CopilotChatRow {
  questions: CopilotQuestion[];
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

const send = <T>(method: "POST" | "PUT" | "PATCH", path: string, body: unknown) =>
  request<T>(path, {
    method,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });

export const api = {
  me: () => request<{ email: string }>("/auth/me"),
  copilot: () => request<CopilotSettings>("/copilot/settings"),
  changeCopilot: (
    body: Pick<CopilotSettings, "is_on" | "brief_on" | "daily_tokens"> & { agrees: boolean },
  ) => send<CopilotSettings>("PUT", "/copilot/settings", body),
  chats: () => request<CopilotChatRow[]>("/copilot/chats"),
  chat: (id: number) => request<CopilotChat>(`/copilot/chats/${id}`),
  askCopilot: (chat: number | null, body: { text: string; path: string }) =>
    send<CopilotChat>(
      "POST",
      chat === null ? "/copilot/chats" : `/copilot/chats/${chat}/questions`,
      body,
    ),
  stopQuestion: (id: number) =>
    request<void>(`/copilot/questions/${id}/cancel`, { method: "POST" }),
  deleteChat: (id: number) => request<void>(`/copilot/chats/${id}`, { method: "DELETE" }),
  brief: () => request<CopilotChat | null>("/copilot/brief"),
  writeBrief: () => request<CopilotChat>("/copilot/brief", { method: "POST" }),
  copilotDraft: (id: number) => request<CopilotDraft>(`/copilot/drafts/${id}`),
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
  simulatorOptions: () => request<SimulatorOptions>("/simulator/options"),
  simulatorView: (ask: SimulatorAsk, again: boolean) =>
    send<SimulatorAnswer>("POST", "/simulator/view", { ...ask, again }),
  prepareSimulator: (ask: { setup: SimulatorSetup; around: number }) =>
    send<PreparedDays>("POST", "/simulator/prepare", ask),
  oiOptions: () => request<OiOptions>("/oi/options"),
  oiDay: (ask: OiAsk, again: boolean) =>
    send<OiAnswer<OiDay>>("POST", "/oi/day", { ...ask, again }),
  oiMoment: (ask: OiAsk, minute: number | null) =>
    send<OiAnswer<OiMoment>>("POST", "/oi/moment", { ...ask, minute }),
  oiCandles: (underlying: string, day: string) =>
    request<OiCandles>(`/oi/candles?underlying=${underlying}&day=${day}`),
  watchOi: (underlying: string, rule: OiRule) =>
    send<OiWatch>("PUT", `/oi/watches/${underlying}`, rule),
  unwatchOi: (underlying: string) => 
    request<undefined>(`/oi/watches/${underlying}`, { method: "DELETE" }),
  oiTests: () =>
    request<{ id: number; name: string; currency: Currency; trades: number; net: number }[]>(
      "/oi/tests",
    ),
  oiGoal: (ask: OiGoalAsk) => send<OiGoal>("POST", "/oi/goal", ask),
  builderOptions: () =>
    request<{ key: string; market: Market; currency: Currency }[]>("/builder/options"),
  builderView: (ask: BuilderAsk) => send<BuilderAnswer>("POST", "/builder/view", ask),
  simulations: () => request<SavedSimulation[]>("/simulator/saved"),
  createSimulation: (name: string, setup: SimulatorSetup) =>
    send<{ id: number }>("POST", "/simulator/saved", { name, setup }),
  changeSimulation: (id: number, name: string, setup: SimulatorSetup) =>
    send<void>("PUT", `/simulator/saved/${id}`, { name, setup }),
  deleteSimulation: (id: number) =>
    request<void>(`/simulator/saved/${id}`, { method: "DELETE" }),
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
  brokers: () => request<BrokerLogin[]>("/brokers"),
  saveZerodhaApp: (app: { api_key: string; secret: string }) =>
    send<void>("PUT", "/brokers/zerodha/app", app),
  startZerodhaLogin: () => send<{ url: string }>("POST", "/brokers/zerodha/login", {}),
  completeZerodhaLogin: (reply: { request_token: string; state: string }) =>
    send<void>("POST", "/brokers/zerodha/login/complete", reply),
  saveKotakApp: (app: { client_code: string; mobile: string; access_token: string }) =>
    send<void>("PUT", "/brokers/kotak/app", app),
  loginKotak: (codes: { code: string; mpin: string }) =>
    send<void>("POST", "/brokers/kotak/login", codes),
  ai: () => request<AiState>("/lab/ai"),
  saveAi: (body: { key?: string; model?: string }) => send<AiModel[]>("PUT", "/lab/ai", body),
  forgetAi: () => request<void>("/lab/ai", { method: "DELETE" }),
  labExamples: () => request<{ key: string; name: string; about: string }[]>("/lab/examples"),
  labStrategies: () => request<LabRow[]>("/lab/strategies"),
  labStrategy: (id: number) => request<LabStrategy>(`/lab/strategies/${id}`),
  describeStrategy: (body: { text: string; source: string | null }) =>
    send<{ id: number }>("POST", "/lab/strategies", body),
  bringCode: (body: { example: string } | { name: string; code: string }) =>
    send<{ id: number }>("POST", "/lab/strategies/code", body),
  renameLab: (id: number, name: string) => send<void>("PATCH", `/lab/strategies/${id}`, { name }),
  removeLab: (id: number) => request<void>(`/lab/strategies/${id}`, { method: "DELETE" }),
  askLab: (id: number, body: { text: string; source: string | null }) =>
    send<void>("POST", `/lab/strategies/${id}/messages`, body),
  cancelMessage: (id: number) => request<void>(`/lab/messages/${id}/cancel`, { method: "POST" }),
  saveLabCode: (id: number, code: string) =>
    send<{ id: number }>("POST", `/lab/strategies/${id}/versions`, { code }),
  labRuns: (id: number) => request<LabRunRow[]>(`/lab/strategies/${id}/runs`),
  labRun: (id: number) => request<LabRun>(`/lab/runs/${id}`),
  startLab: (
    versionId: number,
    kind: LabRunRow["kind"],
    settings: LabSettings & Partial<LabSearch>,
  ) => send<{ id: number }>("POST", `/lab/versions/${versionId}/runs`, { kind, settings }),
  cancelLab: (id: number) => request<void>(`/lab/runs/${id}/cancel`, { method: "POST" }),
  removeLabRun: (id: number) => request<void>(`/lab/runs/${id}`, { method: "DELETE" }),
  labChoices: (instrumentId: number) => request<LabChoice[]>(`/lab/choices/${instrumentId}`),
  goLive: (versionId: number, body: GoLive) =>
    send<{ id: number }>("POST", `/lab/versions/${versionId}/live`, body),
  labLive: (strategyId?: number) =>
    request<LabLive[]>(`/lab/live${strategyId === undefined ? "" : `?strategy_id=${strategyId}`}`),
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
  companyFigures: () => request<CompanyFigures>("/fundamentals"),
  saveUpstoxToken: (token: string) => send<void>("PUT", "/fundamentals/upstox", { token }),
  disconnectUpstox: () => request<void>("/fundamentals/upstox", { method: "DELETE" }),
  addCompanyFile: (text: string) =>
    send<CompanyFileResult>("POST", "/fundamentals/file", { text }),
  saveTelegramBot: (token: string) => send<void>("PUT", "/alerts/telegram", { token }),
  linkTelegram: () => request<TelegramLink>("/alerts/telegram/link", { method: "POST" }),
  disconnectTelegram: () => request<void>("/alerts/telegram", { method: "DELETE" }),
  accounts: () => request<Account[]>("/accounts"),
  createAccount: (account: NewAccount) => send<Account>("POST", "/accounts", account),
  changeAccount: (id: number, change: AccountChange) =>
    send<Account>("PATCH", `/accounts/${id}`, change),
  acceptBroker: (id: number) => send<void>("POST", `/accounts/${id}/accept-broker`, {}),
  previewOrder: (order: OrderDraft) => send<OrderPreview>("POST", "/orders/preview", order),
  placeOrder: (order: OrderDraft & { key: string; draft_id: number | null }) =>
    send<{ group_id: number; is_new: boolean }>("POST", "/orders", order),
  orders: () => request<OrderGroup[]>("/orders"),
  orderHistory: (id: number) =>
    request<{ events: { at: string; what: string; detail: string }[]; checks: Check[] }>(
      `/orders/${id}`,
    ),
  cancelOrder: (id: number) => send<void>("POST", `/orders/${id}/cancel`, {}),
  trades: (closed: boolean) => request<Trade[]>(`/trades?closed=${closed}`),
  closeTrade: (id: number) => send<void>("POST", `/trades/${id}/close`, {}),
  changeStopOrder: (
    id: number,
    change: { on: boolean; percent?: string; instrument_id?: number; price?: string },
  ) => send<void>("PUT", `/trades/${id}/stop-order`, change),
  changeStop: (id: number, stopLoss: string) =>
    send<void>("PUT", `/trades/${id}/stop`, { stop_loss: stopLoss }),
  halts: () => request<Halt[]>("/halts"),
  setHalt: (halt: { level: number; account_id: number | null }) =>
    send<Halt>("POST", "/halts", halt),
  resume: (id: number) => request<void>(`/halts/${id}`, { method: "DELETE" }),
  candles: (id: number) => request<Candle[]>(`/market-data/candles/${id}`),
  risk: (scope: string | null) =>
    request<LiveRisk>(`/risk${scope ? `?scope=${encodeURIComponent(scope)}` : ""}`),
  riskCourse: (scope: string) =>
    request<{ day_pnl: CoursePoint[]; worst: CoursePoint[] }>(
      `/risk/course?scope=${encodeURIComponent(scope)}`,
    ),
  dayReport: (account: number, day: string) =>
    request<DayReport>(`/risk/accounts/${account}/days/${day}`),
  pastResults: (account: number, days: number) =>
    request<PastResults>(`/risk/accounts/${account}/history?days=${days}`),
};
