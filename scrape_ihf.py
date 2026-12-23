"""Sync 2022+ indoor competitions & match officials from ihf.info."""

from __future__ import annotations

import re
import sqlite3
import zlib
from datetime import date, timedelta
from typing import Any

from common import MIN_YEAR, classify_stage, clean, fetch, fetch_text, pool_map, scrape_match_pages, strip_tags

IHF_BASE = "https://www.ihf.info"
SKIP_KW = ("beach", "wheelchair", "africa", "asian-", "nachc", "north-america", "south-america", "central-america", "sca-", "sca--", "europe")
COMP_RE = re.compile(r'href="(/competitions/[^"/]+/\d+/[^"/]+/\d+)"', re.I)
DATE_RE = re.compile(r'href="([^"]*/matches/(\d{4}-\d{2}-\d{2}))"')


def discover_competitions(cfg: dict[str, Any]) -> list[tuple[str, str]]:
    home = fetch_text(f"{IHF_BASE}/competitions")
    seeds = sorted(set(COMP_RE.findall(home)))
    trophies = sorted(set(re.findall(r'href="(/ihf-trophy/[^"/]+/\d+)"', home, re.I)))
    ok = lambda p: not any(k in p.lower() for k in SKIP_KW)

    def expand(urls: list[str]) -> None:
        def _one(url: str) -> list[str]:
            try:
                body = fetch_text(url)
                return COMP_RE.findall(body) + [u.replace("\\/", "/") for u in re.findall(r'"comp_url"\s*:\s*"([^"]+)"', body)]
            except Exception:
                return []

        for links in pool_map(_one, urls, workers=8):
            discovered.update(l for l in links if ok(l))

    discovered = {s for s in seeds if ok(s)} | set(cfg.get("ihf_extra_urls", []))
    expand(
        [f"{IHF_BASE}{s}/history" for s in seeds if ok(s) or "nations-trophy" in s.lower()]
        + [f"{IHF_BASE}{t}{suf}" for t in trophies for suf in ("", "/map")]
    )
    # Second pass: expand /history on Youth & Junior IHF Trophies to pick up 2022-2025 editions
    expand([f"{IHF_BASE}{p}/history" for p in sorted(discovered) if "trophy" in p.lower()])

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


def _parse_omr_pdf(pdf_bytes: bytes) -> list[str]:
    """Extract Referee 1 & 2 from an IHF Official Match Report (OMR.PDF) using pure-Python ToUnicode decoding."""
    streams = [pdf_bytes.decode("latin-1", errors="ignore")]
    for m in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", pdf_bytes, re.S):
        try:
            streams.append(zlib.decompress(m.group(1)).decode("latin-1", errors="ignore"))
        except Exception:
            pass

    cmap: dict[int, str] = {}
    for s in streams:
        for blk in re.findall(r"beginbfchar(.*?)endbfchar", s, re.S):
            for src, dst in re.findall(r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", blk):
                cmap[int(src, 16)] = bytes.fromhex(dst).decode("utf-16-be", errors="ignore")
        for blk in re.findall(r"beginbfrange(.*?)endbfrange", s, re.S):
            for a, b, dst in re.findall(r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", blk):
                for code in range(int(a, 16), int(b, 16) + 1):
                    cmap[code] = chr(int(dst, 16) + (code - int(a, 16)))

    items: list[tuple[float, float, str]] = []
    for s in streams[1:]:
        for bt in re.findall(r"BT(.*?)ET", s, re.S):
            if not (tm := re.search(r"([-\d.]+)\s+([-\d.]+)\s+Tm", bt)):
                continue
            txt = "".join("".join(cmap.get(int(hx[j:j + 4], 16), "") for j in range(0, len(hx), 4)) for hx in re.findall(r"<([0-9A-Fa-f]{4,})>", bt)).strip()
            if txt:
                items.append((float(tm.group(2)), float(tm.group(1)), txt))

    y0 = max((y for y, _, t in items if y > 400 and t.lower().startswith("referees")), default=None)
    y1 = min((y for y, _, t in items if y0 is not None and y > y0 + 5 and ("technical" in t.lower() or "ihf official" in t.lower())), default=None)
    if y0 is None or y1 is None:
        return []
    box = sorted(((y, x, t) for y, x, t in items if y0 + 5 < y < y1 - 2 and not re.search(r"referees|signatures", t, re.I)), key=lambda it: (it[0], it[1]))
    left = clean(" ".join(t for _, x, t in box if x < 390))
    right = clean(" ".join(t for _, x, t in box if x >= 390))
    chunks = [f"{left} {right}"] if (left and right and not re.search(r"\([A-Z]{2,3}\)\s*$", left)) else [left, right]
    found = [clean(p) for ch in chunks for p in re.findall(r"([^()]+?\([A-Z]{2,3}\))", ch) if clean(re.sub(r"\([A-Z]{2,3}\)\s*$", "", p))]
    return list(dict.fromkeys(found))


def parse_ihf_html(page_html: str) -> list[str]:
    """Extract referees from <div class="bottomData">, falling back to the OMR.PDF match report if empty."""
    m = re.search(r'<div class="bottomData"[^>]*>(.*?)</div>', page_html, re.S | re.I)
    m_ref = re.search(r"Referees?\s*:\s*(.+)$", strip_tags(m.group(1)), re.I) if m else None
    refs = [p for part in re.split(r"(?<=\))\s*[-–]\s*", m_ref.group(1)) if re.search(r"\([A-Z]{2,3}\)\s*$", (p := clean(part).strip("-– ")))] if m_ref else []
    if refs:
        return refs
    if pdf_m := re.search(r'href="([^"]+OMR\.pdf[^"]*)"', page_html, re.I):
        pdf_url = pdf_m.group(1) if pdf_m.group(1).startswith("http") else f"{IHF_BASE}{pdf_m.group(1)}"
        try:
            return _parse_omr_pdf(fetch(pdf_url)[1])
        except Exception:
            return []
    return []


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
