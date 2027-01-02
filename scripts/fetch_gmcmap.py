"""Twice-daily fetcher for the public hpns-monitor.github.io dashboard.

Walks gmcmap.com history pages for each configured counter, parses the HTML
table column-by-header, de-duplicates against the existing JSON file, and writes
a compact array-of-arrays JSON to ``data/<param_id>.json``.

Designed to run from .github/workflows/fetch.yml with no extra services.
"""
from __future__ import annotations

import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from bs4 import BeautifulSoup

COUNTERS = [
    {"param_id": "48050335359", "name": "geiger-counter-48050335359"},
]

BASE_URL = "https://gmcmap.com/historyData.asp"
# gmcmap blocks bot-like User-Agents; a normal Firefox UA works.
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0"
PAGE_HARD_CAP = 5000
RETRY_DELAYS = (2, 8, 30, 120)
INTER_PAGE_SLEEP = 0.5
REQUEST_TIMEOUT = (10, 30)  # connect, read (seconds)
MAX_CACHE_AGE = timedelta(hours=24)  # two scheduled fetch intervals
HEADER_TZ_RE = re.compile(r"GMT\s*([+-])\s*(\d{1,2})(?::(\d{2}))?", re.IGNORECASE)

# Fixed output schema — ``rows`` are arrays in this order. ``pci`` is NULL on
# detectors that do not report it.
FIELDS = ["t", "cpm", "acpm", "usv_h", "pci"]

# Map normalized HTML column header → (output-field-index, coercion-kind).
# Coercion-kind is "int" for cpm, "float" for the rest.
HEADER_FIELDS: dict[str, tuple[int, str]] = {
    "cpm":  (FIELDS.index("cpm"),   "int"),
    "acpm": (FIELDS.index("acpm"),  "float"),
    "usvh": (FIELDS.index("usv_h"), "float"),
    "pci":  (FIELDS.index("pci"),   "float"),
}

LAT_HEADERS = {"latitude"}
LON_HEADERS = {"longitude"}

DATA_DIR = Path(__file__).resolve().parent.parent / "data"

log = logging.getLogger("fetch")


def _normalize_header(s: str) -> str:
    return "".join(c for c in s.lower() if c.isalnum())


def _coerce_int(s: str) -> int | None:
    s = s.strip()
    if not s:
        return None
    try:
        return int(s)
    except ValueError:
        try:
            return int(float(s))
        except ValueError:
            return None


def _coerce_float(s: str) -> float | None:
    s = s.strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _parse_tz_offset(header_text: str) -> timezone:
    # gmcmap.com lies in its column header: it labels the Date column "GMT-7:00"
    # but actually serves timestamps already in UTC. Verified by comparing live
    # gmcmap rows against GitHub Actions' real UTC clock. Trust the data, not
    # the header. HEADER_TZ_RE stays above for the day gmcmap fixes this.
    _ = header_text  # silence lint
    return timezone.utc


def fetch_page(session: requests.Session, param_id: str, curpage: int) -> str:
    params = {"Param_ID": param_id, "curpage": curpage}
    for attempt, delay in enumerate((*RETRY_DELAYS, None), start=1):
        try:
            resp = session.get(BASE_URL, params=params, timeout=REQUEST_TIMEOUT)
            resp.raise_for_status()
            return resp.text
        except (requests.exceptions.SSLError, requests.exceptions.InvalidURL):
            raise
        except requests.RequestException as e:
            status = e.response.status_code if e.response is not None else None
            if status is not None and 400 <= status < 500 and status not in (408, 429):
                raise
            if delay is None:
                raise
            log.warning(
                "fetch failed (param_id=%s page=%d attempt=%d), retrying in %ds: %s",
                param_id, curpage, attempt, delay, e,
            )
            time.sleep(delay)


def parse_page(html: str) -> tuple[list[list], float | None, float | None]:
    """Parse one gmcmap history page.

    Returns ``(rows, lat, lon)``. Each row is ``[t_iso_utc, cpm, acpm, usv_h, pci]``
    matching ``FIELDS``. Missing columns are ``None``. ``lat``/``lon`` come from
    the first row's Latitude/Longitude cells, if present.
    """
    soup = BeautifulSoup(html, "lxml")
    container = soup.select_one("#content-table table")
    if container is None:
        return [], None, None
    headers = container.select("thead th")
    if not headers:
        return [], None, None
    tz = _parse_tz_offset(headers[0].get_text())

    # Column index → (output-field-index, coercion-kind) for measurement columns.
    field_at: dict[int, tuple[int, str]] = {}
    lat_idx: int | None = None
    lon_idx: int | None = None
    for idx, th in enumerate(headers[1:], start=1):
        norm = _normalize_header(th.get_text())
        if norm in HEADER_FIELDS:
            field_at[idx] = HEADER_FIELDS[norm]
        elif norm in LAT_HEADERS:
            lat_idx = idx
        elif norm in LON_HEADERS:
            lon_idx = idx

    rows: list[list] = []
    lat: float | None = None
    lon: float | None = None
    for tr in container.select("tbody tr"):
        cells = [td.get_text(strip=True) for td in tr.find_all("td")]
        if not cells:
            continue
        try:
            local_dt = datetime.strptime(cells[0], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
        utc_dt = local_dt.replace(tzinfo=tz).astimezone(timezone.utc)
        row: list = [utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ"), None, None, None, None]
        for idx, (field_idx, kind) in field_at.items():
            if idx < len(cells):
                raw = cells[idx]
                row[field_idx] = _coerce_int(raw) if kind == "int" else _coerce_float(raw)
        if lat is None and lat_idx is not None and lat_idx < len(cells):
            lat = _coerce_float(cells[lat_idx])
        if lon is None and lon_idx is not None and lon_idx < len(cells):
            lon = _coerce_float(cells[lon_idx])
        rows.append(row)
    return rows, lat, lon


def load_existing(path: Path) -> dict:
    if not path.exists():
        return {
            "param_id": "",
            "name": "",
            "lat": None,
            "lon": None,
            "has_pci": False,
            "fields": FIELDS,
            "rows": [],
        }
    with path.open() as f:
        return json.load(f)


def has_recent_readings(rows: list[list]) -> bool:
    if not rows:
        return False
    latest = datetime.strptime(rows[-1][0], "%Y-%m-%dT%H:%M:%S%z")
    return timedelta(0) <= datetime.now(timezone.utc) - latest < MAX_CACHE_AGE


def collect(session: requests.Session, counter: dict) -> dict:
    path = DATA_DIR / f"{counter['param_id']}.json"
    state = load_existing(path)
    state["param_id"] = counter["param_id"]
    state["name"] = counter["name"]
    state["fields"] = FIELDS

    existing_ts: set[str] = {r[0] for r in state["rows"]}
    pages_walked = 0
    new_rows: list[list] = []

    for curpage in range(1, PAGE_HARD_CAP + 1):
        try:
            html = fetch_page(session, counter["param_id"], curpage)
        except requests.Timeout:
            if not has_recent_readings(state["rows"]):
                raise
            # Saving a partial walk could make the next run stop before the gap.
            message = (
                f"[{counter['name']}] GMCMap timed out on page {curpage} after "
                f"{len(RETRY_DELAYS) + 1} attempts. Keeping saved readings through "
                f"{state['rows'][-1][0]}. The next run will retry."
            )
            if os.getenv("GITHUB_ACTIONS") == "true":
                print(f"::warning::{message}")
            else:
                log.warning(message)
            return state
        rows, lat, lon = parse_page(html)
        pages_walked += 1
        if state["lat"] is None and lat is not None:
            state["lat"] = lat
        if state["lon"] is None and lon is not None:
            state["lon"] = lon
        if not rows:
            break
        page_new = [r for r in rows if r[0] not in existing_ts]
        if not page_new:
            break
        new_rows.extend(page_new)
        existing_ts.update(r[0] for r in page_new)
        time.sleep(INTER_PAGE_SLEEP)

    if new_rows:
        state["rows"].extend(new_rows)
        state["rows"].sort(key=lambda r: r[0])
        state["has_pci"] = any(r[FIELDS.index("pci")] is not None for r in state["rows"])
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w") as f:
            json.dump(state, f, separators=(",", ":"))
        # newline at EOF for nicer diffs
        with path.open("a") as f:
            f.write("\n")

    log.info(
        "[%s] +%d new rows over %d page(s); total=%d",
        counter["name"], len(new_rows), pages_walked, len(state["rows"]),
    )
    return state


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stdout,
    )
    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT})

    failures = 0
    for counter in COUNTERS:
        try:
            collect(session, counter)
        except requests.Timeout:
            failures += 1
            log.error(
                "[%s] GMCMap timed out and no recent saved readings are available",
                counter["name"],
            )
        except Exception as e:
            failures += 1
            log.exception("[%s] collection failed: %s", counter["name"], e)
    # Fail the job only if every counter failed.
    return 1 if failures and failures == len(COUNTERS) else 0


if __name__ == "__main__":
    sys.exit(main())
