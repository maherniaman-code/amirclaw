# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.
Details live in `.claude/rules/` (workflow, security, code-style).

## What
amirClaw = one Node/TypeScript process (pm2 app `amirclaw`, AWS EC2) doing 3 jobs:
1. **Owner's Telegram assistant** (`src/index.ts`, grammy): LLM chat (`src/llm.ts`: OpenRouter, NVIDIA,
   Gemini, AgentRouter, Groq; `PRIMARY_PROVIDER` picks first), tools in `src/tools/`, reminders, TTS.
2. **Read-only WhatsApp capture** (`src/whatsapp/client.ts`, Baileys): every group message of the linked
   number -> `workspace/whatsapp_messages.db` (+ Excel, Firestore mirror). Optional 2nd number (`WHATSAPP2_GROUPS`).
3. **Meydan facility reports**: Python engine `reports_engine/` classifies messages into parking,
   maintenance, fire & safety, operations, violations, vehicle permissions, cleaning; sent on Telegram.

## Who and why
The owner (facility manager, talks Arabic) wants reports without reading hundreds of WhatsApp messages.
Only `ALLOWED_USER_IDS` pass the auth middleware. Other clients get their own copy (see "New client").

## Stack
TypeScript (strict, NodeNext, CommonJS) on Node 22 · grammy · Baileys · better-sqlite3 · firebase-admin ·
Python 3.13 (`reports_engine`, PyYAML, openpyxl) · pm2 · GitHub Actions. Rules in `config/meydan_rules.yaml`.

## How to run
```bash
npm install && pip install -r requirements.txt   # needs .env (copy .env.example)
npm run dev                  # local, tsx watch
npm run build && npm start   # production build (pm2 runs dist/index.js)
python3 -m reports_engine.cli --report maintenance --date 04-11-2026 --shift Day   # any report as JSON
python3 -m reports_engine.warehouse --explain <msgid>   # why a message ended up where it did (not via cli)
```
macOS: if Homebrew `python3` fails on expat use `/Library/Frameworks/Python.framework/Versions/3.13/bin/python3`
(`tests/test_bridge.ts` reads `PYTHON_PATH`). Deploy: merge to `main`, then on the server `~/amirclaw/scripts/update.sh`.

## How to test
```bash
python3 -m pytest tests -q            # Python (-k Undo for one)
npx tsc --noEmit                      # types
npx tsx tests/test_corrections.ts     # one TS test (each file is a script)
UPDATE_FIXTURES=1 python3 -m pytest tests/test_fixture_reports.py   # regenerate golden outputs, review diff
python3 -m reports_engine.evaluate --save before.json   # then --diff before.json after a rule change
```
CI (`.github/workflows/tests.yml`) = pytest + tsc + a fixed list of TS tests. Tests never touch `workspace/`:
`tests/conftest.py` freezes `REPORTS_NOW=2026-10-15T12:00+04:00` and uses temp DBs. Use `now_dubai()`, not `datetime.now()`.

## Never
- No Arabic in anything the bot sends (reports, buttons, alerts); `tests/test_english_only.ts` enforces it.
- No SLA breaches in report text (backend only). No phone numbers in reports. HR/leave messages never to Firebase.
- WhatsApp stays read-only: the only send path is `sendTextToGroup()` (parking "Send to Control Room" button).
- Never commit `.env`, `service-account.json`, `workspace/`, `backups/`, `*.db`, session files; never print their values.
- Don't read back the bot's own "MEYDAN PARKING" report as a source.
- Guards' fault messages (Security Team group) go to Needs Review, not operations/maintenance.
- No `rm -rf`, no force push. Merge PRs only after the owner says so ("ادمج"); squash-merge.

## Done means
`npx tsc --noEmit` and `python3 -m pytest tests -q` pass; rule changes have a scenario test and a reviewed
evaluate diff; new CLI fields are mapped in `src/reports/bridge.ts`; no secrets in the diff; PR opened, not merged.

## Lessons learned
- Rules live in data: change `config/meydan_rules.yaml`, not code. Fault keywords = substrings; operations words match
  at word start; `closure_exact` = whole message; negated/asked closures are ignored. Use skill `update-keywords`.
- Each report is a fresh Python process: Python/YAML changes need no restart; TS changes need build + restart.
- Routine vendor work (watering, garbage, cleaning prep) = operations. Maintenance "Full" day = 05:00-05:00 (Asia/Dubai).
- WhatsApp "decrypt errors": deleting `workspace/whatsapp_session/session-*.json` fixed it (16-10).
- WhatsApp code 405 on both numbers at once (1-12, 5 h of messages lost for good): WhatsApp refuses an old Web version.
  `client.ts` now fetches the current version on every connect and backs off between retries (`backoff.ts`). To diagnose:
  connect with an empty session dir (QR arrives = accepted, 405 = refused) from the Mac and the server. Upgrading Baileys alone did not help.
- A vendor written as number + word ("311 vendor" = 311 Entertainment): map it in `operations.vendor_display`.
- Python run by the assistant waits for the owner's Run button and gets a stripped env (`src/security.ts`).

## Architecture notes
- **TS -> Python:** `bridge.ts` `runReportEngine()` spawns `python3 -m reports_engine.cli --report <type>` and parses the
  last JSON line of stdout (`text`, `excel_path`, `diagnostics`, `items`, `missing`).
- **Engine flow** (`manager.py`): parser loads messages (SQLite once `meta.excel_backfill_done`, else Excel; `REPORTS_SOURCE`
  forces one) and groups photo+caption -> `generate_<report>()` classifies (ticket / closure / progress / follow-up / ack),
  `_link_reply` links replies (quote, shared word, nearest open ticket) -> owner corrections override rules ->
  `report_generators.py` text + `excel_exporter.py` workbook. `tickets_db.py` = carry-over, `warehouse.py` = audit
  (`--explain <msgid>`), `reprocess.py` rebuilds both when rules change.
- **Scheduler** (`scheduler.ts`): owner-only messages (07:00 vehicles, 08:00 digest, overdue reminders, 05:00 data quality,
  weekly reports, 10/12/14 parking, hourly Vendor Tasks) each have an `ENABLE_*` flag; `sent_reports_log` in
  `workspace/reports.db` prevents duplicates.
- **State** is all under `workspace/` (gitignored): WhatsApp session, message/ticket/corrections/warehouse/reports DBs.

## Project map
- `src/index.ts` Telegram bot, handlers · `src/llm.ts` providers · `src/config.ts` env · `src/security.ts` guards
- `src/tools/` assistant tools · `src/whatsapp/` capture, store, Excel · `src/cloud/` Firestore, backup
- `src/reports/` bridge.ts (TS->Python), scheduler.ts (timed owner messages), parking_drafts.ts, telegram_handlers.ts
- `reports_engine/` manager.py (flow), whatsapp_parser.py, report_generators.py, tickets_db.py, corrections_db.py, warehouse.py, vendor_tasks.py, evaluate.py, reprocess.py
- `config/meydan_rules.yaml` keywords/slots/capacities · `config/master_data.yaml` staff/vendors
- `scripts/update.sh` deploy · `scripts/new_client.sh` new client · `deploy.sh` first-time server install only
- `tests/` pytest + TS scripts, `tests/fixtures/` anonymized golden data · `docs/` playbook, security review

## New client
One copy per client, never this repo's data: `scripts/new_client.sh CLIENT_NAME`, `docs/NEW_CLIENT_PLAYBOOK.md`,
skill `new-client-setup`. Automated team reports run only with `ENABLE_AUTOMATED_REPORTS=true` (kept off).
