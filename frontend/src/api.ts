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

export class ApiError extends Error {
  constructor(
    readonly status: number,
    message: string,
  ) {
    super(message);
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(`/api${path}`, init);
  if (!response.ok) {
    const body: unknown = await response.json().catch(() => null);
    const detail =
      body !== null && typeof body === "object" && "detail" in body ? body.detail : null;
    throw new ApiError(
      response.status,
      typeof detail === "string" ? detail : `The server returned an error (${response.status})`,
    );
  }
  return response.status === 204 ? (undefined as T) : ((await response.json()) as T);
}

const send = <T,>(method: "POST" | "PUT", path: string, body: unknown) =>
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
  search: (q: string, kind: Kind | "") => {
    const params = new URLSearchParams({ q });
    if (kind) params.set("kind", kind);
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
  candles: (id: number) => request<Candle[]>(`/market-data/candles/${id}`),
};
