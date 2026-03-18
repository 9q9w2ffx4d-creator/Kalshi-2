"""
Position Manager
================
SQLite-backed position tracker with per-trade stop-loss and take-profit logic.

Each row in the `positions` table represents one open (or closed) trade:
  - entry_price_cents : price paid per YES contract at entry (cents)
  - stop_loss_cents   : price at which we exit if we lose too much
  - take_profit_cents : price at which we exit in profit
  - contracts         : number of contracts
  - side              : 'yes' or 'no'

Stop-loss   = entry_price * (1 - stop_loss_pct)
Take-profit = entry_price * (1 + take_profit_pct)

For NO contracts the relationship is reversed:
  NO price = 100 - YES price
  Stop-loss on NO = entry_price * (1 - stop_loss_pct)   (i.e. in NO-price terms)
  Take-profit on NO = entry_price * (1 + take_profit_pct)
"""

import logging
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Dict, Generator, List, Optional

logger = logging.getLogger(__name__)

DB_PATH = "positions.db"

# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

_CREATE_POSITIONS = """
CREATE TABLE IF NOT EXISTS positions (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    ticker              TEXT    NOT NULL,
    player_name         TEXT,
    market_type         TEXT,
    side                TEXT    NOT NULL,      -- 'yes' | 'no'
    action              TEXT    NOT NULL,      -- 'buy' | 'sell'
    contracts           INTEGER NOT NULL,
    entry_price_cents   INTEGER NOT NULL,      -- price paid per contract
    stop_loss_cents     INTEGER NOT NULL,
    take_profit_cents   INTEGER NOT NULL,
    current_price_cents INTEGER,
    order_id            TEXT,
    status              TEXT    NOT NULL DEFAULT 'open',   -- 'open' | 'closed' | 'cancelled'
    close_reason        TEXT,                  -- 'stop_loss' | 'take_profit' | 'manual' | 'expired'
    close_price_cents   INTEGER,
    opened_at           REAL    NOT NULL,
    closed_at           REAL,
    realized_pnl_cents  INTEGER
);
"""

_CREATE_TRADE_LOG = """
CREATE TABLE IF NOT EXISTS trade_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          REAL    NOT NULL,
    event       TEXT    NOT NULL,
    ticker      TEXT,
    detail      TEXT
);
"""


@dataclass
class Position:
    id: int
    ticker: str
    player_name: str
    market_type: str
    side: str                  # 'yes' | 'no'
    action: str
    contracts: int
    entry_price_cents: int
    stop_loss_cents: int
    take_profit_cents: int
    current_price_cents: Optional[int]
    order_id: Optional[str]
    status: str
    close_reason: Optional[str]
    close_price_cents: Optional[int]
    opened_at: float
    closed_at: Optional[float]
    realized_pnl_cents: Optional[int]

    # ---- Derived helpers ----

    @property
    def cost_cents(self) -> int:
        return self.entry_price_cents * self.contracts

    @property
    def unrealized_pnl_cents(self) -> Optional[int]:
        if self.current_price_cents is None:
            return None
        return (self.current_price_cents - self.entry_price_cents) * self.contracts

    @property
    def unrealized_pnl_pct(self) -> Optional[float]:
        if self.current_price_cents is None or self.entry_price_cents == 0:
            return None
        return (self.current_price_cents - self.entry_price_cents) / self.entry_price_cents

    def should_stop_loss(self) -> bool:
        if self.current_price_cents is None:
            return False
        return self.current_price_cents <= self.stop_loss_cents

    def should_take_profit(self) -> bool:
        if self.current_price_cents is None:
            return False
        return self.current_price_cents >= self.take_profit_cents

    def summary(self) -> str:
        curr = self.current_price_cents
        pnl_str = ""
        if curr is not None:
            pnl = self.unrealized_pnl_cents or 0
            pct = (self.unrealized_pnl_pct or 0) * 100
            pnl_str = f"  P&L: ${pnl/100:+.2f} ({pct:+.1f}%)"
        return (
            f"[{self.id}] {self.ticker} ({self.side.upper()}) "
            f"x{self.contracts} @ {self.entry_price_cents}¢  "
            f"SL={self.stop_loss_cents}¢  TP={self.take_profit_cents}¢"
            f"  curr={curr}¢{pnl_str}"
        )


# ---------------------------------------------------------------------------
# PositionManager
# ---------------------------------------------------------------------------

class PositionManager:
    def __init__(
        self,
        stop_loss_pct: float = 0.30,
        take_profit_pct: float = 0.50,
        db_path: str = DB_PATH,
    ):
        self.stop_loss_pct = stop_loss_pct
        self.take_profit_pct = take_profit_pct
        self.db_path = db_path
        self._init_db()

    # ------------------------------------------------------------------
    # Database helpers
    # ------------------------------------------------------------------

    @contextmanager
    def _conn(self) -> Generator[sqlite3.Connection, None, None]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._conn() as conn:
            conn.execute(_CREATE_POSITIONS)
            conn.execute(_CREATE_TRADE_LOG)

    def _log_event(self, conn: sqlite3.Connection, event: str, ticker: str = "", detail: str = "") -> None:
        conn.execute(
            "INSERT INTO trade_log (ts, event, ticker, detail) VALUES (?,?,?,?)",
            (time.time(), event, ticker, detail),
        )

    # ------------------------------------------------------------------
    # SL / TP calculation helpers
    # ------------------------------------------------------------------

    def _calc_stop_loss(self, entry: int, side: str) -> int:
        """Stop loss price in cents."""
        sl = round(entry * (1.0 - self.stop_loss_pct))
        return max(1, min(sl, 99))

    def _calc_take_profit(self, entry: int, side: str) -> int:
        """Take profit price in cents."""
        tp = round(entry * (1.0 + self.take_profit_pct))
        return max(1, min(tp, 99))

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def open_position(
        self,
        ticker: str,
        side: str,
        action: str,
        contracts: int,
        entry_price_cents: int,
        player_name: str = "",
        market_type: str = "",
        order_id: Optional[str] = None,
    ) -> Position:
        """Record a newly opened position."""
        sl = self._calc_stop_loss(entry_price_cents, side)
        tp = self._calc_take_profit(entry_price_cents, side)

        with self._conn() as conn:
            cur = conn.execute(
                """
                INSERT INTO positions
                  (ticker, player_name, market_type, side, action, contracts,
                   entry_price_cents, stop_loss_cents, take_profit_cents,
                   current_price_cents, order_id, status, opened_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    ticker, player_name, market_type, side, action, contracts,
                    entry_price_cents, sl, tp,
                    entry_price_cents, order_id, "open", time.time(),
                ),
            )
            position_id = cur.lastrowid
            self._log_event(
                conn, "OPEN",
                ticker,
                f"side={side} contracts={contracts} entry={entry_price_cents}¢ "
                f"SL={sl}¢ TP={tp}¢",
            )

        logger.info(
            "Opened position #%d %s %s x%d @ %d¢  SL=%d¢  TP=%d¢",
            position_id, ticker, side.upper(), contracts, entry_price_cents, sl, tp,
        )
        return self.get_position_by_id(position_id)

    def close_position(
        self,
        position_id: int,
        close_price_cents: int,
        reason: str = "manual",
    ) -> Optional[Position]:
        """Mark a position as closed and calculate realized P&L."""
        pos = self.get_position_by_id(position_id)
        if not pos or pos.status != "open":
            return None

        pnl = (close_price_cents - pos.entry_price_cents) * pos.contracts

        with self._conn() as conn:
            conn.execute(
                """
                UPDATE positions
                SET status='closed', close_reason=?, close_price_cents=?,
                    closed_at=?, realized_pnl_cents=?
                WHERE id=?
                """,
                (reason, close_price_cents, time.time(), pnl, position_id),
            )
            self._log_event(
                conn, "CLOSE",
                pos.ticker,
                f"reason={reason} close={close_price_cents}¢ pnl=${pnl/100:+.2f}",
            )

        logger.info(
            "Closed position #%d %s %s  P&L=$%+.2f  reason=%s",
            position_id, pos.ticker, pos.side.upper(), pnl / 100, reason,
        )
        return self.get_position_by_id(position_id)

    def update_prices(self, price_map: Dict[str, int]) -> None:
        """
        Update current_price_cents for all open positions.
        price_map: {ticker: current_yes_price_cents}
        For NO positions we invert: no_price = 100 - yes_price.
        """
        with self._conn() as conn:
            for ticker, yes_price in price_map.items():
                # Get all open positions for this ticker
                rows = conn.execute(
                    "SELECT id, side FROM positions WHERE ticker=? AND status='open'",
                    (ticker,),
                ).fetchall()
                for row in rows:
                    pos_id, side = row["id"], row["side"]
                    current = yes_price if side == "yes" else (100 - yes_price)
                    conn.execute(
                        "UPDATE positions SET current_price_cents=? WHERE id=?",
                        (current, pos_id),
                    )

    def check_sl_tp(self) -> List[Dict]:
        """
        Check all open positions for stop-loss or take-profit triggers.
        Returns list of dicts: {position, reason} that need to be closed.
        """
        positions = self.get_open_positions()
        to_close: List[Dict] = []
        for pos in positions:
            if pos.should_stop_loss():
                to_close.append({"position": pos, "reason": "stop_loss"})
                logger.warning(
                    "STOP LOSS triggered: #%d %s @ %d¢ (SL=%d¢)",
                    pos.id, pos.ticker, pos.current_price_cents, pos.stop_loss_cents,
                )
            elif pos.should_take_profit():
                to_close.append({"position": pos, "reason": "take_profit"})
                logger.info(
                    "TAKE PROFIT triggered: #%d %s @ %d¢ (TP=%d¢)",
                    pos.id, pos.ticker, pos.current_price_cents, pos.take_profit_cents,
                )
        return to_close

    def get_open_positions(self) -> List[Position]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM positions WHERE status='open' ORDER BY opened_at"
            ).fetchall()
        return [self._row_to_position(r) for r in rows]

    def get_position_by_id(self, position_id: int) -> Optional[Position]:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM positions WHERE id=?", (position_id,)
            ).fetchone()
        return self._row_to_position(row) if row else None

    def get_position_by_ticker(self, ticker: str) -> Optional[Position]:
        """Return the most recent open position for a ticker."""
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM positions WHERE ticker=? AND status='open' ORDER BY opened_at DESC LIMIT 1",
                (ticker,),
            ).fetchone()
        return self._row_to_position(row) if row else None

    def has_open_position(self, ticker: str) -> bool:
        return self.get_position_by_ticker(ticker) is not None

    def total_exposure_cents(self) -> int:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(entry_price_cents * contracts), 0) FROM positions WHERE status='open'"
            ).fetchone()
        return row[0] if row else 0

    def open_position_count(self) -> int:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM positions WHERE status='open'"
            ).fetchone()
        return row[0] if row else 0

    def pnl_summary(self) -> Dict:
        """Return aggregate P&L statistics."""
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT
                    COUNT(*) FILTER (WHERE status='closed') AS total_closed,
                    COALESCE(SUM(realized_pnl_cents) FILTER (WHERE status='closed'), 0) AS realized_pnl,
                    COUNT(*) FILTER (WHERE status='closed' AND realized_pnl_cents > 0) AS winners,
                    COUNT(*) FILTER (WHERE status='closed' AND realized_pnl_cents <= 0) AS losers,
                    COUNT(*) FILTER (WHERE status='open') AS open_count,
                    COALESCE(SUM(entry_price_cents * contracts) FILTER (WHERE status='open'), 0) AS open_exposure
                FROM positions
                """
            ).fetchone()
        r = dict(rows)
        r["win_rate"] = r["winners"] / max(r["total_closed"], 1)
        r["realized_pnl_dollars"] = r["realized_pnl"] / 100.0
        r["open_exposure_dollars"] = r["open_exposure"] / 100.0
        return r

    def print_summary(self) -> None:
        """Print a formatted summary of all open positions and P&L."""
        open_pos = self.get_open_positions()
        pnl = self.pnl_summary()

        print("\n" + "=" * 80)
        print("OPEN POSITIONS")
        print("=" * 80)
        if open_pos:
            for p in open_pos:
                print("  " + p.summary())
        else:
            print("  (none)")

        print("\nP&L SUMMARY")
        print("-" * 40)
        print(f"  Closed trades : {pnl['total_closed']}")
        print(f"  Win rate      : {pnl['win_rate']:.1%}")
        print(f"  Realized P&L  : ${pnl['realized_pnl_dollars']:+.2f}")
        print(f"  Open positions: {pnl['open_count']}")
        print(f"  Open exposure : ${pnl['open_exposure_dollars']:.2f}")
        print("=" * 80 + "\n")

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_position(row: sqlite3.Row) -> Position:
        d = dict(row)
        return Position(
            id=d["id"],
            ticker=d["ticker"],
            player_name=d.get("player_name", ""),
            market_type=d.get("market_type", ""),
            side=d["side"],
            action=d["action"],
            contracts=d["contracts"],
            entry_price_cents=d["entry_price_cents"],
            stop_loss_cents=d["stop_loss_cents"],
            take_profit_cents=d["take_profit_cents"],
            current_price_cents=d.get("current_price_cents"),
            order_id=d.get("order_id"),
            status=d["status"],
            close_reason=d.get("close_reason"),
            close_price_cents=d.get("close_price_cents"),
            opened_at=d["opened_at"],
            closed_at=d.get("closed_at"),
            realized_pnl_cents=d.get("realized_pnl_cents"),
        )
