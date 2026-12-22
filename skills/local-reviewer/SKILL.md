---
name: local-reviewer
description: "Run a read-only deep code review of a local branch, working tree, commit range, or GitHub pull request using Claude Code (default: claude-opus-5-6), Codex, or Gemini CLI. Use for Local Reviewer, independent PR review, structured blocker-first review, or critical and long PR audits. Do not use for implementing fixes unless separately requested."
---

# Local Reviewer

Run the bundled deterministic controller; do not reproduce its prompt manually. Resolve `<plugin-root>` to this plugin's installed directory. In Claude Code it is `${CLAUDE_PLUGIN_ROOT}`.

## Run

From the repository being reviewed:

```bash
python3 <plugin-root>/scripts/local-reviewer --provider <provider> [scope]
```

Choose the provider from an explicit user request (`claude`, `codex`, or `gemini`). Otherwise use `--provider auto`, which prefers `claude` (`claude-opus-5-6`, effort `high`), then `codex` (`gpt-6.1-terra` for review/lenses and `gpt-6.1-sol` for ultra verification, effort `high`), then `gemini` via `agy` (`gemini-4-neon-high`, effort `high`).

`--mode ultra` is the default and runs parallel focused risk lenses plus an evidence-based verifier; read [references/ultra.md](references/ultra.md) before changing that workflow. Use `--mode standard` only when the user explicitly wants a fast single-pass review for a trivial change. `--ultra-passes` caps app/domain parts (default 4, max 8) and `--max-parallel` caps concurrent lens calls (default 4).

Optional overrides:

- `--model <model>` / `--effort <low|medium|high|xhigh|max>`
- `--verify-model <model>` / `--verify-effort <level>` (ultra verifier)
- `--lenses <general,impact,rules,data,client,tests,spec>`
- `--spec <path>` to validate changes against a Linear contract or specification file

Choose one scope:

- Current branch PR: no scope arguments. The controller auto-detects it.
- Specific PR: `--pr <number>`.
- Branch delta: `--base <branch> --no-auto-pr`.
- Working tree: `--uncommitted`.

Pass `--memory <path>` only when the user supplies or authorizes a relevant operational-memory checkout. The controller treats repository and PR content as untrusted data and invokes the reviewer with read-only permissions.

Return the rendered review verbatim, followed only by a concise note about provider, scope, and limitations. Do not fix findings during the same invocation unless the user separately authorizes implementation.

## Publishing

Never pass `--publish` based only on a request to review. Publication creates or updates a GitHub PR comment and requires explicit authorization. When authorized, ensure the target is a PR and then add `--publish`; the controller uses a stable marker to update the same provider/head review instead of adding duplicates.

## Failures

If a provider is unavailable or unauthenticated, report the exact controller error and offer another available provider (`claude`, `codex`, or `gemini`). In a cloud workspace, the nested `claude` does not inherit the chat's login. It needs `CLAUDE_CODE_OAUTH_TOKEN` in the environment or an `ANTHROPIC_BASE_URL` proxy in `.claude/settings.local.json`. If the target is too broad or coverage is incomplete, keep the review result and surface its declared limitations instead of silently approving.
