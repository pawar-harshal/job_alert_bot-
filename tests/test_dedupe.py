import os
import tempfile

from job_alert_bot.dedupe.Store import Store, make_fingerprint, make_job_key


def row(site, company, title, loc, url):
    return {"site": site, "company": company, "title": title, "location": loc, "job_url": url}


def test_fingerprint_matches_across_sites_and_reposts():
    a = row("linkedin", "Acme Technologies Pvt. Ltd.", "Python Developer (Urgent Hiring)", "Mumbai, Maharashtra, India", "https://linkedin.com/jobs/view/111")
    b = row("indeed", "ACME", "Python Developer", "Mumbai, India", "https://in.indeed.com/viewjob?jk=zzz")
    assert make_fingerprint(a) == make_fingerprint(b) != ""


def test_fingerprint_empty_when_company_unknown():
    assert make_fingerprint(row("web_search", "", "Python Developer", "Mumbai", "u")) == ""


def test_different_city_is_different_job():
    a = row("linkedin", "Acme", "Python Developer", "Mumbai, India", "u1")
    b = row("linkedin", "Acme", "Python Developer", "Pune, India", "u2")
    assert make_fingerprint(a) != make_fingerprint(b)


def test_store_blocks_second_site_and_persists():
    path = os.path.join(tempfile.mkdtemp(), "d.db")
    a = row("linkedin", "Acme Pvt Ltd", "Backend Developer", "Mumbai, India", "https://linkedin.com/jobs/view/1")
    b = row("indeed", "Acme", "Backend Developer", "Mumbai, India", "https://in.indeed.com/viewjob?jk=abc")
    s = Store(path)
    assert s.is_new(make_job_key(a), make_fingerprint(a))
    s.mark_pending(make_job_key(a), make_fingerprint(a))
    assert not s.is_new(make_job_key(b), make_fingerprint(b))      # same run, other site
    s.mark_seen(make_job_key(a), "Backend Developer", "Acme", "linkedin", make_fingerprint(a))
    s.close()
    s2 = Store(path)                                                 # next run
    assert not s2.is_new(make_job_key(b), make_fingerprint(b))      # still a duplicate
    c = row("linkedin", "Acme", "Backend Developer", "Mumbai, India", "https://linkedin.com/jobs/view/999")
    assert not s2.is_new(make_job_key(c), make_fingerprint(c))      # repost, new ID
    d = row("linkedin", "Other Co", "Backend Developer", "Mumbai, India", "https://linkedin.com/jobs/view/5")
    assert s2.is_new(make_job_key(d), make_fingerprint(d))
    s2.close()
