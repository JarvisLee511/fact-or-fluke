import json
from datetime import date
from types import SimpleNamespace

import duckdb
import numpy as np
import pytest

from fof.config import previous_season
from fof.facts import families, text
from fof.store import db


def test_peer_baseline_pools_the_closest_roles_and_never_the_player_himself(monkeypatch):
    monkeypatch.setattr(families, "ROLE_PEERS", 2)
    role = {1: np.array([0.0, 0.0]), 2: np.array([0.1, 0.0]), 3: np.array([0.2, 0.0]), 4: np.array([5.0, 5.0])}
    ctx = SimpleNamespace(role=role, name={1: "A", 2: "B", 3: "C", 4: "D"})
    base = families.peer_baseline(ctx, [(1, 10, 20), (2, 4, 20), (3, 6, 20), (4, 20, 20)])
    assert base[1] == (0.25, ["B", "C"])            # B and C: (4 + 6) / 40, never A's own 10/20
    assert base[4] == (0.25, ["C", "B"])


@pytest.fixture
def con():
    con = duckdb.connect(":memory:")
    con.execute(db.SCHEMA)
    return con


def _played(con, *games):
    """Regular-season games of 2026-27: (game id, day, {player id: team})."""
    for gid, day, players in games:
        con.execute("insert into games (game_id, season, season_type, game_date, tip_utc, status) "
                    "values (?, '2026-27', 'Regular Season', ?, ?, 3)", [gid, day, f"{day} 23:00:00"])
        for pid, team in players.items():
            con.execute("insert into player_games (game_id, player_id, team_code, name, seconds, fg3a, fga) "
                        "values (?, ?, ?, ?, 1800, 10, 15)", [gid, pid, team, f"Player {pid}"])


def _dash(con, day, measure, **row):
    con.execute("insert into dash values ('2026-27', ?, ?, 1, 'BOS', ?)",
                [day, measure, json.dumps({"PLAYER_ID": 1, "PLAYER_NAME": "Player 1", **row})])


def test_catch_and_shoot_share_is_off_the_catch_over_off_the_catch_and_pull_up(con, monkeypatch):
    """12/24: the share was catch-and-shoot threes over the threes in the box scores, cut off at 100% where the
    box scores were games short: Mikal Bridges, 118 of 118. Both counts now come from one tracking snapshot."""
    _played(con, ("g1", "2026-12-18", {1: "BOS"}), ("g2", "2026-12-22", {1: "BOS"}))      # 20 threes in the box scores
    _dash(con, "2026-12-18", "CatchShoot", CATCH_SHOOT_FG3A=100, CATCH_SHOOT_FG3M=40)
    _dash(con, "2026-12-18", "PullUpShot", PULL_UP_FG3A=17, PULL_UP_FG3M=5)
    _dash(con, "2026-12-19", "CatchShoot", CATCH_SHOOT_FG3A=125, CATCH_SHOOT_FG3M=50)
    _dash(con, "2026-12-19", "PullUpShot", PULL_UP_FG3A=20, PULL_UP_FG3M=6)
    _dash(con, "2026-12-20", "CatchShoot", CATCH_SHOOT_FG3A=131, CATCH_SHOOT_FG3M=52)    # its pull-ups did not arrive
    seen = []
    monkeypatch.setattr(families, "peer_baseline", lambda ctx, rows: seen.extend(rows) or {})
    families.shooting_style(families.Context(con, "2026-27"))
    assert seen[0] == (1, 125, 145)                                   # not 131 with the 20 of the day before
    seen.clear()
    families.shooting_style(families.Context(con, "2026-27", date(2026, 12, 18)))
    assert seen[0] == (1, 100, 117)                                   # what that morning knew


def _passes(con, *rows, day="2026-12-19"):
    for player, passer, team, ast in rows:
        con.execute("insert into passes values ('2026-27', ?, ?, ?, ?, ?, 50, ?, 5, 10, 2, 5)",
                    [day, player, passer, team, f"{passer}, Player", ast])


def test_assists_to_and_from_traded_teammates_count(con):
    """12/24: only pairs on one team today were counted, so a traded teammate's assists were missing from the
    passer's total (Nikola Jokić to Jamal Murray) and from what everyone else on the team did."""
    _played(con, ("g1", "2026-11-02", {1: "LAC", 2: "CLE", 3: "CLE", 4: "LAC", 5: "CLE"}),
            ("g2", "2026-12-18", {1: "CLE", 2: "CLE", 3: "UTA", 4: "LAC", 5: "CLE"}))       # 1 came, 3 went
    _passes(con, (2, 1, "CLE", 30), (3, 1, "CLE", 20), (5, 1, "CLE", 10), (4, 1, "LAC", 50),
            (2, 5, "CLE", 10), (3, 5, "CLE", 10), (5, 2, "CLE", 20))
    facts = {(c["subject_id"], c["detail"]["receiver"]): c for c in families.assists(families.Context(con, "2026-27"))}
    c = facts[1, "Player 2"]
    assert (c["k"], c["n"]) == (30, 60)                                # the 20 to player 3 are among his assists
    assert (c["n0"], c["p0"]) == (40, 0.25)                            # and those 5 gave him among the others'
    assert c["detail"]["since_trade"] == "CLE"                         # his 50 for the Clippers are not
    assert text.basis({**c, "family": "ast_partner"}, "2026-27")[1].endswith("his assists for CLE only")
    assert "since_trade" not in facts[5, "Player 2"]["detail"]
    assert not {r for _, r in facts} & {"Player 3", "Player 4"}        # partners are teammates of today


def test_a_pair_reunited_on_a_new_team_is_one_pair(con):
    _played(con, ("g1", "2026-11-02", {1: "LAC", 2: "LAC"}), ("g2", "2026-12-18", {1: "CLE", 2: "CLE"}))
    _passes(con, (2, 1, "LAC", 7), (2, 1, "CLE", 5), (2, 3, "CLE", 1), (2, 4, "CLE", 1), (2, 5, "CLE", 1))
    c = next(c for c in families.passes(families.Context(con, "2026-27"))
             if c["family"] == "pass_fg" and c["detail"]["passer"] == "Player 1")
    assert (c["k"], c["n"], c["n0"]) == (10, 20, 30)                   # both teams' shots, against the other three's


def test_a_past_morning_sees_only_its_own_games_and_snapshots(con):
    _played(con, ("g1", "2026-11-02", {1: "BOS"}), ("g2", "2026-11-05", {1: "MIA"}))
    _passes(con, (1, 2, "BOS", 3), day="2026-11-04")
    _passes(con, (1, 2, "BOS", 9), day="2026-11-06")
    then = families.Context(con, "2026-27", date(2026, 11, 5))
    assert then.team == {1: "BOS"} and then.passes("ast") == [(3,)]    # the game of 11/5 is that evening's
    assert families.Context(con, "2026-27").team == {1: "MIA"}


def test_previous_season():
    assert previous_season("2026-27") == "2025-26"
    assert previous_season("2000-01") == "1999-00"


def test_every_family_has_its_sentences_in_both_directions():
    detail = dict(passer="P", receiver="R", touch="drive", zone="rim", quarter=3, peers=["X", "Y", "Z"],
                  own=0.48, league_clutch=0.44, league_other=0.47)
    named = {"touch_shoot": "touch_shoot:drive", "touch_pass": "touch_pass:elbow", "zone_fg": "zone_fg:mid"}
    for fam in families.FAMILIES:
        for k in (30, 70):
            c = dict(family=named.get(fam, fam), subject="S", k=k, n=100, p0=0.5, detail=detail, scanned=50, luck=2.0)
            zh, en = text.sentence(c)
            assert "S" in zh and "S" in en
            assert text.basis(c, "2025-26")[0].startswith("根據 100 ")
            assert text.verdict(c, "fluke")[0].startswith("光靠運氣，每 25 ")       # 2 expected among 50
    assert {cfg["kind"] for cfg in families.FAMILIES.values()} <= set(text.KIND)
