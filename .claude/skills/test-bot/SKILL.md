---
name: test-bot
description: Run every amirClaw check the way CI does (tsc, pytest, the TypeScript test list) and report what failed. Use when asked to test, check, or verify a change, or before opening a PR.
allowed-tools: Bash, Read, Grep
---

# Test the bot

Run from the repo root. Tests never touch `workspace/` (temp DBs, frozen clock), so they are safe.

1. Types: `npx tsc --noEmit`
2. Python: `python3 -m pytest tests -q` (framework Python on macOS if Homebrew's fails). `@requires_live_data` tests skip: normal.
3. TypeScript tests, same list as CI:
   ```bash
   for t in test_scheduler_verification test_alerts test_corrections test_overdue test_privacy test_english_only test_video_thumb test_video_backfill test_security; do npx tsx "tests/$t.ts" || echo "FAILED $t"; done
   ```
   (If `.github/workflows/tests.yml` lists different tests, follow the workflow file.)
4. Rule or report change: also `python3 -m reports_engine.evaluate --save before.json` on main, then `--diff before.json`
   on the branch, and review every changed decision (or use skill `update-keywords`).
5. Golden outputs changed on purpose: `UPDATE_FIXTURES=1 python3 -m pytest tests/test_fixture_reports.py`, then read `git diff tests/fixtures`.

## Report back
Pass/fail per step, failing output quoted, and anything skipped.
