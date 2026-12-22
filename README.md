# Trading System

One system for trading and analysis across Fyers, Zerodha, Kotak Neo and Delta Exchange.

**It cannot place orders yet.** Phase 1 of the [plan](docs/IMPLEMENTATION_PLAN.md) is built: sign-in with two-factor authentication, the database, and a daily contract list checked across all four brokers.

## Start it

You need Docker 25 or newer, with Compose. Create the secrets file:

```bash
./deploy/init-env.sh
```

Build and start everything:

```bash
docker compose up -d --build
```

Create your login. This prints a setup key for your authenticator app **once**:

```bash
docker compose run --rm api trading create-user you@example.com
```

Open <http://localhost:8080>. The first contract download starts on its own and takes about a minute.

Keep a copy of `.env` somewhere safe. Without `TRADING_MASTER_KEY`, stored secrets cannot be recovered.

## How contracts are checked

Each broker names the same contract differently. Every day at 08:15 IST the system downloads all four contract files and matches Indian contracts by the exchange's own number. Type, expiry, strike, lot size and tick size must then all agree. If anything differs, that contract is blocked at that broker. If a file is missing or damaged, the previous data stays, and becomes blocked after 36 hours.

Run it now instead of waiting:

```bash
docker compose exec scheduler trading sync-instruments
```

## Develop

Tests need a throwaway database:

```bash
docker run -d --name trading-test -e POSTGRES_PASSWORD=test -e POSTGRES_DB=trading_test -p 127.0.0.1:55432:5432 timescale/timescaledb:2.32.3-pg17
```

Then, in `backend/`:

```bash
uv run pytest
```

## Known limits

- **No automatic backups yet.** They arrive in Phase 2, before any market data worth keeping.
- MCX, currency and BSE equities are not included.
- An exchange holiday calendar is not included; Phase 2 needs it.

## Documents

- [Implementation plan](docs/IMPLEMENTATION_PLAN.md)
- [Competitor analysis](docs/COMPETITOR_ANALYSIS.md)
