"""
job_alert_bot entrypoint -- runs one full sourcing + filtering + scoring +
digest cycle. Run on a schedule (cron) on the VM.

Run manually:
    python -m job_alert_bot.JobAlertBot
    python -m job_alert_bot.JobAlertBot --dry-run     # decide, but send nothing

Run on a schedule (every 20-30 min) via cron:
    */25 * * * * /home/<user>/job_alert_bot/venv/bin/python -m job_alert_bot.JobAlertBot

Logging is file-only (see utils/Logger.py).

Pipeline for every job found (cheapest checks first, so the expensive ones
run on as few jobs as possible):

  1. Already seen?     URL key OR company+title+city fingerprint (any site,
                       any job ID, within repost_window_days)  -> skip
  2. Location + title  no description needed                  -> drop
  3. Full description  LinkedIn only, only for the survivors, capped and
                       cached (sourcing/LinkedInDescription.py)
  4. Stack + years     rule-based, whole-word matching        -> drop
  5. LLM scoring       reads the real text, returns min years, seniority
                       and a 0-100 fit score (scoring/LlmScorer.py)
  6. Digest            best match first, with the reason in each entry

If a description can't be fetched (blocked / capped) the job is NOT
silently passed or dropped: it is alerted with a clear
"description unavailable" warning and ranked after fully-checked jobs.
If the LLM is unavailable, the rule-based result (step 4) decides.

A single job failing to process must never crash the whole run.
"""
import csv
import os
import sys
from datetime import datetime

from job_alert_bot.dedupe.Cache import Cache
from job_alert_bot.dedupe.Store import Store, make_fingerprint, make_job_key
from job_alert_bot.enrichment import CareerPageFinder, HrContact
from job_alert_bot.filtering import Stack, cheap_filters, content_filters
from job_alert_bot.scoring import LlmScorer
from job_alert_bot.sourcing import CompanyBoards, JobspySource, ProactiveSearch
from job_alert_bot.sourcing.LinkedInDescription import LinkedInDescriptionFetcher
from job_alert_bot.telegram import Digest, MailMapping
from job_alert_bot.utils import Configuration
from job_alert_bot.utils.Logger import get_logger

log = get_logger("JobAlertBot")

_REPORT_COLUMNS = ["time", "decision", "stage", "reason", "match_score", "min_years", "title", "company", "location", "site", "url"]


def _clean_row(row: dict) -> dict:
    """pandas can hand back NaN for missing cells; turn those into None so
    every later `row.get(x) or ""` behaves."""
    cleaned = {}
    for k, v in row.items():
        if isinstance(v, float) and v != v:  # NaN
            v = None
        cleaned[k] = v
    return cleaned


class _Report:
    """Dry-run decision log -> data/dry_run_report.csv"""

    def __init__(self, enabled: bool):
        self.enabled = enabled
        self.rows = []

    def add(self, row, decision, stage, reason, score=None, min_years=None):
        if not self.enabled:
            return
        self.rows.append([
            datetime.now().strftime("%Y-%m-%d %H:%M:%S"), decision, stage, reason, score, min_years,
            row.get("title"), row.get("company"), row.get("location"), row.get("site"), row.get("job_url"),
        ])

    def write(self):
        if not self.enabled:
            return
        try:
            new_file = not os.path.exists(Configuration.DRY_RUN_REPORT_PATH)
            with open(Configuration.DRY_RUN_REPORT_PATH, "a", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                if new_file:
                    w.writerow(_REPORT_COLUMNS)
                w.writerows(self.rows)
            log.info("Dry-run report written to %s (%d rows).", Configuration.DRY_RUN_REPORT_PATH, len(self.rows))
        except Exception as exc:
            log.error("Could not write dry-run report: %s", exc)


def run_once():
    dry_run = Configuration.DRY_RUN
    store = Store(Configuration.DEDUPE_DB_PATH)
    cache = Cache(Configuration.DEDUPE_DB_PATH)
    fetcher = LinkedInDescriptionFetcher(cache)
    report = _Report(dry_run)

    counters = {"found": 0, "filtered": 0, "errors": 0, "llm_rejected": 0, "desc_unavailable": 0}
    by_site = {}  # site -> {"found", "seen", "dropped", "alert"}

    def site_count(row, key):
        site = (row.get("site") or "unknown").lower()
        by_site.setdefault(site, {"found": 0, "seen": 0, "dropped": 0, "alert": 0})[key] += 1
    pending = []  # dicts: row, job_key, fingerprint, score, exp_note

    def drop(row, job_key, fp, stage, reason, score=None, min_years=None):
        counters["filtered"] += 1
        site_count(row, "dropped")
        log.info("Filtered out [%s]: %s @ %s -- %s", stage, row.get("title"), row.get("company"), reason)
        report.add(row, "dropped", stage, reason, score, min_years)
        if dry_run:
            store.mark_pending(job_key, fp)  # same job under another search term: don't report twice
        else:
            # judged once -- never re-evaluate a job we've already rejected
            store.mark_seen(job_key, row.get("title", "") or "", row.get("company", "") or "", row.get("site", "") or "", fp)

    def process(row: dict):
        counters["found"] += 1
        row = _clean_row(row)
        site_count(row, "found")
        title, company = row.get("title"), row.get("company")

        try:
            job_key = make_job_key(row)
            fp = make_fingerprint(row)

            # 1. already seen (same URL, or same company+title+city anywhere)
            if not store.is_new(job_key, fp):
                site_count(row, "seen")
                return

            # 2. cheap filters: location + title
            ok, reason = cheap_filters(row)
            if not ok:
                drop(row, job_key, fp, "cheap", reason)
                return

            # 3. full description, LinkedIn only, only now that it's worth a request
            description_unavailable = False
            if (row.get("site") or "").lower() == "linkedin" and not Stack.has_usable_description(row):
                full = fetcher.get(job_key, row.get("job_url") or "")
                if full:
                    row["description"] = full
                else:
                    description_unavailable = True
                    counters["desc_unavailable"] += 1

            # 4. rule-based stack + experience
            ok, reason, exp_note = content_filters(row)
            if not ok:
                drop(row, job_key, fp, "rules", reason)
                return

            # 5. LLM scoring. Without a description the model judges from the
            #    title/company only, so it must clear a stricter bar.
            verdict = LlmScorer.score_job(row, job_key, cache)
            if verdict is not None:
                alert, why = LlmScorer.decide(verdict, no_description=description_unavailable)
                if not alert:
                    counters["llm_rejected"] += 1
                    drop(row, job_key, fp, "llm", why, verdict["match_score"], verdict["min_years"])
                    return
                reason = why

            store.mark_pending(job_key, fp)

            # Best-effort company career-page lookup (unchanged behaviour)
            try:
                domain = HrContact.domain_from_row(row)
                career_page_url = CareerPageFinder.find_career_page_listing(company, title, domain)
                if career_page_url:
                    row["career_page_url"] = career_page_url
            except Exception as exc:
                log.warning("Career-page lookup failed for '%s' @ '%s', continuing without it: %s", title, company, exc)

            row["_screening"] = {
                "match_score": verdict["match_score"] if verdict else None,
                "min_years": verdict["min_years"] if verdict else None,
                "reason": verdict["reason"] if verdict else "",
                "description_unavailable": description_unavailable,
            }
            pending.append({
                "row": row, "job_key": job_key, "fp": fp, "exp_note": exp_note,
                "score": verdict["match_score"] if verdict else -1,
            })
            site_count(row, "alert")
            report.add(row, "ALERT", "final", reason, row["_screening"]["match_score"], row["_screening"]["min_years"])
            log.info("Matched: %s @ %s -- %s", title, company, reason)

        except Exception as exc:
            counters["errors"] += 1
            log.error("Unexpected error processing job '%s' @ '%s': %s", title, company, exc)

    try:
        for row in JobspySource.search_all_terms():
            process(row)

        # Target companies' own career boards (Greenhouse / Lever / Ashby).
        # Self-throttled; never raises. See sourcing/CompanyBoards.py.
        for row in CompanyBoards.search_all(cache):
            process(row)

        # Self-throttled internally (see ProactiveSearch.py)
        for row in ProactiveSearch.search_all_terms():
            process(row)

        # Best match first; jobs that couldn't be fully checked (score -1) last.
        pending.sort(key=lambda p: p["score"], reverse=True)

        entries, rows_by_number = [], {}
        for number, p in enumerate(pending, start=1):
            entries.append(Digest.format_job_entry(number, p["row"], p["exp_note"]))
            rows_by_number[number] = p["row"]

        if entries and dry_run:
            log.info("DRY RUN: %d job(s) would have been sent; nothing sent, nothing marked seen.", len(entries))
        elif entries:
            # Saved before sending so /mail works even if a later split message fails.
            MailMapping.save_run(rows_by_number)
            cards = [
                {"row": p["row"], "job_key": p["job_key"], "score": p["score"], "exp_note": p["exp_note"]}
                for p in pending
            ]
            if Digest.send_digest(entries, jobs=cards):
                for p in pending:
                    r = p["row"]
                    store.mark_seen(p["job_key"], r.get("title", "") or "", r.get("company", "") or "", r.get("site", "") or "", p["fp"])
                log.info("Digest sent covering %d new job(s).", len(entries))
            else:
                log.warning(
                    "Digest send failed for at least one message -- jobs NOT marked as seen, "
                    "they'll be retried next run."
                )
        else:
            log.info("No new matching jobs this run -- no digest sent.")
    finally:
        report.write()
        store.close()
        cache.close()

    log.info(
        "Run complete. Jobs scanned: %d, filtered out: %d (LLM: %d), description unavailable: %d, errors: %d, new matches: %d.",
        counters["found"], counters["filtered"], counters["llm_rejected"], counters["desc_unavailable"],
        counters["errors"], len(pending),
    )
    for site, c in sorted(by_site.items()):
        log.info(
            "By site -- %s: found %d, already seen %d, filtered out %d, alerts %d.",
            site, c["found"], c["seen"], c["dropped"], c["alert"],
        )


if __name__ == "__main__":
    if "--dry-run" in sys.argv:
        Configuration.DRY_RUN = True
    run_once()
