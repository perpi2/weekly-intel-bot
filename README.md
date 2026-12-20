# Weekly M&A & Market Intelligence Bot (`weekly-intel-bot`)

A **zero-dependency, stateful cloud intelligence agent** built in pure Python 3.11+ and automated with **GitHub Actions**. Instead of repeating the same news every week, it compares each run against a persisted JSON snapshot (`state/seen_snapshot.json`), suppresses already-seen headlines via SHA-256 fingerprinting, detects material price deltas and M&A trigger keywords, verifies every `[Item N]` citation, and publishes both a **Markdown** digest (rendered directly inside GitHub's Step Summary) and a styled **HTML** brief.

## Why It Matters for Strategy & M&A Teams
- **Stateful Delta Tracking:** Surfaces *only* what changed since the previous run (`suppressed_seen_count` vs `new_items`).
- **Deterministic Guardrails:** Keyword trigger alerts (`acquisition`, `divest`, `förvärv`, `ceo`, `guidance`), configurable price-move threshold (`alert_move_pct`), and an automated `[Item N]` citation gate before any executive summary is published.
- **Zero Infrastructure Cost:** Runs natively on GitHub Actions every Monday at `06:00 UTC` or on demand via **Run workflow** — no server or external packages required.
- **Graceful AI Fallback:** Uses the Gemini REST API when `GEMINI_API_KEY` is configured as a GitHub Actions Secret, and automatically falls back to deterministic delta summaries if no key is set or if a citation check fails.

## Repository Structure
- `weekly_intel.py` — Market snapshot fetcher (Yahoo Finance chart API), Google News RSS fetcher, SHA-256 diff engine, optional Gemini synthesis + citation gate, Markdown/HTML renderers, and offline `--demo` mode.
- `watchlist.json` — Tracked Nordic M&A / industrial-tech targets, search queries, alert threshold, and trigger keywords.
- `state/seen_snapshot.json` — Persisted snapshot committed back automatically by GitHub Actions after each run.
- `.github/workflows/weekly.yml` — Scheduled Monday cron + 1-click manual `workflow_dispatch` (with optional `target_filter` input).
- `tests/test_weekly_intel.py` — Unit tests for stateful deduplication, price/M&A alerts, citation verification, and HTML/Markdown rendering.

## Quick Start (Local)
```powershell
python -m unittest discover -s tests -v
python weekly_intel.py --demo
Start-Process .\reports\latest_weekly_brief.html
```

Live run updating the local snapshot:
```powershell
python weekly_intel.py --update-state
```

## Run Live in the Cloud (GitHub Actions)
1. Create a new GitHub repository named `weekly-intel-bot` and push this folder to `main`.
2. *(Optional)* Add `GEMINI_API_KEY` under **Settings → Secrets and variables → Actions → New repository secret** to enable AI executive takeaways (without it, the bot runs in deterministic delta mode).
3. Go to the **Actions** tab → **Weekly M&A & Market Intel Bot** → **Run workflow**.
4. Open the completed run to read the full digest directly on the page (**Summary**), download `weekly-intel-digest` (`.html` + `.md`), and see `github-actions[bot]` commit the updated `state/seen_snapshot.json`.
