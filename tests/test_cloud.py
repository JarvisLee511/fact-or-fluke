"""The cloud side as the laptop sees it (fof.cloud)."""
import json
from datetime import date, datetime, timedelta, timezone

import pytest

from fof import cloud
from fof.config import ET

DAY = date(2026, 12, 25)
TIPS = [(12, 0), (14, 30), (17, 0), (20, 0), (22, 30)]                 # Christmas, ET


@pytest.fixture
def github(tmp_path, monkeypatch):
    """The private repo with the morning's table, a clock, and gh answering `runs`; what is started lands in
    `started`."""
    table = [{"tip_utc": datetime(2026, 12, 25, h, m, tzinfo=ET).astimezone(timezone.utc).isoformat()} for h, m in TIPS]
    (tmp_path / "watch").mkdir()
    (tmp_path / "watch" / f"{DAY}.json").write_text(json.dumps({"games": table}))
    now, runs, started = [datetime(2026, 12, 25, 9, 0, tzinfo=ET)], [], []

    def gh(args, repo):
        if args[:2] == ["workflow", "run"]:
            started.append(now[0])
            return ""
        return None if runs is None or runs == ["down"] else json.dumps(runs)

    monkeypatch.setattr(cloud, "PRIVATE", tmp_path)
    monkeypatch.setattr(cloud, "now_et", lambda: now[0])
    monkeypatch.setattr(cloud, "_gh", gh)
    return now, runs, started, tmp_path


def _run(at, event="workflow_dispatch", conclusion="success"):
    return {"event": event, "conclusion": conclusion, "createdAt": at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}


def test_the_laptop_starts_a_look_when_one_is_due_and_nothing_else_has(github):
    now, runs, started, _ = github
    now[0] = datetime(2026, 12, 25, 8, 30, tzinfo=ET)
    assert not cloud.start_watch(DAY)                                  # three and a half hours before the first tip
    now[0] = datetime(2026, 12, 25, 9, 0, tzinfo=ET)
    assert cloud.start_watch(DAY) and len(started) == 1
    runs[:] = [_run(now[0] - timedelta(minutes=8))]
    assert not cloud.start_watch(DAY)                                  # Cloudflare started one 8 minutes ago
    runs[:] = ["down"]
    assert not cloud.start_watch(DAY)                                  # GitHub cannot be asked
    assert not cloud.start_watch(DAY + timedelta(days=1)) and len(started) == 1        # no table: no games


def _evening(every=15, event="workflow_dispatch", conclusion="success", first=(9, 0), last=(22, 30)):
    at, end = datetime(2026, 12, 25, *first, tzinfo=ET), datetime(2026, 12, 25, *last, tzinfo=ET)
    out = []
    while at <= end:
        out.append(_run(at, event, conclusion))
        at += timedelta(minutes=every)
    return out


def test_a_watch_that_ran_is_not_worth_a_line(github):
    _, runs, _, _ = github
    runs[:] = _evening()
    assert cloud.watch_note(DAY) is None
    assert cloud.watch_note(DAY - timedelta(days=1)) is None           # no table, no games: nothing to look at


def test_a_watch_that_did_not_run_is_said_and_why(github):
    _, runs, _, _ = github
    runs[:] = [_run(datetime(2026, 12, 25, 19, 12, tzinfo=ET), "schedule")]              # GitHub's own timer only
    note = cloud.watch_note(DAY)
    assert "Cloudflare 沒有啟動賽前更新" in note and "跑了 1 次" in note
    runs[:] = _evening(30, first=(9, 0), last=(13, 0))                # the laptop's own starts are not Cloudflare's
    assert "Cloudflare 沒有啟動賽前更新" in cloud.watch_note(DAY, started=9)
    runs[:] = _evening(conclusion="failure")
    assert cloud.watch_note(DAY).startswith("昨晚的賽前更新只跑成 0 次")
    runs[:] = _evening(last=(12, 0))
    assert "昨晚的賽前更新只跑成 13 次" in cloud.watch_note(DAY)


def test_without_github_the_evenings_own_record_tells(github):
    _, runs, _, repo = github
    runs[:] = ["down"]
    assert "沒有留下紀錄" in cloud.watch_note(DAY)
    (repo / "watch" / f"{DAY}.state.json").write_text("{}")
    assert cloud.watch_note(DAY) is None


def test_the_page_is_asked_what_day_it_shows(monkeypatch):
    asked = []

    def answer(url, headers, **limits):
        asked.append((url, headers["User-Agent"]))
        return b'{"day": "2026-12-24"}'

    monkeypatch.setattr(cloud, "fetch", answer)
    assert cloud.page_day() == "2026-12-24"
    assert asked[0][0].startswith("https://jarvislee511.github.io/fact-or-fluke/data/meta.json?t=")
    assert asked[0][1].startswith("fact-or-fluke/")                    # says who is asking
    monkeypatch.setattr(cloud, "fetch", lambda *a, **k: b"<html>")
    assert cloud.page_day() is None
