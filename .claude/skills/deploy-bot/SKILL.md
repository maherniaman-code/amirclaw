---
name: deploy-bot
description: Deploy amirClaw to the EC2 server after a PR is merged to main, with scripts/update.sh. Use when the owner asks to deploy, update the server, or push the new version live.
allowed-tools: Bash, Read
---

# Deploy

Deploy is outward-facing: confirm with the owner before running anything on the server.

## Pre-checks (local)
1. PR is merged into `main` (owner said "ادمج"); `git fetch && git log origin/main -1`.
2. CI on main is green (`gh run list --branch main -L 1`).

## Steps
1. Ask the owner to confirm: "Deploy <short sha> now?"
2. Run on the server (key path and host come from the owner, see the Deploy section of CLAUDE.md; never copy the key):
   ```bash
   ssh -i <KEY_PATH> ubuntu@<SERVER_HOST> '~/amirclaw/scripts/update.sh'
   ```
   The script pulls main, runs `npm install`/`build`/pm2 restart only if needed, reprocesses if rules changed, then health-checks.
3. Rule-only changes (YAML/Python) need no restart; the script decides.
4. Extra rebuild of tickets without a rule change: add `--reprocess`.
5. Check the script's final health lines. If it fails: `pm2 logs amirclaw --lines 50` and report; do not retry blindly or reset the server.

## First-time server install
`deploy.sh` is only for a brand-new server (installs Node, Python, pm2). Not for updates.

## Report back
Old -> new commit, what the script did (install/build/restart/reprocess), health result.
