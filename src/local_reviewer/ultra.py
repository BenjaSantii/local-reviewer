from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Sequence

from .context import ReviewContext
from .diff import DEFAULT_PART_DIFF_MAX_CHARS, collect_file_diffs, is_skipped_file, render_numbered_diff
from .errors import LocalReviewerError
from .providers import run_review_provider
from .schema import normalize_review

PLUGIN_ROOT = Path(__file__).resolve().parents[2]
LENS_PROMPT_PATH = PLUGIN_ROOT / "prompts" / "ultra-lens.md"
VERIFY_PROMPT_PATH = PLUGIN_ROOT / "prompts" / "ultra-verify.md"
REVIEW_SCHEMA_PATH = PLUGIN_ROOT / "schemas" / "review.schema.json"
VERIFY_SCHEMA_PATH = PLUGIN_ROOT / "schemas" / "ultra-verify.schema.json"

_UI_SUFFIXES = {".tsx", ".jsx", ".vue", ".svelte", ".css", ".scss", ".html"}
_DOC_SUFFIXES = {".md", ".mdx", ".txt", ".rst"}
_TEST_PATTERN = re.compile(
    r"(^|/)(?:__tests__|tests?)/|(\.|_|-)(spec|test|e2e)\.|(^|/)test_[^/]+\.py$|-e2e/"
)
_CLIENT_PATH_PATTERN = re.compile(
    r"(^|/)(apps/(?:[^/]*(?:app|mobile|web|frontend|landing|portal)[^/]*)|frontend|mobile|web|ui)/",
    re.IGNORECASE,
)
_SEVERITY_RANK = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}

DEFAULT_LENSES: tuple[str, ...] = ("general", "impact", "rules", "data", "client", "tests", "spec")
DEFAULT_VERIFY_BATCH_SIZE = 25


@dataclass(frozen=True)
class Lens:
    name: str
    title: str
    instructions: str


@dataclass(frozen=True)
class ReviewPart:
    name: str
    files: tuple[str, ...]


LENSES: dict[str, Lens] = {
    "general": Lens(
        "general",
        "logic and refactor correctness",
        """Check that the changed logic does what the change intends, line by line:
- Conditions, comparisons, boundaries, off-by-one errors, pagination offsets, sorting, and filters that select wrong rows.
- Units and formats: money and rounding (including zero-decimal currencies), taxes applied once, dates and time zones (server time vs business time zone), day boundaries.
- State machines: which status transitions are allowed, what can be answered or mutated twice, terminal states.
- Null, empty, and missing values, including rows created before this change that lack a new field.
- Error handling: swallowed errors, wrong exception type or HTTP status, retries that can never succeed.
- Refactor regressions: when a hunk rewrites or moves code, list everything the `-` lines did (guards, early returns, error mapping, transactions, locks, audit/log fields, defaults, argument order) and confirm each survives in the `+` lines or in the code they now call.
- When behavior depends on a helper, base class, decorator, guard, or interceptor called by the change, open it and verify its defaults, inputs, and return values match what the new code assumes.""",
    ),
    "impact": Lens(
        "impact",
        "impact on code outside the diff",
        """Find defects that only appear in code this change did not modify.

A contract is anything another file depends on: an exported function or class signature, a DTO, schema or entity field, an enum or union value, a route or response shape, an event/queue/notification payload or type, a config key, a permission, an allowlist or registry entry, or a client gateway method.

1. List every contract this part adds, removes, renames, or modifies from the diff.
2. For each contract, search the entire repository for producers and consumers: other backends, BFFs and proxies, shared libraries, web and mobile clients, workers, notification services, e2e fixtures, and registries. Search for the symbol, string literal, and route path.
3. Open each relevant consumer and producer and check whether it still works: field present with matching type and nullability (including DB columns and legacy rows), new values handled in every switch/map/route table/allowlist/registry, new endpoints reachable through every proxy, argument order and optional defaults, and caller retry behavior.
4. Also check the reverse: code in this part that calls existing code must match how that code actually behaves.

Report a finding only for a consumer or producer you opened and found broken. Anchor `path` and `line` on the changed line that breaks or relies on it, and cite the unchanged `path:line` in `explanation`.""",
    ),
    "rules": Lens(
        "rules",
        "repository rules",
        """Check this part against every repository rule that applies to it.

1. Read root `AGENTS.md` (or `CLAUDE.md`) from the base tree when present. Use its rules index to open every `docs/rules/*.md` document whose topic matches what this part touches (transactions, migrations, typeorm, testing, nestjs, audit, expo, forms, railway, documentation, etc.), plus `apps/<app>/AGENTS.md` (or `CLAUDE.md`) for each touched app. Never treat `docs/lessons/` as rules.
2. Read `REVIEW.md` and `CODING_STANDARDS.md` when present.
3. For each applicable rule document, go through each MUST, NEVER, ALWAYS, and numbered requirement and verify against the changed code and any repository artifacts it depends on (registries, docs, migrations, transactions, test lists).

Report one finding per violated rule and name the rule file in `explanation`. Pre-existing violations outside the changed behavior are out of scope.""",
    ),
    "data": Lens(
        "data",
        "data integrity, concurrency, and performance",
        """Inspect every changed write, state transition, and query path for data corruption, duplication, loss, or performance defects:
- Multi-write database operations: are they inside one transaction that obeys the repository's transaction rules (propagation, nested/manual transactions)? What happens if a later step throws?
- Check-then-act races: a value is read, a decision is made, then a write happens. What prevents two concurrent requests from both passing the check (unique constraint, row lock, atomic UPDATE ... WHERE, or nothing)?
- Retries and idempotency: can this handler, webhook, queue consumer, or job run twice for the same input? Find the caller or retry mechanism in the repo. Does a second run insert duplicates, double-count, or fail permanently?
- Side effects (emails, external HTTP/LLM calls, queue publications) executed inside a transaction, while holding a lock, or before commit.
- Queries and loops: N+1 queries inside loops, loading whole tables into memory to count/sum, missing pagination, repeated heavy work on polled endpoints.
- Raw SQL and QueryBuilder: identifier/alias quoting, bound parameters, column types, rounding to integer/decimal column types.
- Personal data (names, national IDs, phones, emails, addresses) sent to external services, model providers, or logs unnecessarily.

For concurrency and retry claims, locate and cite the concurrent or retrying caller (`path:line`).""",
    ),
    "client": Lens(
        "client",
        "clients, UI, and platform parity",
        """Review user-facing clients (web, mobile, desktop shells). Open any applicable client/UI/forms/Expo rule documents from `AGENTS.md` and the touched app's `AGENTS.md` first. Then check:
- Platform parity: when the repository has both web and mobile clients for the same product, does the other client get the same behavior or does the changed contract break it? Search the sibling client for the same procedure, route, screen, or text.
- Platform APIs: browser-only APIs used in native code, native-only calls in web, react-native-web gaps, downloads/sharing/alerts that fail in native shells. Check existing repo helpers.
- Other roles and screens: when adding a status, field, or action for one role, find other screens showing that entity/status (lists, history, details, notifications) and verify they render the new state properly.
- Small screens: actions or info hidden on phones, fixed-width rows/chips/buttons without wrapping that overflow or clip at phone widths.
- Formatting: open helpers for money, taxes, dates, and units to verify values are not formatted or converted twice or in the wrong time zone.
- Forms, errors, and data fetching: validation, unexplained disabled states, swallowed server errors, stale cache/state after mutations, unnecessary polling.""",
    ),
    "tests": Lens(
        "tests",
        "test quality",
        """Review the tests added or modified in this part against the production code they cover. Open any testing rules listed in `AGENTS.md` first.
- Would each test actually fail if the production behavior it covers were broken? Tests that only assert mock return values or pin wrong expectations hide bugs.
- Do expected values follow business rules (zero-decimal currencies, time zones, boundaries) or do they encode a defect?
- Do the tests actually run: are new spec files included in the test command/config, are there `.only` or `.skip`, or invalid fixtures/inputs?
- When repository rules require a specific kind of test (database, integration, e2e), verify it exists.
Do not comment on test style.""",
    ),
    "spec": Lens(
        "spec",
        "specification and requirements compliance",
        """Compare the implementation against the provided specification/contract:
- Missing requirements, acceptance criteria, or edge cases explicitly required by the spec.
- Behavior that contradicts the spec (wrong statuses, wrong permissions, wrong calculations, wrong visibility, wrong defaults).
- Partial implementations where UI, backend, migration, or contract pieces do not connect end to end.
Cite the specific spec requirement and the changed `path:line` where the implementation diverges or omits it.""",
    ),
}


def _render(path: Path, replacements: dict[str, str]) -> str:
    result = path.read_text()
    for key, value in replacements.items():
        result = result.replace("{{" + key + "}}", value)
    return result


SPEC_EXCERPT_CHARS = 2_000


def format_spec_block(spec_text: str | None, *, full: bool = True) -> str:
    if not spec_text:
        return ""
    if full or len(spec_text) <= SPEC_EXCERPT_CHARS:
        return f"# Specification / Contract\n\n<spec>\n{spec_text}\n</spec>"
    excerpt = spec_text[:SPEC_EXCERPT_CHARS].rstrip()
    return (
        "# Specification / Contract (excerpt)\n\n"
        "Only the start of the spec is shown to give intent; the dedicated spec lens checks the full contract. "
        "Do not report spec deviations from this excerpt.\n\n"
        f"<spec>\n{excerpt}\n...\n</spec>"
    )


def _suffix(path: str) -> str:
    return PurePosixPath(path).suffix.lower()


def is_test_path(path: str) -> bool:
    return bool(_TEST_PATTERN.search(path))


def _part_key(path: str) -> str:
    parts = path.split("/")
    if len(parts) > 2 and parts[0] in {"apps", "libs", "packages", "services", "modules", "plugins"}:
        return "/".join(parts[:2])
    return parts[0] if len(parts) > 1 else "(root)"


def split_into_parts(
    changed_files: Sequence[str],
    *,
    file_diffs: dict[str, str] | None = None,
    max_part_files: int = 25,
    max_part_chars: int = DEFAULT_PART_DIFF_MAX_CHARS,
    max_parts: int | None = None,
) -> list[ReviewPart]:
    """Deterministically group changed files by app/library and split oversized groups."""
    groups: dict[str, list[str]] = defaultdict(list)
    for path in changed_files:
        groups[_part_key(path)].append(path)

    diffs = file_diffs or {}
    parts: list[ReviewPart] = []
    for key in sorted(groups):
        bucket = groups[key]
        chunks: list[list[str]] = []
        current: list[str] = []
        current_chars = 0
        for path in bucket:
            size = len(diffs.get(path, ""))
            if current and (len(current) >= max_part_files or (current_chars + size > max_part_chars)):
                chunks.append(current)
                current = [path]
                current_chars = size
            else:
                current.append(path)
                current_chars += size
        if current:
            chunks.append(current)
        if len(chunks) == 1:
            parts.append(ReviewPart(key, tuple(chunks[0])))
        else:
            for index, chunk in enumerate(chunks, start=1):
                parts.append(ReviewPart(f"{key} ({index})", tuple(chunk)))

    if max_parts is not None and max_parts >= 1 and len(parts) > max_parts:
        # Merge smallest groups together so total parts never exceeds max_parts.
        mutable = [[p.name, list(p.files)] for p in parts]
        while len(mutable) > max_parts:
            mutable.sort(key=lambda item: len(item[1]))
            smallest = mutable.pop(0)
            target = mutable[0]
            target[0] = f"{target[0]} + {smallest[0]}"
            target[1].extend(smallest[1])
        parts = [ReviewPart(name, tuple(files)) for name, files in mutable]

    return parts


def lenses_for(
    part: ReviewPart,
    enabled: Sequence[str] = DEFAULT_LENSES,
    *,
    has_spec: bool = False,
) -> list[Lens]:
    paths = list(part.files)
    code = [p for p in paths if _suffix(p) not in _DOC_SUFFIXES]
    if not code:
        wanted = {"rules"}
    else:
        wanted = {"general", "impact", "rules"}
        if any(not is_test_path(p) and _suffix(p) not in _UI_SUFFIXES for p in code):
            wanted.add("data")
        if any(_suffix(p) in _UI_SUFFIXES or _CLIENT_PATH_PATTERN.search(p) for p in code):
            wanted.add("client")
        if any(is_test_path(p) for p in code):
            wanted.add("tests")
    if has_spec:
        wanted.add("spec")
    return [LENSES[name] for name in enabled if name in wanted and name in LENSES]


def _merge_unique(values: Sequence[str]) -> list[str]:
    return list(dict.fromkeys(value for value in values if value))


def _build_lens_prompt(
    context: ReviewContext,
    part: ReviewPart,
    lens: Lens,
    *,
    part_lenses: Sequence[Lens],
    file_diffs: dict[str, str],
) -> str:
    lens_names = {item.name for item in part_lenses}
    reports_missing_tests = lens.name == "tests" or (lens.name == "rules" and "tests" not in lens_names)
    if reports_missing_tests:
        missing_tests_rule = (
            "Report missing tests as at most ONE finding for this part listing every concrete gap, "
            "and only when required by a repository rule or leaving critical changed behavior unverified."
        )
    else:
        missing_tests_rule = "Do not report missing tests or coverage gaps; the dedicated test lens covers them."

    numbered_diff, _ = render_numbered_diff(
        Path(context.root),
        context.diff_args,
        part.files,
        untracked_files=context.untracked_files,
        max_chars=DEFAULT_PART_DIFF_MAX_CHARS,
        file_diffs=file_diffs,
    )
    part_payload = json.dumps(
        {
            "name": part.name,
            "files": list(part.files),
            "total_changed_files": len(context.changed_files),
        },
        ensure_ascii=False,
        indent=2,
    )
    return _render(
        LENS_PROMPT_PATH,
        {
            "LENS_TITLE": lens.title,
            "LENS_INSTRUCTIONS": lens.instructions,
            "REVIEW_CONTEXT": context.prompt_payload(),
            "PART": part_payload,
            "SPEC_BLOCK": format_spec_block(context.spec_text, full=lens.name == "spec"),
            "MISSING_TESTS_RULE": missing_tests_rule,
            "NUMBERED_DIFF": numbered_diff,
        },
    )


def build_ultra_preview(
    context: ReviewContext,
    *,
    max_parts: int | None = None,
    enabled_lenses: Sequence[str] = DEFAULT_LENSES,
) -> str:
    """Preview deterministic parts, lenses, and the first lens prompt without calling a model."""
    file_diffs = collect_file_diffs(
        Path(context.root),
        context.diff_args,
        context.changed_files,
        untracked_files=context.untracked_files,
    )
    reviewable = [p for p in context.changed_files if not is_skipped_file(p, file_diffs.get(p, ""))]
    parts = split_into_parts(reviewable, file_diffs=file_diffs, max_parts=max_parts)
    has_spec = bool(context.spec_text)
    plan_lines = ["# Ultra review plan (deterministic parts x focused lenses)", ""]
    skipped = len(context.changed_files) - len(reviewable)
    if skipped:
        plan_lines.extend([f"- Skipped {skipped} lockfile, binary or generated file(s)", ""])
    first_prompt = ""
    for part in parts:
        active = lenses_for(part, enabled_lenses, has_spec=has_spec)
        plan_lines.append(
            f"- Part `{part.name}` ({len(part.files)} files): {', '.join(lens.name for lens in active)}"
        )
        if not first_prompt and active:
            first_prompt = _build_lens_prompt(
                context, part, active[0], part_lenses=active, file_diffs=file_diffs
            )
    return "\n".join(plan_lines) + "\n\n---\n\n" + first_prompt


def _run_lens_with_retry(
    provider: str,
    *,
    context: ReviewContext,
    part: ReviewPart,
    lens: Lens,
    part_lenses: Sequence[Lens],
    file_diffs: dict[str, str],
    model: str | None,
    effort: str | None,
    timeout: int,
    additional_read_paths: tuple[Path, ...],
    cache_dir: Path | None = None,
) -> tuple[dict[str, Any] | None, list[str], str | None]:
    prompt = _build_lens_prompt(
        context, part, lens, part_lenses=part_lenses, file_diffs=file_diffs
    )
    cache_file: Path | None = None
    if cache_dir is not None:
        key = hashlib.sha256(f"{provider}\0{model}\0{effort}\0{prompt}".encode()).hexdigest()[:24]
        cache_file = cache_dir / f"lens-{key}.json"
        if cache_file.exists():
            review, discarded = normalize_review(json.loads(cache_file.read_text()), context.changed_files)
            return review, discarded, None
    last_error: str | None = None
    for _attempt in (1, 2):
        try:
            raw = run_review_provider(
                provider,
                root=Path(context.root),
                prompt=prompt,
                schema_path=REVIEW_SCHEMA_PATH,
                model=model,
                effort=effort,
                role="review",
                timeout=timeout,
                additional_read_paths=additional_read_paths,
            )
            review, discarded = normalize_review(raw, context.changed_files)
            if cache_file is not None:
                cache_file.parent.mkdir(parents=True, exist_ok=True)
                cache_file.write_text(json.dumps(raw))
            return review, discarded, None
        except LocalReviewerError as exc:
            last_error = str(exc)
    return None, [], f"{lens.name} ({part.name}): {last_error}"


def _dedupe_exact(items: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[tuple[str, int | None, str]] = set()
    result: list[dict[str, Any]] = []
    for item in items:
        key = (item["path"], item.get("line"), item["title"].strip().lower())
        if key in seen:
            continue
        seen.add(key)
        result.append(item)
    return result


def _strip_meta(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "severity": item["severity"],
        "title": item["title"],
        "path": item["path"],
        "line": item["line"],
        "explanation": item["explanation"],
        "recommendation": item["recommendation"],
    }


def _apply_verdicts(
    candidates: list[dict[str, Any]],
    verdicts_raw: Sequence[Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int, int]:
    """Filter candidates using refutation-based verdicts. Returns (blockers, suggestions, refuted, dupes)."""
    by_index: dict[int, dict[str, Any]] = {}
    for entry in verdicts_raw:
        if isinstance(entry, dict) and isinstance(entry.get("index"), int):
            by_index[entry["index"]] = entry

    refuted_count = 0
    duplicate_count = 0
    reported: set[int] = set()
    blockers: list[dict[str, Any]] = []
    suggestions: list[dict[str, Any]] = []

    for index, candidate in enumerate(candidates):
        verdict_entry = by_index.get(index)
        verdict = str(verdict_entry.get("verdict")) if verdict_entry else "missing"

        if verdict == "refuted":
            refuted_count += 1
            continue

        if verdict == "duplicate":
            dup_of = verdict_entry.get("duplicate_of") if verdict_entry else None
            if isinstance(dup_of, int) and 0 <= dup_of < index and dup_of in reported:
                reported.add(index)  # A later duplicate can point at this one.
                duplicate_count += 1
                continue
            # Ignore invalid duplicate_of (e.g., pointing to a refuted finding) so bugs are not lost.

        is_blocker = candidate["_category"] == "blocker"
        if verdict == "unverifiable" and not is_blocker and candidate["severity"] == "P3":
            refuted_count += 1
            continue

        finding = _strip_meta(candidate)
        adjusted = verdict_entry.get("adjusted_severity") if verdict_entry else None
        if adjusted in _SEVERITY_RANK:
            finding["severity"] = adjusted

        reported.add(index)
        if finding["severity"] != "P3":
            blockers.append(finding)
        else:
            suggestions.append(finding)

    return _dedupe_exact(blockers), _dedupe_exact(suggestions), refuted_count, duplicate_count


def _verify_batch(
    provider: str,
    *,
    context: ReviewContext,
    batch: list[dict[str, Any]],
    file_diffs: dict[str, str],
    model: str | None,
    effort: str | None,
    timeout: int,
    additional_read_paths: tuple[Path, ...],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str], int, int, str, list[str], list[str]]:
    ordered = sorted(
        batch,
        key=lambda item: (_SEVERITY_RANK.get(item["severity"], 9), item["path"], item.get("line") or 0),
    )
    cited_paths = sorted({c["path"] for c in ordered})
    verify_diff, _ = render_numbered_diff(
        Path(context.root),
        context.diff_args,
        cited_paths,
        untracked_files=context.untracked_files,
        max_chars=DEFAULT_PART_DIFF_MAX_CHARS,
        file_diffs=file_diffs,
    )
    candidate_payload = [
        {
            "index": idx,
            "category": c["_category"],
            "lens": c["_lens"],
            "part": c["_part"],
            "severity": c["severity"],
            "title": c["title"],
            "path": c["path"],
            "line": c["line"],
            "explanation": c["explanation"],
            "recommendation": c["recommendation"],
        }
        for idx, c in enumerate(ordered)
    ]
    verify_prompt = _render(
        VERIFY_PROMPT_PATH,
        {
            "REVIEW_CONTEXT": context.prompt_payload(),
            "SPEC_BLOCK": format_spec_block(
                context.spec_text, full=any(c["_lens"] == "spec" for c in ordered)
            ),
            "CANDIDATE_FINDINGS": json.dumps(candidate_payload, ensure_ascii=False, indent=2),
            "NUMBERED_DIFF": verify_diff,
        },
    )
    discarded: list[str] = []
    limitations: list[str] = []
    try:
        verify_raw = run_review_provider(
            provider,
            root=Path(context.root),
            prompt=verify_prompt,
            schema_path=VERIFY_SCHEMA_PATH,
            model=model,
            effort=effort,
            role="verify",
            timeout=timeout,
            additional_read_paths=additional_read_paths,
        )
        blockers, suggestions, refuted_count, duplicate_count = _apply_verdicts(
            ordered,
            verify_raw.get("verdicts", []) if isinstance(verify_raw, dict) else [],
        )
        summary = str(verify_raw.get("summary") or "").strip() if isinstance(verify_raw, dict) else ""
        compliance = [
            str(item).strip()
            for item in (verify_raw.get("compliance") or [])
            if str(item).strip()
        ]
        limitations.extend(
            str(item).strip()
            for item in (verify_raw.get("limitations") or [])
            if str(item).strip()
        )
        extra_raw = verify_raw.get("cross_cutting_blockers") or []
        if extra_raw:
            try:
                normalized_extra, extra_discarded = normalize_review(
                    {
                        "summary": "cross-cutting",
                        "blockers": extra_raw,
                        "suggestions": [],
                        "compliance": [],
                        "coverage": {"files_reviewed": [], "limitations": []},
                        "verdict": "request_changes",
                    },
                    context.changed_files,
                )
                discarded.extend(extra_discarded)
                blockers = _dedupe_exact([*blockers, *normalized_extra["blockers"]])
            except LocalReviewerError as exc:
                limitations.append(
                    f"Se omitieron hallazgos cross-cutting malformados del verificador ({exc})."
                )
        return blockers, suggestions, discarded, refuted_count, duplicate_count, summary, compliance, limitations
    except LocalReviewerError as exc:
        limitations.append(
            f"El verificador falló ({exc}); se conservaron los hallazgos candidatos sin filtrar."
        )
        blockers = _dedupe_exact([_strip_meta(c) for c in ordered if c["_category"] == "blocker"])
        suggestions = _dedupe_exact([_strip_meta(c) for c in ordered if c["_category"] == "suggestion"])
        return blockers, suggestions, discarded, 0, 0, "", [], limitations


def run_ultra_review(
    provider: str,
    *,
    context: ReviewContext,
    model: str | None,
    timeout: int,
    max_passes: int = 4,
    effort: str | None = None,
    verify_model: str | None = None,
    verify_effort: str | None = None,
    max_parallel: int = 4,
    verify_batch_size: int = DEFAULT_VERIFY_BATCH_SIZE,
    enabled_lenses: Sequence[str] = DEFAULT_LENSES,
    additional_read_paths: tuple[Path, ...] = (),
    progress: Callable[[str], None] | None = None,
    cache_dir: Path | None = None,
) -> tuple[dict[str, Any], list[str], int]:
    report = progress or (lambda _message: None)
    file_diffs = collect_file_diffs(
        Path(context.root),
        context.diff_args,
        context.changed_files,
        untracked_files=context.untracked_files,
    )
    reviewable = [p for p in context.changed_files if not is_skipped_file(p, file_diffs.get(p, ""))]
    skipped_files = [p for p in context.changed_files if p not in set(reviewable)]
    if skipped_files:
        report(f"skipping {len(skipped_files)} lockfile, binary or generated file(s)")
    parts = split_into_parts(
        reviewable,
        file_diffs=file_diffs,
        max_parts=max_passes if max_passes > 0 else None,
    )
    has_spec = bool(context.spec_text)
    jobs: list[tuple[ReviewPart, Lens, list[Lens]]] = []
    for part in parts:
        active = lenses_for(part, enabled_lenses, has_spec=has_spec)
        for lens in active:
            jobs.append((part, lens, active))

    report(f"running {len(jobs)} focused lens call(s) across {len(parts)} part(s) (parallel={max_parallel})")

    candidates: list[dict[str, Any]] = []
    discarded: list[str] = []
    attested_files: list[str] = []
    lens_limitations: list[str] = []
    lens_compliance: list[str] = []
    failed_lenses: list[str] = []
    summaries: list[str] = []

    worker_count = max(1, min(max_parallel, len(jobs)))
    with ThreadPoolExecutor(max_workers=worker_count) as pool:
        future_map = {
            pool.submit(
                _run_lens_with_retry,
                provider,
                context=context,
                part=part,
                lens=lens,
                part_lenses=part_lenses,
                file_diffs=file_diffs,
                model=model,
                effort=effort,
                timeout=timeout,
                additional_read_paths=additional_read_paths,
                cache_dir=cache_dir,
            ): (part, lens)
            for part, lens, part_lenses in jobs
        }
        for future in as_completed(future_map):
            part, lens = future_map[future]
            review, removed, error = future.result()
            if error:
                failed_lenses.append(error)
                report(f"lens failed: {error}")
                continue
            assert review is not None
            report(
                f"finished {lens.name} on {part.name}: "
                f"{len(review['blockers'])} blocker(s), {len(review['suggestions'])} suggestion(s)"
            )
            discarded.extend(removed)
            attested_files.extend(review["coverage"]["files_reviewed"])
            lens_limitations.extend(review["coverage"]["limitations"])
            lens_compliance.extend(review["compliance"])
            if review["summary"]:
                summaries.append(f"[{part.name}/{lens.name}] {review['summary']}")
            for item in review["blockers"]:
                candidates.append({**item, "_category": "blocker", "_lens": lens.name, "_part": part.name})
            for item in review["suggestions"]:
                candidates.append({**item, "_category": "suggestion", "_lens": lens.name, "_part": part.name})

    if jobs and len(failed_lenses) == len(jobs):
        first = failed_lenses[0].splitlines()[0][:240]
        raise LocalReviewerError(
            f"All {len(failed_lenses)} ultra lens call(s) failed; first error: {first}"
        )

    # Group neighboring parts together so cross-lens duplicates land in the same verifier batch.
    candidates.sort(
        key=lambda item: (_part_key(item["path"]), _SEVERITY_RANK.get(item["severity"], 9), item["path"])
    )

    pass_count = len(jobs)
    refuted_count = 0
    duplicate_count = 0
    verifier_summaries: list[str] = []
    verifier_compliance: list[str] = []
    verifier_limitations: list[str] = []
    blockers: list[dict[str, Any]] = []
    suggestions: list[dict[str, Any]] = []

    if candidates:
        batch_size = max(1, verify_batch_size)
        batches = [candidates[i : i + batch_size] for i in range(0, len(candidates), batch_size)]
        pass_count += len(batches)
        report(
            f"verifying {len(candidates)} candidate finding(s) in {len(batches)} batch(es) with evidence-based verifier"
        )
        verify_workers = max(1, min(max_parallel, len(batches)))
        effective_verify_model = verify_model if verify_model is not None else model
        effective_verify_effort = verify_effort if verify_effort is not None else effort
        with ThreadPoolExecutor(max_workers=verify_workers) as pool:
            batch_futures = [
                pool.submit(
                    _verify_batch,
                    provider,
                    context=context,
                    batch=batch,
                    file_diffs=file_diffs,
                    model=effective_verify_model,
                    effort=effective_verify_effort,
                    timeout=timeout,
                    additional_read_paths=additional_read_paths,
                )
                for batch in batches
            ]
            for future in batch_futures:
                b_blockers, b_suggestions, b_discarded, b_refuted, b_dupes, b_summary, b_comp, b_lims = (
                    future.result()
                )
                blockers.extend(b_blockers)
                suggestions.extend(b_suggestions)
                discarded.extend(b_discarded)
                refuted_count += b_refuted
                duplicate_count += b_dupes
                if b_summary:
                    verifier_summaries.append(b_summary)
                verifier_compliance.extend(b_comp)
                verifier_limitations.extend(b_lims)
        blockers = _dedupe_exact(blockers)
        suggestions = _dedupe_exact(suggestions)
        blockers.sort(key=lambda item: (_SEVERITY_RANK.get(item["severity"], 9), item["path"], item.get("line") or 0))
        suggestions.sort(key=lambda item: (_SEVERITY_RANK.get(item["severity"], 9), item["path"], item.get("line") or 0))

    verifier_summary = " ".join(verifier_summaries) if len(verifier_summaries) == 1 else ""

    changed_set = set(reviewable)
    attested = [path for path in _merge_unique(attested_files) if path in changed_set]
    missing = [path for path in reviewable if path not in set(attested)]

    limitations = list(verifier_limitations or lens_limitations[:5])
    if failed_lenses:
        limitations.append(
            f"Fallaron {len(failed_lenses)} lente(s) durante la revisión profunda: " + "; ".join(failed_lenses[:3])
        )
    if missing:
        limitations.append(f"Los lentes no acreditaron inspección de {len(missing)} archivo(s) modificado(s).")

    if blockers:
        verdict = "request_changes"
    elif failed_lenses or missing:
        verdict = "comment"
    else:
        verdict = "approve"

    summary = verifier_summary or (
        f"Revisión profunda completada sobre {len(parts)} parte(s) y {len(jobs)} lente(s): "
        f"{len(blockers)} blocker(s) y {len(suggestions)} sugerencia(s)."
    )

    compliance = _merge_unique(
        [
            *verifier_compliance,
            *lens_compliance[:5],
            (
                f"Modo ultra profundo: {len(parts)} parte(s), {len(jobs)} lente(s) enfocados en paralelo"
                + (
                    f" y verificador por evidencia ({refuted_count} refutado(s), {duplicate_count} duplicado(s))."
                    if candidates
                    else "."
                )
            ),
        ]
    )

    final_review: dict[str, Any] = {
        "summary": summary,
        "blockers": blockers,
        "suggestions": suggestions,
        "compliance": compliance,
        "coverage": {
            "files_reviewed": attested,
            "limitations": _merge_unique(limitations),
        },
        "verdict": verdict,
    }
    return final_review, discarded, pass_count
