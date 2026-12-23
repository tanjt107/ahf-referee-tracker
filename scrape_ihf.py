"""Sync 2022+ indoor competitions & match officials from ihf.info."""

from __future__ import annotations

import re
import sqlite3
from datetime import date, timedelta
from typing import Any

from common import MIN_YEAR, classify_stage, clean, fetch_text, pool_map, scrape_match_pages, strip_tags

IHF_BASE = "https://www.ihf.info"
SKIP_KW = ("beach", "wheelchair", "africa", "asian-", "nachc", "north-america", "south-america", "central-america", "sca-", "sca--", "europe")
COMP_RE = re.compile(r'href="(/competitions/[^"/]+/\d+/[^"/]+/\d+)"', re.I)
DATE_RE = re.compile(r'href="([^"]*/matches/(\d{4}-\d{2}-\d{2}))"')


def discover_competitions(cfg: dict[str, Any]) -> list[tuple[str, str]]:
    home = fetch_text(f"{IHF_BASE}/competitions")
    seeds = sorted(set(COMP_RE.findall(home)))
    trophies = sorted(set(re.findall(r'href="(/ihf-trophy/[^"/]+/\d+)"', home, re.I)))
    ok = lambda p: not any(k in p.lower() for k in SKIP_KW)

    def _expand(url: str) -> list[str]:
        try:
            body = fetch_text(url)
            return COMP_RE.findall(body) + [u.replace("\\/", "/") for u in re.findall(r'"comp_url"\s*:\s*"([^"]+)"', body)]
        except Exception:
            return []

    first_urls = (
        [f"{IHF_BASE}{s}/history" for s in seeds if ok(s) or "nations-trophy" in s.lower()]
        + [f"{IHF_BASE}{t}{suf}" for t in trophies for suf in ("", "/map")]
    )
    discovered = {s for s in seeds if ok(s)} | set(cfg.get("ihf_extra_urls", []))
    for links in pool_map(_expand, first_urls, workers=8):
        discovered.update(l for l in links if ok(l))

    # Second pass: expand /history on Youth & Junior IHF Trophies to pick up 2022-2025 editions
    trophy_hist = [f"{IHF_BASE}{p}/history" for p in sorted(discovered) if "trophy" in p.lower()]
    for links in pool_map(_expand, trophy_hist, workers=8):
        discovered.update(l for l in links if ok(l))

    max_year = date.today().year
    by_id = {
        p.rsplit("/", 1)[-1]: p for p in sorted(discovered)
        if not (yrs := [int(y) for y in re.findall(r"(20\d{2})", p)]) or (max(yrs) >= MIN_YEAR and min(yrs) <= max_year)
    }
    return sorted(by_id.items(), key=lambda kv: int(kv[0]), reverse=True)


def parse_date_page(day_html: str, day_iso: str) -> list[dict[str, str]]:
    rx = lambda pat, s: strip_tags(m.group(1)) if (m := re.search(pat, s, re.S)) else ""
    cards = []
    for chunk in re.split(r'(?=<div[^>]*class="matchDetails"[^>]*>)', day_html)[1:]:
        m_id = re.search(r'data-ihf-competitions-match-id="(\d+)"', chunk)
        m_st = re.search(r'data-ihf-competitions-match-status="([^"]*)"', chunk)
        if not m_id or (m_st and m_st.group(1) != "E"):
            continue
        mid = m_id.group(1)
        if not (m_link := re.search(rf'href="([^"]*/match-center/{mid})"', chunk)):
            continue
        teams = [strip_tags(t) for t in re.findall(r'<div class="country[^"]*">(.*?)</div>', chunk, re.S)]
        cards.append({
            "match_id": mid, "date": day_iso,
            "stage": classify_stage(rx(r'<div class="groupName[^"]*">(.*?)</div>', chunk)),
            "venue": rx(r'<p class="arena[^"]*">(.*?)</p>', chunk),
            "title": " vs ".join(teams[:2]),
            "score": rx(rf'id="ihf-competitions-score-{mid}"[^>]*>(.*?)</div>', chunk),
            "link": f"{IHF_BASE}{m_link.group(1)}" if m_link.group(1).startswith("/") else m_link.group(1),
        })
    return cards


def parse_ihf_html(page_html: str) -> list[str]:
    """Extract all referees from <div class="bottomData">Referees: ...</div> without splitting hyphenated names."""
    m = re.search(r'<div class="bottomData"[^>]*>(.*?)</div>', page_html, re.S | re.I)
    m_ref = re.search(r"Referees?\s*:\s*(.+)$", strip_tags(m.group(1)), re.I) if m else None
    if not m_ref:
        return []
    return [p for part in re.split(r"(?<=\))\s*[-–]\s*", m_ref.group(1)) if re.search(r"\([A-Z]{2,3}\)\s*$", (p := clean(part).strip("-– ")))]


def sync_ihf(conn: sqlite3.Connection, cfg: dict[str, Any], force_full: bool = False) -> None:
    print("[IHF] Discovering 2022+ indoor competitions on ihf.info...", flush=True)
    discovered = discover_competitions(cfg)
    print(f"[IHF] Found {len(discovered)} candidate competitions.", flush=True)

    existing_comps = {
        r["key"]: (r["end_date"], r["cnt"], r["pending"])
        for r in conn.execute("""
            SELECT c.key, c.end_date, COUNT(m.event_id) AS cnt,
                   SUM(CASE WHEN m.raw_referees IS NULL OR m.scrape_error IS NOT NULL THEN 1 ELSE 0 END) AS pending
            FROM competitions c LEFT JOIN matches m ON m.competition_key = c.key
            WHERE c.source IN ('IHF', 'IHF Trophy') GROUP BY c.key
        """)
    }
    existing_matches = {r["event_id"]: (r["raw_referees"], r["scrape_error"]) for r in conn.execute("SELECT event_id, raw_referees, scrape_error FROM matches WHERE source IN ('IHF', 'IHF Trophy')")}

    cutoff = (date.today() - timedelta(days=30)).isoformat()
    to_fetch: list[tuple[str, str]] = []
    skipped = 0

    for cid, path in discovered:
        comp_key = f"ihf__{cid}"
        prev_c = existing_comps.get(comp_key)
        if not force_full and prev_c and prev_c[0] and prev_c[0] < cutoff and prev_c[1] > 0 and prev_c[2] == 0:
            skipped += 1
            continue

        try:
            date_links = sorted(set(DATE_RE.findall(fetch_text(f"{IHF_BASE}{path}"))))
            if not date_links:
                continue
            first_html = fetch_text(f"{IHF_BASE}{date_links[0][0]}")
            all_dates = sorted(set(DATE_RE.findall(first_html))) or date_links
            day_htmls = {date_links[0][1]: first_html}
            for d, h in pool_map(lambda it: (it[1], fetch_text(f"{IHF_BASE}{it[0]}")), [(u, d) for u, d in all_dates if d not in day_htmls], workers=6):
                day_htmls[d] = h
        except Exception as exc:
            print(f"  [IHF] Skip {path}: {exc}", flush=True)
            continue

        cards = {c["match_id"]: c for d, dh in sorted(day_htmls.items()) for c in parse_date_page(dh, d)}
        if not cards:
            continue

        dates = sorted(c["date"] for c in cards.values() if c["date"])
        start_date, end_date, year = dates[0], dates[-1], int(dates[-1][:4])
        if year < MIN_YEAR:
            continue

        parts = path.strip("/").split("/")
        slug, cat_seg = (parts[1], parts[3]) if len(parts[1]) > len(parts[3]) else (parts[3], parts[1])
        source = "IHF Trophy" if "trophy" in path.lower() else "IHF"
        host_city = next((c["venue"].split("/")[0].strip() for c in cards.values() if c["venue"]), "")

        match_rows = []
        for mid, c in cards.items():
            ev_id = f"ihf:{mid}"
            cached_refs, cached_err = existing_matches.get(ev_id, (None, None))
            if force_full or cached_refs is None or cached_err:
                to_fetch.append((ev_id, c["link"]))
            match_rows.append((ev_id, source, comp_key, c["date"], c["title"], c["score"], c["venue"], c["stage"], c["link"], "E", cached_refs, cached_err))

        with conn:
            conn.execute("INSERT OR REPLACE INTO competitions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         (comp_key, source, int(cid), slug, year, str(year), "", f"{slug} ({cat_seg})", year, "", "", "", start_date, end_date, host_city))
            conn.executemany("INSERT OR REPLACE INTO matches VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", match_rows)
        print(f"  [IHF] {slug} ({source}): {len(match_rows)} finished matches", flush=True)

    print(f"[IHF] Skipped {skipped} completed cached comps | {len(to_fetch)} match pages to fetch", flush=True)
    scrape_match_pages(conn, to_fetch, parse_ihf_html, label="IHF")
