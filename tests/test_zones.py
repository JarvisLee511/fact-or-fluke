"""Shot zones from play-by-play coordinates (fof.store.zones)."""
from datetime import date

import duckdb
import pytest

from fof.store import db, zones

SPOTS = [       # x across and y out from the basket in tenths of a foot, points tried, distance -> the chart's zone
    (0, 10, 2, 1, "Restricted Area", ""), (39, 0, 2, 4, "Restricted Area", ""), (41, 0, 2, 4, "In The Paint (Non-RA)", ""),
    (79, 100, 2, 13, "In The Paint (Non-RA)", ""), (90, 100, 2, 13, "Mid-Range", ""), (0, 150, 2, 15, "Mid-Range", ""),
    (-225, 20, 3, 23, "Left Corner 3", "Left Side(L)"), (225, 87, 3, 24, "Right Corner 3", "Right Side(R)"),
    (225, 95, 3, 24, "Above the Break 3", "Right Side Center(RC)"), (0, 250, 3, 25, "Above the Break 3", "Center(C)"),
    (-150, 200, 3, 25, "Above the Break 3", "Left Side Center(LC)"), (10, 430, 3, 43, "Backcourt", "Back Court(BC)")]


@pytest.fixture
def con():
    con = duckdb.connect(":memory:")
    con.execute(db.SCHEMA)
    for gid in ("g1", "g2"):
        con.execute("insert into games (game_id, season, season_type, game_date, status) "
                    "values (?, '2026-27', 'Regular Season', '2026-12-20', 3)", [gid])
    return con


def _shot(con, gid, n, x, y, value, distance, person=1):
    con.execute("insert into pbp (game_id, action_number, period, team_id, person_id, action_type, sub_type, is_fg, "
                "shot_result, shot_value, shot_distance, x, y) values (?, ?, 1, 10, ?, 'Made Shot', 'Jump Shot', true, "
                "'Made', ?, ?, ?, ?)", [gid, n, person, value, distance, x, y])


def test_every_line_on_the_floor(con):
    for n, (x, y, value, distance, *_) in enumerate(SPOTS, 1):
        _shot(con, "g1", n, x + 0.1, y, value, distance)               # not whole feet: stats.nba.com's own
    assert zones.fill(con, "2026-27") == len(SPOTS)
    got = con.execute("select zone_basic, zone_area, made, game_date, derived from shots order by event_id").fetchall()
    assert [g[:2] for g in got] == [s[4:] for s in SPOTS]
    assert set(g[2:] for g in got) == {(True, date(2026, 12, 20), True)}


def test_whole_feet_are_espns_and_read_a_quarter_of_a_foot_high(con):
    _shot(con, "g1", 1, 220, 90, 3, 24)                 # 9 feet out by ESPN's count, 8.75 by the shot chart's
    _shot(con, "g2", 1, 220, 90, 3, 24)
    _shot(con, "g2", 2, 100.4, 90, 2, 13)               # the same spot in a game with exact coordinates
    zones.fill(con, "2026-27")
    assert con.execute("select game_id, zone_basic from shots where event_id = 1 order by 1").fetchall() == [
        ("g1", "Right Corner 3"), ("g2", "Above the Break 3")]


def test_a_game_with_its_shot_chart_is_left_alone(con):
    _shot(con, "g1", 1, 0, 10, 2, 1)
    _shot(con, "g2", 1, 0, 10, 2, 1)
    con.execute("insert into shots (game_id, event_id, season, zone_basic) values ('g1', 1, '2026-27', 'Mid-Range')")
    assert zones.fill(con, "2026-27") == 1
    assert con.execute("select game_id, zone_basic, derived from shots order by 1").fetchall() == [
        ("g1", "Mid-Range", None), ("g2", "Restricted Area", True)]
