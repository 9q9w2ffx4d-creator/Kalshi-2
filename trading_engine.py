"""
Trading Engine
==============
The heartbeat of the bot. Runs a continuous live-trading loop:

  Every N seconds (configurable 0–10):
    1. Fetch live PGA golf data from all scrapers
    2. Discover / refresh PGA markets on Kalshi
    3. Identify edges (our prob vs Kalshi implied prob)
    4. Open new positions on qualifying opportunities
    5. Monitor existing positions — trigger stop-loss / take-profit closes
    6. Print status dashboard to the terminal

Threading model: single-threaded, synchronous, with time.sleep() for pacing.
This keeps the code simple and avoids race conditions on the SQLite DB.
"""

import logging
import time
import uuid
from typing import Dict, List, Optional

from colorama import Fore, Style, init as colorama_init

from config import Config
from edge_analyzer import EdgeAnalyzer, Opportunity
from kalshi_client import KalshiClient
from pga_scraper import PGAScraper
from position_manager import Position, PositionManager

colorama_init(autoreset=True)
logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# How often to re-discover Kalshi markets (full scan is slow)
# ---------------------------------------------------------------------------
MARKET_REFRESH_INTERVAL = 120  # seconds
SCRAPER_DATA_STALE_WARN = 60   # warn if golf data is older than this


class TradingEngine:
    """
    Orchestrates the full live-trading pipeline.
    Call `run()` to start the bot — it blocks until `stop()` is called.
    """

    def __init__(self, config: Config):
        self.config = config
        self.running = False

        # Initialise sub-components
        self.kalshi = KalshiClient(
            api_key=config.api_key,
            private_key_pem=config.private_key_pem,
            base_url=config.base_url,
        )
        self.scraper = PGAScraper(
            odds_api_key=config.odds_api_key,
            datagolf_api_key=config.datagolf_api_key,
        )
        self.analyzer = EdgeAnalyzer(
            min_edge=config.min_edge,
            min_liquidity=config.min_liquidity,
        )
        self.positions = PositionManager(
            stop_loss_pct=config.stop_loss_pct,
            take_profit_pct=config.take_profit_pct,
        )

        # Internal state
        self._markets_cache: List[Dict] = []
        self._last_market_refresh: float = 0.0
        self._scan_count: int = 0
        self._balance_cents: int = 0
        self._current_tournament: Optional[Dict] = None

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def run(self) -> None:
        """Block until stop() is called. Main event loop."""
        logger.info(
            "Starting Kalshi PGA Trading Bot  [interval=%.1fs  min_edge=%.1f%%  "
            "SL=%.0f%%  TP=%.0f%%  dry_run=%s]",
            self.config.scan_interval,
            self.config.min_edge * 100,
            self.config.stop_loss_pct * 100,
            self.config.take_profit_pct * 100,
            self.config.dry_run,
        )

        if self.config.dry_run:
            print(Fore.YELLOW + "\n  *** DRY-RUN MODE — no real orders will be placed ***\n")

        self.running = True
        self._print_banner()

        while self.running:
            loop_start = time.time()
            try:
                self._run_cycle()
            except KeyboardInterrupt:
                break
            except Exception as exc:
                logger.error("Unhandled error in trading cycle: %s", exc, exc_info=True)

            # Sleep for the remainder of the scan interval
            elapsed = time.time() - loop_start
            sleep_time = max(0.0, self.config.scan_interval - elapsed)
            if sleep_time > 0:
                time.sleep(sleep_time)

        logger.info("Trading engine stopped.")

    def stop(self) -> None:
        """Signal the main loop to stop after the current cycle."""
        self.running = False
        logger.info("Stop signal received.")

    # ------------------------------------------------------------------
    # Core cycle
    # ------------------------------------------------------------------

    def _run_cycle(self) -> None:
        self._scan_count += 1
        ts = time.strftime("%H:%M:%S")

        # ---- 1. Refresh account balance ----
        self._refresh_balance()

        # ---- 2. Refresh markets cache (slower; done every 2 minutes) ----
        if time.time() - self._last_market_refresh > MARKET_REFRESH_INTERVAL:
            self._refresh_markets()

        # ---- 3. Fetch live golf data ----
        player_db = self.scraper.refresh()
        if not player_db:
            logger.warning("No PGA player data available — skipping trade scan")
        else:
            # ---- 4. Find edge opportunities ----
            opportunities = self.analyzer.find_opportunities(
                self._markets_cache, player_db, field_size=156
            )
            if opportunities:
                self._print_opportunities(opportunities)

            # ---- 5. Execute qualifying trades ----
            for opp in opportunities[:5]:   # cap at top-5 opportunities per cycle
                self._maybe_trade(opp)

        # ---- 6. Monitor existing positions (SL/TP) ----
        self._monitor_positions()

        # ---- 7. Status dashboard ----
        if self._scan_count % 10 == 0 or self._scan_count == 1:
            self.positions.print_summary()

        print(
            Fore.CYAN + f"[{ts}] Scan #{self._scan_count}  "
            + Fore.WHITE + f"markets={len(self._markets_cache)}  "
            + Fore.GREEN + f"players={len(player_db)}  "
            + Fore.YELLOW + f"positions={self.positions.open_position_count()}  "
            + Fore.WHITE + f"balance=${self._balance_cents/100:.2f}"
        )

    # ------------------------------------------------------------------
    # Balance
    # ------------------------------------------------------------------

    def _refresh_balance(self) -> None:
        if self.config.dry_run:
            if self._balance_cents == 0:
                self._balance_cents = 10_000_00  # $10,000 simulated balance
            return
        try:
            resp = self.kalshi.get_balance()
            self._balance_cents = resp.get("balance", 0)
        except Exception as exc:
            logger.debug("Balance refresh failed: %s", exc)

    # ------------------------------------------------------------------
    # Market discovery
    # ------------------------------------------------------------------

    def _refresh_markets(self) -> None:
        logger.info("Refreshing Kalshi PGA markets...")
        try:
            markets = self.kalshi.search_golf_markets(self.config.golf_keywords)
            # Enrich each market with current best prices
            enriched: List[Dict] = []
            for m in markets:
                ticker = m.get("ticker", "")
                prices = self.kalshi.get_best_prices(ticker)
                m.update(prices)
                enriched.append(m)

            self._markets_cache = enriched
            self._last_market_refresh = time.time()
            logger.info("Market cache updated: %d PGA markets found", len(enriched))

            # Grab tournament info
            self._current_tournament = self.scraper.get_current_tournament()
            if self._current_tournament:
                logger.info(
                    "Current tournament: %s (%s)",
                    self._current_tournament.get("name"),
                    self._current_tournament.get("status"),
                )
        except Exception as exc:
            logger.error("Market refresh failed: %s", exc)

    def _refresh_market_prices(self) -> None:
        """Update prices on cached markets every scan cycle."""
        updated: List[Dict] = []
        for m in self._markets_cache:
            ticker = m.get("ticker", "")
            prices = self.kalshi.get_best_prices(ticker)
            m.update(prices)
            updated.append(m)
        self._markets_cache = updated

    # ------------------------------------------------------------------
    # Trade execution
    # ------------------------------------------------------------------

    def _maybe_trade(self, opp: Opportunity) -> None:
        """
        Decide whether to open a new position for the given opportunity.
        Guards: position already open, exposure limit, position count limit.
        """
        # Guard: already have an open position on this market
        if self.positions.has_open_position(opp.ticker):
            return

        # Guard: too many positions
        if self.positions.open_position_count() >= self.config.max_open_positions:
            logger.info("Max open positions reached — skipping %s", opp.ticker)
            return

        # Guard: total exposure limit
        exposure = self.positions.total_exposure_cents()
        max_exposure = int(self.config.max_total_exposure * 100)
        if exposure >= max_exposure:
            logger.info("Max exposure reached — skipping %s", opp.ticker)
            return

        # Size the position
        contracts = self.analyzer.size_position(
            opp,
            balance_cents=self._balance_cents,
            max_contracts=self.config.max_position_size,
        )
        if contracts <= 0:
            return

        # Ensure we don't exceed remaining exposure budget
        cost_cents = contracts * opp.kalshi_price
        remaining_exposure = max_exposure - exposure
        if cost_cents > remaining_exposure:
            contracts = max(1, remaining_exposure // opp.kalshi_price)
            cost_cents = contracts * opp.kalshi_price

        if contracts <= 0:
            return

        logger.info(
            "Opportunity: %s  contracts=%d  cost=$%.2f",
            opp, contracts, cost_cents / 100,
        )

        if self.config.dry_run:
            # Simulate the trade
            fake_order_id = f"DRY-{uuid.uuid4().hex[:8].upper()}"
            self.positions.open_position(
                ticker=opp.ticker,
                side=opp.side,
                action=opp.action,
                contracts=contracts,
                entry_price_cents=opp.kalshi_price,
                player_name=opp.player_name,
                market_type=opp.market_type,
                order_id=fake_order_id,
            )
            print(
                Fore.GREEN + f"  [DRY-RUN] OPENED {opp.action.upper()} {opp.side.upper()}"
                + f" {opp.ticker} x{contracts} @ {opp.kalshi_price}¢"
                + f"  edge={opp.edge:+.1%}  conf={opp.confidence:.2f}"
            )
            return

        # Place real order
        order = self.kalshi.place_order(
            ticker=opp.ticker,
            action=opp.action,
            side=opp.side,
            count=contracts,
            price_cents=opp.kalshi_price,
            order_type="limit",
            client_order_id=f"PGA-{uuid.uuid4().hex[:12].upper()}",
        )

        if order:
            order_id = order.get("order_id", "")
            filled_price = order.get("yes_price") or order.get("no_price") or opp.kalshi_price
            filled_count = order.get("count", contracts)

            self.positions.open_position(
                ticker=opp.ticker,
                side=opp.side,
                action=opp.action,
                contracts=filled_count,
                entry_price_cents=filled_price,
                player_name=opp.player_name,
                market_type=opp.market_type,
                order_id=order_id,
            )
            print(
                Fore.GREEN
                + f"  OPENED {opp.action.upper()} {opp.side.upper()} "
                + f"{opp.ticker} x{filled_count} @ {filled_price}¢"
                + f"  edge={opp.edge:+.1%}  order={order_id}"
            )
        else:
            print(Fore.RED + f"  Order FAILED for {opp.ticker}")

    # ------------------------------------------------------------------
    # Position monitoring (SL / TP)
    # ------------------------------------------------------------------

    def _monitor_positions(self) -> None:
        """Fetch current prices for open positions and trigger SL/TP if needed."""
        open_positions = self.positions.get_open_positions()
        if not open_positions:
            return

        # Build a price map from the cached market data
        price_map: Dict[str, int] = {}
        for m in self._markets_cache:
            ticker = m.get("ticker", "")
            yes_bid = m.get("yes_bid")
            yes_ask = m.get("yes_ask")
            if yes_bid is not None and yes_ask is not None:
                # Mid-price for valuation
                price_map[ticker] = (yes_bid + yes_ask) // 2

        # Update stored prices
        self.positions.update_prices(price_map)

        # Check for SL / TP triggers
        to_close = self.positions.check_sl_tp()

        for item in to_close:
            pos: Position = item["position"]
            reason: str = item["reason"]
            close_price = pos.current_price_cents or pos.entry_price_cents

            if self.config.dry_run:
                self.positions.close_position(pos.id, close_price, reason=reason)
                colour = Fore.RED if reason == "stop_loss" else Fore.GREEN
                label = "STOP LOSS" if reason == "stop_loss" else "TAKE PROFIT"
                pnl = (close_price - pos.entry_price_cents) * pos.contracts
                print(
                    colour
                    + f"  [DRY-RUN] {label}: {pos.ticker} @ {close_price}¢  "
                    + f"P&L=${pnl/100:+.2f}"
                )
                continue

            # Real close: place an opposing market/limit order
            # For YES positions: sell YES
            # For NO positions: sell NO
            close_side = pos.side
            close_action = "sell"

            order = self.kalshi.place_order(
                ticker=pos.ticker,
                action=close_action,
                side=close_side,
                count=pos.contracts,
                price_cents=max(1, close_price - 2),  # slightly below mid for fill
                order_type="limit",
            )

            if order:
                actual_price = order.get("yes_price") or order.get("no_price") or close_price
                self.positions.close_position(pos.id, actual_price, reason=reason)
                colour = Fore.RED if reason == "stop_loss" else Fore.GREEN
                label = "STOP LOSS" if reason == "stop_loss" else "TAKE PROFIT"
                pnl = (actual_price - pos.entry_price_cents) * pos.contracts
                print(
                    colour
                    + f"  {label}: {pos.ticker} @ {actual_price}¢  "
                    + f"P&L=${pnl/100:+.2f}  order={order.get('order_id', '')}"
                )
            else:
                logger.error("Failed to close position #%d on %s", pos.id, pos.ticker)

    # ------------------------------------------------------------------
    # Terminal output helpers
    # ------------------------------------------------------------------

    def _print_banner(self) -> None:
        t = self._current_tournament or {}
        print(Fore.CYAN + Style.BRIGHT + "\n" + "=" * 70)
        print(Fore.CYAN + Style.BRIGHT + "  KALSHI PGA GOLF TRADING BOT")
        print(Fore.CYAN + Style.BRIGHT + "=" * 70)
        print(f"  Scan interval : {self.config.scan_interval:.1f}s")
        print(f"  Min edge      : {self.config.min_edge:.1%}")
        print(f"  Stop loss     : {self.config.stop_loss_pct:.1%}")
        print(f"  Take profit   : {self.config.take_profit_pct:.1%}")
        print(f"  Max positions : {self.config.max_open_positions}")
        print(f"  Max exposure  : ${self.config.max_total_exposure:.0f}")
        print(f"  Mode          : {'DRY-RUN' if self.config.dry_run else 'LIVE'}")
        print(f"  Environment   : {'DEMO' if self.config.demo_mode else 'PRODUCTION'}")
        print(Fore.CYAN + "=" * 70 + Style.RESET_ALL + "\n")

    def _print_opportunities(self, opps: List[Opportunity]) -> None:
        if not opps:
            return
        print(Fore.YELLOW + f"\n  Found {len(opps)} edge opportunities:")
        for i, opp in enumerate(opps[:10], 1):
            colour = Fore.GREEN if opp.side == "yes" else Fore.MAGENTA
            print(colour + f"    {i:2d}. {opp}")
        print()
