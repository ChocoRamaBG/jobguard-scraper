"""
JobGuard - polite jobs.bg scraper.

Opens https://www.jobs.bg/front_job_search.php once and scrolls down the list
the way a reader would, collecting every job card as it loads. It never clicks,
never logs in and uses no stealth tricks. If jobs.bg shows a block or CAPTCHA
page, it stops right away and keeps what it already collected.

Output (one pair of files per day, in --out):
    jobs_bg_YYYY-MM-DD.csv   one row per job card
    jobs_bg_YYYY-MM-DD.json  run summary: status, counts, timings

Exit codes:
    0  complete     reached the end of the list
    2  blocked      jobs.bg showed a block / CAPTCHA page (partial data kept)
    3  no_cards     no job cards found (layout changed or page did not load)
    4  incomplete   stopped early (time limit, or list ended well short of the total)
    1  error        unexpected crash (partial data kept)

Install:
    pip install -r requirements.txt
    python -m playwright install chromium

Run:
    python scraper.py                 # visible browser
    python scraper.py --headless      # no window (used on GitHub)
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeout
from playwright.sync_api import sync_playwright

START_URL = "https://www.jobs.bg/front_job_search.php"
BASE_URL = "https://www.jobs.bg"
SOFIA = ZoneInfo("Europe/Sofia")

CSV_FIELDS = [
    "scraped_at",
    "job_id",
    "title",
    "company",
    "company_id",
    "location",
    "work_mode",
    "salary",
    "posted_date",
    "posted_raw",
    "details",
    "url",
]

# Text that only appears on block / challenge pages (checked against visible text, not HTML).
BLOCK_PHRASES = [
    "достъпът е временно ограничен",
    "проверка за това, че не сте робот",
    "не сте робот",
    "just a moment",
    "checking your browser",
    "verify you are human",
    "attention required",
    "access denied",
    "you have been blocked",
]

# Words that Material icon fonts render as text inside cards.
ICON_WORDS = re.compile(
    r"\b(location_on|business_center|new_releases|work|home_work|schedule|payments|euro|"
    r"bookmark_border|bookmark|star_border|star|favorite_border|favorite|apartment|place|"
    r"verified|language|laptop|event|today|access_time|attach_money)\b",
    re.I,
)

EXIT_CODES = {"complete": 0, "error": 1, "blocked": 2, "no_cards": 3, "incomplete": 4}


# --------------------------------------------------------------------------- parsing


def clean(text: str | None) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def visible_text(node) -> str:
    """Text of a node with icon glyphs removed."""
    if node is None:
        return ""
    for icon in node.select("i, .material-icons, .material-symbols-outlined, [class*='material-icon']"):
        icon.decompose()
    return clean(ICON_WORDS.sub(" ", node.get_text(" ", strip=True)))


def parse_posted(raw: str, params: dict, today: date) -> str:
    """Return the posting date as YYYY-MM-DD, or '' if unknown."""
    stamp = str(params.get("list_datetime") or params.get("datetime") or "").strip()
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", stamp)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"

    text = (raw or "").lower()
    if "днес" in text or "today" in text:
        return today.isoformat()
    if "вчера" in text or "yesterday" in text:
        return (today - timedelta(days=1)).isoformat()
    m = re.search(r"(\d{1,2})\.(\d{1,2})\.(\d{2,4})", text)
    if m:
        day, month, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if year < 100:
            year += 2000
        try:
            return date(year, month, day).isoformat()
        except ValueError:
            return ""
    return ""


def split_details(details: str) -> tuple[str, str, str]:
    """From the card's info line, pull out location, work mode and salary."""
    parts = [clean(p) for p in re.split(r"[;|•]", details) if clean(p)]
    location = parts[0] if parts else ""

    low = details.lower()
    if "дистанционн" in low or "remote" in low:
        work_mode = "remote"
    elif "хибрид" in low or "hybrid" in low:
        work_mode = "hybrid"
    else:
        work_mode = ""

    salary = ""
    for part in parts:
        if re.search(r"заплата|лв\.?|bgn|eur|€", part, re.I) and re.search(r"\d", part):
            salary = part
            break

    # The first segment is sometimes the work mode itself, not a city.
    if location and re.search(r"дистанционн|хибрид|remote|hybrid", location, re.I):
        location = ""
    return location, work_mode, salary


def parse_card(html: str, today: date, scraped_at: str) -> dict | None:
    """Turn one job card's HTML into a row. Returns None if it is not a job card."""
    soup = BeautifulSoup(html, "html.parser")
    root = soup.find(True)
    if root is None:
        return None

    params: dict = {}
    raw_params = root.get("additional-params")
    if raw_params:
        try:
            params = json.loads(raw_params)
        except (ValueError, TypeError):
            params = {}

    job_link = root.select_one("a[href*='/job/']")
    url = urljoin(BASE_URL, job_link["href"]) if job_link and job_link.has_attr("href") else ""
    m = re.search(r"/job/(\d+)", url)
    job_id = m.group(1) if m else str(params.get("job_id") or params.get("id") or "")
    if not job_id:
        return None
    if not url:
        url = f"{BASE_URL}/job/{job_id}"

    title = ""
    for selector in (".card-title span:last-of-type", ".card-title", "a.black-link-b"):
        node = root.select_one(selector)
        if node:
            title = visible_text(node)
            if title:
                break
    if not title and job_link:
        title = clean(job_link.get("title") or "") or visible_text(job_link)

    company_link = root.select_one("a[href*='/company/']")
    company_id = ""
    if company_link and company_link.has_attr("href"):
        cm = re.search(r"/company/(\d+)", company_link["href"])
        company_id = cm.group(1) if cm else ""
    if not company_id:
        company_id = str(params.get("company_id") or "")

    company = ""
    if company_link:
        company = visible_text(BeautifulSoup(str(company_link), "html.parser"))
    if not company:
        for selector in (".secondary-text", "[class*='company']"):
            node = root.select_one(selector)
            if node:
                company = visible_text(node)
                if company:
                    break
    if not company and company_link:
        img = company_link.select_one("img[alt]")
        company = clean(img["alt"]) if img else ""

    date_node = root.select_one(".card-date") or root.select_one("[class*='date']")
    posted_raw = visible_text(date_node) if date_node else ""
    posted_raw = re.sub(r"запази.*", "", posted_raw, flags=re.I).strip()

    info_node = root.select_one(".card-info") or root.select_one("[class*='card-info']")
    details = visible_text(info_node) if info_node else ""
    location, work_mode, salary = split_details(details)

    return {
        "scraped_at": scraped_at,
        "job_id": job_id,
        "title": title,
        "company": company,
        "company_id": company_id,
        "location": location,
        "work_mode": work_mode,
        "salary": salary,
        "posted_date": parse_posted(posted_raw, params, today),
        "posted_raw": posted_raw,
        "details": details,
        "url": url,
    }


def block_reason(visible: str, has_captcha_frame: bool) -> str:
    if has_captcha_frame:
        return "captcha frame on page"
    low = visible.lower()
    for phrase in BLOCK_PHRASES:
        if phrase in low:
            return f"page says: {phrase}"
    return ""


def parse_total(text: str) -> int | None:
    digits = re.sub(r"\D", "", text or "")
    return int(digits) if digits else None


# ------------------------------------------------------------------------ browser JS

# Every job card on the page, oldest first. A card is the <li> around a .mdc-card
# (or an <li additional-params>). Returns the HTML of cards from index `start` on.
JS_NEW_CARDS = """
(start) => {
  const roots = [];
  const seen = new Set();
  for (const el of document.querySelectorAll('div.mdc-card, li[additional-params]')) {
    const root = el.closest('li[additional-params]') || el.closest('li') || el;
    if (!seen.has(root)) { seen.add(root); roots.push(root); }
  }
  const from = start > roots.length ? 0 : start;
  const html = [];
  for (let i = from; i < roots.length; i++) html.push(roots[i].outerHTML);
  return { count: roots.length, from, html, height: document.documentElement.scrollHeight };
}
"""

JS_CARD_COUNT = """
() => {
  const roots = new Set();
  for (const el of document.querySelectorAll('div.mdc-card, li[additional-params]')) {
    roots.add(el.closest('li[additional-params]') || el.closest('li') || el);
  }
  return roots.size;
}
"""

JS_CAPTCHA_FRAME = """
() => !!document.querySelector(
  'iframe[src*="captcha-delivery"], iframe[src*="challenges.cloudflare"], iframe[title*="DataDome" i]'
)
"""

JS_TOTAL = """
() => {
  const el = document.querySelector('.milestone-total');
  return el ? el.innerText : '';
}
"""

JS_SCROLL_TO_END = "() => window.scrollTo(0, document.documentElement.scrollHeight)"


# --------------------------------------------------------------------------- the run


@dataclass
class Run:
    started: datetime
    out_dir: Path
    status: str = "error"
    reason: str = ""
    reported_total: int | None = None
    collected: int = 0
    skipped_cards: int = 0
    scroll_loads: int = 0
    source: str = START_URL
    seen_ids: set = field(default_factory=set)

    @property
    def day(self) -> str:
        return self.started.date().isoformat()

    @property
    def csv_path(self) -> Path:
        return self.out_dir / f"jobs_bg_{self.day}.csv"

    @property
    def json_path(self) -> Path:
        return self.out_dir / f"jobs_bg_{self.day}.json"

    def summary(self) -> dict:
        finished = datetime.now(SOFIA)
        return {
            "date": self.day,
            "status": self.status,
            "reason": self.reason,
            "jobs_collected": self.collected,
            "reported_total": self.reported_total,
            "coverage": round(self.collected / self.reported_total, 4) if self.reported_total else None,
            "cards_skipped": self.skipped_cards,
            "scroll_loads": self.scroll_loads,
            "started_at": self.started.isoformat(timespec="seconds"),
            "finished_at": finished.isoformat(timespec="seconds"),
            "minutes": round((finished - self.started).total_seconds() / 60, 1),
            "source": self.source,
        }


def log(message: str) -> None:
    print(f"[{datetime.now(SOFIA):%H:%M:%S}] {message}", flush=True)


def scrape(args: argparse.Namespace, run: Run) -> Run:
    run.out_dir.mkdir(parents=True, exist_ok=True)
    today = run.started.date()
    scraped_at = run.started.isoformat(timespec="seconds")
    deadline = time.monotonic() + args.max_minutes * 60
    http_block = {"reason": ""}

    with run.csv_path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_FIELDS)
        writer.writeheader()

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=args.headless)
            context = browser.new_context(
                locale="bg-BG",
                timezone_id="Europe/Sofia",
                viewport={"width": 1366, "height": 900},
            )
            page = context.new_page()

            def on_response(response):
                # A 403/429 from jobs.bg itself on a page or data request means we are blocked.
                try:
                    host = response.url.split("/")[2]
                except IndexError:
                    return
                if host.endswith(args.block_host) and response.status in (403, 429):
                    if response.request.resource_type in ("document", "xhr", "fetch"):
                        http_block["reason"] = f"HTTP {response.status} from {host}"

            page.on("response", on_response)

            try:
                log(f"Opening {args.url}")
                response = page.goto(args.url, wait_until="domcontentloaded", timeout=60_000)
                if response is not None and response.status in (403, 429, 503):
                    run.status, run.reason = "blocked", f"HTTP {response.status} on the start page"
                    log(f"Blocked: {run.reason}")
                    return run

                try:
                    page.wait_for_function(f"({JS_CARD_COUNT})() > 0", timeout=args.first_wait * 1000)
                except PlaywrightTimeout:
                    reason = block_reason(page.inner_text("body") if page.query_selector("body") else "",
                                          page.evaluate(JS_CAPTCHA_FRAME))
                    if reason:
                        run.status, run.reason = "blocked", reason
                    else:
                        run.status, run.reason = "no_cards", "no job cards appeared on the start page"
                    log(f"Stopping: {run.reason}")
                    return run

                run.reported_total = parse_total(page.evaluate(JS_TOTAL))
                log(f"jobs.bg reports {run.reported_total or 'an unknown number of'} jobs")

                next_index = 0
                idle_loads = 0
                last_height = 0

                while True:
                    batch = page.evaluate(JS_NEW_CARDS, next_index)
                    rows = []
                    for html in batch["html"]:
                        row = parse_card(html, today, scraped_at)
                        if row is None:
                            run.skipped_cards += 1
                        elif row["job_id"] not in run.seen_ids:
                            run.seen_ids.add(row["job_id"])
                            rows.append(row)
                    if rows:
                        writer.writerows(rows)
                        handle.flush()
                    run.collected = len(run.seen_ids)
                    next_index = batch["count"]

                    # Stop at the first sign of a block.
                    captcha = page.evaluate(JS_CAPTCHA_FRAME)
                    if http_block["reason"] or captcha:
                        run.status = "blocked"
                        run.reason = http_block["reason"] or "captcha frame on page"
                        log(f"Blocked: {run.reason}. Kept {run.collected} jobs.")
                        return run

                    if run.reported_total and run.collected >= run.reported_total:
                        run.status, run.reason = "complete", "reached the reported total"
                        log(f"Done: {run.collected} / {run.reported_total}")
                        return run

                    if time.monotonic() > deadline:
                        run.status, run.reason = "incomplete", f"time limit of {args.max_minutes} min reached"
                        log(f"Stopping: {run.reason}. Kept {run.collected} jobs.")
                        return run

                    grew = bool(rows) or batch["height"] > last_height + 5
                    last_height = batch["height"]
                    idle_loads = 0 if grew else idle_loads + 1

                    if idle_loads and idle_loads % 3 == 0:
                        # Nothing new for a while: make sure we are not looking at a block page.
                        reason = block_reason(page.inner_text("body"), False)
                        if reason or batch["count"] == 0:
                            run.status = "blocked"
                            run.reason = reason or "the job list disappeared from the page"
                            log(f"Blocked: {run.reason}. Kept {run.collected} jobs.")
                            return run

                    if idle_loads >= args.max_idle:
                        run.status, run.reason = "complete", "no more jobs loaded (end of list)"
                        log(f"End of list after {run.scroll_loads} loads: {run.collected} jobs")
                        return run

                    if run.scroll_loads % 20 == 0:
                        total = f" / {run.reported_total}" if run.reported_total else ""
                        log(f"{run.collected}{total} jobs after {run.scroll_loads} scrolls")

                    # Scroll to the bottom like a reader and give the next batch time to load.
                    page.mouse.wheel(0, 2500)
                    page.evaluate(JS_SCROLL_TO_END)
                    run.scroll_loads += 1
                    try:
                        page.wait_for_function(
                            f"({JS_CARD_COUNT})() > {batch['count']}", timeout=args.load_wait * 1000
                        )
                    except PlaywrightTimeout:
                        pass
                    time.sleep(args.pause)

            except PlaywrightError as exc:
                run.status, run.reason = "error", f"{type(exc).__name__}: {clean(str(exc))[:300]}"
                log(f"Browser error: {run.reason}")
                return run
            finally:
                run.collected = len(run.seen_ids)
                context.close()
                browser.close()


def finish(run: Run) -> int:
    # The list can end a little short of the reported total (jobs expire during the run).
    if run.status == "complete" and run.reported_total and run.collected < 0.97 * run.reported_total:
        run.status = "incomplete"
        run.reason = f"list ended at {run.collected} of {run.reported_total} reported jobs"
    if run.status == "complete" and run.collected == 0:
        run.status, run.reason = "no_cards", "the list was empty"

    summary = run.summary()
    run.json_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    log(f"Status: {summary['status']} ({summary['reason']}). {summary['jobs_collected']} jobs in {summary['minutes']} min")
    log(f"Saved {run.csv_path} and {run.json_path.name}")
    return EXIT_CODES.get(run.status, 1)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Polite jobs.bg scraper (scroll only, no clicks).")
    parser.add_argument("--out", default="data", help="folder for the daily CSV and summary (default: data)")
    parser.add_argument("--headless", action="store_true", help="run without a browser window")
    parser.add_argument("--pause", type=float, default=2.5, help="seconds to wait after each scroll (default 2.5)")
    parser.add_argument("--load-wait", type=float, default=8, help="max seconds to wait for new cards per scroll")
    parser.add_argument("--first-wait", type=float, default=30, help="max seconds to wait for the first cards")
    parser.add_argument("--max-idle", type=int, default=8, help="scrolls with nothing new before stopping")
    parser.add_argument("--max-minutes", type=float, default=180, help="hard time limit for one run")
    parser.add_argument("--url", default=START_URL, help=argparse.SUPPRESS)
    parser.add_argument("--block-host", default="jobs.bg", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    run = Run(started=datetime.now(SOFIA), out_dir=Path(args.out), source=args.url)
    try:
        scrape(args, run)
    except KeyboardInterrupt:
        run.status, run.reason = "incomplete", "stopped by hand"
        log("Stopped by you.")
    except Exception as exc:  # keep partial data and still write the summary
        run.status, run.reason = "error", f"{type(exc).__name__}: {clean(str(exc))[:300]}"
        run.collected = len(run.seen_ids)
        log(f"Crashed: {run.reason}")
    return finish(run)


if __name__ == "__main__":
    sys.exit(main())
