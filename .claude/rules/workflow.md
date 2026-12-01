# Workflow

1. Work on a branch (`feat/...`, `fix/...`), never directly on `main`.
2. Small change = edit, run the matching test, done. Rule (keyword) change = use skill `update-keywords`
   (evaluate `--save` before, `--diff` after, review every changed decision, add a scenario test).
3. Before saying "done": `npx tsc --noEmit` and `python3 -m pytest tests -q` (plus the TS test you touched).
4. Commit small, message in English, imperative (`feat:`, `fix:`, `docs:`). Open a PR; do not merge.
5. Only the owner merges ("ادمج"); PRs are squash-merged. Then deploy with skill `deploy-bot`.
   Before any deploy or other action on the server, ask the owner and wait for a clear yes.
6. Python/YAML changes need no restart. TypeScript changes need `npm run build` + pm2 restart.
7. Any new field the CLI prints must also be mapped in `src/reports/bridge.ts`.
8. Talk to the owner in plain Arabic; keep commands in English code blocks.
