# Code style (as the code is actually written)

## TypeScript (`src/`)
- `strict` TS, NodeNext, CommonJS output, 4-space indent, single quotes, semicolons.
- Config only through `src/config.ts` (`config.xxx`, env read once with a default). No `process.env` scattered elsewhere
  unless it is a feature flag already read that way.
- One file per tool in `src/tools/`, registered in `src/tools/index.ts`.
- Short comments that explain why (and the owner's date, e.g. "(owner, 30-11)"), not what.
- Time: report logic is Asia/Dubai (`BOT_TIMEZONE`); don't assume the server's local time. Scheduled jobs go through `scheduler.ts`
  with an `ENABLE_*` flag and `sent_reports_log`.
- Tests are plain scripts in `tests/test_*.ts` (`npx tsx`), using `tests/test_helpers.ts`; add new ones to the CI list in
  `.github/workflows/tests.yml`.

## Python (`reports_engine/`)
- Type hints (`Dict`, `List`, `Optional`), module docstring saying what the module is for and who asked.
- Rules and keywords go to `config/meydan_rules.yaml`, not into code. Read them via `config_loader.py`.
- `now_dubai()` from `date_utils.py`, never `datetime.now()`; DB paths from env vars (`*_DB_PATH`) so tests can redirect.
- Every report is a fresh process; do not keep state in module globals.
- Tests: pytest in `tests/`, scenario tests for rule changes, golden outputs in `tests/fixtures/`.

## Output text
- English only in anything the bot sends; names without phone numbers; WhatsApp bold with `*...*`.
