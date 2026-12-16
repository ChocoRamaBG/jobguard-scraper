# JobGuard: jobs.bg scraper

This opens `https://www.jobs.bg/front_job_search.php` once and scrolls down the list like a reader would, saving every job card as it loads. It doesn't click anything, open the job pages or log in.

It's built to be polite:

- It uses one normal Chromium window and makes one page load per run.
- It waits 2.5 s after every scroll, which is slower than a person scrolling.
- It uses no stealth tricks: no faked browser fingerprint, no hidden `webdriver` flag, no proxies and no random "human" jitter.
- If jobs.bg shows a block or CAPTCHA page, or answers 403/429, it **stops at once** and keeps what it already has. It never waits for someone to solve a CAPTCHA.

## Run it on your PC

```bash
pip install -r requirements.txt
python -m playwright install chromium
python scraper.py               # a browser window opens and scrolls
python scraper.py --headless    # same, without a window
```

Results go to `data/jobs_bg_YYYY-MM-DD.csv` and `data/jobs_bg_YYYY-MM-DD.json`.

Options: `--pause 2.5` (seconds between scrolls), `--max-minutes 180` (time limit), `--max-idle 8` (scrolls with nothing new before it treats the list as finished), `--out folder`.

## Run it daily on GitHub

The repo already contains the workflow: `.github/workflows/daily-scrape.yml`.

1. It runs every day at 06:17 Sofia time. To start a run now, go to **Actions → Daily jobs.bg scrape → Run workflow**.
2. Each run commits `data/snapshots/jobs_bg_YYYY-MM-DD.csv.gz` plus its `.json` summary to the repo.
3. If a run is blocked or stops early, the workflow is marked failed and GitHub emails you. The partial data is still saved.

If the save step fails with a permission error, go to **Settings → Actions → General → Workflow permissions** and choose **Read and write permissions**.

## The CSV (one row per job card)

| column | example |
| --- | --- |
| scraped_at | 2026-12-17T06:17:02+02:00 |
| job_id | 8455175 (the number in jobs.bg/job/…) |
| title | Senior React developer |
| company | OCADO BULGARIA EOOD |
| company_id | 6993 (the number in jobs.bg/company/…) |
| location | София |
| work_mode | remote / hybrid / empty |
| salary | Заплата от 3000 до 4500 BGN (only if the card shows one) |
| posted_date | 2026-12-15 (from the card; "днес"/"вчера" converted) |
| posted_raw | the date text exactly as shown on the card |
| details | the card's whole info line, unprocessed |
| url | https://www.jobs.bg/job/8455175 |

## The summary (status of each run)

| status | exit code | meaning |
| --- | --- | --- |
| complete | 0 | reached the end of the list (at least 97% of the total jobs.bg reported) |
| blocked | 2 | jobs.bg showed a block / CAPTCHA page or answered 403/429; partial data kept |
| no_cards | 3 | no job cards found: the page layout changed or it didn't load |
| incomplete | 4 | time limit hit, or the list ended well short of the reported total |
| error | 1 | unexpected crash; partial data kept |

Only a `complete` snapshot should be used to decide that a job has disappeared. A blocked or incomplete day only tells you which jobs were still there.

## Good to know

- The card selectors (`.card-title`, `.card-info`, `.card-date`, `additional-params`, `/job/` and `/company/` links) come from your earlier scrapers, which worked in May 2026. If jobs.bg changes its layout, the run ends with `no_cards` or lots of empty columns. The fix is then in `parse_card()`.
- When this was written, jobs.bg was showing your network the page "Достъпът е временно ограничен". Wait until jobs.bg opens normally in your own browser before you test. jobs.bg sits behind DataDome / Cloudflare bot protection, so runs from GitHub's servers may well be blocked. If that keeps happening, the clean fix is to ask jobs.bg for permission or a data feed (+359 2 439 22 22).
- Each snapshot is about 1–2 MB compressed, so the repo grows by roughly 0.5 GB a year.
