"""Thin, robust client for the Dubai Land Department open-data gateway.

Facts learned the hard way (and verified 2026-09-28):
* POST JSON to  https://gateway.dubailand.gov.ae/open-data/<command>
* EVERY declared P_* parameter must be present (empty string if unused) - otherwise the
  gateway returns an HTML 500 page. A body of {} returns responseCode 420 INVALID_REQUEST.
* Dates are MM/DD/YYYY. Paging via P_TAKE / P_SKIP; each row carries TOTAL for the window.
* No API key. Be polite: small concurrency, retries with back-off, weekly windows.
"""
from __future__ import annotations

import logging
import os
import random
import time
from datetime import date, timedelta
from typing import Iterator

import requests

from config import COMMAND_PARAMS, GATEWAY, PAGE_SIZE, USER_AGENT, WINDOW_DAYS

log = logging.getLogger("dld")
_HEADERS = {"Content-Type": "application/json", "Accept": "application/json", "User-Agent": USER_AGENT,
            "Origin": "https://dubailand.gov.ae", "Referer": "https://dubailand.gov.ae/"}


def _new_session() -> requests.Session:
    s = requests.Session()
    s.headers.update(_HEADERS)
    return s


_session = _new_session()


def _mdY(d: date) -> str:
    return d.strftime("%m/%d/%Y")


def _post(command: str, body: dict, retries: int | None = None, timeout: int = 120) -> list[dict]:
    """POST with long, patient retries.

    The gateway WAF sometimes 403s datacenter IPs (GitHub Actions) for stretches
    of an hour or more (26 Dec 2026: both scheduled runs plus a manual re-run all
    failed inside 2 minutes with the old 6 attempts / 93s of back-off, while the
    same code had worked 23-25 Dec). Waiting inside the run is cheap - the
    workflow allows 330 minutes - so ride out a temporary block instead of
    losing the whole day's refresh: 16 attempts, back-off 5s doubling to a
    300s cap with jitter, roughly 50 minutes of waiting in the worst case.
    DLD_RETRIES overrides the attempt count (e.g. small values for local smoke runs).
    """
    global _session
    if retries is None:
        retries = int(os.getenv("DLD_RETRIES", "16"))
    url = f"{GATEWAY}/{command}"
    delay = 5.0
    for attempt in range(1, retries + 1):
        retry_after = None
        try:
            r = _session.post(url, json=body, timeout=timeout)
            if r.status_code == 200:
                try:
                    payload = r.json()
                except ValueError:
                    raise RuntimeError("non-JSON body (a required P_* parameter is probably missing)")
                code = payload.get("responseCode")
                if code not in (None, 200):
                    raise RuntimeError(f"gateway responseCode {code}: {payload.get('validationErrorsList')}")
                return (payload.get("response") or {}).get("result") or []
            if r.status_code in (403, 429, 500, 502, 503, 504):  # 403 from gateway WAF is often transient/IP-based; back off and retry
                retry_after = r.headers.get("Retry-After")
                raise RuntimeError(f"HTTP {r.status_code}")
            r.raise_for_status()
        except Exception as e:  # noqa: BLE001
            if attempt == retries:
                raise
            wait = delay * random.uniform(0.8, 1.2)  # jitter, so retries do not land in lockstep
            if retry_after and str(retry_after).isdigit():
                wait = max(wait, float(retry_after))
            log.warning("%s attempt %d/%d failed (%s); retrying in %.0fs", command, attempt, retries, e, wait)
            time.sleep(wait)
            delay = min(delay * 2, 300.0)
            if attempt % 4 == 0:
                _session = _new_session()  # fresh connection pool; a poisoned keep-alive can pin the block
    return []


def fetch_window(command: str, start: date, end: date, page_size: int = PAGE_SIZE) -> list[dict]:
    """All rows for [start, end] (inclusive), paging until TOTAL is exhausted."""
    params = {p: "" for p in COMMAND_PARAMS[command]}
    params.update({"P_FROM_DATE": _mdY(start), "P_TO_DATE": _mdY(end), "P_TAKE": str(page_size)})
    rows: list[dict] = []
    skip, total = 0, None
    while True:
        params["P_SKIP"] = str(skip)
        page = _post(command, params)
        if not page:
            break
        if total is None:
            total = int(page[0].get("TOTAL") or len(page))
        rows.extend(page)
        skip += len(page)
        if skip >= total or len(page) < page_size:
            break
        time.sleep(0.5)  # be polite between pages
    log.info("%s %s->%s: %d rows (TOTAL %s)", command, start, end, len(rows), total)
    return rows


def iter_windows(start: date, end: date, days: int = WINDOW_DAYS) -> Iterator[tuple[date, date]]:
    cur = start
    while cur <= end:
        nxt = min(cur + timedelta(days=days - 1), end)
        yield cur, nxt
        cur = nxt + timedelta(days=1)


def fetch_range(command: str, start: date, end: date) -> list[dict]:
    out: list[dict] = []
    for a, b in iter_windows(start, end):
        out.extend(fetch_window(command, a, b))
    return out
