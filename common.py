"""Shared HTTP, SQLite, concurrency, text, stage, and competition helpers."""

from __future__ import annotations

import gzip
import html
import json
import re
import sqlite3
import time
import unicodedata
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable, Iterable

ROOT = Path(__file__).resolve().parent
DB_PATH = ROOT / "data" / "ahf.db"
MIN_YEAR = 2022
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0.0.0 Safari/537.36",
    "Accept-Encoding": "gzip",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS competitions (
    key TEXT PRIMARY KEY, source TEXT, league_id INTEGER, league_slug TEXT,
    season_id INTEGER, season_name TEXT, name TEXT, league TEXT, year INTEGER,
    category TEXT, gender TEXT, tier TEXT, start_date TEXT, end_date TEXT, host_city TEXT
);
CREATE TABLE IF NOT EXISTS matches (
    event_id TEXT PRIMARY KEY, source TEXT, competition_key TEXT, date TEXT, title TEXT,
    score TEXT, venue TEXT, stage TEXT, link TEXT, wp_modified TEXT, raw_referees TEXT, scrape_error TEXT
);
CREATE TABLE IF NOT EXISTS match_referees (
    event_id TEXT, competition_key TEXT, referee_name TEXT, country TEXT, gender TEXT, level TEXT,
    PRIMARY KEY (event_id, referee_name)
);
"""


def open_db() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def load_referees(cfg: dict[str, Any]) -> dict[str, dict[str, str]]:
    refs = {n: {**p, "level": p.get("level", "")} for n, p in cfg.get("historical_referees", {}).items()}
    for cp in cfg.get("couples", []):
        for n in cp["names"]:
            refs[n] = {"country": cp["country"], "gender": cp["gender"], "level": cp["level"]}
    return refs


def fetch(url: str, retries: int = 3) -> tuple[dict[str, str], bytes]:
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=HEADERS), timeout=25) as r:
                raw = r.read()
                if "gzip" in (r.headers.get("Content-Encoding") or "").lower():
                    raw = gzip.decompress(raw)
                return {k.lower(): v for k, v in r.headers.items()}, raw
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError) as exc:
            if (isinstance(exc, urllib.error.HTTPError) and exc.code not in (429, 500, 502, 503, 504)) or attempt == retries - 1:
                raise
            time.sleep(1.2 * (2**attempt))
    raise RuntimeError(url)


def fetch_text(url: str) -> str:
    return fetch(url)[1].decode("utf-8", errors="replace")


def pool_map(fn: Callable[[Any], Any], items: Iterable[Any], workers: int = 8) -> list[Any]:
    item_list = list(items)
    if not item_list:
        return []
    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(item_list)))) as pool:
        return list(pool.map(fn, item_list))


def scrape_match_pages(conn: sqlite3.Connection, to_fetch: list[tuple[str, str]], parser: Any, label: str, workers: int = 8) -> None:
    if not to_fetch:
        return
    done = errors = 0
    batch: list[tuple[str, str | None, str]] = []

    def worker(item: tuple[str, str]) -> tuple[str, str, str | None]:
        time.sleep(0.03)
        try:
            return item[0], json.dumps(parser(fetch_text(item[1])), ensure_ascii=False), None
        except Exception as exc:
            return item[0], "[]", str(exc)

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for fut in as_completed(pool.submit(worker, it) for it in to_fetch):
            ev_id, refs_json, err = fut.result()
            batch.append((refs_json, err, ev_id))
            done, errors = done + 1, errors + bool(err)
            if done % 50 == 0 or done == len(to_fetch):
                with conn:
                    conn.executemany("UPDATE matches SET raw_referees=?, scrape_error=? WHERE event_id=?", batch)
                batch.clear()
                print(f"  [{label}] [{done}/{len(to_fetch)}] fetched (errors: {errors})", flush=True)


def clean(text: str) -> str:
    return " ".join(html.unescape(text or "").replace("\xa0", " ").split()).strip()


def strip_tags(s: str) -> str:
    return clean(re.sub(r"<[^>]+>", " ", s))


def valid_date(s: str) -> str:
    d = (s or "")[:10]
    return d if len(d) == 10 and "2000" <= d[:4] <= "2100" else ""


def ascii_key(s: str) -> str:
    a = "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c))
    return " ".join(re.sub(r"[^a-z0-9]+", " ", a.lower()).split())


def classify_stage(label: str) -> str:
    t = clean(label)
    if re.search(r"\b(?:gold\s*medal(?:\s*match)?|finals?)\b|(?<!\d)(?:place\s*)?1\s*[/\-–]\s*2(?:\s*place)?(?!\d)", t, re.I) and not re.search(r"semi|quarter|1/4|1/8|main|prelim|round|phase|group|placement|5|7|9|11|13|15", t, re.I):
        return "Final"
    if re.search(r"\b(?:bronze(?:\s*medal)?|3rd\s*place)\b|(?<!\d)(?:place\s*)?3\s*[/\-–]\s*4(?:\s*place)?(?!\d)", t, re.I):
        return "3rd Place"
    if re.search(r"\b(?:semi[\s\-]?finals?|sf)\b|(?<!\d)1\s*[/\-–]\s*4(?!\d)", t, re.I):
        return "Semi-Final"
    return ""


def classify_comp(league_name: str, slug: str, source: str, cfg: dict[str, Any]) -> tuple[str, str, str, str]:
    """Return (short_name, category, gender, tier) where tier is Senior | Junior | Youth | U16/U17."""
    low = f"{league_name} {slug}".replace("-", " ").lower()
    category = "Club" if ("club" in low or "super globe" in low) else "National"
    gender = "Women" if "women" in low else ("Men" if "men" in low else "Mixed")
    tier = (
        "Youth" if ("trophy" in low and "youth" in low) else
        "Junior" if ("trophy" in low and "junior" in low) else
        "U16/U17" if any(k in low for k in ("u 16", "u 17", "u16", "u17")) else
        "Youth" if any(k in low for k in ("youth", "u 18", "u18", "u 19", "u19")) else
        "Junior" if any(k in low for k in ("junior", "u 20", "u20", "u 21", "u21")) else
        "Senior"
    )
    if source == "AHF":
        short = cfg.get("league_short_names", {}).get(slug)
        if not short:
            short = re.sub(r"^Asian\s+|\bHandball\b", "", league_name.replace("’", "'"), flags=re.I)
            short = clean(re.sub(r"\bChampionship\b", "Champ", short, flags=re.I))
        return short, category, gender, tier

    gp = f"{gender}'s " if gender in ("Men", "Women") else ""
    if "trophy" in low:
        t_label = "Nations Trophy" if "nations trophy" in low else f"{tier} IHF Trophy"
        zm = re.search(r"zone\s*([ivx]+(?:\s*[ab])?)\b", low, re.I)
        suffix = f" (Asia {''.join(zm.group(1).split()).upper()})" if zm else (" (Oceania)" if "oceania" in low else (" (IC)" if "intercontinental" in low else ""))
        return f"{gp}{t_label}{suffix}", category, gender, tier

    rules = [
        ("olympic qualification", f"{gp}Olympic Qual."),
        ("youth olympic", f"Youth Olympics ({gender})"),
        ("olympic", f"Olympic Games ({gender})"),
        ("super globe", f"{gp}Club WC"),
        ("club world", f"{gp}Club WC"),
        ("emerging nations", f"{gp}Emerging Nations"),
    ]
    for kw, label in rules:
        if kw in low:
            return label, category, gender, tier
    if tier == "U16/U17":
        return f"{gp}{'U-16' if '16' in low else 'U-17'} WC", category, gender, tier
    return (f"{gp}{tier} WC" if tier in ("Youth", "Junior") else f"{gp}World Champ"), category, gender, tier
