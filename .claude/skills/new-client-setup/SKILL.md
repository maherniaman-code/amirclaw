---
name: new-client-setup
description: Set up this WhatsApp-reports Telegram bot for a NEW client - create a clean copy with scripts/new_client.sh, interview the owner (reports, WhatsApp groups, shifts), fill the rules and .env placeholders, import their chat exports, tune keywords with evaluate save/diff, add scenario tests, deploy to their own server and hand over. Use when the user says "new client", "set this up for someone else", "عميل جديد", "جهز البوت لحد تاني".
allowed-tools: Bash, Read, Write, Edit, Grep, Glob
---

# New client setup

## Goal
Deliver a working, read-only WhatsApp-to-Telegram reports bot for a different client, in their own folder,
on their own server, without touching or leaking the first client's data. Read `docs/NEW_CLIENT_PLAYBOOK.md` first.

## Never
- Work inside the first client's repo/folder or server: always inside the new copy.
- Copy `.env`, `service-account.json`, `workspace/`, `backups/`, `*.db`, WhatsApp session files, chat exports into git.
- Add a WhatsApp send path. The client's owner presses a Telegram button; nothing else sends.
- Enter or invent tokens or passwords: the client creates the Telegram bot (BotFather) and gives you the token to put in `.env` yourself.

## Steps
1. **Interview** (ask the owner, one short message): client name (lowercase, dashes), which reports they want,
   exact WhatsApp group names, who may use the bot (Telegram user ids), shift times and time zone.
2. **Create the copy**: `scripts/new_client.sh CLIENT_NAME [DEST]`, then `cd DEST`. Tell the user the path.
3. **Fill the rules**: every `TODO(client)` in `config/meydan_rules.yaml`; building names in `config/master_data.yaml`;
   delete reports the client does not want from the schedule flags in CLAUDE.md. Show the diff to the user.
4. **Check it loads**: `python3 -c "from reports_engine.config_loader import load_rules_config as l; print(l()['groups'])"`.
5. **Import real wording**: ask for chat exports (WhatsApp > Export chat), then
   `python3 -m reports_engine.import_chat_export EXPORT.zip` (dry run) and `--apply` after the user agrees.
6. **Tune**: `python3 -m reports_engine.evaluate --save before.json`, edit keyword lists, `--diff before.json`;
   review every changed decision with the user; add a scenario test per change in `tests/test_reports_engine.py`.
7. **Test**: `python3 -m pytest tests -q`, `npx tsc --noEmit`. Report failures plainly (engine tests that assert
   the first client's wording may need adapting; say which and why, do not delete them silently).
8. **Server**: only with the user's go-ahead and the client's server details. `./deploy.sh` once, link WhatsApp by
   QR (the user scans), `pm2 save`; afterwards `scripts/update.sh`.
9. **Trial week**: owner-only drafts. Keep `ENABLE_AUTOMATED_REPORTS` off until the client approves.
10. **Hand over**: update the new copy's CLAUDE.md with the client name, groups, server, and any rule they asked for.

## Output
Tell the user in simple Arabic (commands in English code blocks): what was created, what is still `TODO`, and
the one decision you need next.
