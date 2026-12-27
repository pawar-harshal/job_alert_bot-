import json
import os
import tempfile

from job_alert_bot.dedupe.Cache import Cache
from job_alert_bot.sourcing import CompanyBoards as CB
from job_alert_bot.utils import Configuration


def test_location_rules():
    assert CB.location_ok("Mumbai, India")
    assert CB.location_ok("Navi Mumbai")
    assert CB.location_ok("Thane, Maharashtra")
    assert CB.location_ok("Remote - India", True)
    assert CB.location_ok("Remote (Worldwide)", True)
    assert CB.location_ok("Remote", True)                       # no country: the AI decides
    assert CB.location_ok("Anywhere", True)
    assert not CB.location_ok("Remote - US", True)
    assert not CB.location_ok("Remote, United States", True)
    assert not CB.location_ok("Remote - Europe", True)
    assert not CB.location_ok("Remote - EMEA", True)
    assert CB.location_ok("Remote - US or India", True)         # India named -> keep
    assert not CB.location_ok("Bangalore, India")
    assert not CB.location_ok("London, UK")


def test_candidate_slugs():
    assert CB.candidate_slugs("Hugging Face")[:2] == ["huggingface", "hugging-face"]
    assert "hugging" in CB.candidate_slugs("Hugging Face")
    assert CB.candidate_slugs("Weights & Biases")[0] == "weightsbiases"
    assert CB.candidate_slugs("Razorpay") == ["razorpay"]


def test_read_company_names(tmp_path):
    f = tmp_path / "c.txt"
    f.write_text("# comment\n\nRazorpay\nHugging Face | huggingface,hf | hf.co  # trailing\n")
    assert CB.read_company_names(str(f)) == [("Razorpay", [], ""), ("Hugging Face", ["huggingface", "hf"], "hf.co")]


def test_adapters_normalise(monkeypatch):
    gh = {"jobs": [{"title": "Backend Engineer", "location": {"name": "Remote - India"}, "absolute_url": "https://boards.greenhouse.io/x/jobs/1",
                    "content": "&lt;p&gt;Python &amp;amp; FastAPI, 1-3 years&lt;/p&gt;", "updated_at": "2026-12-20T10:00:00Z", "offices": []}]}
    lever = [{"text": "Software Engineer", "categories": {"location": "Mumbai", "allLocations": ["Mumbai", "Remote"]}, "hostedUrl": "https://jobs.lever.co/x/2",
              "descriptionPlain": "Build APIs", "lists": [{"text": "You have", "content": "<li>2 years Python</li>"}], "createdAt": 1766000000000, "workplaceType": "hybrid"}]
    ashby = {"jobs": [{"title": "AI Engineer", "location": "Remote", "isRemote": True, "jobUrl": "https://jobs.ashbyhq.com/x/3",
                       "descriptionPlain": "LLM apps", "publishedAt": "2026-12-21T00:00:00Z", "secondaryLocations": [{"location": "Mumbai"}]},
                      {"title": "Hidden", "isListed": False, "jobUrl": "https://x/4"}]}
    payloads = {"greenhouse": gh, "lever": lever, "ashby": ashby}
    monkeypatch.setattr(CB, "_get_json", lambda url: next(v for k, v in payloads.items() if k in url or (k == "lever" and "lever.co" in url)))

    g = CB.fetch_greenhouse("x", "Co")[0]
    assert g["site"] == "greenhouse" and g["is_remote"] and "Python & FastAPI" in g["description"] and g["date_posted"] == "2026-12-20"
    l = CB.fetch_lever("x", "Co")[0]
    assert l["location"] == "Mumbai | Remote" and "2 years Python" in l["description"] and l["date_posted"].startswith("2025-12")
    a = CB.fetch_ashby("x", "Co")
    assert len(a) == 1 and a[0]["is_remote"] and a[0]["location"] == "Remote | Mumbai"


def test_missing_board_returns_none(monkeypatch):
    monkeypatch.setattr(CB, "_get_json", lambda url: None)
    assert CB.fetch_greenhouse("nope", "Co") is None and CB.fetch_lever("nope", "Co") is None and CB.fetch_ashby("nope", "Co") is None


def _row(title, loc, remote=False, url="https://j/1"):
    return {"site": "ashby", "title": title, "company": "Co", "location": loc, "job_url": url, "description": "d", "date_posted": "", "is_remote": remote}


def test_discover_and_search(monkeypatch, tmp_path):
    path = str(tmp_path / "boards.json")
    monkeypatch.setattr(Configuration, "COMPANY_BOARDS_PATH", path)
    monkeypatch.setattr(CB.time, "sleep", lambda s: None)
    rows = [_row("A", "Mumbai", url="https://j/a"), _row("B", "Remote - US", True, url="https://j/b"), _row("C", "Remote - India", True, url="https://j/c")]
    monkeypatch.setitem(CB._FETCHERS, "greenhouse", lambda slug, name: None)
    monkeypatch.setitem(CB._FETCHERS, "lever", lambda slug, name: None)
    monkeypatch.setitem(CB._FETCHERS, "ashby", lambda slug, name: rows if slug == "goodco" else None)

    lines = []
    boards, missing = CB.discover([("GoodCo", [], "goodco.com"), ("Ghost Inc", [], "")], out=lines.append)
    assert boards == [{"company": "GoodCo", "platform": "ashby", "slug": "goodco", "domain": "goodco.com"}]
    assert missing == ["Ghost Inc"] and json.load(open(path))["boards"] == boards
    assert any("GoodCo" in l and "ashby" in l and " 3 " in l for l in lines)

    got = list(CB.search_all())
    assert [r["title"] for r in got] == ["A", "C"]                       # US-only remote dropped
    assert all(r["company_url_direct"] == "https://goodco.com" for r in got)


def test_search_all_is_throttled(monkeypatch, tmp_path):
    monkeypatch.setattr(Configuration, "COMPANY_BOARDS_PATH", str(tmp_path / "b.json"))
    json.dump({"boards": [{"company": "Co", "platform": "ashby", "slug": "co", "domain": ""}]}, open(Configuration.COMPANY_BOARDS_PATH, "w"))
    monkeypatch.setattr(CB.time, "sleep", lambda s: None)
    monkeypatch.setitem(CB._FETCHERS, "ashby", lambda slug, name: [_row("A", "Mumbai")])
    cache = Cache(os.path.join(tempfile.mkdtemp(), "c.db"))
    assert len(list(CB.search_all(cache))) == 1
    assert list(CB.search_all(cache)) == []                              # within the interval
    cache.set_meta("company_boards_last_run", "0")
    assert len(list(CB.search_all(cache))) == 1
    monkeypatch.setattr(Configuration, "COMPANY_BOARDS_ENABLED", False)
    assert list(CB.search_all(None)) == []


def test_one_broken_board_does_not_stop_the_rest(monkeypatch, tmp_path):
    monkeypatch.setattr(Configuration, "COMPANY_BOARDS_PATH", str(tmp_path / "b.json"))
    json.dump({"boards": [{"company": "Bad", "platform": "ashby", "slug": "bad", "domain": ""},
                          {"company": "Good", "platform": "lever", "slug": "good", "domain": ""}]}, open(Configuration.COMPANY_BOARDS_PATH, "w"))
    monkeypatch.setattr(CB.time, "sleep", lambda s: None)

    def boom(slug, name):
        raise RuntimeError("boom")
    monkeypatch.setitem(CB._FETCHERS, "ashby", boom)
    monkeypatch.setitem(CB._FETCHERS, "lever", lambda slug, name: [_row("Ok", "Mumbai")])
    assert [r["title"] for r in CB.search_all()] == ["Ok"]
