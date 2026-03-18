"""
Utilities
=========
Logging setup, formatting helpers, and odds conversion utilities.
"""

import logging
import sys
from typing import Optional

from colorama import Fore, Style, init as colorama_init

colorama_init(autoreset=True)


# ---------------------------------------------------------------------------
# Coloured log formatter
# ---------------------------------------------------------------------------

_LEVEL_COLOURS = {
    logging.DEBUG:    Fore.WHITE,
    logging.INFO:     Fore.CYAN,
    logging.WARNING:  Fore.YELLOW,
    logging.ERROR:    Fore.RED,
    logging.CRITICAL: Fore.RED + Style.BRIGHT,
}


class ColouredFormatter(logging.Formatter):
    FMT = "%(asctime)s  %(levelname)-8s  %(name)-20s  %(message)s"
    DATE_FMT = "%H:%M:%S"

    def format(self, record: logging.LogRecord) -> str:
        colour = _LEVEL_COLOURS.get(record.levelno, "")
        formatter = logging.Formatter(self.FMT, datefmt=self.DATE_FMT)
        msg = formatter.format(record)
        return colour + msg + Style.RESET_ALL


def setup_logger(name: str, level: int = logging.INFO) -> logging.Logger:
    """Return a logger with coloured console output."""
    logger = logging.getLogger(name)
    if logger.handlers:
        return logger   # already configured

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(ColouredFormatter())
    logger.addHandler(handler)
    logger.setLevel(level)
    return logger


def configure_root_logger(level: int = logging.INFO) -> None:
    """Configure the root logger (affects all modules)."""
    root = logging.getLogger()
    root.setLevel(level)
    if not root.handlers:
        h = logging.StreamHandler(sys.stdout)
        h.setFormatter(ColouredFormatter())
        root.addHandler(h)
    # Silence noisy third-party loggers
    for name in ("urllib3", "requests", "charset_normalizer"):
        logging.getLogger(name).setLevel(logging.WARNING)


# ---------------------------------------------------------------------------
# Odds conversion helpers
# ---------------------------------------------------------------------------

def american_to_prob(odds: float) -> float:
    """Convert American moneyline odds to implied probability."""
    if odds > 0:
        return 100.0 / (odds + 100.0)
    return abs(odds) / (abs(odds) + 100.0)


def decimal_to_prob(odds: float) -> float:
    """Convert decimal odds to implied probability (includes vig)."""
    if odds <= 1.0:
        return 0.0
    return 1.0 / odds


def prob_to_american(prob: float) -> str:
    """Format a probability as American odds string."""
    if prob <= 0 or prob >= 1:
        return "N/A"
    if prob >= 0.5:
        return f"{round(-prob / (1 - prob) * 100):+d}"
    return f"{round((1 - prob) / prob * 100):+d}"


def normalise_probs(probs: dict) -> dict:
    """Divide each probability by the total (remove vig)."""
    total = sum(probs.values())
    if total <= 0:
        return probs
    return {k: v / total for k, v in probs.items()}


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------

def fmt_cents(cents: int) -> str:
    return f"${cents / 100:.2f}"


def fmt_pct(val: float) -> str:
    return f"{val * 100:.1f}%"


def fmt_price(cents: int) -> str:
    """Format Kalshi price in cents as percentage string."""
    return f"{cents}¢ ({cents:.0f}%)"
