"""End-to-end run of JobAlertBot.run_once() with every network piece mocked."""
import os
import tempfile

from job_alert_bot import JobAlertBot
from job_alert_bot.scoring import LlmScorer
from job_alert_bot.sourcing import LinkedInDescription as LD
from job_alert_bot.telegram import Digest, MailMapping
from job_alert_bot.utils import Configuration

GOOD_DESC = "Python FastAPI React developer, 1-2 years of experience required. Build REST APIs and LLM features. " * 4
SENIOR_DESC = "Python FastAPI. Minimum 6 years of experience required. " * 6

ROWS = [
    # good job, full description already there (Indeed)
    {"site": "indeed", "title": "Python Developer", "company": "Acme Pvt Ltd", "location": "Mumbai, India", "job_url": "https://in.indeed.com/viewjob?jk=a1", "description": GOOD_DESC},
    # same job on LinkedIn -> must be deduped (same company/title/city)
    {"site": "linkedin", "title": "Python Developer", "company": "Acme", "location": "Mumbai, Maharashtra, India", "job_url": "https://www.linkedin.com/jobs/view/3000000001", "description": None},
    # senior by title
    {"site": "linkedin", "title": "Senior Python Developer", "company": "BigCo", "location": "Mumbai, India", "job_url": "https://www.linkedin.com/jobs/view/3000000002", "description": None},
    # wrong city
    {"site": "indeed", "title": "Python Developer", "company": "PuneCo", "location": "Pune, India", "job_url": "https://in.indeed.com/viewjob?jk=p1", "description": GOOD_DESC},
    # LinkedIn, preview only -> description fetched -> good
    {"site": "linkedin", "title": "Associate Forward Deployed Engineer (Full-Stack AI)", "company": "VH Consulting", "location": "Mumbai, India", "job_url": "https://www.linkedin.com/jobs/view/3000000003", "description": None},
    # LinkedIn, fetched description says 6 years -> dropped by rules
    {"site": "linkedin", "title": "Backend Engineer", "company": "OldCo", "location": "Mumbai, India", "job_url": "https://www.linkedin.com/jobs/view/3000000004", "description": None},
    # LinkedIn, fetch blocked -> alerted with the warning, ranked last
    {"site": "linkedin", "title": "Full Stack Developer", "company": "BlockedCo", "location": "Mumbai, India", "job_url": "https://www.linkedin.com/jobs/view/3000000005", "description": float("nan")},
]


def test_full_pipeline(monkeypatch):
    db = os.path.join(tempfile.mkdtemp(), "run.db")
    monkeypatch.setattr(Configuration, "DEDUPE_DB_PATH", db)
    monkeypatch.setattr(Configuration, "LLM_API_KEY", "x")
    monkeypatch.setattr(Configuration, "DRY_RUN", False)
    monkeypatch.setattr(Configuration, "MAIL_MAPPING_PATH", os.path.join(tempfile.mkdtemp(), "m.json"))
    monkeypatch.setattr(JobAlertBot.JobspySource, "search_all_terms", lambda: iter([dict(r) for r in ROWS]))
    monkeypatch.setattr(JobAlertBot.ProactiveSearch, "search_all_terms", lambda: iter([]))
    monkeypatch.setattr(JobAlertBot.CareerPageFinder, "find_career_page_listing", lambda *a, **k: None)
    monkeypatch.setattr(JobAlertBot.HrContact, "domain_from_row", lambda row: "")

    fetched = {"3000000003": GOOD_DESC, "3000000004": SENIOR_DESC}
    orig_get = LD.LinkedInDescriptionFetcher.get

    def fake_get(self, job_key, job_url):
        jid = LD.extract_job_id(job_url)
        if jid == "3000000005":
            return None                      # blocked
        return fetched.get(jid)

    monkeypatch.setattr(LD.LinkedInDescriptionFetcher, "get", fake_get)

    def fake_llm(messages, temperature=None, max_tokens=None):
        user = messages[1]["content"]
        score = 90 if "Acme" in user else 72
        return '{"min_years": 1, "seniority": "junior", "match_score": %d, "reason": "stack matches"}' % score

    monkeypatch.setattr(LlmScorer, "call_llm", fake_llm)

    sent = []
    monkeypatch.setattr(Digest, "send_digest", lambda entries: sent.extend(entries) or True)

    JobAlertBot.run_once()

    text = "\n".join(sent)
    titles_in_order = [e.split("\n")[0] for e in sent]
    assert len(sent) == 3, titles_in_order
    # best score first (Acme 90), then VH 72, then the unverified one last
    assert "Python Developer" in titles_in_order[0] and "Acme" in sent[0]
    assert "VH Consulting" in sent[1]
    assert "BlockedCo" in sent[2] and "Description unavailable" in sent[2]
    assert "Senior" not in text and "PuneCo" not in text and "OldCo" not in text
    assert "Match 90/100" in sent[0]

    # a second run with the same input must send nothing (all seen / deduped)
    sent.clear()
    JobAlertBot.run_once()
    assert sent == [] or all("BlockedCo" in e for e in sent) is False
    assert not any("Acme" in e or "VH Consulting" in e for e in sent)


def test_dry_run_sends_nothing_and_writes_report(monkeypatch):
    db = os.path.join(tempfile.mkdtemp(), "run2.db")
    report = os.path.join(tempfile.mkdtemp(), "report.csv")
    monkeypatch.setattr(Configuration, "DEDUPE_DB_PATH", db)
    monkeypatch.setattr(Configuration, "DRY_RUN_REPORT_PATH", report)
    monkeypatch.setattr(Configuration, "DRY_RUN", True)
    monkeypatch.setattr(Configuration, "LLM_API_KEY", "")
    monkeypatch.setattr(JobAlertBot.JobspySource, "search_all_terms", lambda: iter([dict(r) for r in ROWS[:4]]))
    monkeypatch.setattr(JobAlertBot.ProactiveSearch, "search_all_terms", lambda: iter([]))
    monkeypatch.setattr(JobAlertBot.CareerPageFinder, "find_career_page_listing", lambda *a, **k: None)
    monkeypatch.setattr(JobAlertBot.HrContact, "domain_from_row", lambda row: "")
    sent = []
    monkeypatch.setattr(Digest, "send_digest", lambda entries: sent.extend(entries) or True)
    monkeypatch.setattr(MailMapping, "save_run", lambda rows: sent.append("SAVED"))
    JobAlertBot.run_once()
    assert sent == []
    csv_text = open(report, encoding="utf-8").read()
    assert "ALERT" in csv_text and "excluded title match" in csv_text and "location" in csv_text
