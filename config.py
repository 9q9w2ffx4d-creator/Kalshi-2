"""
Configuration for the Kalshi PGA Golf Trading Bot.
Settings are loaded from environment variables (.env file) and can be
overridden by CLI arguments passed in main.py.
"""

import os
from dataclasses import dataclass, field
from typing import Optional

from dotenv import load_dotenv

load_dotenv()


@dataclass
class Config:
    # -----------------------------------------------------------------
    # Trading parameters
    # -----------------------------------------------------------------
    scan_interval: float = float(os.getenv("SCAN_INTERVAL", "5"))
    """Seconds between market scans (0–10)."""

    min_edge: float = float(os.getenv("MIN_EDGE", "0.05"))
    """Minimum probability edge required to open a trade (0.05 = 5 %)."""

    stop_loss_pct: float = float(os.getenv("STOP_LOSS_PCT", "0.30"))
    """Close position if it loses this fraction of entry cost (0.30 = 30 %)."""

    take_profit_pct: float = float(os.getenv("TAKE_PROFIT_PCT", "0.50"))
    """Close position if it gains this fraction of entry cost (0.50 = 50 %)."""

    max_position_size: int = int(os.getenv("MAX_POSITION_SIZE", "100"))
    """Maximum number of contracts for a single position."""

    max_total_exposure: float = float(os.getenv("MAX_TOTAL_EXPOSURE", "500.0"))
    """Maximum total dollar exposure across all open positions."""

    max_risk_per_trade: float = 0.02
    """Fraction of current balance to risk on a single trade (Kelly-scaled)."""

    max_open_positions: int = 10
    """Hard limit on simultaneous open positions."""

    dry_run: bool = os.getenv("DRY_RUN", "false").lower() == "true"
    """When True, log trades but never send real orders to Kalshi."""

    demo_mode: bool = os.getenv("KALSHI_DEMO_MODE", "false").lower() == "true"
    """When True, connect to the Kalshi demo environment."""

    # -----------------------------------------------------------------
    # Kalshi API credentials
    # -----------------------------------------------------------------
    api_key: str = field(default_factory=lambda: os.getenv("KALSHI_API_KEY", ""))
    private_key_path: str = field(
        default_factory=lambda: os.getenv("KALSHI_PRIVATE_KEY_PATH", "./kalshi_private_key.pem")
    )

    # -----------------------------------------------------------------
    # External data API keys (optional)
    # -----------------------------------------------------------------
    odds_api_key: str = field(default_factory=lambda: os.getenv("ODDS_API_KEY", ""))
    datagolf_api_key: str = field(default_factory=lambda: os.getenv("DATAGOLF_API_KEY", ""))

    # -----------------------------------------------------------------
    # Market discovery keywords (searches Kalshi market titles)
    # -----------------------------------------------------------------
    golf_keywords: list = field(
        default_factory=lambda: [
            "pga", "golf", "masters", "open championship",
            "us open", "players championship", "ryder cup",
            "tour championship", "fedex cup",
        ]
    )

    # Minimum Kalshi liquidity (contracts available) to trade a market
    min_liquidity: int = 5

    # -----------------------------------------------------------------
    # Derived properties
    # -----------------------------------------------------------------
    @property
    def base_url(self) -> str:
        if self.demo_mode:
            return "https://demo-api.kalshi.co/trade-api/v2"
        return "https://trading-api.kalshi.com/trade-api/v2"

    @property
    def private_key_pem(self) -> Optional[str]:
        path = self.private_key_path
        if path and os.path.exists(path):
            with open(path, "r") as fh:
                return fh.read()
        return None

    def validate(self) -> None:
        """Raise ValueError if required fields are missing."""
        if not self.api_key:
            raise ValueError(
                "KALSHI_API_KEY is not set. "
                "Add it to your .env file or pass it as an environment variable."
            )
        if not self.private_key_pem and not self.dry_run:
            raise ValueError(
                f"RSA private key not found at '{self.private_key_path}'. "
                "Generate one with: openssl genrsa -out kalshi_private_key.pem 2048"
            )
        if not 0 <= self.scan_interval <= 10:
            raise ValueError("SCAN_INTERVAL must be between 0 and 10 seconds.")
