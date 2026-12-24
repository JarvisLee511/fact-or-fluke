"""What the database build puts right on the way in (fof.store.build)."""
import duckdb

from fof.store import build, db

BASE = build.espn.ESPN_ID_BASE


def _con():
    con = duckdb.connect(":memory:")
    con.execute(db.SCHEMA)
    return con


def test_a_player_espn_named_first_moves_to_his_real_id(monkeypatch):
    """12/24: Jonas Aidoo and Zack Austin had played under stand-in ids; the league's index has them by now."""
    con, late, unknown = _con(), BASE + 1, BASE + 2
    db.upsert(con, "player_games", [
        dict(game_id="g1", player_id=late, team_id=10, name="Zack Austin", seconds=600, pts=4),
        dict(game_id="g2", player_id=7, team_id=10, name="Zack Austin", seconds=300, pts=2),
        dict(game_id="g1", player_id=unknown, team_id=11, name="Tyreke Key", seconds=60, pts=0)])
    db.upsert(con, "players", [dict(player_id=late, name="Zack Austin", team_id=10), dict(player_id=7, name="Zack Austin")])
    db.upsert(con, "pbp", [dict(game_id="g1", action_number=1, person_id=late), dict(game_id="g1", action_number=2, person_id=8),
                           dict(game_id="g1", action_number=3, person_id=unknown)])
    monkeypatch.setattr(build.espn, "player_index", lambda: [
        dict(PERSON_ID=7, PLAYER_FIRST_NAME="Zack", PLAYER_LAST_NAME="Austin", TEAM_ID=10, ROSTER_STATUS=1),
        dict(PERSON_ID=8, PLAYER_FIRST_NAME="Braden", PLAYER_LAST_NAME="Key", TEAM_ID=11, ROSTER_STATUS=1)])
    assert build.merge_stand_ins(con) == 1
    assert con.execute("select game_id, player_id, pts from player_games order by all").fetchall() == [
        ("g1", 7, 4), ("g1", unknown, 0), ("g2", 7, 2)]                # another Key on his team is not him
    assert con.execute("select player_id from players").fetchall() == [(7,)]
    assert con.execute("select person_id from pbp order by action_number").fetchall() == [(7,), (8,), (unknown,)]


def test_a_passes_table_without_teams_is_made_again():
    con = _con()
    con.execute("drop table passes")
    con.execute("create table passes (season VARCHAR, as_of DATE, player_id BIGINT, passer_id BIGINT, "
                "PRIMARY KEY (season, as_of, player_id, passer_id))")
    con.execute("insert into passes values ('2025-26', '2026-07-01', 1, 2)")
    build._passes_by_team(con)
    row = dict(season="2025-26", as_of="2026-07-01", player_id=1, passer_id=2, ast=3)
    db.upsert(con, "passes", [dict(row, team_code="LAC"), dict(row, team_code="CLE")])
    build._passes_by_team(con)                                         # with teams it stays as it is
    assert con.execute("select team_code from passes order by 1").fetchall() == [("CLE",), ("LAC",)]
