"""Normalize AHF member countries, match raw names to registered referees, and rebuild match_referees."""

from __future__ import annotations

import difflib
import json
import re
import sqlite3
import unicodedata
from collections import defaultdict
from typing import Any

from common import ascii_key, classify_comp, clean, load_referees


def parse_referees(raw_entries: list[str]) -> list[tuple[str, str]]:
    """Parse raw referee strings into [(name, country), ...], dropping stray AHF delegate <dd>."""
    split_names = lambda s: [clean(n).strip(",;- ") for n in re.split(r"\s*(?:&|/|\band\b)\s*", s, flags=re.I) if clean(n).strip(",;- ")]
    groups: list[list[tuple[str, str]]] = []
    for text in (clean(e) for e in raw_entries if clean(e)):
        matches = list(re.finditer(r"([^&;/]+?)\s*\(([^()]+)\)", text))
        if len(matches) >= 2:
            group = [(n, clean(m.group(2))) for m in matches for n in split_names(m.group(1))]
        else:
            m = re.match(r"^(.*?)\s*\(([^()]+)\)\s*$", text)
            group = [(n, clean(m.group(2)) if m else "") for n in split_names(clean(m.group(1)) if m else text)]
        if group:
            groups.append(group)

    if len(groups) > 1 and any(len(g) >= 2 for g in groups):
        groups = [g for g in groups if len(g) >= 2]
    return [pair for g in groups for pair in g]


def _name_tokens(name: str) -> list[str]:
    s = "".join(c for c in unicodedata.normalize("NFKD", name) if not unicodedata.combining(c)).lower()
    s = re.sub(r"\bdr\.?\b", " ", re.sub(r"['’`]", "", s))
    return re.findall(r"[a-z]+", re.sub(r"\b(al|el)[\s\-]+([a-z])", r"\1\2", s).replace("-", ""))


def resolve_referee_name(
    raw_name: str, country: str, aliases: dict[str, str],
    reg_by_country: dict[str, list[tuple[str, list[str]]]], auto_matched: dict[str, str],
) -> str:
    low = raw_name.lower()
    if low in aliases:
        return aliases[low]
    candidates = reg_by_country.get(country, [])
    if exact := next((c for c, _ in candidates if c.lower() == low), None):
        return exact

    raw_toks = _name_tokens(raw_name)
    fallback = " ".join(w.title() if w.isupper() and len(w) > 1 else w for w in raw_name.split())
    if len(raw_toks) < 2 or not candidates:
        return fallback

    scored: list[tuple[float, str]] = []
    for canon, ctoks in candidates:
        short, long_t = (raw_toks, ctoks) if len(raw_toks) <= len(ctoks) else (ctoks, raw_toks)
        if len(short) < 2:
            continue
        used, scores = set(), []
        for rt in short:
            best_i, best_r = max(
                ((i, 1.0 if rt == ct else difflib.SequenceMatcher(None, rt, ct).ratio()) for i, ct in enumerate(long_t) if i not in used),
                key=lambda x: x[1], default=(-1, 0.0),
            )
            if best_r < 0.78:
                break
            used.add(best_i)
            scores.append(best_r)
        if len(scores) == len(short):
            scored.append((sum(scores) / len(scores), canon))

    if scored:
        scored.sort(reverse=True)
        best, runner_up = scored[0], (scored[1][0] if len(scored) > 1 else 0.0)
        if best[0] >= 0.85 and ((best[0] == 1.0 and runner_up < 1.0) or (best[0] - runner_up) >= 0.06):
            auto_matched[f"{raw_name} ({country})"] = best[1]
            return best[1]
    return fallback


def rebuild_normalized(conn: sqlite3.Connection, cfg: dict[str, Any]) -> dict[str, Any]:
    ahf_map = {ascii_key(v): canon for canon, vs in cfg["ahf_members"].items() for v in [canon, *vs]}
    non_ahf = {ascii_key(v) for v in cfg["non_ahf_known"]}
    aliases = {clean(k).lower(): clean(v) for k, v in cfg.get("aliases", {}).items()}
    ref_defs = load_referees(cfg)
    profiles = {clean(k).lower(): v for k, v in ref_defs.items()}

    reg_by_country: dict[str, list[tuple[str, list[str]]]] = defaultdict(list)
    for canon, prof in ref_defs.items():
        if prof.get("country"):
            reg_by_country[prof["country"]].append((canon, _name_tokens(canon)))

    comps = [dict(r) for r in conn.execute("SELECT * FROM competitions")]
    by_name: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for c in comps:
        short, c["category"], c["gender"], c["tier"] = classify_comp(c["league"], c["league_slug"], c["source"], cfg)
        c["name"] = f"{c['year']} {short}" if c["year"] else short
        by_name[c["name"]].append(c)
    for name, dupes in by_name.items():
        if len(dupes) > 1:
            for c in dupes:
                c["name"] = f"{name} ({c['host_city'] or c['start_date'][:7]})"

    ref_rows, unknown_countries, missing_profiles, auto_matched, guest_refs = [], defaultdict(set), set(), {}, set()
    for m in conn.execute("SELECT event_id, source, competition_key, raw_referees FROM matches WHERE raw_referees IS NOT NULL"):
        raw_list = json.loads(m["raw_referees"])
        if m["source"] != "AHF":
            raw_list = raw_list[:2]  # Slot 3 on ihf.info is the hall Reserve Referee
        for raw_name, raw_country in parse_referees(raw_list):
            ck = ascii_key(raw_country)
            if ck in ahf_map:
                country = ahf_map[ck]
                name = resolve_referee_name(raw_name, country, aliases, reg_by_country, auto_matched)
                prof = profiles.get(name.lower())
                if prof is None:
                    missing_profiles.add(f"{name} ({country})")
                ref_rows.append((m["event_id"], m["competition_key"], name, country, (prof or {}).get("gender", ""), (prof or {}).get("level", "")))
            elif ck in non_ahf:
                guest_refs.add(f"{raw_name} ({raw_country})")
            else:
                unknown_countries[raw_country or "(missing)"].add(raw_name)

    with conn:
        conn.executemany("UPDATE competitions SET name=?, category=?, gender=?, tier=? WHERE key=?", [(c["name"], c["category"], c["gender"], c["tier"], c["key"]) for c in comps])
        conn.execute("DELETE FROM match_referees")
        conn.executemany("INSERT OR IGNORE INTO match_referees VALUES (?,?,?,?,?,?)", ref_rows)

    return {
        "guest_refs": len(guest_refs),
        "unknown_countries": {k: sorted(v) for k, v in sorted(unknown_countries.items())},
        "missing_profiles": sorted(missing_profiles),
        "auto_matched": dict(sorted(auto_matched.items())),
    }
