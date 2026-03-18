"""
Kalshi REST API v2 Client
=========================
Handles authentication (RSA key signing), market discovery, order management,
and position tracking via the Kalshi trading API.

Authentication reference:
  KALSHI-ACCESS-KEY       : your API key ID
  KALSHI-ACCESS-TIMESTAMP : current time in milliseconds (str)
  KALSHI-ACCESS-SIGNATURE : base64(RSA_PKCS1v15_SHA256(timestamp + METHOD + /trade-api/v2 + path))
"""

import base64
import time
import json
import logging
from typing import Optional, Dict, List, Any

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# HTTP session with automatic retry on transient failures
# ---------------------------------------------------------------------------
_RETRY_STRATEGY = Retry(
    total=3,
    backoff_factor=1,
    status_forcelist=[429, 500, 502, 503, 504],
    allowed_methods=["GET", "POST", "DELETE"],
)


def _build_session() -> requests.Session:
    adapter = HTTPAdapter(max_retries=_RETRY_STRATEGY)
    session = requests.Session()
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


# ---------------------------------------------------------------------------
# KalshiClient
# ---------------------------------------------------------------------------

class KalshiClient:
    """Full-featured Kalshi REST API v2 client with RSA authentication."""

    API_PATH_PREFIX = "/trade-api/v2"

    def __init__(self, api_key: str, private_key_pem: Optional[str], base_url: str):
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self._session = _build_session()

        # Load RSA private key once at init
        self._private_key = None
        if private_key_pem:
            key_bytes = (
                private_key_pem.encode("utf-8")
                if isinstance(private_key_pem, str)
                else private_key_pem
            )
            self._private_key = serialization.load_pem_private_key(key_bytes, password=None)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _sign(self, timestamp_ms: str, method: str, path: str) -> str:
        """Create the PKCS1v15/SHA-256 signature Kalshi expects."""
        msg = f"{timestamp_ms}{method.upper()}{self.API_PATH_PREFIX}{path}"
        sig = self._private_key.sign(
            msg.encode("utf-8"),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )
        return base64.b64encode(sig).decode("utf-8")

    def _headers(self, method: str, path: str) -> Dict[str, str]:
        ts = str(int(time.time() * 1000))
        headers = {
            "Content-Type": "application/json",
            "KALSHI-ACCESS-KEY": self.api_key,
            "KALSHI-ACCESS-TIMESTAMP": ts,
        }
        if self._private_key:
            headers["KALSHI-ACCESS-SIGNATURE"] = self._sign(ts, method, path)
        return headers

    def _url(self, path: str) -> str:
        return f"{self.base_url}{self.API_PATH_PREFIX}{path}"

    def _get(self, path: str, params: Optional[Dict] = None) -> Any:
        r = self._session.get(
            self._url(path), headers=self._headers("GET", path), params=params, timeout=10
        )
        self._raise(r)
        return r.json()

    def _post(self, path: str, body: Dict) -> Any:
        r = self._session.post(
            self._url(path),
            headers=self._headers("POST", path),
            data=json.dumps(body),
            timeout=10,
        )
        self._raise(r)
        return r.json()

    def _delete(self, path: str) -> Any:
        r = self._session.delete(
            self._url(path), headers=self._headers("DELETE", path), timeout=10
        )
        self._raise(r)
        return r.json()

    @staticmethod
    def _raise(response: requests.Response) -> None:
        if not response.ok:
            logger.error(
                "Kalshi API error %s: %s", response.status_code, response.text[:400]
            )
            response.raise_for_status()

    # ------------------------------------------------------------------
    # Account
    # ------------------------------------------------------------------

    def get_balance(self) -> Dict:
        """Return account balance. Keys: balance, payout."""
        return self._get("/portfolio/balance")

    # ------------------------------------------------------------------
    # Markets
    # ------------------------------------------------------------------

    def get_markets(
        self,
        status: str = "open",
        series_ticker: Optional[str] = None,
        limit: int = 200,
        cursor: Optional[str] = None,
    ) -> Dict:
        params: Dict[str, Any] = {"status": status, "limit": limit}
        if series_ticker:
            params["series_ticker"] = series_ticker
        if cursor:
            params["cursor"] = cursor
        return self._get("/markets", params=params)

    def get_all_open_markets(self, max_pages: int = 20) -> List[Dict]:
        """Paginate through all open markets."""
        markets: List[Dict] = []
        cursor: Optional[str] = None
        for _ in range(max_pages):
            resp = self.get_markets(cursor=cursor)
            page = resp.get("markets", [])
            markets.extend(page)
            cursor = resp.get("cursor")
            if not cursor or not page:
                break
        return markets

    def search_golf_markets(self, keywords: List[str]) -> List[Dict]:
        """Return open markets whose title/ticker matches any golf keyword."""
        all_markets = self.get_all_open_markets()
        result: List[Dict] = []
        for m in all_markets:
            text = (m.get("title", "") + " " + m.get("ticker", "")).lower()
            if any(kw.lower() in text for kw in keywords):
                result.append(m)
        logger.info("Found %d golf-related markets on Kalshi", len(result))
        return result

    def get_market(self, ticker: str) -> Optional[Dict]:
        try:
            return self._get(f"/markets/{ticker}").get("market")
        except requests.HTTPError:
            return None

    def get_orderbook(self, ticker: str, depth: int = 10) -> Optional[Dict]:
        """Return orderbook dict with 'yes' and 'no' sides."""
        try:
            return self._get(f"/markets/{ticker}/orderbook", params={"depth": depth}).get(
                "orderbook"
            )
        except requests.HTTPError:
            return None

    def get_best_prices(self, ticker: str) -> Dict[str, Optional[int]]:
        """
        Return best bid and ask for YES contracts (in cents).
        Uses the market endpoint which includes yes_bid / yes_ask directly.
        """
        m = self.get_market(ticker)
        if not m:
            return {"yes_bid": None, "yes_ask": None}
        return {
            "yes_bid": m.get("yes_bid"),   # best price someone will pay for YES
            "yes_ask": m.get("yes_ask"),   # cheapest someone will sell YES
            "volume": m.get("volume", 0),
            "open_interest": m.get("open_interest", 0),
        }

    # ------------------------------------------------------------------
    # Orders
    # ------------------------------------------------------------------

    def place_order(
        self,
        ticker: str,
        action: str,       # "buy" | "sell"
        side: str,         # "yes" | "no"
        count: int,        # number of contracts
        price_cents: int,  # limit price in cents (1–99)
        order_type: str = "limit",
        client_order_id: Optional[str] = None,
    ) -> Optional[Dict]:
        """
        Place a limit order.

        action="buy" + side="yes"  → buy YES contracts (bullish)
        action="buy" + side="no"   → buy NO contracts (bearish on YES)
        action="sell" + side="yes" → sell existing YES contracts
        """
        body: Dict[str, Any] = {
            "ticker": ticker,
            "action": action,
            "side": side,
            "count": count,
            "type": order_type,
        }
        if side == "yes":
            body["yes_price"] = price_cents
        else:
            body["no_price"] = price_cents

        if client_order_id:
            body["client_order_id"] = client_order_id

        try:
            resp = self._post("/portfolio/orders", body)
            return resp.get("order")
        except requests.HTTPError as exc:
            logger.error("Order placement failed for %s: %s", ticker, exc)
            return None

    def cancel_order(self, order_id: str) -> bool:
        try:
            self._delete(f"/portfolio/orders/{order_id}")
            return True
        except requests.HTTPError as exc:
            logger.error("Cancel failed for order %s: %s", order_id, exc)
            return False

    def get_orders(
        self,
        status: Optional[str] = None,
        ticker: Optional[str] = None,
        limit: int = 100,
    ) -> List[Dict]:
        params: Dict[str, Any] = {"limit": limit}
        if status:
            params["status"] = status
        if ticker:
            params["ticker"] = ticker
        resp = self._get("/portfolio/orders", params=params)
        return resp.get("orders", [])

    def cancel_all_open_orders(self, ticker: Optional[str] = None) -> int:
        """Cancel all resting orders, optionally filtered by ticker. Returns count cancelled."""
        orders = self.get_orders(status="resting", ticker=ticker)
        cancelled = 0
        for o in orders:
            if self.cancel_order(o["order_id"]):
                cancelled += 1
        return cancelled

    # ------------------------------------------------------------------
    # Positions
    # ------------------------------------------------------------------

    def get_positions(self) -> List[Dict]:
        """
        Return list of market_positions dicts with keys:
          ticker, position (net YES contracts), market_exposure, unrealized_pnl, realized_pnl
        """
        resp = self._get("/portfolio/positions")
        return resp.get("market_positions", [])

    def get_position(self, ticker: str) -> Optional[Dict]:
        positions = self.get_positions()
        for p in positions:
            if p.get("ticker") == ticker:
                return p
        return None

    # ------------------------------------------------------------------
    # Market type helpers
    # ------------------------------------------------------------------

    @staticmethod
    def market_type(market: Dict) -> str:
        """Classify market as 'winner', 'top5', 'top10', 'top20', or 'other'."""
        title = (market.get("title", "") + " " + market.get("subtitle", "")).lower()
        if "top 5" in title or "top5" in title:
            return "top5"
        if "top 10" in title or "top10" in title:
            return "top10"
        if "top 20" in title or "top20" in title:
            return "top20"
        if "win" in title or "winner" in title:
            return "winner"
        return "other"

    @staticmethod
    def extract_player_name(market: Dict) -> Optional[str]:
        """
        Best-effort extraction of a player name from market title/subtitle.
        Kalshi market titles are typically like 'Will Scottie Scheffler win the Masters?'
        """
        title = market.get("title", "")
        subtitle = market.get("subtitle", "")
        # Try to strip common prefixes
        for prefix in ("Will ", "Does ", "Can "):
            if title.startswith(prefix):
                name_part = title[len(prefix):]
                # stop at verb
                for verb in (" win", " finish", " make", " place", " end"):
                    if verb in name_part.lower():
                        idx = name_part.lower().index(verb)
                        return name_part[:idx].strip()
        # Fallback: use subtitle if it looks like a name
        if subtitle and len(subtitle.split()) <= 4:
            return subtitle.strip()
        return None
