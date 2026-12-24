"""site/app.js on the data in site/data, run in Node with just enough of a browser for it to load."""
import json
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

SITE = Path(__file__).resolve().parents[1] / "site"
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(not NODE, reason="needs Node")

PAGE = r"""
const fs = require("fs"), vm = require("vm");
const { site, lang, meta, corrected } = JSON.parse(process.argv[2]), found = {};
const element = (own) => new Proxy(own, { get: (t, k) => (k in t ? t[k] : () => []) });
const query = (sel) => (found[sel] ??= element({ hidden: false, innerHTML: "", dataset: {} }));
const read = (name) => {
  const data = JSON.parse(fs.readFileSync(`${site}/data/${name}.json`, "utf8"));
  if (name === "meta") Object.assign(data, meta);
  if (name === "standings") data.seasons[0].corrected_on = corrected;
  return data;
};
const window = { location: { href: "https://example.org/", hash: "" }, scrollTo() {},
                 matchMedia: () => ({ matches: false, addEventListener() {} }) };
const page = vm.createContext({
  ...window, window, URL, console, localStorage: { getItem: () => null, setItem() {} }, history: { replaceState() {} },
  document: { documentElement: { lang, dataset: {} }, querySelector: query, querySelectorAll: () => [], addEventListener() {} },
  fetch: async (url) => ({ ok: true, json: async () => read(/(\w+)\.json/.exec(String(url))[1]) }),
});
vm.runInContext(fs.readFileSync(`${site}/app.js`, "utf8"), page);
vm.runInContext("init()", page).then(() => console.log(JSON.stringify(
  { hidden: query("#stale").hidden, notice: query("#stale").innerHTML, standings: query("#view-standings").innerHTML,
    fluke: query("#view-fluke").innerHTML })));
"""


def _page(hours: float, lang: str = "zh-Hant", corrected: str | None = None) -> dict:
    """What the page shows a visitor when its data is `hours` old."""
    at = datetime.now(timezone.utc) - timedelta(hours=hours)
    given = {"site": SITE.as_posix(), "lang": lang, "meta": {"generated_at": at.isoformat()}, "corrected": corrected}
    r = subprocess.run([NODE, "-e", PAGE, "page", json.dumps(given)], capture_output=True, text=True, encoding="utf-8",
                       timeout=60)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def test_old_data_says_so_by_the_visitors_clock():
    assert _page(2)["hidden"] and _page(29.5)["hidden"]
    seen = _page(31.5)
    assert not seen["hidden"] and "資料已經 31 小時沒有更新" in seen["notice"]
    assert "This data is 10 days old" in _page(24 * 10 + 1, lang="en")["notice"]


def test_a_corrected_season_says_so_on_the_standings_only():
    seen = _page(2, corrected="2026-12-24")
    assert "更正（12/24）" in seen["standings"] and "更正" not in seen["fluke"]
    assert "Correction (12/24)" in _page(2, lang="en", corrected="2026-12-24")["standings"]
    assert "更正" not in _page(2)["standings"]
