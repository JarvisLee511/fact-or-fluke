"""The cloud side as the laptop sees it, through git and the GitHub CLI: is the page showing today's data, did
last night's pre-game watch run (fof.watch), does it need starting now.

Nothing here may stop or hang a morning run: a command that does not finish in time is stopped together with
everything it started, and when GitHub cannot be asked there is simply nothing to report.
"""
from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
from datetime import date, datetime, time, timedelta
from pathlib import Path
from time import time as epoch

from . import watch
from .config import ET, ROOT, now_et
from .ingest.espn import HEADERS
from .ingest.http import FetchError, fetch

SITE_URL = "https://jarvislee511.github.io/fact-or-fluke/"
PRIVATE = ROOT / "private"
LOOK = timedelta(minutes=15)             # how often the watch is meant to look
SILENT = timedelta(minutes=20)           # no look for this long: its timer has not started one
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

log = logging.getLogger("fof")


def command(cmd: list[str], cwd: Path | None = None, timeout: float = 120) -> subprocess.CompletedProcess | None:
    """The finished command; None when it could not start or did not finish in time. Then everything it started is
    stopped too: a push hangs in a helper of git's, and waiting for that one would hang this run as well."""
    try:
        p = subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, encoding="utf-8", errors="replace", creationflags=NO_WINDOW,
                             start_new_session=os.name != "nt", env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    except OSError as e:
        log.warning("%s: %s", cmd[0], e)
        return None
    try:
        out, err = p.communicate(timeout=timeout)
        return subprocess.CompletedProcess(cmd, p.returncode, out, err)
    except subprocess.TimeoutExpired:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True, creationflags=NO_WINDOW)
        else:
            os.killpg(p.pid, signal.SIGKILL)
        try:
            p.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            pass
        log.warning("%s ... %s: stopped after %.0f s", cmd[0], " ".join(cmd[-2:]), timeout)
        return None


def _gh(args: list[str], repo: Path) -> str | None:
    """The answer of a gh command about the repository checked out at `repo`; None when there is none."""
    r = command(["gh", *args], cwd=repo, timeout=60) if (repo / ".git").exists() else None
    if r is None or r.returncode:
        log.warning("gh %s: %s", " ".join(args[:3]), (r.stderr or r.stdout).strip()[:200] if r else "no answer")
        return None
    return r.stdout


# --- the page ------------------------------------------------------------------------------------------

def page_day() -> str | None:
    """The day of the data visitors get right now; None when the page cannot be read."""
    try:        # GitHub's cache holds a file for 10 minutes: a new query asks for a fresh one
        return json.loads(fetch(f"{SITE_URL}data/meta.json?t={epoch():.0f}", HEADERS, timeout=20, retries=1)).get("day")
    except (FetchError, ValueError) as e:
        log.warning("the page: %s", e)
        return None


def deploy_page() -> bool:
    """Build and publish the page again from what is pushed."""
    return _gh(["workflow", "run", "pages.yml"], ROOT) is not None


# --- the pre-game watch --------------------------------------------------------------------------------

def _tips(day: date) -> list[datetime]:
    """The tip times of the day's games in the watch's table (none: no games, or no morning run)."""
    path = PRIVATE / "watch" / f"{day}.json"
    return [datetime.fromisoformat(g["tip_utc"]) for g in json.loads(path.read_text(encoding="utf-8"))["games"]] \
        if path.exists() else []


def _runs(*query: str) -> list[dict] | None:
    """Runs of the watch's workflow, the newest first; None when GitHub cannot be asked."""
    said = _gh(["run", "list", "-w", "watch.yml", "--json", "event,conclusion,createdAt", *query], PRIVATE)
    try:
        return None if said is None else [{**r, "at": datetime.fromisoformat(r["createdAt"])} for r in json.loads(said)]
    except (ValueError, KeyError):
        return None


def start_watch(day: date) -> bool:
    """Start a look of the pre-game watch when one is due and none has started for a while: Cloudflare's timer
    starts them, this stands in for it as long as the laptop's own runs go on (until 13:00)."""
    now = now_et()
    if not watch.due(_tips(day), now):
        return False
    runs = _runs("-L", "1")
    if runs is None or any(now - r["at"] < SILENT for r in runs):
        return False
    return _gh(["workflow", "run", "watch.yml", "-f", "dry=false"], PRIVATE) is not None


def watch_note(day: date, started: int = 0) -> str | None:
    """What the next morning's email says about the watch of `day`: nothing when it ran as it should.
    `started`: how many of its looks the laptop started (start_watch), so not Cloudflare."""
    tips = _tips(day)
    looks = [t for i in range(96) if watch.due(tips, t := datetime.combine(day, time(0), ET) + i * LOOK)]
    if not looks:
        return None
    lost = "傷兵更新和收盤賠率可能不全。"
    runs = _runs("-L", "200", "--created", f">={day}")
    if runs is None:                    # what it left in the private repo tells whether it ran at all
        return None if (PRIVATE / "watch" / f"{day}.state.json").exists() else f"昨晚的賽前更新沒有留下紀錄，{lost}"
    runs = [r for r in runs if looks[0] <= r["at"] <= looks[-1] + LOOK]
    good = sum(r["conclusion"] == "success" for r in runs)
    if sum(r["event"] == "workflow_dispatch" for r in runs) <= started:
        return (f"昨晚 Cloudflare 沒有啟動賽前更新（多半是 GitHub token 失效），只靠備援跑了 {good} 次，"
                f"應該要約 {len(looks)} 次。{lost}")
    if good * 3 < len(looks):
        return f"昨晚的賽前更新只跑成 {good} 次，應該要約 {len(looks)} 次。{lost}"
    return None
