import pytest

from fof.ingest import http, nbastats
from fof.ingest.http import FetchError, redact


def test_redact_hides_keys_in_query_strings():
    url = "https://api.the-odds-api.com/v4/sports/basketball_nba/odds?apiKey=abc123&regions=us"
    assert redact(url) == "https://api.the-odds-api.com/v4/sports/basketball_nba/odds?apiKey=***&regions=us"
    assert "abc123" not in str(FetchError(url, 401, b"denied"))
    assert redact("https://x.test/a?api_key=1&token=2&q=3") == "https://x.test/a?api_key=***&token=***&q=3"


def test_an_answer_that_breaks_off_is_asked_for_again_then_no_answer(monkeypatch):
    """Not an error of its own kind, which would have ended the morning run."""
    tries = []

    class Broken:
        headers = {}

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def read(self):
            tries.append(1)
            raise http.http.client.IncompleteRead(b"{")

    monkeypatch.setattr(http.urllib.request, "urlopen", lambda *a, **k: Broken())
    monkeypatch.setattr(http.time, "sleep", lambda s: None)
    with pytest.raises(http.FetchError):
        http.request("https://example.com/x", retries=1)
    assert len(tries) == 2


def test_a_page_instead_of_json_is_no_answer_from_stats_nba(monkeypatch):
    monkeypatch.setattr(nbastats, "fetch", lambda *a, **k: b"<html>Access Denied</html>")
    with pytest.raises(http.FetchError):
        nbastats.get_json("boxscoretraditionalv3", GameID="0022600001")
