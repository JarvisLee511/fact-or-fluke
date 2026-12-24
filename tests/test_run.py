import logging
import subprocess
import sys
import time
from datetime import date, datetime, timedelta

import pytest

from fof import cloud, run
from fof.config import ET
from fof.ingest.http import FetchError


def _git(repo, *args) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout


def test_a_rerun_with_nothing_staged_commits_nothing_and_warns_nothing(tmp_path, caplog):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.name", "test")
    _git(tmp_path, "config", "user.email", "test@example.com")
    (tmp_path / "ledger.jsonl").write_text("{}\n")
    _git(tmp_path, "add", "ledger.jsonl")
    with caplog.at_level(logging.WARNING, logger="fof"):
        run._commit("ledger 2026-11-02", tmp_path)
        run._commit("ledger 2026-11-02", tmp_path)      # the same day again: nothing new
    assert _git(tmp_path, "log", "--format=%s").splitlines() == ["ledger 2026-11-02"]
    assert not caplog.records


def _commit_file(repo, name, message):
    (repo / name).write_text(message + "\n")
    _git(repo, "add", name)
    _git(repo, "commit", "-q", "-m", message)


def _clones(tmp_path):
    """The private repo's remote, the laptop's clone (at private/, where the run looks) and a cloud workflow's."""
    seed, remote = tmp_path / "seed", tmp_path / "remote.git"
    seed.mkdir()
    _git(seed, "init", "-q")
    _git(seed, "config", "user.name", "test")
    _git(seed, "config", "user.email", "test@example.com")
    _commit_file(seed, "README", "start")
    subprocess.run(["git", "clone", "-q", "--bare", str(seed), str(remote)], check=True, capture_output=True)
    clones = []
    for name in ("private", "cloud"):
        d = tmp_path / name
        subprocess.run(["git", "clone", "-q", str(remote), str(d)], check=True, capture_output=True)
        _git(d, "config", "user.name", "test")
        _git(d, "config", "user.email", "test@example.com")
        clones.append(d)
    return remote, *clones


def test_a_push_the_cloud_beat_is_pulled_again_and_retried(tmp_path, monkeypatch):
    remote, laptop, cloud = _clones(tmp_path)
    _commit_file(laptop, "ledger.jsonl", "ledger 2026-11-07")
    real, raced = run._git, []

    def racing(args, repo=None):            # the cloud pushes a snapshot between the laptop's pull and its push
        if args[0] == "push" and not raced:
            raced.append(True)
            _commit_file(cloud, "snapshot.json", "odds snapshot")
            _git(cloud, "push", "-q")
        return real(args, repo)

    monkeypatch.setattr(run, "_git", racing)
    monkeypatch.setattr(run, "sleep", lambda s: None)
    assert run._push(laptop)
    assert _git(remote, "log", "--format=%s").splitlines() == ["ledger 2026-11-07", "odds snapshot", "start"]


def test_a_day_already_done_makes_the_push_its_run_could_not(tmp_path, monkeypatch):
    remote, laptop, _ = _clones(tmp_path)
    _commit_file(laptop, "ledger.jsonl", "ledger 2026-11-07")        # committed, every push refused
    for name, path in (("ROOT", tmp_path), ("DATA", tmp_path / "data"), ("STATE", tmp_path / "state")):
        monkeypatch.setattr(run, name, path)
    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", list(root.handlers))      # main() adds a stdout handler
    monkeypatch.setattr(cloud, "PRIVATE", laptop)                      # no watch table: nothing to start
    run._save_state(date(2026, 11, 7), {"emailed": True})
    assert not run._unpushed(tmp_path / "cloud") and run._unpushed()
    assert run.main(["--day", "2026-11-07"]) == 0
    assert _git(remote, "log", "-1", "--format=%s").strip() == "ledger 2026-11-07" and not run._unpushed()


def test_an_odds_api_that_is_down_is_waited_for_until_the_noon_cutoff(tmp_path, monkeypatch):
    now = [datetime(2026, 11, 7, 9, 30, tzinfo=ET)]
    slow = []
    tonight = {"gameId": "0022600189", "gameDateEst": "2026-11-07T00:00:00Z", "gameStatus": 1,
               "gameDateTimeUTC": "2026-11-08T00:00:00Z"}

    def down(*args, **kwargs):
        raise FetchError("https://api.the-odds-api.com/v4/sports/basketball_nba/odds?apiKey=secret", 503)

    monkeypatch.setattr(run, "ROOT", tmp_path)                                 # no private repo: no git
    monkeypatch.setattr(run, "now_et", lambda: now[0])
    monkeypatch.setattr(run.raw, "RAW", tmp_path / "raw")
    monkeypatch.setenv("ODDS_API_KEY", "secret")
    monkeypatch.setattr(run.odds, "snapshot", down)
    monkeypatch.setattr(run.collect, "schedule",
                        lambda season, day, **kw: {"leagueSchedule": {"gameDates": [{"games": [tonight]}]}})
    monkeypatch.setattr(run.collect, "dashboards", lambda *args, **kwargs: slow.append("dashboards"))
    monkeypatch.setattr(run.collect, "player_index", lambda *args, **kwargs: None)
    monkeypatch.setattr(run.injury, "latest_stamps", lambda season: [])
    info = run.collect_day(date(2026, 11, 7), force=False)
    assert info["go"] is False and info["odds"] is False and not slow          # stopped before the slow fetches
    now[0] = datetime(2026, 11, 7, 12, 0, tzinfo=ET)
    info = run.collect_day(date(2026, 11, 7), force=False)
    assert info["go"] is True and info["odds"] is False and slow == ["dashboards"]


def test_a_stats_nba_that_does_not_answer_sends_the_morning_to_espn(tmp_path, monkeypatch):
    """11/11-11/16: stats.nba.com left every request hanging; each morning failed at its first fetch."""
    now = [datetime(2026, 11, 17, 6, 0, tzinfo=ET)]

    def hangs(*args, **kwargs):
        raise FetchError("https://stats.nba.com/stats/scheduleleaguev2", None, b"The read operation timed out")

    def game(gid, day, status, espn_id):
        return {"gameId": gid, "gameDateEst": f"{day}T00:00:00Z", "gameStatus": status, "espnId": espn_id,
                "postponedStatus": "N", "homeTeam": {"teamTricode": "BOS", "teamId": 1610612738},
                "awayTeam": {"teamTricode": "MIA", "teamId": 1610612748}}

    converted = []

    def convert(g, season, ids):
        converted.append(g["gameId"])
        for kind in ("box", "pbp"):
            run.raw.save({}, "games", season, kind, g["gameId"])

    monkeypatch.setattr(run, "ROOT", tmp_path)                                 # no private repo: no git
    monkeypatch.setattr(run, "now_et", lambda: now[0])
    monkeypatch.delenv("ODDS_API_KEY", raising=False)
    monkeypatch.setattr(run.raw, "RAW", tmp_path / "raw")
    monkeypatch.setattr(run.collect, "schedule", hangs)
    run.raw.save({"leagueSchedule": {"gameDates": [{"games": [
        game("0022600239", "2026-11-15", 3, "11"), game("0022600240", "2026-11-16", 3, "12"),
        game("0022600241", "2026-11-17", 1, "13")]}]}}, "schedule", "2026-27", "2026-11-10")
    monkeypatch.setattr(run.espn, "schedule", lambda base, base_day, day, also: {**base, "source": "espn"})
    monkeypatch.setattr(run.espn, "game", convert)
    monkeypatch.setattr(run.espn, "player_index", lambda: [])
    monkeypatch.setattr(run.espn, "rosters", lambda ids, teams: {"source": "espn", "teams": sorted(teams)})
    monkeypatch.setattr(run.injury, "latest_stamps", lambda season: [])
    info = run.collect_day(date(2026, 11, 17), force=False)
    assert info["source"] == "espn" and info["complete"] and info["go"] is False      # ready, but before 08:30
    assert converted == ["0022600240", "0022600239"]               # every finished game the archive lacked, newest first
    assert run.raw.load("schedule", "2026-27", "2026-11-17")["source"] == "espn"
    assert not run.raw.exists("players", "2026-27", "2026-11-17")
    now[0] = datetime(2026, 11, 17, 8, 30, tzinfo=ET)
    info = run.collect_day(date(2026, 11, 17), force=False)
    assert info["go"] is True and info["finals"] == info["scheduled"] == 1
    assert converted == ["0022600240", "0022600239"]               # nothing converted twice
    assert run.raw.load("players", "2026-27", "2026-11-17")["teams"] == ["BOS", "MIA"]   # today's rosters


def _union_attrs(repo):
    (repo / ".gitattributes").write_text("ledger/*.jsonl merge=union\n")
    (repo / "ledger").mkdir(exist_ok=True)
    (repo / "ledger" / "pregame.jsonl").write_text("")
    _git(repo, "add", ".gitattributes", "ledger/pregame.jsonl")
    _git(repo, "commit", "-q", "-m", "attrs")
    _git(repo, "push", "-q")


def _append(repo, line, message):
    with open(repo / "ledger" / "pregame.jsonl", "a") as f:
        f.write(line + "\n")
    _git(repo, "add", "ledger/pregame.jsonl")
    _git(repo, "commit", "-q", "-m", message)


def test_two_writers_appending_to_one_ledger_keep_both_lines(tmp_path, monkeypatch):
    """11/07: the cloud and another writer each added rows to ledger/pregame.jsonl; the rebase stopped on it."""
    remote, laptop, cloud = _clones(tmp_path)
    _union_attrs(cloud)
    _git(laptop, "pull", "-q")
    _append(cloud, '{"id": "cloud"}', "watch")
    _git(cloud, "push", "-q")
    _append(laptop, '{"id": "laptop"}', "ledger")
    monkeypatch.setattr(run, "sleep", lambda s: None)
    assert run._push(laptop)
    _git(cloud, "pull", "-q")
    assert (cloud / "ledger" / "pregame.jsonl").read_text().splitlines() == ['{"id": "cloud"}', '{"id": "laptop"}']


def test_a_pull_that_stops_on_a_conflict_never_leaves_the_repo_mid_rebase(tmp_path, monkeypatch):
    remote, laptop, cloud = _clones(tmp_path)
    _commit_file(cloud, "README", "cloud edit")
    _git(cloud, "push", "-q")
    _commit_file(laptop, "README", "laptop edit")                  # same file, both sides: a real conflict
    monkeypatch.setattr(run, "sleep", lambda s: None)
    assert not run._push(laptop)
    assert not (laptop / ".git" / "rebase-merge").exists() and not (laptop / ".git" / "rebase-apply").exists()
    assert _git(laptop, "status", "--porcelain") == ""
    assert _git(laptop, "log", "-1", "--format=%s").strip() == "laptop edit"   # the commit is kept for next time


# --- a gap of ten days ------------------------------------------------------------------------------------

BACK = date(2027, 1, 9)                 # the first morning after the laptop was off since 12/31


def _season(day=BACK, first=date(2026, 12, 28), espn_id=False):
    """Two games a night from `first` through the night before `day`, and tonight's first at 19:00 ET."""
    games = []
    for i in range((day - first).days + 1):
        d = first + timedelta(days=i)
        for j in range(2):
            gid = f"00226{i:03d}{j:02d}"
            games.append({"gameId": gid, "gameDateEst": f"{d}T00:00:00Z", "gameStatus": 3 if d < day else 1,
                          "gameDateTimeUTC": f"{d + timedelta(days=1)}T00:00:00Z", "postponedStatus": "N",
                          "homeTeam": {"teamTricode": "BOS", "teamId": 1}, "awayTeam": {"teamTricode": "MIA", "teamId": 2},
                          **({"espnId": gid[-4:]} if espn_id else {})})
    return {"leagueSchedule": {"gameDates": [{"games": games}]}}


def _box(gid, players):
    return {"boxScoreTraditional": {"gameId": gid, "awayTeam": {"players": []}, "homeTeam": {"players": [
        {"personId": p, "statistics": {"minutes": "PT20M00.00S"}} for p in players]}}}


@pytest.fixture
def gap(tmp_path, monkeypatch):
    """The archive as it was on 12/31 (the games of 12/28-12/30, their shots, everyone's passes), and a
    stats.nba.com that has everything. The requests land in `asked`, "down" makes it stop answering."""
    now, asked, down = [datetime(2027, 1, 9, 9, 0, tzinfo=ET)], [], []
    sched = _season()
    day_of = {g["gameId"]: g["gameDateEst"][:10] for g in run._games(sched)}
    players = {gid: [100 + int(gid[-4:-2]) % 7, 200 + int(gid[-4:-2]) % 3] for gid in day_of}
    monkeypatch.setattr(run.raw, "RAW", tmp_path / "raw")
    monkeypatch.setattr(run, "ROOT", tmp_path)
    monkeypatch.setattr(run, "now_et", lambda: now[0])
    monkeypatch.setenv("ODDS_API_KEY", "k")
    monkeypatch.setattr(run.odds, "snapshot", lambda key: asked.append(("odds", "")) or ([], {}))
    monkeypatch.setattr(run.injury, "latest_stamps", lambda season: [])

    def shots(d):
        return {"resultSets": [{"name": "Shot_Chart_Detail", "headers": ["GAME_ID"],
                                "rowSet": [[gid] for gid, x in day_of.items() if x == d]}]}

    def fetch(endpoint, params, **limits):
        what = params.get("GameID") or params.get("PlayerID") or params.get("PtMeasureType") or ""
        if endpoint == "shotchartdetail":
            what = datetime.strptime(params["DateFrom"], "%m/%d/%Y").date().isoformat()
        if down and len(asked) >= down[0]:
            raise FetchError(f"https://stats.nba.com/stats/{endpoint}", None)
        asked.append((endpoint, what))
        return {"scheduleleaguev2": lambda: sched, "boxscoretraditionalv3": lambda: _box(what, players[what]),
                "shotchartdetail": lambda: shots(what), "leaguedashptstats": lambda: {
                    "resultSets": [{"name": "x", "headers": ["PLAYER_ID"], "rowSet": [[1]]}]}}.get(endpoint, dict)()

    monkeypatch.setattr(run.ns, "fetch_json", fetch)
    for gid, d in day_of.items():
        if d <= "2026-12-30":
            run.raw.save(_box(gid, players[gid]), "games", "2026-27", "box", gid)
            run.raw.save({}, "games", "2026-27", "pbp", gid)
            for p in players[gid]:
                run.raw.save({}, "passes", "2026-27", "2026-12-31", str(p))
    run.raw.save(shots("2026-12-28"), "shots", "2026-27", "RegularSeason_20261228_20261228")
    run.raw.save({"resultSets": [{"name": "Shot_Chart_Detail", "headers": ["GAME_ID"], "rowSet": [
        [gid] for gid, d in day_of.items() if "2026-12-29" <= d <= "2026-12-30"]}]}, "shots", "2026-27",
        "RegularSeason_20261229_20261230")
    return now, asked, down


def _lacking(day=BACK):
    games = run._games(_season())
    yday = day - timedelta(days=1)
    return (len(run.catchup.games(games, "2026-27", yday)), len(run.catchup.shot_days(games, "2026-27", yday)),
            len(run.catchup.passers(games, "2026-27")))


def test_ten_days_off_are_made_good_in_one_run(gap):
    now, asked, _ = gap
    games = run._games(_season())
    info = run.collect_day(BACK, force=False)
    assert info["go"] and info["odds"] and info["left"] == 0 and "source" not in info
    assert _lacking() == (0, 0, 0)
    count = {}
    for endpoint, _ in asked:
        count[endpoint] = count.get(endpoint, 0) + 1
    # 9 nights of 2 games, one shot chart a night, one passes request for each of the 10 players, 11 dashboards
    assert count == {"scheduleleaguev2": 1, "boxscoretraditionalv3": 18, "playbyplayv3": 18, "shotchartdetail": 9,
                     "leaguedashptstats": 8, "leaguedashplayerptshot": 4, "playerdashptpass": 10, "odds": 1, "playerindex": 1}
    last = [w for e, w in asked if e == "boxscoretraditionalv3"]
    assert last[:2] == [g["gameId"] for g in games if g["gameDateEst"][:10] == "2027-01-08"]     # last night's first
    before = len(asked)
    now[0] += timedelta(minutes=30)                                    # had the rest of the day failed: nothing twice
    run.collect_day(BACK, force=False)
    assert {e for e, _ in asked[before:]} <= {"scheduleleaguev2", "leaguedashptstats", "leaguedashplayerptshot", "playerindex"}


def test_a_stats_nba_that_gives_up_halfway_leaves_the_rest_for_tomorrow(gap, monkeypatch):
    now, asked, down = gap
    monkeypatch.setattr(run.collect, "player_index", lambda *a: None)
    down.append(30)                                                    # after 30 answers: silence
    info = run.collect_day(BACK, force=False)
    assert info["go"] and info["left"] > 0                             # the day goes on with what there is
    down.clear()
    now[0] = datetime(2027, 1, 10, 9, 0, tzinfo=ET)
    assert _lacking() != (0, 0, 0)
    run.collect_day(BACK, force=False)
    assert _lacking() == (0, 0, 0)


def test_the_catch_up_stops_in_time_for_todays_predictions(gap, monkeypatch):
    """Back home with 20 minutes to the first tip: predictions are never made after it."""
    now, asked, _ = gap
    now[0] = datetime(2027, 1, 9, 18, 50, tzinfo=ET)                   # the first tip is at 19:00
    info = run.collect_day(BACK, force=False)
    assert info["go"] and info["finals"] == 2 and _lacking()[0] == 16  # last night's two, nothing older
    assert info["left"] > 0


def test_ten_days_off_are_made_good_from_espn(gap, monkeypatch):
    now, asked, down = gap
    down.append(0)                                                     # stats.nba.com says nothing at all
    run.raw.save(_season(date(2026, 12, 31)), "schedule", "2026-27", "2026-12-31")
    seen, bad = [], ["0022600900"]

    def convert(g, season, ids):
        if g["gameId"] in bad:
            raise KeyError("boxscore")
        for kind in ("box", "pbp"):
            run.raw.save(_box(g["gameId"], [1]), "games", season, kind, g["gameId"])

    monkeypatch.setattr(run.espn, "schedule",
                        lambda base, base_day, day, also: seen.append((base_day, day)) or _season(espn_id=True))
    monkeypatch.setattr(run.espn, "game", convert)
    monkeypatch.setattr(run.espn, "player_index", lambda: [])
    monkeypatch.setattr(run.espn, "rosters", lambda ids, teams: {})
    info = run.collect_day(BACK, force=False)
    assert seen == [(date(2026, 12, 31), BACK)]                        # every scoreboard since the last schedule
    assert info["go"] and info["complete"] and _lacking()[0] == 1      # one bad old game costs only itself
    # the same with a game of last night: worth waiting for, until the cutoff
    games = [g["gameId"] for g in run._games(_season()) if g["gameDateEst"][:10] == "2027-01-08"]
    for kind in ("box", "pbp"):
        run.raw.path("games", "2026-27", kind, games[0]).unlink()
    bad.append(games[0])
    assert run.collect_day(BACK, force=False)["go"] is False
    now[0] = datetime(2027, 1, 9, 12, 0, tzinfo=ET)
    info = run.collect_day(BACK, force=False)
    assert info["go"] and info["partial"]


def test_an_early_first_tip_moves_the_cutoff_and_a_day_without_games_buys_no_odds(monkeypatch):
    def at(h, m=0):
        monkeypatch.setattr(run, "now_et", lambda: datetime(2026, 12, 25, h, m, tzinfo=ET))

    noon, late = datetime(2026, 12, 25, 12, 0, tzinfo=ET), datetime(2026, 12, 25, 19, 0, tzinfo=ET)
    at(10, 30)
    assert run._waits([noon], False) and not run._waits([noon], True)
    at(11)
    assert not run._waits([noon], False) and run._waits([late], False)
    at(12)
    assert not run._waits([late], False)
    tbd = {"gameDateEst": "2026-12-25T00:00:00Z", "gameDateTimeUTC": "2026-12-25T05:00:00Z"}
    assert run._tips([tbd], date(2026, 12, 25)) == []                  # midnight: no time set yet


def test_the_odds_are_bought_once_a_morning(tmp_path, monkeypatch):
    now, calls = [datetime(2026, 12, 25, 8, 30, tzinfo=ET)], []
    monkeypatch.setattr(run.raw, "RAW", tmp_path / "raw")
    monkeypatch.setattr(run, "now_et", lambda: now[0])
    monkeypatch.setenv("ODDS_API_KEY", "k")
    monkeypatch.setattr(run.odds, "snapshot", lambda key: calls.append(now[0]) or ([], {}))
    assert run._odds_snapshot(date(2026, 12, 25))
    now[0] += timedelta(minutes=30)                                    # the run failed later on and starts over
    assert run._odds_snapshot(date(2026, 12, 25)) and len(calls) == 1
    now[0] += timedelta(minutes=45)                                    # too old by now
    assert run._odds_snapshot(date(2026, 12, 25)) and len(calls) == 2


# --- one run at a time, and a morning that ends once --------------------------------------------------------

HOLD = """
import sys, time
from pathlib import Path
from fof import run
run.STATE = Path(sys.argv[1])
print(run._lock(), flush=True)
time.sleep(60)
"""


def test_a_second_run_waits_and_a_killed_one_leaves_no_lock(tmp_path, monkeypatch):
    """On Windows the old check (os.kill(pid, 0)) never found the other run, so two could work at once."""
    monkeypatch.setattr(run, "STATE", tmp_path)
    other = subprocess.Popen([sys.executable, "-c", HOLD, str(tmp_path)], stdout=subprocess.PIPE, text=True)
    try:
        assert other.stdout.readline().strip() == "True"
        assert not run._lock()
    finally:
        other.kill()
        other.wait()
        other.stdout.close()
    until = time.monotonic() + 20                                      # Windows takes a moment to let go of it
    while not run._lock():
        assert time.monotonic() < until
        time.sleep(0.1)
    assert not run._lock()
    run._unlock()
    assert run._lock()
    run._unlock()


def test_a_command_that_hangs_is_stopped_with_what_it_started(tmp_path):
    """A push hangs in a helper git started: killing git alone left the run waiting for the helper's output."""
    child = f"import os, time; open(r'{tmp_path / 'pid'}', 'w').write(str(os.getpid())); time.sleep(60)"
    parent = f"import subprocess, sys; subprocess.run([sys.executable, '-c', {child!r}])"
    began = time.monotonic()
    assert cloud.command([sys.executable, "-c", parent], timeout=3) is None
    assert time.monotonic() - began < 30
    pid = (tmp_path / "pid").read_text()
    if sys.platform == "win32":
        assert pid.encode() not in subprocess.run(["tasklist", "/FI", f"PID eq {pid}"], capture_output=True).stdout
    assert cloud.command(["no-such-program-anywhere"]) is None
    assert cloud.command([sys.executable, "-c", "print('done')"]).stdout.strip() == "done"


@pytest.fixture
def morning(tmp_path, monkeypatch):
    """main() with the collecting, the database and the network stubbed: what is sent and pushed, in order."""
    sent, pushed = [], []
    for name, path in (("ROOT", tmp_path), ("DATA", tmp_path / "data"), ("STATE", tmp_path / "state"),
                       ("WATCH", tmp_path / "private" / "watch")):
        monkeypatch.setattr(run, name, path)
    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", list(root.handlers))
    monkeypatch.setattr(run, "collect_day", lambda day, force: {"go": True, "partial": False})
    monkeypatch.setattr(run.build, "build", lambda seasons: {})
    monkeypatch.setattr(run.db, "connect", lambda: type("Con", (), {"close": lambda self: None})())
    monkeypatch.setattr(run.standings, "update", lambda con, season, day: {"listed": 1})
    monkeypatch.setattr(run.standings, "outdated", lambda con, season: False)
    monkeypatch.setattr(run, "predict", lambda con, day: ([], {"games": []}))
    monkeypatch.setattr(run, "scorecard", lambda con, day: {})
    monkeypatch.setattr(run.publish, "last_night", lambda con, day, season: {})
    monkeypatch.setattr(run.publish, "publish", lambda *a: None)
    for name in ("PREDICTIONS", "BETS"):
        monkeypatch.setattr(run.ledger, name, tmp_path / f"{name}.jsonl")
    monkeypatch.setattr(cloud, "watch_note", lambda day, started: None)
    monkeypatch.setattr(cloud, "page_day", lambda: None)
    monkeypatch.setattr(cloud, "start_watch", lambda day: False)
    monkeypatch.setattr(run.email, "send", lambda *a: sent.append(a) or "id")
    monkeypatch.setattr(run, "_deliver", lambda day: pushed.append(day) or True)
    return sent, pushed


def test_a_push_that_dies_does_not_bring_a_second_email(morning, monkeypatch):
    sent, pushed = morning

    def dies(day):
        raise subprocess.TimeoutExpired("git push", 120)

    fine = run._deliver
    monkeypatch.setattr(run, "_deliver", dies)
    assert run.main(["--day", "2026-12-25"]) == 1 and len(sent) == 1
    monkeypatch.setattr(run, "_deliver", fine)
    assert run.main(["--day", "2026-12-25"]) == 0
    assert len(sent) == 1 and pushed == [date(2026, 12, 25)]           # the next run brings what was missing
    assert run.main(["--day", "2026-12-25"]) == 0 and len(pushed) == 1


def test_an_email_that_cannot_be_sent_does_not_hold_up_the_page(morning, monkeypatch):
    sent, pushed = morning
    works = run.email.send

    def down(*a):
        raise FetchError("https://api.resend.com/emails", 503)

    monkeypatch.setattr(run.email, "send", down)
    assert run.main(["--day", "2026-12-25"]) == 0 and pushed == [date(2026, 12, 25)]
    monkeypatch.setattr(run.email, "send", works)
    assert run.main(["--day", "2026-12-25"]) == 0 and len(sent) == 1   # the next run sends it


def test_what_went_wrong_is_in_the_email(morning, monkeypatch):
    sent, _ = morning

    def broken(con, season, day):
        raise RuntimeError("no standings today")

    asked = []
    monkeypatch.setattr(run.standings, "update", broken)
    monkeypatch.setattr(cloud, "watch_note", lambda day, started: asked.append((day, started)) or "昨晚的賽前更新沒跑。")
    run._save_state(date(2026, 12, 24), {"watch_started": 2})
    assert run.main(["--day", "2026-12-25"]) == 0
    assert "注意：趣味數據今天更新失敗" in sent[0][1] and "注意：昨晚的賽前更新沒跑。" in sent[0][1]
    assert asked == [(date(2026, 12, 24), 2)]


# --- the page -----------------------------------------------------------------------------------------------

def test_a_refused_site_push_is_tried_again_and_left_to_the_next_run(tmp_path, monkeypatch):
    remote, laptop, _ = _clones(tmp_path)                              # here the laptop's clone is the public repo
    (laptop / "site" / "data").mkdir(parents=True)
    (laptop / "site" / "data" / "today.json").write_text("{}\n")
    monkeypatch.setattr(run, "ROOT", laptop)
    monkeypatch.setattr(run, "WATCH", laptop / "private" / "watch")
    waits, refuse = [], [True] * 3
    real = run._git

    def refusing(args, repo=None):
        return False if args[0] == "push" and refuse and refuse.pop() else real(args, repo)

    monkeypatch.setattr(run, "_git", refusing)
    monkeypatch.setattr(run, "sleep", waits.append)
    assert run._deliver(date(2026, 12, 25)) is False and waits == [15, 60, 0]
    assert _git(remote, "log", "-1", "--format=%s").strip() == "start"
    assert run._deliver(date(2026, 12, 25)) is True                    # the next run: the commit is still there
    assert _git(remote, "log", "-1", "--format=%s").strip() == "site data 2026-12-25"


def test_a_page_still_showing_yesterday_is_deployed_again_three_times_at_most(morning, monkeypatch):
    day, now, shown, deployed = date(2026, 12, 25), [datetime(2026, 12, 25, 8, 40, tzinfo=ET)], ["2026-12-24"], []
    monkeypatch.setattr(run, "now_et", lambda: now[0])
    monkeypatch.setattr(cloud, "page_day", lambda: shown[0])
    monkeypatch.setattr(cloud, "deploy_page", lambda: deployed.append(now[0]) or True)
    run._save_state(day, {"emailed": True, "delivered": True, "finished": "2026-12-25T08:35:00-05:00"})
    run.main(["--day", "2026-12-25"])
    assert deployed == []                                              # pushed 5 minutes ago: it may be on its way
    for _ in range(5):
        now[0] += timedelta(minutes=30)
        run.main(["--day", "2026-12-25"])
    assert len(deployed) == 3
    shown[0] = "2026-12-25"
    run.main(["--day", "2026-12-25"])
    assert run._state(day)["live"] is True
