#!/usr/bin/env python3
"""
Kalshi PGA Golf Trading Bot
===========================
Live trading bot that continuously scans Kalshi prediction markets for
PGA Tour golf tournaments and trades based on statistical edges.

Markets targeted:
  - Outright tournament winner
  - Top 5 finish
  - Top 10 finish
  - Top 20 finish

Data sources:
  - DataGolf in-play win / top-N probabilities (best signal)
  - ESPN live leaderboard (scores and positions)
  - PGA Tour Stats API (SG Total, world ranking)
  - The Odds API consensus bookmaker odds (optional, API key required)

Usage:
  python main.py [OPTIONS]

  --scan-interval SECS     Seconds between full market scans (0–10, default 5)
  --min-edge PCT           Minimum edge % to open a trade (default 0.05 = 5%)
  --stop-loss PCT          Stop loss from entry price (default 0.30 = 30%)
  --take-profit PCT        Take profit from entry price (default 0.50 = 50%)
  --max-positions N        Maximum simultaneous open positions (default 10)
  --max-exposure DOLLARS   Maximum total $ exposure (default 500)
  --dry-run                Simulate trades without real orders
  --demo                   Use Kalshi demo environment
  --verbose                Show DEBUG-level logs

Quick start:
  1. cp .env.example .env
  2. Edit .env — add KALSHI_API_KEY and path to your RSA private key
  3. pip install -r requirements.txt
  4. python main.py --dry-run          # test without real money
  5. python main.py                    # live trading
"""

import argparse
import signal
import sys

from config import Config
from trading_engine import TradingEngine
from utils import configure_root_logger, setup_logger

logger = setup_logger(__name__)


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Kalshi PGA Golf Live Trading Bot",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )

    p.add_argument(
        "--scan-interval", type=float, default=None,
        metavar="SECS",
        help="Seconds between market scans (0–10, default: from .env or 5)",
    )
    p.add_argument(
        "--min-edge", type=float, default=None,
        metavar="PCT",
        help="Minimum edge fraction to trade (e.g. 0.05 for 5%%, default: 0.05)",
    )
    p.add_argument(
        "--stop-loss", type=float, default=None,
        dest="stop_loss_pct",
        metavar="PCT",
        help="Stop-loss fraction from entry (e.g. 0.30 for 30%%, default: 0.30)",
    )
    p.add_argument(
        "--take-profit", type=float, default=None,
        dest="take_profit_pct",
        metavar="PCT",
        help="Take-profit fraction from entry (e.g. 0.50 for 50%%, default: 0.50)",
    )
    p.add_argument(
        "--max-positions", type=int, default=None,
        dest="max_open_positions",
        metavar="N",
        help="Maximum simultaneous open positions (default: 10)",
    )
    p.add_argument(
        "--max-exposure", type=float, default=None,
        dest="max_total_exposure",
        metavar="DOLLARS",
        help="Maximum total $ exposure across all positions (default: 500)",
    )
    p.add_argument(
        "--dry-run", action="store_true", default=None,
        help="Simulate trades — no real orders placed",
    )
    p.add_argument(
        "--demo", action="store_true", default=None,
        help="Use Kalshi demo (paper-trading) environment",
    )
    p.add_argument(
        "--verbose", "-v", action="store_true",
        help="Enable DEBUG-level logging",
    )

    return p.parse_args()


def build_config(args: argparse.Namespace) -> Config:
    """Create Config from .env defaults, overridden by CLI args where provided."""
    cfg = Config()

    if args.scan_interval is not None:
        cfg.scan_interval = args.scan_interval
    if args.min_edge is not None:
        cfg.min_edge = args.min_edge
    if args.stop_loss_pct is not None:
        cfg.stop_loss_pct = args.stop_loss_pct
    if args.take_profit_pct is not None:
        cfg.take_profit_pct = args.take_profit_pct
    if args.max_open_positions is not None:
        cfg.max_open_positions = args.max_open_positions
    if args.max_total_exposure is not None:
        cfg.max_total_exposure = args.max_total_exposure
    if args.dry_run:
        cfg.dry_run = True
    if args.demo:
        cfg.demo_mode = True

    return cfg


def main() -> None:
    args = parse_args()

    import logging
    configure_root_logger(logging.DEBUG if args.verbose else logging.INFO)

    config = build_config(args)

    # Validate configuration (raises ValueError with helpful messages)
    try:
        config.validate()
    except ValueError as exc:
        print(f"\n  ERROR: {exc}\n")
        sys.exit(1)

    engine = TradingEngine(config)

    # Graceful shutdown on SIGINT / SIGTERM
    def _shutdown(sig, frame):
        print("\n\nShutting down... (press Ctrl-C again to force quit)")
        engine.stop()

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    engine.run()

    # Final summary on exit
    engine.positions.print_summary()


if __name__ == "__main__":
    main()
