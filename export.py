"""Export the self-contained interactive HTML matrix from SQLite."""

from __future__ import annotations

import json
import re
import sqlite3
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from common import ROOT

MULTI_RE = re.compile(r"^(\d{4}\s+(?:Asian Games|Asian Youth Games|Olympic Games|Youth Olympics|SEA Games|GCC Games))\s+\((?:Men|Women)\)$")
TROPHY_YJ_RE = re.compile(r"^(\d{4}\s+(?:Men's|Women's)\s+)(?:Youth|Junior)\s+(IHF Trophy(?:\s*\([^)]+\))?)$")


def resolve_host_country(slug: str, host_city: str, league: str, cfg: dict[str, Any]) -> str:
    low, city = f"{slug} {league}".replace("-", " ").lower(), host_city.strip().lower()
    cities = cfg.get("host_cities", {})
    return (
        next((v for pat, v in cfg.get("host_overrides", {}).items() if pat in low), None)
        or cities.get(city)
        or next((v for ck, v in cities.items() if ck and ck in city), None)
        or next((v for v in sorted(set(cities.values()), key=len, reverse=True) if v.lower().replace(",", "") in low), None)
        or host_city
    )


def merge_ui_events(comps: list[dict[str, Any]], individuals: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Merge co-hosted Men/Women multi-sport games and Youth/Junior IHF Trophies for the UI."""
    def group_info(c: dict[str, Any]) -> tuple[str, str, str] | None:
        if m := MULTI_RE.match(c["name"]):
            return ("mw", c["source"], m.group(1))
        if c["source"] == "IHF Trophy" and (m := TROPHY_YJ_RE.match(c["name"])):
            return ("yj", c["source"], f"{m.group(1)}{m.group(2)}")
        return None

    grouped: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for c in comps:
        if g := group_info(c):
            grouped[g].append(c)

    remap, merged_comps, seen = {}, [], set()
    for c in comps:
        g = group_info(c)
        if not (g and len(grouped[g]) > 1):
            merged_comps.append(c)
            continue
        if g in seen:
            continue
        seen.add(g)
        grp, (kind, _, mname) = grouped[g], g
        new_key = "merged__" + "__".join(sorted(x["key"] for x in grp))
        for x in grp:
            remap[x["key"]] = new_key
        merged_comps.append({
            **grp[0], "key": new_key, "name": mname,
            "gender": "M&W" if kind == "mw" else grp[0]["gender"],
            "tier": "Jr/Yth" if kind == "yj" else grp[0]["tier"],
            "start_date": min((x["start_date"] for x in grp if x["start_date"]), default=""),
            "end_date": max((x["end_date"] for x in grp if x["end_date"]), default=""),
            "league": f"{mname} ({'Men & Women' if kind == 'mw' else 'Junior & Youth'})",
        })

    merged_inds = []
    for r in individuals:
        nc: dict[str, dict[str, int]] = defaultdict(lambda: {"all": 0, "F": 0, "3": 0, "SF": 0})
        for ck, cell in r["counts"].items():
            for k in ("all", "F", "3", "SF"):
                nc[remap.get(ck, ck)][k] += cell.get(k, 0)
        merged_inds.append({**r, "counts": {k: dict(v) for k, v in nc.items()}})
    return merged_comps, merged_inds


def export_html(conn: sqlite3.Connection, cfg: dict[str, Any]) -> tuple[Path, list[dict[str, Any]], list[str]]:
    out = ROOT / "output"
    out.mkdir(parents=True, exist_ok=True)

    all_comps = [dict(r) for r in conn.execute("""
        SELECT c.*, COUNT(DISTINCT mr.event_id) AS ahf_matches
        FROM competitions c LEFT JOIN match_referees mr ON mr.competition_key = c.key
        GROUP BY c.key ORDER BY COALESCE(NULLIF(c.end_date, ''), c.start_date) DESC, c.key DESC
    """)]
    for c in all_comps:
        c["host_country"] = resolve_host_country(c["league_slug"], c["host_city"], c["league"], cfg)
    comps = [c for c in all_comps if c["ahf_matches"] > 0]
    empty_comps = [f"[{c['source']}] {c['name']}" for c in all_comps if c["ahf_matches"] == 0]

    stage_code = {"Final": "F", "3rd Place": "3", "Semi-Final": "SF"}
    rows_map: dict[tuple[str, str, str, str], dict[str, dict[str, int]]] = defaultdict(lambda: defaultdict(lambda: {"all": 0, "F": 0, "3": 0, "SF": 0}))
    for r in conn.execute("""
        SELECT mr.referee_name AS name, mr.country, mr.gender, mr.level, mr.competition_key, m.stage, COUNT(DISTINCT mr.event_id) AS cnt
        FROM match_referees mr JOIN matches m ON m.event_id = mr.event_id
        GROUP BY mr.referee_name, mr.country, mr.gender, mr.level, mr.competition_key, m.stage
    """):
        cell = rows_map[(r["name"], r["country"], r["gender"], r["level"])][r["competition_key"]]
        cell["all"] += r["cnt"]
        if code := stage_code.get(r["stage"]):
            cell[code] += r["cnt"]

    individuals = [
        {"name": n, "country": c, "gender": g, "level": lv, "counts": {k: dict(v) for k, v in cm.items()}}
        for (n, c, g, lv), cm in sorted(rows_map.items(), key=lambda kv: (kv[0][1].lower(), kv[0][0].lower()))
    ]

    ui_comps, ui_inds = merge_ui_events(comps, individuals)
    payload = json.dumps({"generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "competitions": ui_comps, "individuals": ui_inds}, ensure_ascii=False).replace("</", "<\\/")
    html_path = out / "index.html"
    html_path.write_text((ROOT / "template.html").read_text(encoding="utf-8").replace("__AHF_DATA__", payload), encoding="utf-8")
    return html_path, comps, empty_comps
