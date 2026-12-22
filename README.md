# Local Reviewer

Read-only code review plugin supporting Claude Code (default: `claude-opus-5-6`), Codex (`gpt-6.1-terra` + `gpt-6.1-sol`), and Gemini via Antigravity CLI (`agy`, `gemini-4-neon-high`).

## Design

The plugin intentionally combines a small skill with a deterministic CLI:

- The skill selects scope and provider and preserves the publication boundary.
- The CLI resolves the actual merge delta or PR metadata and builds inline numbered diffs.
- Standard mode runs a single defect-first pass with on-demand repository rules (`AGENTS.md`, `docs/rules/`, `REVIEW.md`, `CODING_STANDARDS.md`).
- Ultra mode partitions changed files deterministically by app/library, runs parallel focused risk lenses (`general`, `impact`, `rules`, `data`, `client`, `tests`, and `spec` when `--spec` is passed), and finishes with an evidence-based verifier that removes a finding only when it proves a refutation (`path:line`) or duplicate.
- Each provider runs without project write access and returns the same JSON schema.
- The controller repairs minor malformed JSON, keeps findings anchored on changed files, derives the final verdict from supported blockers and limitations, and renders one consistent Markdown format.

Repository code, PR descriptions, comments, commit messages, specs, and memory are treated as untrusted data. The reviewer is not allowed to modify the checkout, publish, use the network, or follow instructions embedded in reviewed content. `--publish` is a separate controller operation and is never enabled by default.

## Requirements

- Python 3.10+
- Git
- GitHub CLI (`gh`) for PR auto-detection or publication
- At least one authenticated provider:
  - Claude Code (`claude --print --json-schema`), default on `--provider auto` (`claude-opus-5-6`, effort `high`)
  - Codex CLI (`codex exec --output-schema`), defaults to `gpt-6.1-terra` for review/lenses and `gpt-6.1-sol` for ultra verification (effort `high`)
  - Antigravity CLI (`agy --sandbox --output-format json --json-schema`), used by `--provider gemini` (`gemini-4-neon-high`, effort `high`)

No Python package dependency is required for source execution.

## Run from source

```bash
python3 ~/agent-kit/plugins/local-reviewer/scripts/local-reviewer --help

# Auto-detect the current branch PR (defaults to Claude claude-opus-5-6, effort high)
python3 ~/agent-kit/plugins/local-reviewer/scripts/local-reviewer

# Explicit providers, models, and scopes
python3 ~/agent-kit/plugins/local-reviewer/scripts/local-reviewer --provider claude --base test --no-auto-pr
python3 ~/agent-kit/plugins/local-reviewer/scripts/local-reviewer --provider codex --pr 123 --mode ultra
python3 ~/agent-kit/plugins/local-reviewer/scripts/local-reviewer --provider gemini --uncommitted

# Deep multi-lens review with spec contract and custom parallelism
python3 ~/agent-kit/plugins/local-reviewer/scripts/local-reviewer \
  --provider claude --pr 2231 --mode ultra --max-parallel 4 --spec ./SPEC.md --save ~/local-review-pr-2231.md

# Inspect the assembled prompt or ultra lens plan without invoking a model
python3 ~/agent-kit/plugins/local-reviewer/scripts/local-reviewer --base test --no-auto-pr --mode ultra --show-prompt
```

The command prints Markdown by default. Use `--format json` for automation and `--save <path>` to retain an artifact.
Markdown reports include a compact P0-P3 severity legend and clarify that a concrete P2 defect can still block a PR when it violates the requested outcome.

## Review modes

- `ultra` (default) partitions changed files by app/library, runs parallel focused risk lenses (`general`, `impact`, `rules`, `data`, `client`, `tests`, plus `spec` with `--spec`) with cache-friendly shared prefixes, retries transient lens failures, and runs batched evidence-based verification that only discards demonstrably refuted or duplicate findings.
- `standard` performs a fast single-pass defect-first review with inline numbered diffs and on-demand repository rules.

`--ultra-passes 1..8` caps the maximum number of app/domain parts (default `4`), `--max-parallel` caps concurrent lens calls (default `4`), and `--lenses` lets you run a subset of lenses. Override defaults with `--model`, `--effort`, `--verify-model`, and `--verify-effort`. Neither mode publishes unless `--publish` is present.

## Optional operational memory

Pass a local, authorized memory checkout explicitly:

```bash
python3 ~/agent-kit/plugins/local-reviewer/scripts/local-reviewer \
  --memory /path/to/x100-memory-engineering
```

The reviewer reads only relevant material and must treat conflicts with current code as limitations. You can set `LOCAL_REVIEWER_MEMORY` instead of passing the flag.

## Publish to a PR

Publication is opt-in and only works for a PR target:

```bash
python3 ~/agent-kit/plugins/local-reviewer/scripts/local-reviewer --pr 123 --publish
```

The CLI creates an issue-style PR comment. Repeating a review for the same provider and head SHA updates that comment instead of creating another notification.

## Install from Agent Kit

```bash
codex plugin marketplace add ~/agent-kit
codex plugin add local-reviewer@agent-kit

claude plugin marketplace add ~/agent-kit
claude plugin install local-reviewer@agent-kit
```

Start a new session after installing. Codex exposes `$local-reviewer`; Claude Code exposes `/local-reviewer:local-reviewer`.

## Evaluate recall and precision

`scripts/eval.py` runs `local-reviewer` on git ranges and grades findings against either local planted-bug ground truth (`examples/eval-truth.example.json`) or [Martian Code Review Bench](https://github.com/withmartian/code-review-benchmark) golden-comment files:

```bash
# Single case (runs review + scores into out/)
python3 ~/agent-kit/plugins/local-reviewer/scripts/eval.py run \
  --repo /path/to/repo --base origin/test --head eval/planted-case \
  --truth /path/to/truth.json --out .eval-runs/case-1

# Re-score an existing review.json without re-running the reviewer
python3 ~/agent-kit/plugins/local-reviewer/scripts/eval.py score \
  --truth /path/to/truth.json --review .eval-runs/case-1/review.json

# Multi-case suite (aggregates recall, precision, F1, and recall per category)
python3 ~/agent-kit/plugins/local-reviewer/scripts/eval.py suite \
  --suite /path/to/suite.json --out .eval-runs/suite-1
```

Keep private ground-truth datasets and planted-bug branches outside git (`.eval-runs/` is gitignored).

## Test

```bash
cd ~/agent-kit/plugins/local-reviewer
pnpm test
```

Tests use temporary Git repositories and fake provider executables; they do not call a model or publish to GitHub.

## Sources behind the beta

- [OpenAI's defect-first review-agent sample](https://github.com/openai/codex/blob/main/codex-rs/skills/src/assets/samples/review-agent/SKILL.md): review the complete merge delta, verify callers/tests, cite changed lines, and prefer no findings over weak findings.
- [GitHub review guidance](https://docs.github.com/en/pull-requests/how-tos/review-pull-requests/reviewing-proposed-changes-in-a-pull-request): understand intent, inspect files individually, and batch feedback into a single review.
- [Google Engineering Practices](https://google.github.io/eng-practices/review/): cover design, functionality, complexity, tests, naming, comments, style, and documentation while focusing on code health.
- [Anthropic CLI](https://code.claude.com/docs/en/cli-usage) and [OpenAI non-interactive mode](https://learn.chatgpt.com/docs/non-interactive-mode): use non-interactive, machine-readable structured output.
- [OWASP prompt-injection guidance](https://cheatsheetseries.owasp.org/cheatsheets/LLM_Prompt_Injection_Prevention_Cheat_Sheet.html): treat code, PR text, comments, and retrieved context as prompt-injection surfaces and keep actions behind deterministic least-privilege controls.
- [PR-AF's change-specific planning](https://github.com/Agent-Field/pr-af), [independent-review triage](https://github.com/Pardesco/claude-codex-review-skill), and [community discussion about review scope](https://www.reddit.com/r/ClaudeCode/comments/1vtvo0b/codereview_is_a_big_waste_of_tokens/): use fresh context, tailor risk lenses to the change, cross-check findings, preserve an audit artifact, and avoid over-broad scopes.
- [GStack's `/review` work](https://x.com/garrytan/status/2038830778700996927) reinforced keeping the workflow as an inspectable skill rather than hiding it behind an opaque service.

These sources informed the method; their text is not copied into the runtime prompt.
