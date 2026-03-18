"""
Edge Analyzer
=============
Compares our estimated "true" probability for each PGA outcome
against the price (implied probability) on Kalshi.

If our estimate exceeds the Kalshi ask by MIN_EDGE  → BUY YES opportunity
If our estimate falls below the Kalshi bid by MIN_EDGE → BUY NO opportunity

Probability estimation strategy (multi-factor blend):
  1. DataGolf in-play model probability  (weight 0.50)  ← most accurate
  2. Consensus bookmaker implied prob    (weight 0.30)  ← independent signal
  3. Position-adjusted naive probability (weight 0.20)  ← live scoring adjustment

The Bayesian position adjustment boosts / discounts probabilities based on
a player's current tournament position and holes remaining.
"""

import logging
import math
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------

MARKET_TYPES = ("winner", "top5", "top10", "top20")


@dataclass
class Opportunity:
    ticker: str                     # Kalshi market ticker
    market_type: str                # 'winner' | 'top5' | 'top10' | 'top20'
    player_name: str
    action: str                     # 'buy' | 'sell'
    side: str                       # 'yes' | 'no'
    true_prob: float                # our estimated probability (0–1)
    kalshi_price: int               # Kalshi price in cents (1–99)
    kalshi_implied: float           # kalshi_price / 100
    edge: float                     # true_prob - kalshi_implied (signed)
    abs_edge: float                 # abs(edge)
    suggested_contracts: int = 0
    confidence: float = 0.0         # 0–1 composite confidence score
    sources: List[str] = field(default_factory=list)

    def __str__(self) -> str:
        direction = "BUY YES" if self.side == "yes" else "BUY NO"
        return (
            f"{direction:9s} {self.ticker:45s} | "
            f"true={self.true_prob:.1%}  kalshi={self.kalshi_implied:.1%}  "
            f"edge={self.edge:+.1%}  conf={self.confidence:.2f}"
        )


# ---------------------------------------------------------------------------
# Position-based probability adjustment
# ---------------------------------------------------------------------------

def _position_multiplier(rank: Optional[int], total_score: Optional[int],
                         thru: Optional[int], market_type: str,
                         field_size: int = 156) -> float:
    """
    Return a scalar [0.5, 2.0] that adjusts the base probability
    based on current live tournament standing.

    Logic:
    - Being in the lead late in a tournament is worth a large boost.
    - Being many strokes back late in the tournament shrinks probability.
    - Early in the tournament (few holes played) the adjustment is muted.
    """
    if rank is None or thru is None:
        return 1.0

    total_holes = 72  # 4-round tournament
    holes_played = thru
    fraction_complete = max(0.0, min(1.0, holes_played / total_holes))

    # How many players must finish ahead of this player for a loss?
    # winner=0, top5=4, top10=9, top20=19
    target_finish = {"winner": 0, "top5": 4, "top10": 9, "top20": 19}.get(market_type, 0)

    # Current rank vs target — positive means we need improvement
    rank_gap = rank - 1 - target_finish  # how many players to pass

    # As more holes are played, the rank becomes more predictive
    weight = fraction_complete ** 1.5

    if rank_gap <= 0:
        # Already in the target finishing position — slight boost
        mult = 1.0 + weight * 0.5
    else:
        # Need to improve; discount increases with holes played and rank gap
        discount = weight * min(rank_gap / max(target_finish + 10, 1), 1.0) * 0.6
        mult = 1.0 - discount

    return max(0.15, min(2.0, mult))


# ---------------------------------------------------------------------------
# Edge Analyzer
# ---------------------------------------------------------------------------

class EdgeAnalyzer:
    """
    Finds and ranks trading opportunities by comparing our probability
    estimates to current Kalshi market prices.
    """

    # Probability source weights — must sum to 1.0
    WEIGHT_DATAGOLF = 0.55
    WEIGHT_BOOKMAKER = 0.25
    WEIGHT_POSITION = 0.20

    def __init__(self, min_edge: float = 0.05, min_liquidity: int = 5):
        self.min_edge = min_edge
        self.min_liquidity = min_liquidity

    # ------------------------------------------------------------------
    # Probability estimation
    # ------------------------------------------------------------------

    def estimate_probability(
        self,
        player_data: Dict,
        market_type: str,
        field_size: int = 156,
    ) -> Tuple[float, float, List[str]]:
        """
        Returns (estimated_probability, confidence, data_sources_used).

        confidence is a 0–1 score based on how many sources contributed.
        """
        sources: List[str] = []
        components: List[Tuple[float, float]] = []   # (probability, weight)

        # ---- DataGolf component (best source) -----
        dg_field = {
            "winner": "win_prob",
            "top5": "top5_prob",
            "top10": "top10_prob",
            "top20": "top20_prob",
        }.get(market_type)

        dg_prob = player_data.get(dg_field) if dg_field else None
        if dg_prob is not None and dg_prob > 0:
            components.append((dg_prob, self.WEIGHT_DATAGOLF))
            sources.append("datagolf")

        # ---- Bookmaker consensus component ----
        book_prob = player_data.get("book_win_prob")
        if book_prob is not None and book_prob > 0 and market_type == "winner":
            components.append((book_prob, self.WEIGHT_BOOKMAKER))
            sources.append("odds_api")
        elif book_prob is not None and book_prob > 0:
            # Approximate top-N probabilities from win prob using rough scaling
            scale = {"top5": 3.5, "top10": 6.0, "top20": 10.0}.get(market_type, 1.0)
            scaled = min(book_prob * scale, 0.98)
            components.append((scaled, self.WEIGHT_BOOKMAKER))
            sources.append("odds_api_scaled")

        # ---- Position adjustment component ----
        naive_prob = self._naive_position_prob(player_data, market_type, field_size)
        if naive_prob is not None:
            components.append((naive_prob, self.WEIGHT_POSITION))
            sources.append("position_model")

        if not components:
            return 0.0, 0.0, []

        # Normalise weights to sum to 1
        total_w = sum(w for _, w in components)
        blended = sum(p * (w / total_w) for p, w in components)

        # Apply live-position multiplier
        mult = _position_multiplier(
            player_data.get("rank"),
            player_data.get("total_score"),
            player_data.get("thru"),
            market_type,
            field_size,
        )
        adjusted = max(0.001, min(0.999, blended * mult))

        # Confidence: more sources = higher confidence; DataGolf = biggest boost
        confidence = 0.0
        if "datagolf" in sources:
            confidence += 0.50
        if "odds_api" in sources or "odds_api_scaled" in sources:
            confidence += 0.30
        if "position_model" in sources:
            confidence += 0.20
        confidence = min(confidence, 1.0)

        return adjusted, confidence, sources

    def _naive_position_prob(
        self, player_data: Dict, market_type: str, field_size: int
    ) -> Optional[float]:
        """
        Naive binomial approximation: given current rank and holes remaining,
        estimate probability of finishing in top-N.
        """
        rank = player_data.get("rank")
        if rank is None:
            return None

        target = {"winner": 1, "top5": 5, "top10": 10, "top20": 20}.get(market_type, 1)
        if rank <= target:
            # Currently in the money — probability scaled by how comfortably
            fraction = target / field_size
            return min(fraction * 1.5, 0.99)
        else:
            # Need to move up; probability decreases with rank distance
            gap = rank - target
            decay = math.exp(-gap / max(target, 5))
            return max(decay * (target / field_size), 0.001)

    # ------------------------------------------------------------------
    # Opportunity scanning
    # ------------------------------------------------------------------

    def find_opportunities(
        self,
        golf_markets: List[Dict],
        player_db: Dict[str, Dict],
        field_size: int = 156,
    ) -> List[Opportunity]:
        """
        For each Kalshi golf market, compute the edge and return
        actionable Opportunity objects sorted by abs_edge descending.
        """
        opportunities: List[Opportunity] = []

        for market in golf_markets:
            ticker = market.get("ticker", "")
            yes_bid = market.get("yes_bid")   # in cents
            yes_ask = market.get("yes_ask")   # in cents
            volume = market.get("volume", 0)
            status = market.get("status", "")

            # Skip closed / illiquid markets
            if status != "open":
                continue
            if yes_bid is None or yes_ask is None:
                continue
            if volume < self.min_liquidity:
                continue

            # Identify market type
            mtype = self._classify_market(market)
            if mtype not in MARKET_TYPES:
                continue

            # Extract player name from market
            player_name = self._extract_player(market)
            if not player_name:
                continue

            # Look up player in our database
            player_data = self._find_player(player_name, player_db)
            if not player_data:
                continue

            # Estimate true probability
            true_prob, confidence, sources = self.estimate_probability(
                player_data, mtype, field_size
            )
            if true_prob <= 0 or confidence < 0.3:
                continue

            # ---- Edge calculation ----
            # BUY YES: edge = true_prob - (yes_ask/100)
            yes_ask_prob = yes_ask / 100.0
            yes_bid_prob = yes_bid / 100.0
            no_ask_prob = (100 - yes_bid) / 100.0   # buying NO = buying at (100-bid)

            buy_yes_edge = true_prob - yes_ask_prob
            buy_no_edge = (1.0 - true_prob) - no_ask_prob

            opp: Optional[Opportunity] = None

            if buy_yes_edge >= self.min_edge:
                opp = Opportunity(
                    ticker=ticker,
                    market_type=mtype,
                    player_name=player_data["name"],
                    action="buy",
                    side="yes",
                    true_prob=true_prob,
                    kalshi_price=yes_ask,
                    kalshi_implied=yes_ask_prob,
                    edge=buy_yes_edge,
                    abs_edge=abs(buy_yes_edge),
                    confidence=confidence,
                    sources=sources,
                )
            elif buy_no_edge >= self.min_edge:
                opp = Opportunity(
                    ticker=ticker,
                    market_type=mtype,
                    player_name=player_data["name"],
                    action="buy",
                    side="no",
                    true_prob=1.0 - true_prob,
                    kalshi_price=100 - yes_bid,
                    kalshi_implied=no_ask_prob,
                    edge=buy_no_edge,
                    abs_edge=abs(buy_no_edge),
                    confidence=confidence,
                    sources=sources,
                )

            if opp:
                opportunities.append(opp)

        # Sort best edge first
        opportunities.sort(key=lambda x: x.abs_edge * x.confidence, reverse=True)
        return opportunities

    # ------------------------------------------------------------------
    # Position sizing (fractional Kelly)
    # ------------------------------------------------------------------

    def size_position(
        self,
        opp: Opportunity,
        balance_cents: int,
        max_contracts: int,
        kelly_fraction: float = 0.25,
    ) -> int:
        """
        Kelly criterion position sizing.
        f* = (b*p - q) / b   where b = (100 - price) / price (profit ratio on $1 bet)
        Returns number of contracts (clipped to max_contracts).
        """
        p = opp.true_prob
        q = 1.0 - p
        price = opp.kalshi_price / 100.0

        if price <= 0 or price >= 1:
            return 0

        b = (1.0 - price) / price   # profit per $1 wagered
        if b <= 0:
            return 0

        kelly_f = (b * p - q) / b
        if kelly_f <= 0:
            return 0

        # Fractional Kelly — much safer
        f = kelly_f * kelly_fraction * opp.confidence

        # Convert to contracts: each contract costs `price` dollars
        bankroll_dollars = balance_cents / 100.0
        dollars_to_risk = bankroll_dollars * f
        contracts = int(dollars_to_risk / price)

        return max(1, min(contracts, max_contracts))

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _classify_market(market: Dict) -> str:
        text = (
            market.get("title", "")
            + " "
            + market.get("subtitle", "")
            + " "
            + market.get("ticker", "")
        ).lower()
        if "top 5" in text or "top5" in text:
            return "top5"
        if "top 10" in text or "top10" in text:
            return "top10"
        if "top 20" in text or "top20" in text:
            return "top20"
        if "win" in text or "champion" in text:
            return "winner"
        return "other"

    @staticmethod
    def _extract_player(market: Dict) -> Optional[str]:
        """Extract player name from market title/subtitle."""
        title = market.get("title", "")
        subtitle = market.get("subtitle", "")

        # Try subtitle first — Kalshi often puts player name there
        if subtitle and 1 <= len(subtitle.split()) <= 5:
            return subtitle.strip()

        # Parse title: "Will [Name] win/finish..."
        for prefix in ("Will ", "Can ", "Does "):
            if title.startswith(prefix):
                rest = title[len(prefix):]
                for stop in (" win", " finish", " make", " place", " be ", " end"):
                    idx = rest.lower().find(stop)
                    if idx > 0:
                        candidate = rest[:idx].strip()
                        if 1 <= len(candidate.split()) <= 4:
                            return candidate

        return None

    @staticmethod
    def _find_player(name: str, player_db: Dict[str, Dict], threshold: float = 0.65) -> Optional[Dict]:
        """Fuzzy-lookup player in the database."""
        from pga_scraper import fuzzy_match
        match = fuzzy_match(name, list(player_db.keys()), threshold)
        return player_db.get(match) if match else None
