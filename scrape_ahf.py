"""Sync 2022+ indoor competitions & match officials from asianhandball.org."""

from __future__ import annotations

import json
import re
import sqlite3
from collections import defaultdict
from typing import Any

from common import MIN_YEAR, classify_stage, clean, fetch, scrape_match_pages, strip_tags, valid_date

AHF_API = "https://asianhandball.org/wp-json/sportspress/v2"


def _fetch_all(endpoint: str, fields: str) -> list[dict[str, Any]]:
    items, page = [], 1
    while True:
        hdrs, body = fetch(f"{AHF_API}/{endpoint}?per_page=100&page={page}&_fields={fields}")
        items.extend(json.loads(body.decode("utf-8")))
        if page >= int(hdrs.get("x-wp-totalpages", "1")):
            return items
        page += 1


def parse_ahf_html(page_html: str) -> list[str]:
    refs: list[str] = []
    for dl in re.findall(r'<dl[^>]*sp-event-officials[^>]*>(.*?)</dl>', page_html, re.S | re.I):
        for dt, body in re.findall(r'<dt[^>]*>(.*?)</dt>(.*?)(?=<dt[^>]*>|$)', dl, re.S | re.I):
            if "referee" in strip_tags(dt).lower():
                refs.extend(val for dd in re.findall(r'<dd[^>]*>(.*?)</dd>', body, re.S | re.I) if (val := strip_tags(dd)))
    return refs


def sync_ahf(conn: sqlite3.Connection, cfg: dict[str, Any], force_full: bool = False) -> None:
    print("[AHF] Fetching SportsPress catalog & calendars...", flush=True)
    leagues = {x["id"]: x for x in _fetch_all("leagues", "id,name,slug")}
    seasons = {x["id"]: x for x in _fetch_all("seasons", "id,name,slug")}
    venues = {x["id"]: clean(x["name"]) for x in _fetch_all("venues", "id,name,slug")}
    events = _fetch_all("events", "id,date,modified,link,title,leagues,seasons,venues,main_results")

    priority = {"Final": 3, "3rd Place": 2, "Semi-Final": 1}
    stage_map: dict[int, str] = {}
    for cal in _fetch_all("calendars", "title,data"):
        if (st := classify_stage((cal.get("title") or {}).get("rendered", ""))) and isinstance(cal.get("data"), list):
            for item in cal["data"]:
                if isinstance(item, dict) and "ID" in item and priority[st] > priority.get(stage_map.get(int(item["ID"]), ""), 0):
                    stage_map[int(item["ID"])] = st

    existing = {r["event_id"]: (r["wp_modified"], r["raw_referees"], r["scrape_error"]) for r in conn.execute("SELECT event_id, wp_modified, raw_referees, scrape_error FROM matches WHERE source='AHF'")}
    excl = [k.lower() for k in cfg.get("exclude_keywords", ["beach"])]

    groups: dict[tuple[int, int], list[dict[str, Any]]] = defaultdict(list)
    for ev in events:
        if ev.get("leagues") and (lg := leagues.get(ev["leagues"][0])) and not any(k in f"{lg['name']} {lg['slug']}".lower() for k in excl):
            groups[(ev["leagues"][0], ev["seasons"][0] if ev.get("seasons") else 0)].append(ev)

    to_fetch, comp_rows, match_rows = [], [], []
    for (lid, sid), evs in groups.items():
        league, season = leagues[lid], seasons.get(sid, {"name": "", "slug": f"s{sid}"})
        dates = sorted(d for e in evs if (d := valid_date(e.get("date", ""))))
        start_date, end_date = (dates[0], dates[-1]) if dates else ("", "")
        year = int(end_date[:4]) if end_date else int((re.search(r"20\d{2}", season["name"]) or [0])[0])
        if year and year < MIN_YEAR:
            continue

        comp_key = f"{league['slug']}__{season['slug']}"
        comp_venues = sorted({venues[v] for e in evs for v in (e.get("venues") or []) if v in venues})
        host_city = next((v.split(",")[-1].strip() for v in comp_venues if "," in v), "")
        comp_rows.append((comp_key, "AHF", lid, league["slug"], sid, season["name"], "", clean(league["name"]), year, "", "", "", start_date, end_date, host_city))

        for ev in evs:
            eid_int, ev_id = int(ev["id"]), f"ahf:{int(ev['id'])}"
            prev = existing.get(ev_id)
            cached_refs, cached_err = (prev[1], prev[2]) if prev else (None, None)
            if (force_full or prev is None or prev[0] != ev.get("modified", "") or cached_refs is None or cached_err) and ev.get("link"):
                to_fetch.append((ev_id, ev["link"]))
            res = ev.get("main_results") or []
            score = " - ".join(str(x) for x in res if str(x).strip()) if len(res) >= 2 else ""
            venue = next((venues[v] for v in (ev.get("venues") or []) if v in venues), "")
            match_rows.append((ev_id, "AHF", comp_key, valid_date(ev.get("date", "")), clean((ev.get("title") or {}).get("rendered", "")), score, venue, stage_map.get(eid_int, ""), ev.get("link", ""), ev.get("modified", ""), cached_refs, cached_err))

    with conn:
        conn.execute("DELETE FROM competitions WHERE source='AHF'")
        conn.executemany("INSERT INTO competitions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", comp_rows)
        conn.executemany("INSERT OR REPLACE INTO matches VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", match_rows)

    print(f"[AHF] Indoor matches: {len(match_rows)} total | {len(to_fetch)} to fetch | {len(match_rows) - len(to_fetch)} cached", flush=True)
    scrape_match_pages(conn, to_fetch, parse_ahf_html, label="AHF")
