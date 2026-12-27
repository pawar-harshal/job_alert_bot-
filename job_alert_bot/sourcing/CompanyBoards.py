"""
Direct job feeds from target companies' own careers boards.

Greenhouse, Lever and Ashby publish every open job as free, public JSON
(full description included). Reading those directly means:
  * no LinkedIn/Indeed blocking -- it works from the cloud VM,
  * the AI scores the REAL description, not just a title,
  * you see a job the day the company posts it, before it is on job sites.

Two steps:
  1. DISCOVER (run once, and whenever companies.txt changes):
         python -m job_alert_bot.sourcing.CompanyBoards discover
     tries each name in data/companies.txt on the three platforms and
     writes the ones that exist to data/company_boards.json.
  2. WATCH (automatic): JobAlertBot calls search_all() every run. It
     fetches the saved boards (at most every company_boards_interval_hours)
     and yields jobs in the same shape as the jobspy rows, so they go through
     the same filters, AI scoring, dedupe and Telegram cards.

Extra CLI:  `list` prints the currently eligible jobs without scoring or
marking anything.

companies.txt format (one per line, # for comments):
    Razorpay
    Hugging Face | huggingface,hugging-face      <- optional explicit slugs
    Postman | postman | postman.com              <- optional company domain (for HR lookup)
"""
import html
import json
import os
import re
import sys
import time
from datetime import datetime, timezone

import requests
from bs4 import BeautifulSoup

from job_alert_bot.utils import Configuration
from job_alert_bot.utils.Logger import get_logger

log = get_logger("sourcing.CompanyBoards")

_TIMEOUT = 20
_HEADERS = {"User-Agent": "Mozilla/5.0 (job-alert-bot; personal use)"}
_PLATFORMS = ("greenhouse", "lever", "ashby")
_META_KEY = "company_boards_last_run"

_FOREIGN_ONLY = re.compile(
    r"\b(us|usa|u\.s\.a?\.?|united states|canada|uk|united kingdom|europe|emea|eu|germany|france|spain|"
    r"netherlands|ireland|poland|portugal|americas|latam|north america|australia|new zealand|brazil|mexico)\b"
)
_OPEN_TO_INDIA = re.compile(r"\b(india|worldwide|anywhere|global|globally|apac|asia)\b")


# ------------------------------------------------------------ helpers

def _text(html_or_text: str) -> str:
    if not html_or_text:
        return ""
    raw = html.unescape(html_or_text)
    return re.sub(r"\s+", " ", BeautifulSoup(raw, "html.parser").get_text(" ")).strip()


def location_ok(location: str, remote: bool = False) -> bool:
    """Mumbai-area, or remote that is open to India (worldwide/anywhere/India, or
    no country named at all -- the AI judges those). Remote restricted to the
    US / EU / UK etc. is dropped before it costs an AI call."""
    loc = (location or "").lower()
    if any(kw.lower() in loc for kw in Configuration.MUMBAI_AREA_KEYWORDS):
        return True
    if not (remote or "remote" in loc):
        return False
    if _OPEN_TO_INDIA.search(loc):
        return True
    return not _FOREIGN_ONLY.search(loc)


def _get_json(url: str):
    try:
        resp = requests.get(url, headers=_HEADERS, timeout=_TIMEOUT)
        if resp.status_code != 200:
            return None
        return resp.json()
    except Exception:
        return None


def _iso_from_ms(ms) -> str:
    try:
        return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
    except Exception:
        return ""


# ------------------------------------------------- platform adapters
# Each fetcher returns a list of normalized rows, or None if no such board.

def fetch_greenhouse(slug: str, company: str):
    data = _get_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true")
    if not isinstance(data, dict) or "jobs" not in data:
        return None
    rows = []
    for j in data["jobs"]:
        loc = (j.get("location") or {}).get("name") or ""
        offices = " | ".join(o.get("name", "") for o in (j.get("offices") or []) if o.get("name"))
        location = loc if (not offices or offices in loc) else (f"{loc} | {offices}" if loc else offices)
        rows.append({
            "site": "greenhouse", "title": j.get("title") or "", "company": company, "location": location,
            "job_url": j.get("absolute_url") or "", "description": _text(j.get("content") or ""),
            "date_posted": (j.get("updated_at") or "")[:10], "is_remote": "remote" in location.lower(),
        })
    return rows


def fetch_lever(slug: str, company: str):
    data = _get_json(f"https://api.lever.co/v0/postings/{slug}?mode=json")
    if not isinstance(data, list):
        return None
    rows = []
    for j in data:
        cat = j.get("categories") or {}
        places = cat.get("allLocations") or ([cat["location"]] if cat.get("location") else [])
        location = " | ".join(places)
        remote = (j.get("workplaceType") or "").lower() == "remote" or "remote" in location.lower()
        desc = j.get("descriptionPlain") or _text(j.get("description") or "")
        for lst in j.get("lists") or []:
            desc += " " + (lst.get("text") or "") + " " + _text(lst.get("content") or "")
        rows.append({
            "site": "lever", "title": j.get("text") or "", "company": company, "location": location,
            "job_url": j.get("hostedUrl") or "", "description": desc.strip(),
            "date_posted": _iso_from_ms(j.get("createdAt")), "is_remote": remote,
        })
    return rows


def fetch_ashby(slug: str, company: str):
    data = _get_json(f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
    if not isinstance(data, dict) or "jobs" not in data:
        return None
    rows = []
    for j in data["jobs"]:
        if j.get("isListed") is False:
            continue
        places = [j.get("location") or ""] + [s.get("location", "") for s in (j.get("secondaryLocations") or [])]
        location = " | ".join(p for p in places if p)
        remote = bool(j.get("isRemote")) or (j.get("workplaceType") or "").lower() == "remote"
        rows.append({
            "site": "ashby", "title": j.get("title") or "", "company": company, "location": location,
            "job_url": j.get("jobUrl") or "", "description": j.get("descriptionPlain") or _text(j.get("descriptionHtml") or ""),
            "date_posted": (j.get("publishedAt") or "")[:10], "is_remote": remote,
        })
    return rows


_FETCHERS = {"greenhouse": fetch_greenhouse, "lever": fetch_lever, "ashby": fetch_ashby}


# ---------------------------------------------------- company files

def _data_path(name: str) -> str:
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", name)


def read_company_names(path: str = None):
    """-> list of (name, explicit_slugs, domain)"""
    path = path or _data_path("companies.txt")
    out = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            parts = [p.strip() for p in line.split("|")]
            slugs = [s.strip() for s in parts[1].split(",") if s.strip()] if len(parts) > 1 and parts[1] else []
            domain = parts[2] if len(parts) > 2 else ""
            out.append((parts[0], slugs, domain))
    return out


def candidate_slugs(name: str):
    base = re.sub(r"[^a-z0-9 ]+", "", name.lower()).strip()
    words = base.split()
    cands = ["".join(words), "-".join(words)]
    if len(words) > 1:
        cands.append(words[0])
    seen, out = set(), []
    for c in cands:
        if c and c not in seen:
            seen.add(c)
            out.append(c)
    return out


def load_boards():
    path = Configuration.COMPANY_BOARDS_PATH
    if not os.path.exists(path):
        return []
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f).get("boards", [])
    except Exception as exc:
        log.warning("Could not read %s: %s", path, exc)
        return []


# ------------------------------------------------------------ discovery

def discover(names=None, delay: float = 0.15, out=print):
    names = names if names is not None else read_company_names()
    boards, missing = [], []
    out(f"{'Company':26} {'Platform':10} {'Slug':22} {'Jobs':>5} {'Eligible':>8}  Example")
    for name, slugs, domain in names:
        found = None
        for slug in (slugs or candidate_slugs(name)):
            for platform in _PLATFORMS:
                rows = _FETCHERS[platform](slug, name)
                time.sleep(delay)
                if rows is not None:
                    found = (platform, slug, rows)
                    break
            if found:
                break
        if not found:
            missing.append(name)
            continue
        platform, slug, rows = found
        eligible = [r for r in rows if location_ok(r["location"], r["is_remote"])]
        example = (eligible or rows or [{"title": "-"}])[0]["title"][:38]
        out(f"{name[:26]:26} {platform:10} {slug[:22]:22} {len(rows):>5} {len(eligible):>8}  {example}")
        boards.append({"company": name, "platform": platform, "slug": slug, "domain": domain})

    os.makedirs(os.path.dirname(Configuration.COMPANY_BOARDS_PATH), exist_ok=True)
    with open(Configuration.COMPANY_BOARDS_PATH, "w", encoding="utf-8") as f:
        json.dump({"boards": boards}, f, indent=1)
    out(f"\nSaved {len(boards)} boards to {Configuration.COMPANY_BOARDS_PATH}")
    out(f"No public board found for {len(missing)}: " + ", ".join(missing))
    return boards, missing


# ---------------------------------------------------------------- watch

def fetch_board(board: dict):
    rows = _FETCHERS[board["platform"]](board["slug"], board["company"])
    if rows is None:
        return []
    domain = board.get("domain") or ""
    out = []
    for r in rows:
        if not r["job_url"] or not location_ok(r["location"], r["is_remote"]):
            continue
        if domain:
            r["company_url_direct"] = f"https://{domain}"
        out.append(r)
    return out


def search_all(cache=None):
    """Yields eligible rows from every saved board. Throttled: does nothing if it
    ran within company_boards_interval_hours. Never raises."""
    if not Configuration.COMPANY_BOARDS_ENABLED:
        return
    boards = load_boards()
    if not boards:
        return
    if cache is not None:
        last = cache.get_meta(_META_KEY)
        try:
            if last and (time.time() - float(last)) < Configuration.COMPANY_BOARDS_INTERVAL_HOURS * 3600:
                return
        except ValueError:
            pass
        cache.set_meta(_META_KEY, str(time.time()))

    log.info("Reading %d company career boards.", len(boards))
    total = 0
    for board in boards:
        try:
            rows = fetch_board(board)
        except Exception as exc:
            log.warning("Board %s failed: %s", board.get("company"), exc)
            continue
        total += len(rows)
        yield from rows
        time.sleep(0.2)
    log.info("Company boards: %d eligible job(s) in view.", total)


def _cli(argv):
    cmd = argv[1] if len(argv) > 1 else ""
    if cmd == "discover":
        discover()
    elif cmd == "list":
        for board in load_boards():
            for r in fetch_board(board):
                print(f"{r['company'][:22]:22} | {r['title'][:55]:55} | {r['location'][:38]}")
    else:
        print("usage: python -m job_alert_bot.sourcing.CompanyBoards discover|list")


if __name__ == "__main__":
    _cli(sys.argv)
