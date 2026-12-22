# Ultra review

Ultra mode raises bug recall through deterministic app/library partitioning, parallel focused risk lenses with inline numbered diffs, and an evidence-based verifier.

The controller performs:

1. Deterministic grouping of Git-changed files by app or library (sub-chunking large groups), capped by `--ultra-passes` (1..8, default 4).
2. Parallel focused lens sessions per part (bounded by `--max-parallel`, default 4), each with read-only repo access and numbered diffs:
   - `general`: line-by-line logic, units/money/time zones, state machines, and `-` vs `+` refactor regressions.
   - `impact`: cross-file contracts, callers, consumers, registries, proxies, and gateways outside the diff.
   - `rules`: on-demand checks against root `AGENTS.md`, matching `docs/rules/*.md`, touched `apps/<app>/AGENTS.md`, `REVIEW.md`, and `CODING_STANDARDS.md`.
   - `data`: transactions, check-then-act locks, retry idempotency, side effects in transactions, N+1 queries, and PII.
   - `client`: web/mobile parity, platform APIs, role screens, small screens, formatting, forms, and fetching.
   - `tests`: whether tests actually fail on broken production behavior and whether required tests exist.
   - `spec`: enabled automatically when `--spec <file>` is provided.
3. One retry per failed lens; if a lens still fails, the remaining lenses continue and the gap is reported in `limitations` (preventing an `approve` verdict).
4. A fresh evidence-based verifier (`--verify-model` / `--verify-effort`) that reads the repository for every candidate and classifies each as `confirmed`, `unverifiable`, `refuted`, or `duplicate`. Only `refuted` with quoted `path:line` proof removes a finding. If the verifier fails, candidate findings are preserved with a declared limitation.
5. Deterministic normalization that keeps findings anchored on changed files, unions attested coverage, and derives the verdict from supported blockers and limitations.

Default models per provider (all at `high` effort):

- `claude` (default on `--provider auto`): `claude-opus-5-6` for lenses and verifier.
- `codex`: `gpt-6.1-terra` for lenses, `gpt-6.1-sol` for verifier.
- `gemini` (via `agy`): `gemini-4-neon-high` for lenses and verifier.

Ultra mode does not execute tests by itself. Treat blockers as evidence-backed defects and declared limitations as part of the verdict. Publication remains a separate explicit `--publish` operation.
