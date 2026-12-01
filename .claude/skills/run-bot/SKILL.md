---
name: run-bot
description: Run amirClaw locally (Telegram bot, WhatsApp capture) or generate one report with the Python engine to see a change working. Use when asked to run, start, or try the bot or a report.
allowed-tools: Bash, Read
---

# Run the bot

## Before
- `.env` must exist (copy `.env.example`, fill values yourself; never print them). Check only that the file exists.
- Local run uses the same WhatsApp session folder (`workspace/whatsapp_session`) as a real link: do not run two copies
  against one session, and do not run locally while the server bot uses the same number unless the owner agrees.

## Steps
1. `npm install` (only if `node_modules` is missing or `package.json` changed).
2. `npx tsc --noEmit` first; stop if it fails.
3. Start: `npm run dev` (background). Watch the first lines of output for: Telegram bot started, WhatsApp connected/QR.
4. To see a report without the bot, run the engine directly:
   `python3 -m reports_engine.cli --report <parking|maintenance|fire_safety|operations|violations|vehicles|cleaning> --date dd-mm-yyyy [--shift Day|Night|Full] [--slot 10:00]`
   (macOS: use the framework Python if Homebrew's python fails on expat.)
5. Stop the dev process when done.

## Report back
What started, any error lines (quoted), and for reports the generated text.
