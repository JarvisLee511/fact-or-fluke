"""Rebuild the season from the raw archive and write the site data of the last published morning again: after a
change to how fun facts are found, counted or worded (raise standings.RULES when they are counted differently),
or after missed games were added to data/raw.

It fetches nothing, sends nothing, makes no prediction and leaves the ledgers alone. The new site/data still has
to be committed and pushed."""
import json
import sys
from datetime import date

from fof import publish, run
from fof.config import season_of
from fof.facts import standings
from fof.store import build, db


def main() -> int:
    if not run._lock():
        print("a daily run is in progress: try again when it is done")
        return 1
    try:
        meta = json.loads((publish.SITE_DATA / "meta.json").read_text(encoding="utf-8"))
        day = date.fromisoformat(meta["day"])
        season, st = season_of(day), run._state(day)
        print(build.build({season}))
        con = db.connect()
        print(season, standings.update(con, season, day))
        if season != publish.DEMO:
            print(publish.DEMO, standings.update(con, publish.DEMO, publish.DEMO_DAY))
        publish.publish(con, day, season, run.scorecard(con, day), publish.last_night(con, day, season),
                        st.get("partial", False), st.get("source", "nba"), at=meta["generated_at"])
        con.close()
        print(f"site/data of {day} written again")
        return 0
    finally:
        run._unlock()


if __name__ == "__main__":
    sys.exit(main())
