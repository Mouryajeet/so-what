# Personal Health System

A local-first personal health operating system: WHOOP history, natural-language food, drink and water logging,
waking-day tracking, daily/weekly/monthly reports, a journal, a missing-data detector, a behaviour scorecard,
a personal pattern-finding engine and a database-driven dashboard.

Pure Python 3 standard library + SQLite. No third-party packages, no network calls.

```
health/
├── CLAUDE.md               operating instructions for Claude (no personal data)
├── hs.py                   command-line entry point
├── hslib/
│   ├── db.py               schema (27 tables), inserts, corrections history, backup, CSV export
│   ├── whoop.py            repeatable, duplicate-safe WHOOP export import (raw files preserved; revisions kept)
│   ├── whoop_report.py     historical WHOOP analysis (coverage, 7/30/90/365-day baselines, trends, anomalies)
│   ├── days.py             active waking-day model (day = most recent wake-up, never midnight)
│   ├── intake.py           food / drink / water / supplement / weight / measurement / workout / note logging
│   ├── analysis.py         day summary, daily scores (with methods), evidence-only "what could be better"
│   ├── reports.py          daily report + journal, weekly scorecard + report, monthly report
│   ├── missing.py          missing-data detector & check-in registry
│   ├── insights.py         intelligence engine (permutation tests, Spearman, Benjamini–Hochberg)
│   ├── stats.py            dependency-free statistics
│   └── dashboard.py        builds dashboard JSON from SQLite; snapshot or live server
├── dashboard/template.html the dashboard UI (vanilla JS/SVG, mobile-friendly, light/dark)
├── reference/              typical portion values for common Indian foods & drinks (approximate, labelled)
├── tests/test_system.py    end-to-end tests on synthetic data
├── data/        (git-ignored) raw WHOOP files, reports, journal, photos, backups, exports
└── database/    (git-ignored) health.db
```

## Privacy
`health/data/`, `health/database/`, `health/dashboard/out/` and `*.db` are git-ignored. Only code is ever committed.
Nothing is sent to external services.

## Persistence (important in cloud sessions)
The cloud container is temporary. Git-ignored data disappears when the container is recycled, so the
database needs a durable home the user has approved. Options are documented in the hand-over; until one is
chosen, run `hs backup` regularly and treat the container copy as temporary.

## Common commands
```
python3 health/hs.py import-whoop <export.zip>      # safe to repeat; only new/changed rows are written
python3 health/hs.py whoop-report                    # historical WHOOP analysis
python3 health/hs.py day open --wake 09:15 | day status | day close --bedtime "02:10" | day reopen 2026-11-30
python3 health/hs.py log food|drink|water|weight|measure|workout|note|supplement ...   (see CLAUDE.md)
python3 health/hs.py report daily [day] --coach notes.json | report weekly [end] | report monthly [YYYY-MM]
python3 health/hs.py journal [day] | search biryani
python3 health/hs.py missing | checkin list | checkin answer <id> skipped|forgot|unknown|ignored|later|answered
python3 health/hs.py insights | scorecard [end-date]
python3 health/hs.py dashboard build                 # → health/dashboard/out/dashboard.html (self-contained)
python3 health/hs.py dashboard serve                 # live: http://127.0.0.1:8765 re-reads SQLite on every load
python3 health/hs.py profile set|show · goal add|list · target set|show · kb add|list · product add|list
python3 health/hs.py validate | backup | export | sql "SELECT ..."
python3 -m unittest discover -s health/tests -v
```

## Design notes
* **Waking day:** each entry gets `day_id` = the latest wake-up at or before its timestamp; the original clock
  time is always kept. Recording a wake-up later re-assigns entries after it. Entries >22 h after the last
  wake-up are refused until the user confirms whether they slept.
* **Estimates:** every food/drink item carries a point estimate, a calorie range, a confidence and a verification
  level (`estimated`, `reference`, `label_verified`). Reports and the dashboard show which is which.
* **Missing ≠ zero:** absent water, meals, weights or WHOOP data are reported as missing and excluded from scores.
* **Corrections:** every change is recorded in `corrections`; deletes are soft; WHOOP re-imports keep old values
  in `whoop_revisions`; journals keep every version.
* **Statistics:** group comparisons use permutation tests and Cohen's d, correlations use Spearman's ρ, and all
  p-values are corrected for multiple comparisons (Benjamini–Hochberg) before a confidence label is given.
* **Clock-time statistics** (bedtime, wake time, last meal) use a circular method anchored in the day's largest
  empty gap, so times around midnight or noon are not distorted.
