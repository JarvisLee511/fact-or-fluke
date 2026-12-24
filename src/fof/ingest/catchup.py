"""What the archive still lacks, and asking for it without holding up the morning.

A day can be missed (the laptop off, stats.nba.com down, one game that would not load), so each morning looks at
the whole season and not only at last night: finished games without a box score or play-by-play, dates without
their shot chart, players who have played since their passes were last read. One run makes good a gap of any
length; when the source stops answering, or the time for it is up, the next morning asks for the rest.
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import date
from time import monotonic

from ..store import raw
from . import nbastats as ns
from .http import FetchError

FAILURES = 3        # unanswered requests in a row: the source is down, not one document

log = logging.getLogger(__name__)


class Patience:
    """Asks for things the morning can do without, until `seconds` are up or nothing answers any more."""

    def __init__(self, seconds: float):
        self.until, self.unanswered, self.left = monotonic() + seconds, 0, 0

    def ask(self, what: str, fetch: Callable[[], object]) -> bool:
        """True when `fetch` worked. A refusal (404) or a document that cannot be read costs only itself."""
        if self.unanswered >= FAILURES or monotonic() > self.until:
            self.left += 1
            return False
        try:
            fetch()
        except (FetchError, LookupError, TypeError, ValueError) as e:
            silent = isinstance(e, FetchError) and (e.status in (None, 429) or not 400 <= e.status < 500)
            self.unanswered = self.unanswered + 1 if silent else 0
            log.warning("%s: %s: %s", what, type(e).__name__, e)
            return False
        self.unanswered = 0
        return True


def day_of(game: dict) -> date:
    return date.fromisoformat(game["gameDateEst"][:10])


def games(schedule: list[dict], season: str, until: date) -> list[dict]:
    """The finished games through `until` without a box score or without play-by-play, latest first."""
    return sorted((g for g in schedule if g["gameStatus"] == 3 and day_of(g) <= until
                   and not all(raw.exists("games", season, kind, g["gameId"]) for kind in ("box", "pbp"))),
                  key=lambda g: (g["gameDateEst"], g["gameId"]), reverse=True)


def shot_days(schedule: list[dict], season: str, until: date) -> list[date]:
    """The dates through `until` with a finished regular-season game no archived shot chart has, latest first."""
    have = {r["GAME_ID"] for f in raw.files("shots", season)
            for r in ns.result_sets(raw.read(f)).get("Shot_Chart_Detail", [])}
    return sorted({day_of(g) for g in schedule if g["gameStatus"] == 3 and day_of(g) <= until
                   and g["gameId"].startswith("002") and g["gameId"] not in have}, reverse=True)


def passers(schedule: list[dict], season: str) -> list[int]:
    """The players who have played a regular-season game since their passes were last read (a snapshot holds the
    games before its day). Those with a stand-in id (fof.ingest.espn) are nobody stats.nba.com knows."""
    from .espn import ESPN_ID_BASE
    read = {int(f.name.split(".")[0]): d.name for d in sorted(raw.RAW.joinpath("passes", season).glob("*"))
            for f in raw.files("passes", season, d.name)}
    last: dict[int, str] = {}
    for g in schedule:
        if g["gameStatus"] == 3 and g["gameId"].startswith("002") and raw.exists("games", season, "box", g["gameId"]):
            box = raw.load("games", season, "box", g["gameId"])["boxScoreTraditional"]
            for p in box["homeTeam"]["players"] + box["awayTeam"]["players"]:
                if p["statistics"].get("minutes"):
                    last[p["personId"]] = max(last.get(p["personId"], ""), g["gameDateEst"][:10])
    return sorted(p for p, d in last.items() if p < ESPN_ID_BASE and d >= read.get(p, ""))
