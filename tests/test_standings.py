from datetime import date, timedelta

import duckdb
import pytest

from fof.facts import standings

D1 = date(2026, 11, 1)


def fact(key, family, z, listed=False, observing=False, fluke=False, k=60, n=100, p0=0.4, luck=0.5, **detail):
    rate = k / n
    return dict(key=key, family=family, season="2026-27", subject_id=1, subject="Test Player", team="BOS",
                k=k, n=n, p0=p0, rate=rate, p_hat=rate, z=z, listed_now=listed, observing_now=observing,
                fluke_now=fluke, luck=luck, scanned=100, detail={"touch": "elbow", **detail})


@pytest.fixture
def run(monkeypatch):
    con = duckdb.connect(":memory:")

    def go(day, cands):
        monkeypatch.setattr(standings.families, "candidates", lambda con, season, day: [])
        monkeypatch.setattr(standings, "evaluate", lambda _: cands)
        return standings.update(con, "2026-27", day)

    def status():
        return {k: (s, r) for k, s, r in con.execute("select key, status, rank from facts").fetchall()}
    go.con = con
    return go, status


def test_ranks_cover_every_listed_fact_by_strength(run):
    go, status = run
    go(D1, [fact("a", "cs_share", 5.0, listed=True), fact("b", "cs_share", 7.0, listed=True),
            fact("c", "cs_share", 1.0, observing=True)])
    assert status() == {"a": ("listed", 2), "b": ("listed", 1), "c": ("observing", 1)}


def test_listed_facts_take_turns_by_kind(run):
    go, status = run
    go(D1, [fact("s1", "cs_share", 9.0, listed=True), fact("s2", "cs_share", 8.0, listed=True),
            fact("s3", "pullup_3p", 7.0, listed=True), fact("p1", "ast_partner", 5.0, listed=True, receiver="R")])
    # cs_share and pullup_3p are both shot style: style's 1st, partners' 1st, then style's 2nd and 3rd
    assert {k: r for k, (_, r) in status().items()} == {"s1": 1, "p1": 2, "s2": 3, "s3": 4}


def test_a_fluke_gets_its_verdict_and_goes_when_the_gap_does(run):
    go, status = run
    go(D1, [fact("h", "home_3p", 1.0, fluke=True, luck=3.2)])
    assert status() == {"h": ("fluke", 1)}
    assert go.con.execute("select verdict_zh from facts").fetchone()[0] == \
        "光靠運氣，每 31 人就會有 1 人差這麼多，這次掃過 100 人"       # 3.2 expected among 100
    go(D1 + timedelta(days=1), [fact("h", "home_3p", 0.2)])
    assert status() == {}


def test_a_split_gap_that_luck_explains_is_a_fluke_elsewhere_it_is_watched():
    # 49 players with no home/away gap and one 15-point gap on 60 threes: across 50, luck explains it
    cands = [dict(family="home_3p", key=f"k{i}", k=21, n=60, p0=0.35, n0=60, detail={}) for i in range(49)]
    cands.append(dict(family="home_3p", key="lucky", k=30, n=60, p0=0.35, n0=60, detail={}))
    out = {c["key"]: c for c in standings.evaluate(cands)}
    assert out["lucky"]["fluke_now"] and not out["lucky"]["listed_now"] and out["lucky"]["luck"] >= 1
    same = {c["key"]: c for c in standings.evaluate([dict(c, family="cs_share") for c in cands])}
    assert same["lucky"]["observing_now"] and not same["lucky"]["fluke_now"]      # not a split: keep watching


def test_a_one_way_family_has_no_story_the_other_way():
    cands = [dict(family="ast_partner", key=f"k{i}", k=5, n=200, p0=0.3, n0=2000, detail={}) for i in range(10)]
    cands.append(dict(family="ast_partner", key="up", k=120, n=200, p0=0.3, n0=2000, detail={}))
    out = {c["key"]: c for c in standings.evaluate(cands)}
    assert out["up"]["listed_now"]
    assert not any(c["listed_now"] or c["observing_now"] or c["fluke_now"] for k, c in out.items() if k != "up")


def test_observing_fact_that_falls_back_is_dropped(run):
    go, status = run
    go(D1, [fact("c", "cs_share", 1.0, observing=True)])
    go(D1 + timedelta(days=1), [fact("c", "cs_share", 0.2)])
    assert status() == {}


def test_listed_fact_missing_from_the_scan_gets_the_grace_then_goes(run):
    go, status = run
    go(D1, [fact("a", "cs_share", 5.0, listed=True), fact("b", "cs_share", 4.0, listed=True)])
    go(D1 + timedelta(days=1), [fact("b", "cs_share", 6.0, listed=True)])   # a keeps its last numbers
    assert status()["a"] == ("listed", 2)
    out = go(D1 + timedelta(days=15), [fact("b", "cs_share", 4.0, listed=True)])
    assert status()["a"] == ("eliminated", None) and out["eliminated"] == 1


def test_switching_to_the_other_view_of_a_fact_is_not_a_flip(run):
    go, status = run
    go(D1, [fact("t", "touch_shoot:elbow", 5.0, listed=True, k=60)])                 # shoots more
    out = go(D1 + timedelta(days=1), [fact("t", "touch_pass:elbow", -5.0, k=20)])  # passes less: same story
    assert status()["t"] == ("listed", 1) and out["eliminated"] == 0 and out["new_listed"] == 0


def test_direction_flip_within_one_view_eliminates_at_once(run):
    go, status = run
    go(D1, [fact("a", "cs_share", 5.0, listed=True, k=60)])
    out = go(D1 + timedelta(days=1), [fact("a", "cs_share", -1.0, k=30)])
    assert status()["a"] == ("eliminated", None) and out["eliminated"] == 1


def _mornings(monkeypatch, rules, by_day):
    """How facts are counted from now on: the facts each morning finds, whatever the season's data."""
    monkeypatch.setattr(standings, "RULES", rules)
    monkeypatch.setattr(standings.families, "candidates", lambda con, season, day: by_day.get(day, []))
    monkeypatch.setattr(standings, "evaluate", lambda cands: cands)


def test_a_corrected_count_is_replayed_and_not_called_eliminated(monkeypatch):
    """12/24: catch-and-shoot shares had been capped at 100%. Counted right, some of those facts were never there;
    a plain update would have shown them as overturned by new games."""
    con, days = duckdb.connect(":memory:"), [D1 + timedelta(days=i) for i in range(20)]
    wrong, right, late = (f"cs_share|2026-27|{i}|" for i in (1, 2, 3))
    demo = "cs_share|2025-26|9|"
    _mornings(monkeypatch, 1, {d: [fact(wrong, "cs_share", 9.0, listed=True), fact(right, "cs_share", 5.0, listed=True),
                                   fact(late, "cs_share", 1.0, observing=True)] for d in days})
    for d in days[:-1]:
        standings.update(con, "2026-27", d)
    monkeypatch.setattr(standings.families, "candidates", lambda con, season, day: [
        dict(fact(demo, "cs_share", 5.0, listed=True), season="2025-26")])
    standings.update(con, "2025-26", D1)
    # counted right: `right` has been listed since the third morning, `late` only shows today, `wrong` never
    _mornings(monkeypatch, 2, {d: ([fact(right, "cs_share", 5.0, listed=True)] if d >= days[2] else [])
                                  + ([fact(late, "cs_share", 1.0, observing=True)] if d == days[-1] else [])
                               for d in days})
    out = standings.update(con, "2026-27", days[-1])
    assert (out["listed"], out["eliminated"], out["new_listed"]) == (1, 0, 0)
    rows = con.execute("select key, status, first_seen, listed_on from facts where season = '2026-27' order by 1").fetchall()
    assert rows == [(right, "listed", D1, days[2]), (late, "observing", D1, None)]      # the first-seen day is kept
    assert con.execute("select count(*) from fact_history where key = ?", [wrong]).fetchall() == [(0,)]
    assert con.execute("select count(*), min(day) from fact_history where key = ?", [right]).fetchall() == [(18, days[2])]
    assert con.execute("select version, corrected_on is not null from fact_rules where season = '2026-27'"
                       ).fetchall() == [(2, True)]
    assert con.execute("select status from facts where key = ?", [demo]).fetchall() == [("listed",)]   # another season
    assert standings.outdated(con, "2025-26") and not standings.outdated(con, "2026-27")


def test_a_new_season_is_not_called_corrected(monkeypatch):
    con = duckdb.connect(":memory:")
    _mornings(monkeypatch, 2, {D1: [fact("cs_share|2026-27|1|", "cs_share", 5.0, listed=True)]})
    standings.update(con, "2026-27", D1)
    assert con.execute("from fact_rules").fetchall() == [("2026-27", 2, None)]


def test_a_replay_that_fails_changes_nothing_and_the_morning_goes_on(monkeypatch):
    con, key = duckdb.connect(":memory:"), "cs_share|2026-27|1|"
    _mornings(monkeypatch, 1, {D1: [fact(key, "cs_share", 5.0, listed=True)]})
    standings.update(con, "2026-27", D1)

    def broken(con, season, day):
        if day == D1:
            raise RuntimeError("that morning cannot be read")
        return [fact(key, "cs_share", 6.0, listed=True)]

    monkeypatch.setattr(standings, "RULES", 2)
    monkeypatch.setattr(standings.families, "candidates", broken)
    out = standings.update(con, "2026-27", D1 + timedelta(days=1))
    assert out["listed"] == 1 and out["new_listed"] == 0
    assert standings.outdated(con, "2026-27")                          # tomorrow tries again
