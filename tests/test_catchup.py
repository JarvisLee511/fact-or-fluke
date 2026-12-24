"""What the archive lacks after missed mornings, and asking for it (fof.ingest.catchup)."""
from datetime import date

import pytest

from fof.ingest import catchup
from fof.ingest.espn import ESPN_ID_BASE
from fof.ingest.http import FetchError
from fof.store import raw

SEASON = "2026-27"


@pytest.fixture(autouse=True)
def archive(tmp_path, monkeypatch):
    monkeypatch.setattr(raw, "RAW", tmp_path / "raw")


def game(gid, day, status=3):
    return {"gameId": gid, "gameDateEst": f"{day}T00:00:00Z", "gameStatus": status}


def box(gid, *players):
    raw.save({"boxScoreTraditional": {"homeTeam": {"players": [
        {"personId": p, "statistics": {"minutes": m}} for p, m in players]}, "awayTeam": {"players": []}}},
        "games", SEASON, "box", gid)


def test_games_without_a_box_score_or_without_play_by_play_are_missing_whenever_they_were():
    """12/24: the 18 games of 11/7 and 12/14, two mornings the laptop was off, had been missing ever since."""
    sched = [game("0022600001", "2026-11-07"), game("0022600002", "2026-12-14"), game("0022600003", "2026-12-23"),
             game("0022600004", "2026-12-24"), game("0022600005", "2026-12-23", status=1)]
    for gid, kinds in (("0022600002", ["box"]), ("0022600003", ["box", "pbp"])):
        for kind in kinds:
            raw.save({}, "games", SEASON, kind, gid)
    assert [g["gameId"] for g in catchup.games(sched, SEASON, date(2026, 12, 23))] == ["0022600002", "0022600001"]


def test_shot_charts_are_missing_by_game_not_by_file():
    raw.save({"resultSets": [{"name": "Shot_Chart_Detail", "headers": ["GAME_ID"], "rowSet": [["0022600001"]]}]},
             "shots", SEASON, "RegularSeason_20261020_20261031")
    sched = [game("0022600001", "2026-10-30"), game("0022600002", "2026-10-30"),       # the second ended late
             game("0022600003", "2026-11-02"), game("0062600001", "2026-12-15")]       # a cup final has no shot chart
    assert catchup.shot_days(sched, SEASON, date(2026, 12, 23)) == [date(2026, 11, 2), date(2026, 10, 30)]


def test_passes_are_asked_for_when_a_player_has_played_since_his_last_snapshot():
    """After a gap, everyone who played in it, not only last night's players."""
    sched = [game("0022600001", "2026-12-18"), game("0022600002", "2026-12-20"), game("0022600003", "2026-12-23")]
    box("0022600001", (1, "PT30M00.00S"), (2, "PT30M00.00S"), (3, "PT30M00.00S"))
    box("0022600002", (2, "PT12M00.00S"), (4, ""), (ESPN_ID_BASE + 9, "PT05M00.00S"))
    box("0022600003", (5, "PT01M00.00S"))
    for pid in (1, 2):
        raw.save({}, "passes", SEASON, "2026-12-19", str(pid))         # covers the games up to 12/18
    raw.save({}, "passes", SEASON, "2026-12-18", "3")                  # taken the morning of his game
    assert catchup.passers(sched, SEASON) == [2, 3, 5]                 # 4 did not play, the stand-in is unknown there


def test_a_source_that_stops_answering_is_not_asked_all_night():
    asked = []

    def answer(status):
        def fetch():
            asked.append(status)
            if status != 200:
                raise FetchError("https://stats.nba.com/stats/x", status)
        return fetch

    spare = catchup.Patience(60)
    assert [spare.ask("x", answer(s)) for s in (None, 200, 404, None, 503, None, 200, 200)] == [
        False, True, False, False, False, False, False, False]
    assert asked == [None, 200, 404, None, 503, None] and spare.left == 2      # three in a row: the rest tomorrow
    assert catchup.Patience(-1).ask("x", answer(200)) is False and len(asked) == 6         # no time for any of it


def test_a_document_that_cannot_be_read_costs_only_itself():
    spare = catchup.Patience(60)
    assert [spare.ask("game", lambda: {}["boxscore"]) for _ in range(4)] == [False] * 4
    assert spare.ask("game", lambda: None)
