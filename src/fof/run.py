"""Daily pipeline (laptop). Scheduled every 30 minutes from 06:00 ET; each ET day is processed once.

collect  refresh the schedule, fetch last night's box scores and play-by-play, check whether last night's
         tracking data is out; once it is (or at the noon cutoff, D5) take an odds snapshot, then fetch
         season-to-date dashboards, the injury report, and the shots, passes and earlier games the archive
         still lacks (fof.ingest.catchup). An odds API that is down is waited for the same way: until the
         cutoff, then the day goes on without prices (the email says so). When stats.nba.com does not
         answer, the games come from ESPN instead (fof.ingest.espn)
analyze  rebuild the DB, advance the fun fact standings, predict today's games with the v2 player model
         (never after tip-off), append to the ledgers, leave the pre-game watch its table (fof.watch), email
         the digest, push both repos
later    the runs after a day is done send again what GitHub refused, deploy the page again when visitors still
         get yesterday's, and start the pre-game watch when nothing else has (fof.cloud)
Progress is checkpointed in data/state/<day>.json; a lock file stops two runs overlapping.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from datetime import date, datetime, time, timedelta, timezone
from time import sleep

from . import betting, cloud, digest, ledger, publish
from .config import DATA, ET, ROOT, now_et, season_of
from .facts import standings
from .ingest import catchup, collect, espn, injury, odds
from .ingest import nbastats as ns
from .ingest.http import FetchError
from .model import baseline, player
from .notify import email
from .store import build, db, raw

MODEL_LABELS = {"baseline-elo-context-v1": "Elo＋賽程情境", player.MODEL: "球員影響力＋傷兵報告"}
MODEL_LABELS_EN = {"baseline-elo-context-v1": "Elo + schedule context", player.MODEL: "Player impact + injury report"}
CUTOFF = time(12, 0)
FIRST_TIP = timedelta(hours=1)           # this long before the day's first tip nothing is waited for any more
ESPN_START = time(8, 30)                 # on ESPN days: no tracking data to wait for, so not before this
ODDS_FRESH = timedelta(hours=3)          # an older line is no price: the email would show it as this morning's
ODDS_AGAIN = timedelta(hours=1)          # a run that has to start over uses the snapshot it already paid for
CATCH_UP = timedelta(minutes=30)         # for everything the day can do without, over LEAD before the next tip
LEAD = timedelta(minutes=15)
PUSH_WAITS = (15, 60)                    # seconds before the second and third try to push the site
DEPLOYS = 3                              # how often a day's page is deployed again
GAME_PREFIXES = ("002", "004", "005", "006")
STATE = DATA / "state"
WATCH = ROOT / "private" / "watch"        # the evening watch's tables (fof.watch)
GIT_AUTH = ["-c", "credential.helper=",
            "-c", 'credential.helper=!f(){ echo username=x-access-token; echo "password=$(gh auth token)"; };f']

log = logging.getLogger("fof")


def _state(day: date) -> dict:
    p = STATE / f"{day}.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def _save_state(day: date, st: dict) -> None:
    STATE.mkdir(parents=True, exist_ok=True)
    tmp = STATE / f"{day}.json.tmp"
    tmp.write_text(json.dumps(st, indent=1, default=str), encoding="utf-8")
    os.replace(tmp, STATE / f"{day}.json")


_locks: list = []


def _lock() -> bool:
    """Hold data/state/run.lock until _unlock; False when another run holds it. The system lets go of it when the
    process ends, however it ends, so there is no such thing as a stale lock."""
    STATE.mkdir(parents=True, exist_ok=True)
    f = open(STATE / "run.lock", "a")
    try:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return False
    _locks.append(f)
    return True


def _unlock() -> None:
    while _locks:
        _locks.pop().close()


def _games(sched: dict) -> list[dict]:
    return [g for gd in sched["leagueSchedule"]["gameDates"] for g in gd["games"]
            if g["gameId"][:3] in GAME_PREFIXES and g.get("postponedStatus") != "Y"]


def _tips(games: list[dict], day: date) -> list[datetime]:
    """The day's tip times (a game whose time is still open says midnight: not one)."""
    tips = [datetime.fromisoformat(g["gameDateTimeUTC"]).astimezone(ET) for g in games
            if catchup.day_of(g) == day and g.get("gameDateTimeUTC")]
    return sorted(t for t in tips if t.hour >= 9)


def _waits(tips: list[datetime], force: bool) -> bool:
    """Whether a run that lacks something leaves the day to a later one: until the cutoff, or FIRST_TIP before the
    day's first tip when that comes sooner."""
    now = now_et()
    return not force and now.time() < CUTOFF and not (tips and now >= tips[0] - FIRST_TIP)


def _patience(tips: list[datetime]) -> catchup.Patience:
    now = now_et()
    return catchup.Patience(min([CATCH_UP, *(t - LEAD - now for t in tips if t > now)]).total_seconds())


def collect_day(day: date, force: bool) -> dict:
    """Last night's games from stats.nba.com; when it does not answer (since 2026-11-11 it leaves scripts
    hanging), from ESPN (fof.ingest.espn)."""
    try:
        return _collect_nba(day, force)
    except FetchError as e:
        log.warning("stats.nba.com: %s -> ESPN", e)
        return _collect_espn(day, force)


def _collect_nba(day: date, force: bool) -> dict:
    season, yday = season_of(day), day - timedelta(days=1)
    games = _games(collect.schedule(season, day, quick=True))
    tips = _tips(games, day)
    last = [g for g in games if catchup.day_of(g) == yday]
    finals = [g for g in last if g["gameStatus"] == 3]

    def fetch_game(g: dict) -> None:
        for kind in collect.GAME_ENDPOINTS:
            collect.game(kind, g["gameId"], season)

    for g in finals:
        fetch_game(g)
    tracking_ready = True
    if any(g["gameId"].startswith("002") for g in finals):
        d = yday.strftime("%m/%d/%Y")
        rows = next(iter(ns.result_sets(ns.get_json("leaguedashptstats", **{
            **ns.LEAGUE_DASH_DEFAULTS, "PtMeasureType": "Passing", "Season": season,
            "DateFrom": d, "DateTo": d})).values()), [])
        tracking_ready = len(rows) > 0
    complete = len(finals) == len(last) and tracking_ready
    info = {"finals": len(finals), "scheduled": len(last), "tracking_ready": tracking_ready,
            "complete": complete, "partial": not complete}
    if not complete and _waits(tips, force):
        return {**info, "go": False}
    # first: while the API is down, a retry costs one call, not all below. No games, no prices needed
    priced = _odds_snapshot(day) if tips else True
    if not priced and _waits(tips, force):
        return {**info, "go": False, "odds": False}
    if tracking_ready:  # otherwise these would still show yesterday's totals; keep the last good snapshot
        collect.dashboards(season, day, refresh=True)
    spare = _patience(tips)
    for g in catchup.games(games, season, yday):
        spare.ask(f"game {g['gameId']}", lambda g=g: fetch_game(g))
    for d in catchup.shot_days(games, season, yday):
        spare.ask(f"shots {d}", lambda d=d: collect.shots(season, "Regular Season", d, d, refresh=True))
    for pid in catchup.passers(games, season) if tracking_ready else ():
        spare.ask(f"passes {pid}", lambda pid=pid: collect.passes(season, day, pid, 0, refresh=True))
    info["left"] = spare.left               # asked for tomorrow
    _injury_report(day, season)
    try:
        collect.player_index(season, day)       # today's rosters, for the expected minutes
    except FetchError as e:
        log.warning("player index: %s", e)
    _pull()
    return {**info, "go": True, "odds": priced}


def _collect_espn(day: date, force: bool) -> dict:
    """The same morning from ESPN: the last schedule archived, kept current from ESPN's scoreboards, and box
    scores and play-by-play for every finished game the archive lacks (yesterday's, and those of any day that
    was missed). ESPN has last night's games by 06:00 but no tracking data to wait for, so the run
    waits until ESPN_START, about when the stats.nba.com mornings went (and the morning injury report is out).
    Today's rosters come from ESPN's team pages; tracking dashboards, passes and shot zones keep their last
    stats.nba.com snapshot."""
    season, yday = season_of(day), day - timedelta(days=1)
    base = raw.files("schedule", season)[-1]
    known = raw.read(base)
    unseen = {catchup.day_of(g) for g in catchup.games(_games(known), season, yday) if not g.get("espnId")}
    sched = espn.schedule(known, date.fromisoformat(base.name.split(".")[0]), day, unseen)
    raw.save(sched, "schedule", season, day.isoformat())
    games, ids = _games(sched), espn.Ids(espn.player_index())
    tips = _tips(games, day)
    spare = _patience(tips)
    try:
        for g in catchup.games(games, season, yday):
            if g.get("espnId"):
                spare.ask(f"ESPN game {g['gameId']}", lambda g=g: espn.game(g, season, ids))
    finally:
        ids.save()
    last = [g for g in games if catchup.day_of(g) == yday]
    finals = [g for g in last if g["gameStatus"] == 3]
    complete = len(finals) == len(last) and not catchup.games(finals, season, yday)
    info = {"source": "espn", "finals": len(finals), "scheduled": len(last), "complete": complete,
            "partial": not complete, "left": spare.left}
    if (not complete or now_et().time() < ESPN_START) and _waits(tips, force):
        return {**info, "go": False}
    priced = _odds_snapshot(day) if tips else True
    if not priced and _waits(tips, force):
        return {**info, "go": False, "odds": False}
    _injury_report(day, season)
    teams = {s["teamTricode"]: s["teamId"] for g in games for s in (g["homeTeam"], g["awayTeam"])
             if s.get("teamTricode")}
    try:                                    # today's rosters, for the expected minutes
        raw.save(espn.rosters(ids, teams), "players", season, day.isoformat())
    except (FetchError, KeyError) as e:
        log.warning("ESPN rosters: %s", e)
    _pull()
    return {**info, "go": True, "odds": priced}


def _injury_report(day: date, season: str) -> None:
    try:
        stamp = injury.latest_stamps(season)[-1]
        raw.save(injury.parse(injury.download(stamp)), "injury", day.isoformat(), stamp)
    except (FetchError, IndexError) as e:
        log.warning("injury report: %s", e)


def _odds_snapshot(day: date) -> bool:
    """This morning's odds snapshot; False when the API is down or refuses this time (no key: nothing to wait for)."""
    key, taken = os.environ.get("ODDS_API_KEY"), raw.files("odds", day.isoformat())
    if not key:
        return True
    if taken:
        at = datetime.combine(day, datetime.strptime(taken[-1].name[:6], "%H%M%S").time(), ET)
        if now_et() - at < ODDS_AGAIN:
            return True
    try:
        games_odds, quota = odds.snapshot(key)
    except FetchError as e:
        log.warning("odds: %s", e)
        return False
    raw.save({"taken_at": now_et().isoformat(), "quota": quota, "games": games_odds},
             "odds", day.isoformat(), now_et().strftime("%H%M%S"))
    return True


def _git(args: list[str], repo=None) -> bool:
    """git in the private repo by default (ledger, snapshots), or the public one (site data); False if it failed
    or hung."""
    repo = repo or ROOT / "private"
    if (repo / ".git").exists():
        r = cloud.command(["git", "-C", str(repo), *GIT_AUTH, *args])
        if r is None:
            return False
        if r.returncode:
            log.warning("git %s: %s", " ".join(args), (r.stderr or r.stdout).strip()[:300])
            return False
    return True


def _pull(repo=None) -> bool:
    """git pull --rebase; one that stops on a conflict is aborted, so the repo is never left mid-rebase (every
    later pull and push would fail on it). Append-only ledgers merge as a union (private/.gitattributes)."""
    if _git(["pull", "-q", "--rebase"], repo):
        return True
    repo = repo or ROOT / "private"
    if (repo / ".git" / "rebase-merge").exists() or (repo / ".git" / "rebase-apply").exists():
        _git(["rebase", "--abort"], repo)
    return False


def _push(repo=None, tries: int = 5) -> bool:
    """Pull, then push the private repo. The cloud workflows push to it at any minute: a push one of them beat
    is pulled again and retried."""
    for i in range(tries):
        if _pull(repo) and _git(["push", "-q"], repo):
            return True
        if i + 1 < tries:
            sleep(5 * (i + 1))
    log.error("private repo not pushed after %d tries; the next scheduled run tries again", tries)
    return False


def _unpushed(repo=None) -> bool:
    """The private repo (or `repo`) holds commits its remote does not have."""
    r = cloud.command(["git", "-C", str(repo or ROOT / "private"), "rev-list", "--count", "@{u}..HEAD"])
    return r is not None and r.returncode == 0 and r.stdout.strip() not in ("", "0")


def _commit(message: str, repo=None) -> None:
    """Commit what is staged; nothing staged (a rerun of a day already pushed) is not worth a warning."""
    repo = repo or ROOT / "private"
    if (repo / ".git").exists():
        staged = cloud.command(["git", "-C", str(repo), "diff", "--cached", "--quiet"])
        if staged is not None and staged.returncode:
            _git(["commit", "-q", "-m", message], repo)


def _deliver(day: date) -> bool:
    """Commit and push the day's ledger and watch table (private) and site data (public); False while GitHub lacks
    any of it. Doing it again is harmless. Nothing else writes to the public repo, so it is not pulled first."""
    _git(["add", "ledger", *(["watch"] if WATCH.exists() else [])])
    _commit(f"ledger {day}")
    kept = not _unpushed() or _push()
    _git(["add", "site/data"], ROOT)
    _commit(f"site data {day}", ROOT)
    for wait in (*PUSH_WAITS, 0):
        if not _unpushed(ROOT) or _git(["push", "-q"], ROOT):
            return kept
        sleep(wait)
    log.error("site data not pushed after %d tries; the next scheduled run tries again", len(PUSH_WAITS) + 1)
    return False


def _later(day: date, st: dict) -> None:
    """A run after the day is done: whatever of it has not arrived yet, and the pre-game watch when it is due."""
    if not st.get("delivered", True):
        st["delivered"] = _deliver(day)
    elif _unpushed():
        _push()
    done = st.get("finished")
    if done and not st.get("live") and now_et() - datetime.fromisoformat(done) > timedelta(minutes=10):
        shown = cloud.page_day()
        if shown and shown >= day.isoformat():
            st["live"] = True
        elif shown and st.get("deploys", 0) < DEPLOYS and cloud.deploy_page():
            log.warning("the page still shows %s: deployed again", shown)
            st["deploys"] = st.get("deploys", 0) + 1
    if cloud.start_watch(day):
        log.info("pre-game watch started from here")
        st["watch_started"] = st.get("watch_started", 0) + 1
    _save_state(day, st)


def predict(con, day: date) -> tuple[list[dict], dict]:
    """Ledger rows for today's games not started yet, and the evening watch's table (watch/<day>.json)."""
    cols = ["game_id", "season", "game_date", "tip_utc", "home_id", "away_id", "home_code", "away_code",
            "home_score", "away_score", "neutral", "status"]
    # Elo over the whole history, as in the backtest the v2 weights were fitted on
    games = [dict(zip(cols, r)) for r in con.execute(
        f"select {', '.join(cols)} from games where tip_utc is not null order by tip_utc").fetchall()]
    now = now_et()
    upcoming = [r for r in baseline.feature_rows(games) if r["game_date"] == day and r["status"] != 3
                and r["tip_utc"].replace(tzinfo=timezone.utc) > now]
    params = player.load_params()
    made = player.predict(con, day, upcoming, now, params)
    out, table = [], []
    for r in upcoming:
        m, tip = made[r["game_id"]], r["tip_utc"].replace(tzinfo=timezone.utc)
        p = m["p_home"]
        mv = betting.market_view(con, r["home_code"], r["away_code"], day, now, fresh=ODDS_FRESH)
        val = betting.value(p, mv, r["home_code"], r["away_code"]) if mv else {"ev": None, "pick": None,
                                                                               "suspect": None}
        out.append(dict(
            id=f"{r['game_id']}:{player.VERSION}", made_at=now.isoformat(), version=player.VERSION,
            model=player.MODEL, game_id=r["game_id"], game_date=day.isoformat(), tip_utc=tip.isoformat(),
            home=r["home_code"], away=r["away_code"], p_home=round(p, 4),
            features={k: round(v, 3) for k, v in m["features"].items()},
            why={k: round(v, 4) for k, v in m["why"].items()},
            elo=[round(r["elo_home"], 1), round(r["elo_away"], 1)],
            strength=[round(v, 2) for v in m["strength"]], healthy=[round(v, 2) for v in m["healthy"]],
            report_at=m["report_at"],
            market_p_home=round(mv["market_p_home"], 4) if mv and mv["market_p_home"] else None,
            odds_taken_at=str(mv["taken_at"]) if mv else None, best=mv["best"] if mv else None,
            ev={k: round(v, 4) for k, v in val["ev"].items()} if val["ev"] else None, pick=val["pick"],
            suspect=val.get("suspect")))
        table.append(dict(game_id=r["game_id"], tip_utc=tip.isoformat(), home=r["home_code"], away=r["away_code"],
                          x=list(r["x"]), p_home=p, teams=m["table"]))
    watch = {"day": day.isoformat(), "made_at": now.isoformat(), "model": player.MODEL, "version": player.VERSION,
             "weights": params["weights"], "rates": params["rates"], "report_rates": params["report_rates"],
             "followed": publish.FOLLOWED, "games": table}
    return out, watch


def scorecard(con, day: date) -> dict:
    """The current model's record (every prediction with a result, yesterday's, its paper bets) and, scored
    apart, each model it replaced."""
    results = {gid: (h > a) for gid, h, a in con.execute(
        "select game_id, home_score, away_score from games where status = 3").fetchall()}
    made = ledger.read(ledger.PREDICTIONS)
    model_of = {p["id"]: p.get("model") for p in made}
    yday = (day - timedelta(days=1)).isoformat()

    def summary(ps):
        if not ps:
            return {}
        mk = [p for p in ps if p.get("market_p_home") is not None]
        return {"n": len(ps), "model_correct": sum((p["p_home"] > 0.5) == results[p["game_id"]] for p in ps),
                "market_n": len(mk),
                "market_correct": sum((p["market_p_home"] > 0.5) == results[p["game_id"]] for p in mk)}

    def card(model):
        ps = [p for p in made if p.get("model") == model and p["game_id"] in results]
        bets = [b for b in ledger.read(ledger.BETS) if model_of.get(b["pred_id"]) == model and b["game_id"] in results]
        settled = [betting.settle(b["price"], results[b["game_id"]] == (b["side"] == "home")) for b in bets]
        days = sorted(p["game_date"] for p in made if p.get("model") == model)
        return {"model": model, "label": MODEL_LABELS.get(model, model), "label_en": MODEL_LABELS_EN.get(model, model),
                "since": days[0] if days else day.isoformat(),
                "until": days[-1] if days else None, "all": summary(ps),
                "yesterday": summary([p for p in ps if p["game_date"] == yday]),
                "bets": {"n": len(bets), "wins": sum(s[0] > 0 for s in settled),
                         "profit": sum(s[0] for s in settled), "profit_after_tax": sum(s[1] for s in settled)}}

    earlier = sorted({p.get("model") for p in made} - {player.MODEL},
                     key=lambda m: min(p["game_date"] for p in made if p.get("model") == m))
    return {**card(player.MODEL), "previous": [card(m) for m in earlier]}


def analyze(day: date, st: dict, send: bool, push: bool = True) -> dict:
    season, notes = season_of(day), []
    counts = build.build({season})       # past seasons never change; scripts/build_db.py reloads everything
    con = db.connect()
    try:
        changes = standings.update(con, season, day)
        if season != publish.DEMO and standings.outdated(con, publish.DEMO):
            standings.update(con, publish.DEMO, publish.DEMO_DAY)
    except Exception:                    # today's predictions go out whatever happens to the fun facts
        log.exception("standings not updated")
        changes, notes = None, ["趣味數據今天更新失敗，網站上還是上一次的。"]
    night = publish.last_night(con, day, season)
    made, watch = predict(con, day)
    n_pred = ledger.append(ledger.PREDICTIONS, made)
    if watch["games"]:
        path = WATCH / f"{day}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(watch, ensure_ascii=False, default=str), encoding="utf-8")
        os.replace(tmp, path)
    n_bet = ledger.append(ledger.BETS, [dict(
        id=f"{p['id']}:bet", pred_id=p["id"], game_id=p["game_id"], game_date=p["game_date"],
        side="home" if p["pick"] == p["home"] else "away", team=p["pick"], price=p["best"][p["pick"]][0],
        book=p["best"][p["pick"]][1], stake=betting.STAKE, ev=p["ev"][p["pick"]], made_at=p["made_at"])
        for p in made if p.get("pick")])
    preds = ledger.for_day(day, player.MODEL)                         # the email shows what the ledger holds
    card = scorecard(con, day)
    publish.publish(con, day, season, card, night, st.get("partial", False), st.get("source", "nba"))
    con.close()
    sent = None
    if send:
        yday = day - timedelta(days=1)
        notes += filter(None, [cloud.watch_note(yday, _state(yday).get("watch_started", 0))])
        try:
            sent = email.send(*digest.compose(day, preds, cloud.SITE_URL, notes))
        except (RuntimeError, ValueError) as e:
            log.error("email not sent; the next scheduled run tries again: %s", e)
        else:                            # noted before the pushes: one that hangs must not mean a second email
            st.update(emailed=True, delivered=False)
            _save_state(day, st)
    if push:
        st["delivered"] = _deliver(day)
    return {"rows": counts, "standings": changes, "predictions_new": n_pred,
            "bets_new": n_bet, "email": sent}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--day", type=date.fromisoformat, default=None)
    ap.add_argument("--force", action="store_true", help="skip the wait for complete data")
    ap.add_argument("--no-email", action="store_true")
    ap.add_argument("--dry", action="store_true", help="local only: no email, no git push")
    args = ap.parse_args(argv)
    if args.dry:
        args.no_email = True
    day = args.day or now_et().date()
    (DATA / "logs").mkdir(parents=True, exist_ok=True)
    logging.basicConfig(filename=DATA / "logs" / f"run-{day}.log", level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    if sys.stdout is not None:
        logging.getLogger().addHandler(logging.StreamHandler(sys.stdout))
    if not _lock():
        log.info("another run is in progress")
        return 0
    try:
        st = _state(day)
        if st.get("emailed"):
            log.info("%s already done", day)
            _later(day, st)
            return 0
        if not st.get("collected"):
            info = collect_day(day, args.force)
            log.info("collect: %s", info)
            if not info["go"]:
                return 0
            st.update(collected=True, partial=info["partial"], source=info.get("source", "nba"))
            _save_state(day, st)
        result = analyze(day, st, send=not args.no_email, push=not args.dry)
        st.update(result=result, finished=now_et().isoformat())
        _save_state(day, st)
        log.info("done: %s", result)
        return 0
    except Exception:
        log.exception("run failed; the next scheduled run retries")  # pythonw has no console to print it
        return 1
    finally:
        _unlock()
