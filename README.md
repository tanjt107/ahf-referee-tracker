# AHF Referee Tracker

Interactive championship matrix tracking **Asian Handball Federation (AHF) member referees** across **2022+ indoor handball competitions** from [asianhandball.org](https://asianhandball.org) and [ihf.info](https://www.ihf.info).

**Live Dashboard:** https://tanjt107.github.io/ahf-referee-tracker/

---

## Features

- **Dual-source scraping**: Syncs indoor competitions and match officials from both AHF (SportsPress API) and IHF (World Championships, Olympic Games, Club WC, Emerging Nations, and Asian/Oceanian/Intercontinental IHF Trophy).
- **AHF member focus**: Filters out non-AHF guest referees and normalizes country variants, name orderings, and spelling differences against the official 2026–2027 AHF / IHF referee lists (with Gender & Level tags).
- **Knockout stage highlights**: Labels **Final (`F`)**, **3rd Place (`3/4`)**, and **Semi-Final (`SF`)** appointments directly on each competition cell.
- **Clean three-view dashboard**: Single self-contained HTML app (`output/index.html`) grouped by official referee **couples**, with **By Couple** (inline championship pills + slide-over detail drawer with `IHF / AHF / Trophy` and per-partner breakdowns), **By Championship** (year-grouped expandable cards), and **Compact Matrix** (GitHub-style square heatmap with knockout borders & floating tooltips), plus live search, year pills, start-date filter, and multi-select dropdowns.
- **Zero dependencies**: Built purely with Python 3.10+ standard library (`sqlite3`, `urllib`, `concurrent.futures`).

## Data Scope

- **2022 onwards**, **indoor handball only** (beach and wheelchair competitions are excluded); includes both national-team and club tournaments.
- Co-hosted multi-sport tournaments (e.g., Asian Games Men & Women) and co-hosted Youth/Junior IHF Trophies are stored separately in SQLite and merged into a single column in the dashboard UI.

## Usage

Requires **Python 3.10+** (no `pip install` needed):

```bash
python main.py              # Incremental update (AHF + IHF) and build dashboard
python main.py --build-only # Re-normalize and rebuild dashboard from data/ahf.db
python main.py --full       # Force re-scrape all matches
```

## Project Structure

| File | Description |
| :--- | :--- |
| `main.py` | CLI entrypoint and pipeline orchestration |
| `common.py` | HTTP client, SQLite schema, concurrency, stage & competition classifiers |
| `scrape_ahf.py` | `asianhandball.org` SportsPress API & match page scraper |
| `scrape_ihf.py` | `ihf.info` competition discovery & match center scraper |
| `normalize.py` | AHF federation filter and fuzzy referee name matcher |
| `export.py` | Host country lookup, UI event merging, and HTML generation |
| `config.json` | AHF federations, official referee couples (`names`/`country`/`gender`/`level`), historical referees, aliases, host cities |
| `template.html` | Self-contained interactive HTML/CSS/JS matrix template |
| `data/ahf.db` | SQLite database and incremental scrape cache |
| `.github/workflows/deploy.yml` | Monthly auto-sync and GitHub Pages deployment |

## Updating & Hosting

- **Referee registry**: Update `couples` (and `historical_referees`, `aliases`, or `host_cities`) in `config.json`, then run `python main.py --build-only`.
- **Automatic updates**: `.github/workflows/deploy.yml` builds and deploys `output/index.html` to GitHub Pages on every push to `main` (`--build-only`) and runs a full incremental sync on the **1st of every month at 00:00 UTC** (or manually via **Actions → Run workflow**).
- **GitHub Pages setup**: Enable once under **Settings → Pages → Build and deployment → Source → GitHub Actions**.
