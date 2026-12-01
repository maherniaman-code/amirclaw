# Playbook: delivering this bot to a new client

One bot copy per client, on the client's own server, with the client's own WhatsApp number and Telegram bot.
Nothing is shared between clients: no common database, no common token.

## What the product is (for the sales conversation)
1. **Read-only WhatsApp capture**: records the groups the client chooses. It never writes to a group unless
   the client's owner presses a "Send" button on Telegram.
2. **Classification into daily reports**: maintenance, fire & safety, operations/vendors, parking,
   violations, vehicle permissions, cleaning. Tickets carry over between shifts (done / not done).
3. **Owner on Telegram**: drafts arrive first, the owner corrects them (corrections are remembered) and sends.
4. **Weekly keyword review**: the bot lists what it missed; rules are updated and tested.

## What is reusable vs what is client-specific
| Reusable (do not touch per client) | Client-specific (edit per client) |
|---|---|
| `src/` (Telegram, WhatsApp, scheduler, bridge) | `config/meydan_rules.yaml`: group names, capacities, shift times, keyword lists, teams |
| `reports_engine/` (parser, ticket linking, renderers) | `config/master_data.yaml`: building spellings, staff names |
| `scripts/` (update, evaluate, reprocess, import) | `.env`: bot token, allowed Telegram ids, API keys |
| `tests/` engine behaviour | scenario tests added from the client's real wording |

The rules file keeps the name `meydan_rules.yaml` because the code loads that path. Do not rename it per client.

## Steps
1. **Create the copy**: `scripts/new_client.sh CLIENT_NAME [DEST]`. It makes a clean tree with no history, no owner data,
   no secrets, blank group names and a `CLIENT_SETUP.md` checklist.
2. **Discovery call** (30 min): which reports, which groups, who is the owner, shift times, language.
   Fill the `TODO(client)` lines in the rules.
3. **Server**: a small Ubuntu machine (the owner's cloud account, not yours). `./deploy.sh`, link WhatsApp by QR,
   `pm2 save`. Afterwards the only deploy command is `scripts/update.sh`.
4. **Teach the wording**: import 30-60 days of exported chats, run `evaluate --save`, edit the keyword lists,
   `evaluate --diff`, review every changed decision with the client. The `update-keywords` skill does this loop.
5. **Trial week**: owner-only drafts on Telegram; nothing reaches a team group. Keep `ENABLE_AUTOMATED_REPORTS` off.
6. **Go live**: turn on only the schedules the client approved.
7. **Maintenance**: weekly keyword review (15 minutes), updates through PRs, never edit the server by hand.

## Rules that protect you and the client
- The client's data stays on the client's server. Never copy chats or `workspace/` to your laptop except for a
  review, and delete them afterwards.
- Never commit `.env`, `service-account.json`, `workspace/`, `backups/`, `*.db`, session files.
- The bot only reads WhatsApp. Any new send path needs the client's written approval.
- Reports print names without phone numbers; HR / leave messages never go to the cloud mirror.
- Merge only when the client owner says so; deploy right after.
- Write down in the contract that WhatsApp may block a linked number (read-only use lowers the risk, it does not remove it).

## Known limits to say out loud
- Accuracy depends on the wording of the client's guards; expect corrections for the first 2-4 weeks.
- The code loads one rules file and one language (English reports). A second language is a code change, not config.
- Engine tests encode the first client's rules; for a new client add scenario tests from their real messages.

## Time and effort (first client took the longest, a second one should be faster)
Discovery 0.5 day, server and WhatsApp 0.5 day, rules and wording 2-4 days, trial week, then ~1 hour a week.
