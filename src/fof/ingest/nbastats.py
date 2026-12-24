"""Thin client for stats.nba.com, the endpoints behind nba.com's own stats pages."""
from __future__ import annotations

import json
from urllib.parse import urlencode

from .http import FetchError, fetch

STATS_HEADERS = {
    "Referer": "https://www.nba.com/",
    "Origin": "https://www.nba.com",
    "x-nba-stats-origin": "stats",
    "x-nba-stats-token": "true",
}


def get_json(endpoint: str, **params) -> dict:
    return fetch_json(endpoint, params)


def fetch_json(endpoint: str, params: dict, timeout: float | None = None, retries: int | None = None) -> dict:
    url = f"https://stats.nba.com/stats/{endpoint}?" + urlencode(params)
    body = fetch(url, STATS_HEADERS, timeout=timeout, retries=retries)
    try:
        return json.loads(body)
    except ValueError:                  # a page about something being wrong is no answer either
        raise FetchError(url, 200, body) from None


def result_sets(payload: dict) -> dict[str, list[dict]]:
    """Flatten the classic {resultSets: [{name, headers, rowSet}]} shape into {name: [row dicts]}."""
    sets = payload.get("resultSets") or payload.get("resultSet") or []
    if isinstance(sets, dict):
        sets = [sets]
    return {s["name"]: [dict(zip(s["headers"], row)) for row in s["rowSet"]] for s in sets}


LEAGUE_DASH_DEFAULTS = dict(
    College="", Conference="", Country="", DateFrom="", DateTo="", Division="", DraftPick="",
    DraftYear="", GameScope="", Height="", LastNGames=0, LeagueID="00", Location="", Month=0,
    OpponentTeamID=0, Outcome="", PORound=0, PerMode="Totals", PlayerExperience="",
    PlayerOrTeam="Player", PlayerPosition="", SeasonSegment="", SeasonType="Regular Season",
    StarterBench="", TeamID=0, VsConference="", VsDivision="", Weight="",
)
