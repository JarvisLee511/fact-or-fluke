"""Rebuild the database from the raw archive (safe any time: every load is an upsert). Only complete files
are read: the archive writes *.json.gz.tmp first and renames when done."""
from __future__ import annotations

import json

from ..config import DATA, RAW, ROOT
from ..ingest import espn
from . import db, history_odds, load, raw, stints, zones


def _seasons(kind: str):
    return sorted(p.name for p in (RAW / kind).glob("*") if p.is_dir())


def injuries(con, history: bool) -> int:
    """The daily run's injury reports (raw/injury/<day>/) and, with `history`, the past seasons' ones
    (raw/injury_hist/<season>/, scripts/backfill_injury.py)."""
    n = 0
    for kind in ("injury", "injury_hist") if history else ("injury",):
        for folder in _seasons(kind):
            batch = []
            for f in raw.files(kind, folder):
                batch += load.injury_rows(raw.read(f), f.name.split(".")[0])
            n += db.upsert(con, "injuries", batch)
    return n


def merge_stand_ins(con) -> int:
    """Move the players ESPN named before the league's index knew them to the ids the index has for them now
    (the archived box scores, play-by-play and rosters keep the stand-in ids). -> players moved."""
    known = espn.real_ids(con.execute("""
        select player_id, any_value(name), any_value(team_id) from (
            select player_id, name, team_id from player_games union all select player_id, name, team_id from players)
        where player_id >= ? group by 1""", [espn.ESPN_ID_BASE]).fetchall(), espn.player_index())
    for stand_in, pid in known.items():
        for table in ("player_games", "players"):
            con.execute(f"insert or replace into {table} select * replace (? as player_id) from {table} "
                        "where player_id = ?", [pid, stand_in])
            con.execute(f"delete from {table} where player_id = ?", [stand_in])
        con.execute("update pbp set person_id = ? where person_id = ?", [pid, stand_in])
    return len(known)


def _passes_by_team(con) -> None:
    """A passes table from before its rows said which team they were made for is dropped: build loads it again."""
    if not con.execute("select 1 from duckdb_columns() where table_name = 'passes' and column_name = 'team_code'"
                       ).fetchall():
        con.execute("drop table passes")
        con.execute(db.SCHEMA)


def build(seasons: set[str] | None = None) -> dict[str, int]:
    """Load the archive. `seasons` limits the per-season files to those seasons: the daily run reloads only the
    current one, since past seasons never change. None (scripts/build_db.py) reloads everything."""
    from ..betting import odds_rows

    con = db.connect()
    counts: dict[str, int] = {}

    def add(table: str, rows: list[dict]):
        counts[table] = counts.get(table, 0) + db.upsert(con, table, rows)

    def _wanted(kind: str):
        return [s for s in _seasons(kind) if seasons is None or s in seasons]

    _passes_by_team(con)
    for season in _wanted("schedule"):
        fs = raw.files("schedule", season)
        if fs:
            add("games", load.schedule_rows(raw.read(fs[-1]), season))
    latest_index = max((f for s in _seasons("players") for f in raw.files("players", s)), default=None,
                       key=lambda p: (p.parent.name, p.name))       # newest season first: its rosters are today's
    if latest_index:
        con.execute("delete from players where player_id >= ?", [espn.ESPN_ID_BASE])   # stand-ins since merged or gone
        add("players", load.player_rows(raw.read(latest_index)))
    for kind, loader, table in (("box", load.box_rows, "player_games"), ("pbp", load.pbp_rows, "pbp")):
        for season in _wanted("games"):
            batch: list[dict] = []
            for f in raw.files("games", season, kind):
                batch += loader(raw.read(f))
                if len(batch) > 200_000:
                    add(table, batch)
                    batch = []
            add(table, batch)
    counts["stand_ins_merged"] = merge_stand_ins(con)
    counts.update(stints.build(con, seasons))
    if seasons is None:     # past seasons only, for the backtest; the daily run has no use for it
        con.execute("delete from odds_history")         # rebuilt whole, so a changed match leaves nothing stale
        add("odds_history", history_odds.rows(con))
    for season in sorted(seasons) if seasons else _seasons("shots"):
        con.execute("delete from shots where derived and season = ?", [season])
        for f in raw.files("shots", season):
            st = "Playoffs" if f.name.startswith("Playoffs") else "Regular Season"
            add("shots", load.shot_rows(raw.read(f), season, st))
        counts["shots_from_pbp"] = counts.get("shots_from_pbp", 0) + zones.fill(con, season)
    for season in _wanted("dash"):
        for day in sorted(p.name for p in (RAW / "dash" / season).glob("*")):
            for f in raw.files("dash", season, day):
                add("dash", load.dash_rows(raw.read(f), season, day, f.name.split(".")[0]))
    wanted, loaded = _wanted("passes"), {s for (s,) in con.execute("select distinct season from passes").fetchall()}
    for season in _seasons("passes"):
        if season in loaded and season not in wanted:
            continue
        for day in sorted(p.name for p in (RAW / "passes" / season).glob("*")):
            batch = []
            for f in raw.files("passes", season, day):
                batch += load.pass_rows(raw.read(f), season, day)
            add("passes", batch)
    counts["injuries"] = injuries(con, history=seasons is None)
    con.execute("delete from odds where taken_at >= commence_utc::timestamptz")   # live odds loaded before
    for day in _seasons("odds"):
        for f in raw.files("odds", day):
            add("odds", odds_rows(raw.read(f)))
    for p in sorted((DATA / "snapshots" / "odds").glob("*/*.json")) + sorted(
            (ROOT / "private" / "snapshots" / "odds").glob("*/*.json")):
        add("odds", odds_rows(json.loads(p.read_text(encoding="utf-8"))))
    con.close()
    return counts
