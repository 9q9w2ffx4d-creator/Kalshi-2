"""
PGA Golf Data Scraper
=====================
Pulls live scoring and probability data from multiple free and paid sources:

  1. DataGolf In-Play API  — win / top-5 / top-10 / top-20 probabilities (best source)
  2. ESPN Golf API          — live leaderboard scores and positions (no key)
  3. PGA Tour Stats API     — player stats: SG Total, world ranking, recent form (no key)
  4. The Odds API           — consensus bookmaker outright odds (key optional)

All scrapers return a unified player dict:
  {
    "name":         str,          # canonical player name
    "rank":         int | None,   # current tournament position
    "total_score":  int | None,   # strokes vs par (negative = under par)
    "thru":         int | None,   # holes completed in current round
    "today":        int | None,   # current round score vs par
    "win_prob":     float | None, # DataGolf win probability (0.0–1.0)
    "top5_prob":    float | None,
    "top10_prob":   float | None,
    "top20_prob":   float | None,
    "book_win_prob": float | None, # consensus bookmaker win probability
    "sg_total":     float | None, # Strokes Gained Total (season avg)
    "world_rank":   int | None,
    "data_sources": List[str],    # which sources contributed
  }
"""

import difflib
import logging
import time
from typing import Dict, List, Optional, Tuple

import requests

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/122.0 Safari/537.36"
    ),
    "Accept": "application/json",
}

_SESSION = requests.Session()
_SESSION.headers.update(_HEADERS)


def _get(url: str, params: Optional[Dict] = None, timeout: int = 10) -> Optional[Dict]:
    """GET JSON with basic error handling."""
    try:
        r = _SESSION.get(url, params=params, timeout=timeout)
        if r.status_code == 200:
            return r.json()
        logger.debug("HTTP %s from %s", r.status_code, url)
    except Exception as exc:
        logger.debug("Request failed for %s: %s", url, exc)
    return None


# ---------------------------------------------------------------------------
# Name normalisation / fuzzy matching
# ---------------------------------------------------------------------------

def _normalise(name: str) -> str:
    return name.lower().strip().replace(".", "").replace("-", " ")


def fuzzy_match(name: str, candidates: List[str], threshold: float = 0.70) -> Optional[str]:
    """Return the best matching candidate name, or None if below threshold."""
    norm = _normalise(name)
    best_score = 0.0
    best_match: Optional[str] = None
    for c in candidates:
        score = difflib.SequenceMatcher(None, norm, _normalise(c)).ratio()
        if score > best_score:
            best_score = score
            best_match = c
    return best_match if best_score >= threshold else None


# ---------------------------------------------------------------------------
# 1. DataGolf In-Play API
# ---------------------------------------------------------------------------

DATAGOLF_INPLAY_URL = (
    "https://feeds.datagolf.com/preds/in-play"
    "?tour=pga&dead_heat=no&odds_format=percent&file_format=json"
)
DATAGOLF_PRETOURNAMENT_URL = (
    "https://feeds.datagolf.com/preds/pre-tournament"
    "?tour=pga&odds_format=percent&file_format=json"
)


def _fetch_datagolf(api_key: Optional[str] = None) -> Dict[str, Dict]:
    """
    Fetch DataGolf in-play predictions.
    Returns dict keyed by player name with probability fields.
    Falls back to pre-tournament predictions if no live tournament running.
    """
    params = {}
    if api_key:
        params["key"] = api_key

    data = _get(DATAGOLF_INPLAY_URL, params=params)
    source_label = "datagolf_inplay"

    # If no live data, try pre-tournament
    if not data or not data.get("data"):
        data = _get(DATAGOLF_PRETOURNAMENT_URL, params=params)
        source_label = "datagolf_pretournament"

    if not data:
        logger.warning("DataGolf returned no data")
        return {}

    players: Dict[str, Dict] = {}
    rows = data.get("data") or data.get("players") or []

    for row in rows:
        name = row.get("player_name") or row.get("name", "")
        if not name:
            continue

        # In-play endpoint field names
        win_pct = row.get("win") or row.get("win_prob") or 0.0
        top5_pct = row.get("top_5") or row.get("top5") or 0.0
        top10_pct = row.get("top_10") or row.get("top10") or 0.0
        top20_pct = row.get("top_20") or row.get("top20") or 0.0

        # DataGolf returns percentages (0–100), convert to 0–1
        players[name] = {
            "name": name,
            "win_prob": float(win_pct) / 100.0 if win_pct else None,
            "top5_prob": float(top5_pct) / 100.0 if top5_pct else None,
            "top10_prob": float(top10_pct) / 100.0 if top10_pct else None,
            "top20_prob": float(top20_pct) / 100.0 if top20_pct else None,
            "data_sources": [source_label],
        }

    logger.info("DataGolf: loaded %d players", len(players))
    return players


# ---------------------------------------------------------------------------
# 2. ESPN Golf Scoreboard API
# ---------------------------------------------------------------------------

ESPN_SCOREBOARD_URL = (
    "https://site.api.espn.com/apis/site/v2/sports/golf/pga/scoreboard"
)


def _fetch_espn_scoreboard() -> Dict[str, Dict]:
    """
    Returns live leaderboard data from ESPN.
    Keys: rank, total_score, thru, today, round_scores, player_name.
    """
    data = _get(ESPN_SCOREBOARD_URL)
    if not data:
        logger.warning("ESPN scoreboard returned no data")
        return {}

    players: Dict[str, Dict] = {}

    events = data.get("events", [])
    for event in events:
        competitions = event.get("competitions", [])
        for comp in competitions:
            competitors = comp.get("competitors", [])
            for comp_entry in competitors:
                athlete = comp_entry.get("athlete", {})
                name = athlete.get("displayName", "")
                if not name:
                    continue

                stats = {s["name"]: s["value"] for s in comp_entry.get("statistics", [])}

                # Score vs par (may be string like "-5" or "E")
                score_str = comp_entry.get("score", "E")
                try:
                    total_score = int(score_str)
                except (ValueError, TypeError):
                    total_score = 0  # Even par

                position_str = comp_entry.get("status", {}).get("type", {}).get("shortDetail", "")
                rank_str = comp_entry.get("status", {}).get("position", {}).get("id", "")
                try:
                    rank = int(rank_str)
                except (ValueError, TypeError):
                    rank = None

                linescores = comp_entry.get("linescores", [])
                round_scores: List[Optional[int]] = []
                for ls in linescores:
                    val = ls.get("value")
                    try:
                        round_scores.append(int(val))
                    except (ValueError, TypeError):
                        round_scores.append(None)

                today = round_scores[-1] if round_scores else None
                thru_raw = comp_entry.get("status", {}).get("thru")
                try:
                    thru = int(thru_raw)
                except (ValueError, TypeError):
                    thru = 18 if position_str == "F" else None

                players[name] = {
                    "name": name,
                    "rank": rank,
                    "total_score": total_score,
                    "thru": thru,
                    "today": today,
                    "round_scores": round_scores,
                    "data_sources": ["espn"],
                }

    logger.info("ESPN: loaded %d players", len(players))
    return players


# ---------------------------------------------------------------------------
# 3. PGA Tour Stats API (unofficial)
# ---------------------------------------------------------------------------

PGATOUR_STATS_URL = "https://www.pgatour.com/api/v2/stats"
PGATOUR_LEADERBOARD_URL = "https://www.pgatour.com/api/v2/tournaments/current"


def _fetch_pgatour_leaderboard() -> Dict[str, Dict]:
    """
    Scrape the PGA Tour's current leaderboard JSON.
    Returns player stats including SG Total and world ranking.
    """
    headers = {
        "User-Agent": _HEADERS["User-Agent"],
        "Accept": "application/json",
        "x-api-key": "da2-gsrx5bibzbb4njvhl7t37wqyl4",  # Public key used by pgatour.com
    }

    players: Dict[str, Dict] = {}

    try:
        r = _SESSION.get(PGATOUR_LEADERBOARD_URL, headers=headers, timeout=10)
        if r.status_code != 200:
            return {}
        data = r.json()
    except Exception as exc:
        logger.debug("PGA Tour API error: %s", exc)
        return {}

    rows = (
        data.get("data", {})
        .get("leaderboardV2", {})
        .get("players", [])
    )

    for row in rows:
        player_info = row.get("player", {})
        name = player_info.get("displayName", "")
        if not name:
            continue

        world_rank = None
        rank_str = player_info.get("owgr")
        try:
            world_rank = int(rank_str)
        except (ValueError, TypeError):
            pass

        sg_total = None
        for stat in row.get("stats", []):
            if "strokes gained" in stat.get("statName", "").lower() and "total" in stat.get("statName", "").lower():
                try:
                    sg_total = float(stat["statValue"].replace("+", ""))
                except (ValueError, TypeError, AttributeError):
                    pass

        players[name] = {
            "name": name,
            "world_rank": world_rank,
            "sg_total": sg_total,
            "data_sources": ["pgatour"],
        }

    logger.info("PGA Tour API: loaded %d players", len(players))
    return players


# ---------------------------------------------------------------------------
# 4. The Odds API (bookmaker consensus)
# ---------------------------------------------------------------------------

ODDS_API_URL = "https://api.the-odds-api.com/v4/sports/golf_pga/odds"


def _fetch_bookmaker_odds(api_key: str) -> Dict[str, float]:
    """
    Fetch consensus bookmaker outright winner odds and convert to probabilities.
    Returns dict {player_name: win_probability (0–1)}.
    """
    if not api_key:
        return {}

    params = {
        "apiKey": api_key,
        "regions": "us,uk",
        "markets": "outrights",
        "oddsFormat": "decimal",
        "bookmakers": "fanduel,draftkings,betmgm,pinnacle,betway",
    }

    data = _get(ODDS_API_URL, params=params)
    if not data:
        logger.warning("The Odds API returned no data")
        return {}

    # Aggregate across books: average implied probability
    player_probs: Dict[str, List[float]] = {}

    for event in (data if isinstance(data, list) else []):
        for bookmaker in event.get("bookmakers", []):
            for market in bookmaker.get("markets", []):
                if market.get("key") != "outrights":
                    continue
                for outcome in market.get("outcomes", []):
                    name = outcome.get("name", "")
                    price = outcome.get("price", 0.0)
                    if name and price > 1.0:
                        implied = 1.0 / price
                        player_probs.setdefault(name, []).append(implied)

    # Average across books and normalise to sum=1
    result: Dict[str, float] = {}
    for name, probs in player_probs.items():
        result[name] = sum(probs) / len(probs)

    # Normalise (bookmakers include vig)
    total = sum(result.values())
    if total > 0:
        result = {k: v / total for k, v in result.items()}

    logger.info("The Odds API: loaded odds for %d players", len(result))
    return result


# ---------------------------------------------------------------------------
# 5. PGA Tour Recent Form (via DataGolf historical rounds)
# ---------------------------------------------------------------------------

DATAGOLF_HISTORY_URL = (
    "https://feeds.datagolf.com/preds/approach-skill"
    "?file_format=json"
)


def _fetch_recent_form(api_key: Optional[str] = None) -> Dict[str, Dict]:
    """
    Fetch recent-form stats: approach, off-the-tee, around-the-green skill scores.
    """
    params = {}
    if api_key:
        params["key"] = api_key
    data = _get(DATAGOLF_HISTORY_URL, params=params)
    if not data:
        return {}

    players: Dict[str, Dict] = {}
    for row in data.get("players", []) or []:
        name = row.get("player_name", "")
        if not name:
            continue
        players[name] = {
            "name": name,
            "approach_skill": row.get("approach_putt_gain"),
            "ott_skill": row.get("ott_gain"),
            "around_green_skill": row.get("arg_gain"),
            "data_sources": ["datagolf_skill"],
        }
    return players


# ---------------------------------------------------------------------------
# Main aggregator
# ---------------------------------------------------------------------------

class PGAScraper:
    """
    Aggregates data from all sources into a single unified player dict.
    Call `refresh()` to update — it returns the merged player database.
    """

    def __init__(self, odds_api_key: str = "", datagolf_api_key: str = ""):
        self.odds_api_key = odds_api_key
        self.datagolf_api_key = datagolf_api_key
        self._cache: Dict[str, Dict] = {}
        self._last_refresh: float = 0.0
        self._cache_ttl: float = 30.0  # seconds

    # ------------------------------------------------------------------

    def refresh(self, force: bool = False) -> Dict[str, Dict]:
        """
        Pull fresh data from all sources and merge.
        Results are cached for `_cache_ttl` seconds to avoid hammering APIs.
        """
        now = time.time()
        if not force and (now - self._last_refresh) < self._cache_ttl:
            return self._cache

        # Fetch from all sources in sequence
        dg_players = _fetch_datagolf(self.datagolf_api_key)
        espn_players = _fetch_espn_scoreboard()
        book_probs = _fetch_bookmaker_odds(self.odds_api_key)
        pga_players = _fetch_pgatour_leaderboard()

        # Start with DataGolf as the base (best probability source)
        merged: Dict[str, Dict] = {}

        def _get_or_create(name: str) -> Dict:
            if name not in merged:
                merged[name] = {
                    "name": name,
                    "rank": None,
                    "total_score": None,
                    "thru": None,
                    "today": None,
                    "win_prob": None,
                    "top5_prob": None,
                    "top10_prob": None,
                    "top20_prob": None,
                    "book_win_prob": None,
                    "sg_total": None,
                    "world_rank": None,
                    "data_sources": [],
                }
            return merged[name]

        # Merge DataGolf predictions
        for name, pdata in dg_players.items():
            p = _get_or_create(name)
            p.update({k: v for k, v in pdata.items() if k != "name" and v is not None})

        # Merge ESPN leaderboard
        espn_names = list(espn_players.keys())
        for name, edata in espn_players.items():
            canonical = fuzzy_match(name, list(merged.keys())) or name
            p = _get_or_create(canonical)
            for k in ("rank", "total_score", "thru", "today", "round_scores"):
                if edata.get(k) is not None:
                    p[k] = edata[k]
            if "espn" not in p["data_sources"]:
                p["data_sources"].append("espn")

        # Merge bookmaker odds
        book_names = list(book_probs.keys())
        for name, prob in book_probs.items():
            canonical = fuzzy_match(name, list(merged.keys())) or name
            p = _get_or_create(canonical)
            p["book_win_prob"] = prob
            if "odds_api" not in p["data_sources"]:
                p["data_sources"].append("odds_api")

        # Merge PGA Tour stats
        for name, pdata in pga_players.items():
            canonical = fuzzy_match(name, list(merged.keys())) or name
            p = _get_or_create(canonical)
            for k in ("world_rank", "sg_total"):
                if pdata.get(k) is not None:
                    p[k] = pdata[k]
            if "pgatour" not in p["data_sources"]:
                p["data_sources"].append("pgatour")

        self._cache = merged
        self._last_refresh = now
        logger.info("PGAScraper: merged data for %d players", len(merged))
        return merged

    def get_player(self, name: str, threshold: float = 0.70) -> Optional[Dict]:
        """Fuzzy-lookup a player by name."""
        candidates = list(self._cache.keys())
        match = fuzzy_match(name, candidates, threshold)
        return self._cache.get(match) if match else None

    def get_current_tournament(self) -> Optional[Dict]:
        """Return basic info about the current/upcoming PGA Tour event."""
        data = _get(ESPN_SCOREBOARD_URL)
        if not data:
            return None
        events = data.get("events", [])
        if not events:
            return None
        ev = events[0]
        return {
            "name": ev.get("name"),
            "short_name": ev.get("shortName"),
            "status": ev.get("status", {}).get("type", {}).get("description"),
            "season_type": ev.get("seasonType", {}).get("name"),
        }

    def leaderboard_summary(self, top_n: int = 20) -> List[Dict]:
        """Return top N players sorted by tournament rank."""
        players = [p for p in self._cache.values() if p.get("rank") is not None]
        players.sort(key=lambda x: x["rank"])
        return players[:top_n]
