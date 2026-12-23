"""CLI entrypoint for AHF & IHF indoor handball referee monitoring (2022+).

Usage:
    python main.py              # Incremental update (AHF + IHF) and build dashboard
    python main.py --build-only # Re-normalize and rebuild dashboard from data/ahf.db
    python main.py --full       # Force re-scrape all matches
"""

from __future__ import annotations

import argparse
import json

from common import DB_PATH, ROOT, open_db
from export import export_html
from normalize import rebuild_normalized
from scrape_ahf import sync_ahf
from scrape_ihf import sync_ihf


def main() -> None:
    ap = argparse.ArgumentParser(description="Monitor AHF referees across AHF & IHF indoor championships (2022+).")
    ap.add_argument("--build-only", action="store_true", help="Rebuild dashboard from data/ahf.db without scraping")
    ap.add_argument("--full", action="store_true", help="Force re-scrape all matches")
    args = ap.parse_args()

    cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    with open_db() as conn:
        if not args.build_only:
            sync_ahf(conn, cfg, force_full=args.full)
            sync_ihf(conn, cfg, force_full=args.full)
        info = rebuild_normalized(conn, cfg)
        html_path, active_comps, empty_comps = export_html(conn, cfg)
        by_src = dict(conn.execute("SELECT c.source, COUNT(DISTINCT mr.event_id) FROM competitions c JOIN match_referees mr ON mr.competition_key = c.key GROUP BY c.source").fetchall())
        stages = dict(conn.execute("SELECT stage, COUNT(DISTINCT m.event_id) FROM matches m JOIN match_referees mr ON mr.event_id = m.event_id WHERE m.stage != '' GROUP BY m.stage").fetchall())

    print(f"\nDone: {len(active_comps)} active indoor comps | AHF-refereed matches: {by_src} | {info['guest_refs']} guests filtered")
    print(f"Knockout stages: Final={stages.get('Final', 0)}, 3rd Place={stages.get('3rd Place', 0)}, Semi-Final={stages.get('Semi-Final', 0)}")
    print(f"Database  : {DB_PATH}\nDashboard : {html_path}")
    for tag, val in [("[WARNING] Unknown countries", info["unknown_countries"]), ("[INFO] Missing gender/level", info["missing_profiles"][:20])]:
        if val:
            print(f"\n{tag} (update config.json): {val}")
    if info["auto_matched"]:
        print(f"\n[AUTO-MATCH] Matched {len(info['auto_matched'])} raw names to registered list.")
    if empty_comps:
        print(f"\n[INFO] {len(empty_comps)} comps had 0 AHF-refereed matches (hidden from matrix).")


if __name__ == "__main__":
    main()
