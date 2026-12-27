import os
import tempfile

from job_alert_bot.utils import Configuration
from job_alert_bot.dedupe.Cache import Cache
from job_alert_bot.scoring import LlmScorer
from job_alert_bot.sourcing import LinkedInDescription as LD


def test_parse_verdict_clean_json_and_fenced():
    v = LlmScorer.parse_verdict('{"min_years": 1, "seniority": "junior", "match_score": 82, "reason": "Good fit"}')
    assert v == {"min_years": 1, "seniority": "junior", "match_score": 82, "reason": "Good fit"}
    v = LlmScorer.parse_verdict('```json\n{"min_years": null, "seniority": "ENTRY", "match_score": 140, "reason": "x"}\n```')
    assert v["min_years"] is None and v["seniority"] == "entry" and v["match_score"] == 100


def test_parse_verdict_garbage_is_none():
    assert LlmScorer.parse_verdict("sorry I cannot") is None
    assert LlmScorer.parse_verdict('{"match_score": "high"}') is None
    assert LlmScorer.parse_verdict("") is None


def test_decide_thresholds():
    ok = {"min_years": 1, "seniority": "junior", "match_score": 80, "reason": "r"}
    assert LlmScorer.decide(ok)[0] is True
    assert LlmScorer.decide({**ok, "min_years": 4})[0] is False
    assert LlmScorer.decide({**ok, "seniority": "senior"})[0] is False
    assert LlmScorer.decide({**ok, "match_score": 40})[0] is False


def test_score_job_uses_cache_and_mocked_llm(monkeypatch):
    from job_alert_bot.utils import Configuration
    monkeypatch.setattr(Configuration, "LLM_API_KEY", "x")
    calls = []

    def fake(messages, temperature=None, max_tokens=None):
        calls.append(1)
        assert temperature == 0
        return '{"min_years": 2, "seniority": "junior", "match_score": 77, "reason": "stack matches"}'

    monkeypatch.setattr(LlmScorer, "call_llm", fake)
    cache = Cache(os.path.join(tempfile.mkdtemp(), "c.db"))
    row = {"title": "Python Developer", "company": "Acme", "location": "Mumbai", "description": "Python FastAPI 1-2 years"}
    v1 = LlmScorer.score_job(row, "k1", cache)
    v2 = LlmScorer.score_job(row, "k1", cache)
    assert v1 == v2 and v1["match_score"] == 77 and len(calls) == 1   # second call served from cache


def test_score_job_returns_none_without_key(monkeypatch):
    from job_alert_bot.utils import Configuration
    monkeypatch.setattr(Configuration, "LLM_API_KEY", "")
    cache = Cache(os.path.join(tempfile.mkdtemp(), "c.db"))
    assert LlmScorer.score_job({"title": "x"}, "k", cache) is None


def test_extract_job_id():
    assert LD.extract_job_id("https://www.linkedin.com/jobs/view/4012345678") == "4012345678"
    assert LD.extract_job_id("https://in.linkedin.com/jobs/view/python-developer-at-acme-4012345678?trk=x") == "4012345678"
    assert LD.extract_job_id("https://in.indeed.com/viewjob?jk=abc") is None


SAMPLE_HTML = """<html><body><div class="show-more-less-html__markup">
<p>We need a <strong>Python</strong> developer.</p><ul><li>2+ years of experience</li><li>FastAPI</li></ul>
</div></body></html>"""


def test_parse_description():
    text = LD.parse_description(SAMPLE_HTML)
    assert "Python" in text and "2+ years of experience" in text
    assert LD.parse_description("<html><body>nothing</body></html>") is None


class _Resp:
    def __init__(self, status, text=""):
        self.status_code, self.text = status, text


def test_fetcher_caches_and_stops_after_block(monkeypatch):
    from job_alert_bot.utils import Configuration
    monkeypatch.setattr(Configuration, "LINKEDIN_DESC_DELAY_MIN_SECONDS", 0)
    monkeypatch.setattr(Configuration, "LINKEDIN_DESC_DELAY_MAX_SECONDS", 0)
    cache = Cache(os.path.join(tempfile.mkdtemp(), "c.db"))
    responses = [_Resp(200, SAMPLE_HTML), _Resp(429)]
    calls = []

    def fake_get(url, headers=None, timeout=None):
        calls.append(url)
        return responses.pop(0)

    monkeypatch.setattr(LD.requests, "get", fake_get)
    f = LD.LinkedInDescriptionFetcher(cache)
    u1 = "https://www.linkedin.com/jobs/view/1000000001"
    u2 = "https://www.linkedin.com/jobs/view/1000000002"
    u3 = "https://www.linkedin.com/jobs/view/1000000003"
    assert "FastAPI" in f.get(u1, u1)
    assert "FastAPI" in f.get(u1, u1) and len(calls) == 1      # cached, no second request
    assert f.get(u2, u2) is None                               # 429 -> blocked
    assert f.get(u3, u3) is None and len(calls) == 2           # no more requests this run
    f2 = LD.LinkedInDescriptionFetcher(cache)                  # next run: still cooling down
    assert f2.get(u3, u3) is None and len(calls) == 2


def test_fetcher_respects_per_run_cap(monkeypatch):
    from job_alert_bot.utils import Configuration
    monkeypatch.setattr(Configuration, "LINKEDIN_DESC_DELAY_MIN_SECONDS", 0)
    monkeypatch.setattr(Configuration, "LINKEDIN_DESC_DELAY_MAX_SECONDS", 0)
    monkeypatch.setattr(Configuration, "LINKEDIN_DESC_MAX_PER_RUN", 2)
    cache = Cache(os.path.join(tempfile.mkdtemp(), "c.db"))
    monkeypatch.setattr(LD.requests, "get", lambda *a, **k: _Resp(200, SAMPLE_HTML))
    f = LD.LinkedInDescriptionFetcher(cache)
    got = [f.get(f"k{i}", f"https://www.linkedin.com/jobs/view/20000000{i:02d}") for i in range(4)]
    assert got[0] and got[1] and got[2] is None and got[3] is None


def test_title_only_needs_higher_score_and_is_not_cached(monkeypatch, tmp_path):
    from job_alert_bot.dedupe.Cache import Cache
    monkeypatch.setattr(Configuration, "MIN_MATCH_SCORE", 70)
    monkeypatch.setattr(Configuration, "MIN_MATCH_SCORE_NO_DESC", 75)
    v = {"min_years": 1, "seniority": "junior", "match_score": 72, "reason": "ok"}
    assert LlmScorer.decide(v)[0] is True
    assert LlmScorer.decide(v, no_description=True)[0] is False
    assert LlmScorer.decide({**v, "match_score": 80}, no_description=True)[0] is True

    monkeypatch.setattr(Configuration, "LLM_API_KEY", "x")
    monkeypatch.setattr(Configuration, "LLM_SCORING_ENABLED", True)
    monkeypatch.setattr(LlmScorer, "call_llm", lambda *a, **k: '{"min_years": 1, "seniority": "junior", "match_score": 80, "reason": "r"}')
    cache = Cache(str(tmp_path / "c.db"))
    LlmScorer.score_job({"title": "Python Developer", "company": "X", "description": ""}, "k1", cache)
    assert cache.get_verdict("k1") is None            # title-only guess is not stored
    LlmScorer.score_job({"title": "Python Developer", "company": "X", "description": "Python FastAPI role " * 20}, "k2", cache)
    assert cache.get_verdict("k2") is not None
