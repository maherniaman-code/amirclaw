# Security

- Never read out, print, copy or commit values from `.env`, `service-account.json`, `workspace/`,
  `backups/`, `memory.db`, `*.db`, WhatsApp `session-*.json`. Refer to variables by name only.
- `.env.example` has names only. Real phone numbers, group names with numbers, chat IDs never go into docs, tests or fixtures
  (fixtures in `tests/fixtures/` are anonymized; keep them so).
- Only `ALLOWED_USER_IDS` may use the bot (auth middleware in `src/index.ts`). Do not loosen it.
- WhatsApp is read-only. The only send path is `sendTextToGroup()` in `src/whatsapp/client.ts`, triggered by the owner's
  button. Do not add another.
- The assistant reads untrusted text (web, files, group messages). Keep the guards in `src/security.ts`: Python code waits
  for the owner's Run tap, runs with `safeChildEnv()` (no secrets), file reads are limited to allowed folders,
  scraping blocks private network addresses. Add a test in `tests/test_security.ts` when touching them.
- Reports print names without phone numbers; HR/leave messages never go to Firebase (`src/privacy.ts`).
- No Arabic in text the bot sends; no SLA breaches in report text.
- Never run `rm -rf` or force push. Never disable hooks or tests to make something pass.
- Deploys use the SSH key from the owner's machine; never copy the key or the server address into new files.
