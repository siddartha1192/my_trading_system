from alembic import context

import trading.alerts.models
import trading.auth.models
import trading.autorun.models
import trading.backtest.models
import trading.copilot.models
import trading.core.audit
import trading.fundamentals.models
import trading.fyers.models
import trading.instruments.models
import trading.lab.models
import trading.market_data.models
import trading.oi.models
import trading.orders.models
import trading.risk.models
import trading.scanner.models
import trading.signals.models
import trading.simulator.models  # noqa: F401 - imported so every table is registered
from trading.core.db import Base, get_engine

if context.is_offline_mode():
    raise SystemExit("Offline migrations are not supported")

with get_engine().connect() as connection:
    context.configure(connection=connection, target_metadata=Base.metadata)
    with context.begin_transaction():
        context.run_migrations()
