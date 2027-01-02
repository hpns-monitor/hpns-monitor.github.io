# hpns-monitor.github.io

Static dashboard for the [gmcmap.com](https://gmcmap.com) Geiger counter at
Hunters Point Naval Shipyard:

- [Geiger — Param_ID 48050335359](https://gmcmap.com/historyData.asp?Param_ID=48050335359)

## How it works

- A scheduled **GitHub Action** ([`.github/workflows/fetch.yml`](.github/workflows/fetch.yml))
  is scheduled for 00:05 and 12:05 UTC each day. It executes
  [`scripts/fetch_gmcmap.py`](scripts/fetch_gmcmap.py),
  which scrapes gmcmap's HTML history table for each counter, parses it
  column-by-header, de-duplicates against the existing JSON, and commits
  updates into [`data/`](data/).
- If a page times out, the fetcher retries after 2, 8, 30 and 120 seconds.
  If all attempts time out, it leaves the JSON unchanged so the next run can
  catch up. GitHub Actions reports a warning if the latest saved reading is
  less than 24 hours old. A timeout with missing or older data fails the job.
- The **static page** at <https://hpns-monitor.github.io/> loads those JSON
  files via `fetch()` (same origin → no CORS issue) and renders charts and a
  map entirely client-side. No server, no backend.

## Local development

```bash
# Install dependencies and run the offline tests with Python 3.12
pip install requests==2.32.3 beautifulsoup4==4.12.3 lxml==5.3.0
python -m unittest discover -s tests

# Run the fetcher once locally (optional — Action already does this)
python scripts/fetch_gmcmap.py

# Serve the site
python -m http.server 8000
# → http://localhost:8000/
```

## Seeding from a local SQLite collector

If you've been running the companion Streamlit collector (which writes a
SQLite DB), you can pre-populate the JSON files for an immediate-history
launch:

```bash
python scripts/export_sqlite.py /path/to/gmcmap.db
```

## Files

```
.github/workflows/fetch.yml   # twice-daily cron + manual dispatch
scripts/fetch_gmcmap.py       # gmcmap → JSON
scripts/export_sqlite.py      # one-shot SQLite → JSON seed
data/<param_id>.json          # per-counter, append-only, deduplicated
index.html, app.js, style.css # dashboard
```

Data is from gmcmap.com (public). All times are displayed in Pacific
(PST/PDT auto).
10/20/26
