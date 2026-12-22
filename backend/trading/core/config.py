import base64
import binascii
from datetime import time
from functools import lru_cache
from zoneinfo import ZoneInfo

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

IST = ZoneInfo("Asia/Kolkata")


class Settings(BaseSettings):
    """Runtime settings, read from TRADING_* environment variables."""

    model_config = SettingsConfigDict(env_prefix="TRADING_", hide_input_in_errors=True)

    database_url: SecretStr
    # Encrypts secrets stored in the database. Losing it makes them unreadable.
    master_key: SecretStr
    # Browsers treat http://localhost as secure, so this can stay on in development.
    cookie_secure: bool = True
    session_hours: int = 12
    max_failed_logins: int = 5
    lockout_minutes: int = 15
    # Brokers publish the day's contract files before the market opens.
    instrument_sync_time: time = time(8, 15)
    # Option chains recorded every three minutes, as instrument keys, and how many
    # expiries of each. The past cannot be downloaded later, so prefer more to fewer.
    option_chains: tuple[str, ...] = (
        "NSE:NIFTY:INDEX",
        "NSE:BANKNIFTY:INDEX",
        "NSE:FINNIFTY:INDEX",
        "NSE:MIDCPNIFTY:INDEX",
        "BSE:SENSEX:INDEX",
    )
    option_chain_expiries: int = 2
    # Daily candles kept for the scanner. A 200-day average needs almost a year by itself.
    daily_history_years: int = 3
    # Where strategy code is run. Only this socket connects the sealed container to the rest.
    sandbox_socket: str = "/run/sandbox/tests/jobs"
    # Where TradingView sends alerts from: https://www.tradingview.com/support/solutions/43000529348
    webhook_senders: tuple[str, ...] = (
        "52.89.214.238",
        "34.212.75.30",
        "54.218.53.128",
        "52.32.178.7",
    )

    @field_validator("master_key")
    @classmethod
    def _master_key_is_32_bytes(cls, value: SecretStr) -> SecretStr:
        try:
            key = base64.b64decode(value.get_secret_value(), validate=True)
        except binascii.Error as exc:
            raise ValueError("must be base64") from exc
        if len(key) != 32:
            raise ValueError("must decode to exactly 32 bytes")
        return value


@lru_cache
def get_settings() -> Settings:
    return Settings()
