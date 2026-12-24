from datetime import date, datetime, timedelta, timezone

from fof import ledger, scores
from fof.model import player
from fof.store import db

TIP = datetime(2026, 11, 3, 0, 0, tzinfo=timezone.utc)       # 19:00 ET on 11/2


def _odds(taken, home_price, away_price, book="fanduel"):
    return [dict(taken_at=taken, event_id="e1", commence_utc=TIP.replace(tzinfo=None), home="BOS", away="MIA", book=book,
                 market="h2h", outcome=side, price=price, point=None)
            for side, price in (("BOS", home_price), ("MIA", away_price))]


def test_the_page_scores_the_model_its_bets_and_both_versions(tmp_path, monkeypatch):
    for name in ("PREDICTIONS", "BETS", "PREGAME", "BETS_PREGAME"):
        monkeypatch.setattr(ledger, name, tmp_path / f"{name.lower()}.jsonl")
    con = db.connect(tmp_path / "fof.duckdb")
    db.upsert(con, "games", [dict(game_id="g1", game_date=date(2026, 11, 2), status=3, home_score=110, away_score=99)])
    db.upsert(con, "odds", _odds(TIP - timedelta(hours=10), 1.80, 2.10) + _odds(TIP - timedelta(minutes=20), 1.70, 2.25)
              + _odds(TIP - timedelta(minutes=40), 1.65, 2.20, book="lowvig"))       # not a Massachusetts book
    pred = dict(id="g1:v2", game_id="g1", game_date="2026-11-02", tip_utc=TIP.isoformat(), home="BOS", away="MIA",
                model=player.MODEL, p_home=0.62, market_p_home=0.54)
    ledger.append(ledger.PREDICTIONS, [pred])
    ledger.append(ledger.BETS, [dict(id="g1:v2:bet", pred_id="g1:v2", game_id="g1", side="home", price=1.80)])
    ledger.append(ledger.BETS_PREGAME, [dict(id="g1:v2:pre:bet", game_id="g1", game_date="2026-11-02",
                                             tip_utc=TIP.isoformat(), home="BOS", away="MIA", model=player.MODEL,
                                             side="away", team="MIA", price=2.30)])
    ledger.append(ledger.PREGAME, [dict(pred, id="g1:v2:pre:1800", p_home=0.70, made_at=(TIP - timedelta(hours=1)).isoformat()),
                                   dict(pred, id="g1:v2:pre:late", p_home=0.10, made_at=(TIP + timedelta(minutes=5)).isoformat())])
    card = {"model": player.MODEL, "label": "x", "since": "2026-11-02", "previous": []}
    page = scores.page(con, date(2026, 11, 3), card)
    assert page["model_all"]["n"] == 1 and page["model_all"]["correct"] == 1
    assert page["model_vs_market"]["market"]["n"] == 1
    assert page["calibration"] == [{"lo": 0.6, "hi": 0.7, "n": 1, "predicted": 0.62, "actual": 1.0}]
    led = page["ledger"]
    assert (led["n"], led["wins"]) == (1, 1) and abs(led["profit"] - 0.8) < 1e-9 and abs(led["profit_after_tax"] - 0.56) < 1e-9
    close_home = (1 / 1.70) / (1 / 1.70 + 1 / 2.25)          # the line 20 minutes before tip, not the morning's
    assert abs(page["clv"]["mean"] - (close_home * 1.80 - 1)) < 1e-9 and page["clv"]["beat"] == 1
    ver = page["versions"]
    assert ver["pregame"]["n"] == 1 and abs(ver["pregame"]["log_loss"] - 0.3566749) < 1e-6   # the 0.70; the late one ignored
    assert [b["book"] for b in page["books"]] == ["FanDuel"]
    eve = page["evening"]                                          # the evening's own book: MIA, lost
    assert (eve["n"], eve["wins"], eve["profit"], eve["profit_after_tax"]) == (1, 0, -1.0, -1.0)
    assert abs(eve["clv"]["mean"] - ((1 - close_home) * 2.30 - 1)) < 1e-9 and eve["clv"]["beat"] == 0


def test_every_model_label_has_an_english_one():
    """The site is bilingual: a model added without an English name would show Chinese to English readers."""
    from fof import run
    assert set(run.MODEL_LABELS) == set(run.MODEL_LABELS_EN)


def test_morning_pregame_and_closing_are_compared_on_the_same_games(tmp_path, monkeypatch):
    """12/24: each row had its own games (266, 266 and 259), so the three log losses did not compare."""
    for name in ("PREDICTIONS", "BETS", "PREGAME", "BETS_PREGAME"):
        monkeypatch.setattr(ledger, name, tmp_path / f"{name.lower()}.jsonl")
    con = db.connect(tmp_path / "fof.duckdb")
    base = dict(game_date="2026-11-02", tip_utc=TIP.isoformat(), home="BOS", away="MIA", model=player.MODEL)
    for gid, morning, pregame in (("g1", 0.6, 0.7), ("g2", None, 0.9), ("g3", 0.2, 0.1)):    # g2: no morning number
        db.upsert(con, "games", [dict(game_id=gid, game_date=date(2026, 11, 2), status=3, home_score=110, away_score=99)])
        if morning:
            ledger.append(ledger.PREDICTIONS, [dict(base, id=f"{gid}:v2", game_id=gid, p_home=morning, market_p_home=0.5)])
        ledger.append(ledger.PREGAME, [dict(base, id=f"{gid}:pre", game_id=gid, p_home=pregame,
                                            made_at=(TIP - timedelta(hours=1)).isoformat())])
    lines = {"g1": 0.65, "g2": 0.8, "g3": None}                        # g3: nothing taken near the tip
    monkeypatch.setattr(scores, "closing", lambda con, r: lines[r["game_id"]] and {"market_p_home": lines[r["game_id"]]})
    ver = scores.page(con, date(2026, 11, 3), {"model": player.MODEL, "label": "x", "since": "2026-11-02"})["versions"]
    assert ver["recomputed"] == 3 and [ver[k]["n"] for k in ("pregame", "morning_same_games", "closing_market")] == [1, 1, 1]
    assert [round(ver[k]["brier"], 4) for k in ("pregame", "morning_same_games", "closing_market")] == [0.09, 0.16, 0.1225]
