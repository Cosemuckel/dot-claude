# Project vault

`project-vault/` is an Obsidian notebook on git branch `obsidian` (a worktree). `hooks/vault_ctl.py` owns git and
change detection; `vault-keeper` (Haiku leaf) only writes markdown. Hooks add a `VAULT:` context line (`clean`,
`dirty (n files: ...)`, `disabled`, `unavailable (<reason>)`) and never block; `CLAUDE_VAULT_DISABLE=1` disables it.

Orchestrator, per response:
1. `disabled` or `unavailable`: tell the user once in one line; skip vault steps.
2. `dirty`: print `Vault changes found; launching vault-keeper to organize.`, call `VAULT OP: sync` (or fold into
   `begin`), print `Vault organized.`; act on `PLAN-CHANGED` or new inbox items before planning.
3. CHANGE, DIAGNOSE, AUDIT: `VAULT OP: begin` (keep the ID), `update` with `status: awaiting-feedback` before
   asking the user, `finish` with the testing `verification:`. QUESTION records nothing.

Vault calls run one at a time, pass names and short summaries (never note contents), and relay an `ASK:` as the
single question. Say recorded/updated/organized, never completion words. Packet, ops, output: `vault-protocol` skill.

Budget exemption: `vault-keeper` calls carry a `VAULT OP:` header instead of an ORCHESTRATION CONTROL block, do not
use the descendant budget, and are capped at 8 per prompt by `agent_guard.py`. It is a leaf; only the orchestrator
calls it. Uncommitted vault changes are user edits. Guide: `.claude/docs/VAULT.md`.
