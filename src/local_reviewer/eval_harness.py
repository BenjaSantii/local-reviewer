from __future__ import annotations

import argparse
import json
import sys
import tempfile
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from .context import collect_context
from .errors import LocalReviewerError
from .providers import available_provider, resolve_effort, resolve_model, run_review_provider
from .render import render_markdown
from .schema import normalize_review
from .ultra import DEFAULT_LENSES, run_ultra_review
from .cli import PROMPT_PATH, SCHEMA_PATH, build_prompt

PLUGIN_ROOT = Path(__file__).resolve().parents[2]
JUDGE_PROMPT_PATH = PLUGIN_ROOT / "prompts" / "eval-judge.md"
JUDGE_SCHEMA_PATH = PLUGIN_ROOT / "schemas" / "eval-score.schema.json"


@dataclass(frozen=True)
class GroundTruth:
    bugs: tuple[dict[str, Any], ...]
    decoys: tuple[dict[str, Any], ...]
    known_issues: tuple[dict[str, Any], ...]


def load_ground_truth(path_or_raw: Path | dict[str, Any]) -> GroundTruth:
    """Load local planted-bug truth.json or Martian Code Review Bench golden-comment JSON."""
    raw = json.loads(path_or_raw.read_text(encoding="utf-8")) if isinstance(path_or_raw, Path) else path_or_raw
    if not isinstance(raw, dict):
        raise LocalReviewerError("Ground truth must be a JSON object.")

    # Native / TurboReview-compatible format: {"bugs": [...], "decoys": [...], "non_planted": [...]}
    if "bugs" in raw:
        bugs_list = raw.get("bugs") or []
        bugs: list[dict[str, Any]] = []
        for idx, item in enumerate(bugs_list, start=1):
            if not isinstance(item, dict):
                continue
            categories = item.get("categories")
            if not categories:
                single = item.get("category") or item.get("tag") or "general"
                categories = [single] if isinstance(single, str) else list(single)
            bugs.append(
                {
                    "id": str(item.get("id") or f"B{idx:02}"),
                    "file": str(item.get("file") or item.get("path") or ""),
                    "lines": item.get("lines") or item.get("line"),
                    "categories": [str(c) for c in categories if str(c).strip()] or ["general"],
                    "description": str(item.get("description") or item.get("comment") or "").strip(),
                    "expected_comment": str(item.get("expected_comment") or "").strip(),
                }
            )
        decoys = tuple(
            {
                "id": str(item.get("id") or f"D{idx:02}"),
                "file": str(item.get("file") or item.get("path") or ""),
                "lines": item.get("lines") or item.get("line"),
                "description": str(item.get("description") or "").strip(),
            }
            for idx, item in enumerate(raw.get("decoys") or [], start=1)
            if isinstance(item, dict)
        )
        known_raw = raw.get("known_issues") or raw.get("non_planted") or []
        known = tuple(item for item in known_raw if isinstance(item, (dict, str)))
        return GroundTruth(bugs=tuple(bugs), decoys=decoys, known_issues=known)

    # Martian Code Review Bench format: {"golden_comments": [...]} or {"comments": [...]}
    golden = raw.get("golden_comments")
    if golden is None and isinstance(raw.get("comments"), list):
        golden = raw["comments"]
    if isinstance(golden, list):
        bugs = []
        for idx, item in enumerate(golden, start=1):
            if not isinstance(item, dict):
                continue
            tags = item.get("tags") or item.get("categories") or []
            if isinstance(tags, str):
                tags = [tags]
            if not tags:
                tags = [str(item.get("category") or item.get("severity") or "general")]
            bugs.append(
                {
                    "id": str(item.get("id") or f"M{idx:02}"),
                    "file": str(item.get("file") or item.get("path") or ""),
                    "lines": item.get("lines") or item.get("line"),
                    "categories": [str(t) for t in tags if str(t).strip()] or ["general"],
                    "description": str(
                        item.get("comment") or item.get("body") or item.get("description") or ""
                    ).strip(),
                    "expected_comment": "",
                }
            )
        return GroundTruth(bugs=tuple(bugs), decoys=(), known_issues=())

    raise LocalReviewerError(
        "Unrecognized ground truth format: expected 'bugs' (local format) or 'golden_comments' (Martian format)."
    )


def extract_review_comments(review_payload: dict[str, Any], *, include_suggestions: bool = True) -> list[dict[str, Any]]:
    """Extract normalized review findings from local-reviewer JSON or TurboReview result.json."""
    # Support both {"review": {"blockers": ...}} (local-reviewer --format json) and direct review dict
    review_obj = review_payload.get("review") if isinstance(review_payload.get("review"), dict) else review_payload
    if isinstance(review_obj.get("blockers"), list):
        items: list[tuple[str, dict[str, Any]]] = [("blocker", b) for b in review_obj["blockers"]]
        if include_suggestions and isinstance(review_obj.get("suggestions"), list):
            items.extend(("suggestion", s) for s in review_obj["suggestions"])
        comments = []
        for idx, (category, item) in enumerate(items, start=1):
            comments.append(
                {
                    "id": f"C{idx:02}",
                    "category": category,
                    "severity": item.get("severity", ""),
                    "path": item.get("path", ""),
                    "line": item.get("line"),
                    "title": item.get("title", ""),
                    "body": f"{item.get('explanation', '')} Recomendación: {item.get('recommendation', '')}".strip(),
                }
            )
        return comments

    # Also accept TurboReview / Mira format: {"result": {"comments": [...]}} or {"comments": [...]}
    result_obj = review_payload.get("result") if isinstance(review_payload.get("result"), dict) else review_payload
    if isinstance(result_obj.get("comments"), list):
        return [
            {
                "id": f"C{idx:02}",
                "category": c.get("category", "comment"),
                "severity": c.get("severity", ""),
                "path": c.get("path", ""),
                "line": c.get("line"),
                "title": c.get("title", ""),
                "body": c.get("body", ""),
            }
            for idx, c in enumerate(result_obj["comments"], start=1)
        ]

    raise LocalReviewerError("Unrecognized review JSON format.")


def build_judge_prompt(truth: GroundTruth, comments: Sequence[dict[str, Any]]) -> str:
    bugs_payload = [
        {
            "id": b["id"],
            "file": b["file"],
            "lines": b["lines"],
            "categories": b["categories"],
            "description": b["description"],
            "expected_comment": b["expected_comment"],
        }
        for b in truth.bugs
    ]
    return (
        JUDGE_PROMPT_PATH.read_text(encoding="utf-8")
        .replace("{{BUGS}}", json.dumps(bugs_payload, ensure_ascii=False, indent=2))
        .replace("{{DECOYS}}", json.dumps(list(truth.decoys), ensure_ascii=False, indent=2))
        .replace("{{KNOWN_ISSUES}}", json.dumps(list(truth.known_issues), ensure_ascii=False, indent=2))
        .replace("{{COMMENTS}}", json.dumps(list(comments), ensure_ascii=False, indent=2))
    )


def compute_score(truth: GroundTruth, comments: Sequence[dict[str, Any]], judge_verdicts: Sequence[dict[str, Any]]) -> dict[str, Any]:
    by_id = {str(v.get("id")): v for v in judge_verdicts if isinstance(v, dict)}
    verdicts = [
        by_id.get(
            c["id"],
            {"id": c["id"], "match": "other", "valid": False, "why": "missing judge verdict"},
        )
        for c in comments
    ]

    bug_ids = {b["id"] for b in truth.bugs}
    decoy_ids = {d["id"] for d in truth.decoys}

    found_ids = sorted({str(v["match"]) for v in verdicts if str(v["match"]) in bug_ids})
    missed_ids = sorted(bug_ids - set(found_ids))
    decoys_hit = sorted({str(v["match"]) for v in verdicts if str(v["match"]) in decoy_ids})

    useful_comments = sum(
        1
        for v in verdicts
        if str(v["match"]) in bug_ids
        or str(v["match"]) == "known"
        or (str(v["match"]) == "other" and v.get("valid") is True)
    )
    false_positives = sum(
        1
        for v in verdicts
        if str(v["match"]) in decoy_ids
        or (str(v["match"]) == "other" and v.get("valid") is not True)
    )

    total_bugs = len(truth.bugs)
    total_comments = len(comments)
    recall = round(len(found_ids) / total_bugs, 4) if total_bugs else 1.0
    precision = round(useful_comments / total_comments, 4) if total_comments else 1.0
    f1 = round((2 * precision * recall) / (precision + recall), 4) if (precision + recall) > 0 else 0.0

    cat_totals: dict[str, int] = defaultdict(int)
    cat_found: dict[str, int] = defaultdict(int)
    found_set = set(found_ids)
    for bug in truth.bugs:
        primary = bug["categories"][0] if bug["categories"] else "general"
        cat_totals[primary] += 1
        if bug["id"] in found_set:
            cat_found[primary] += 1

    by_category = {
        cat: {
            "found": cat_found[cat],
            "total": cat_totals[cat],
            "recall": round(cat_found[cat] / cat_totals[cat], 4) if cat_totals[cat] else 1.0,
        }
        for cat in sorted(cat_totals)
    }

    return {
        "bugs_found": len(found_ids),
        "bugs_total": total_bugs,
        "recall": recall,
        "precision": precision,
        "f1": f1,
        "comments_total": total_comments,
        "useful_comments": useful_comments,
        "false_positives": false_positives,
        "decoys_hit": decoys_hit,
        "found_bug_ids": found_ids,
        "missed_bug_ids": missed_ids,
        "by_category": by_category,
        "verdicts": verdicts,
    }


def score_review(
    truth: GroundTruth,
    review_payload: dict[str, Any],
    *,
    judge_provider: str,
    judge_model: str | None = None,
    judge_effort: str | None = "medium",
    timeout: int = 600,
    include_suggestions: bool = True,
) -> dict[str, Any]:
    comments = extract_review_comments(review_payload, include_suggestions=include_suggestions)
    if not comments:
        return compute_score(truth, comments, [])

    prompt = build_judge_prompt(truth, comments)
    with tempfile.TemporaryDirectory(prefix="local-reviewer-judge-") as tmp:
        raw = run_review_provider(
            judge_provider,
            root=Path(tmp),
            prompt=prompt,
            schema_path=JUDGE_SCHEMA_PATH,
            model=judge_model,
            effort=judge_effort,
            role="verify",
            timeout=timeout,
        )
    verdicts = raw.get("comments") if isinstance(raw, dict) and isinstance(raw.get("comments"), list) else []
    return compute_score(truth, comments, verdicts)


def aggregate_scores(case_scores: Sequence[tuple[str, dict[str, Any]]]) -> dict[str, Any]:
    bugs_found = sum(s["bugs_found"] for _, s in case_scores)
    bugs_total = sum(s["bugs_total"] for _, s in case_scores)
    comments_total = sum(s["comments_total"] for _, s in case_scores)
    useful_comments = sum(s["useful_comments"] for _, s in case_scores)
    false_positives = sum(s["false_positives"] for _, s in case_scores)
    decoys_hit = sum(len(s["decoys_hit"]) for _, s in case_scores)

    recall = round(bugs_found / bugs_total, 4) if bugs_total else 1.0
    precision = round(useful_comments / comments_total, 4) if comments_total else 1.0
    f1 = round((2 * precision * recall) / (precision + recall), 4) if (precision + recall) > 0 else 0.0

    cat_found: dict[str, int] = defaultdict(int)
    cat_total: dict[str, int] = defaultdict(int)
    for _, score in case_scores:
        for cat, stats in score.get("by_category", {}).items():
            cat_found[cat] += int(stats["found"])
            cat_total[cat] += int(stats["total"])

    by_category = {
        cat: {
            "found": cat_found[cat],
            "total": cat_total[cat],
            "recall": round(cat_found[cat] / cat_total[cat], 4) if cat_total[cat] else 1.0,
        }
        for cat in sorted(cat_total)
    }

    return {
        "cases": len(case_scores),
        "bugs_found": bugs_found,
        "bugs_total": bugs_total,
        "recall": recall,
        "precision": precision,
        "f1": f1,
        "comments_total": comments_total,
        "useful_comments": useful_comments,
        "false_positives": false_positives,
        "decoys_hit": decoys_hit,
        "by_category": by_category,
        "per_case": {name: score for name, score in case_scores},
    }


def format_summary_markdown(summary: dict[str, Any]) -> str:
    lines = [
        "# Local Reviewer Eval Summary",
        "",
        f"- **Recall:** {summary['bugs_found']}/{summary['bugs_total']} ({summary['recall'] * 100:.1f}%)",
        f"- **Precision:** {summary['useful_comments']}/{summary['comments_total']} ({summary['precision'] * 100:.1f}%)",
        f"- **F1:** {summary['f1'] * 100:.1f}",
        f"- **False positives:** {summary['false_positives']} (decoys hit: {summary['decoys_hit']})",
        "",
    ]
    if summary.get("by_category"):
        lines.extend(["## Recall by category", "", "| Category | Found | Total | Recall |", "| --- | ---: | ---: | ---: |"])
        for cat, stats in summary["by_category"].items():
            lines.append(f"| `{cat}` | {stats['found']} | {stats['total']} | {stats['recall'] * 100:.1f}% |")
        lines.append("")
    if summary.get("per_case"):
        lines.extend(["## Per case", "", "| Case | Bugs | Recall | FP | Missed |", "| --- | ---: | ---: | ---: | --- |"])
        for name, score in summary["per_case"].items():
            missed = ", ".join(score["missed_bug_ids"]) or "-"
            lines.append(
                f"| `{name}` | {score['bugs_found']}/{score['bugs_total']} | "
                f"{score['recall'] * 100:.1f}% | {score['false_positives']} | {missed} |"
            )
        lines.append("")
    return "\n".join(lines)


def run_single_case(
    *,
    repo: Path,
    base: str | None,
    head: str,
    truth_source: Path | dict[str, Any],
    out_dir: Path,
    provider: str,
    mode: str,
    model: str | None,
    effort: str | None,
    verify_model: str | None,
    verify_effort: str | None,
    judge_provider: str,
    judge_model: str | None,
    judge_effort: str | None,
    spec: Path | None = None,
    max_passes: int = 4,
    max_parallel: int = 4,
    timeout: int = 1500,
    include_suggestions: bool = True,
) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    context = collect_context(
        repo,
        base=base,
        head=head,
        auto_pull_request=False,
        spec=spec,
    )
    resolved_model = resolve_model(provider, model, role="review")
    resolved_verify_model = resolve_model(
        provider,
        verify_model if verify_model is not None else model,
        role="verify",
    )
    resolved_effort = resolve_effort(provider, effort, role="review")

    if mode == "ultra":
        review, discarded, pass_count = run_ultra_review(
            provider,
            context=context,
            model=model,
            effort=effort,
            verify_model=verify_model,
            verify_effort=verify_effort,
            timeout=timeout,
            max_passes=max_passes,
            max_parallel=max_parallel,
            enabled_lenses=DEFAULT_LENSES,
            progress=lambda msg: print(f"eval: {msg}", file=sys.stderr),
        )
    else:
        prompt = build_prompt(context)
        raw = run_review_provider(
            provider,
            root=Path(context.root),
            prompt=prompt,
            schema_path=SCHEMA_PATH,
            model=model,
            effort=effort,
            role="review",
            timeout=timeout,
        )
        review, discarded = normalize_review(raw, context.changed_files)
        pass_count = 1

    review_payload = {
        "provider": provider,
        "mode": mode,
        "model": resolved_model,
        "verify_model": resolved_verify_model if mode == "ultra" else None,
        "effort": resolved_effort,
        "context": json.loads(context.prompt_payload()),
        "review": review,
        "discarded_findings": discarded,
    }
    markdown = render_markdown(
        review,
        context,
        provider=provider,
        mode=mode,
        pass_count=pass_count,
        discarded=discarded,
        model=resolved_model,
        verify_model=resolved_verify_model if mode == "ultra" else None,
        effort=resolved_effort,
    )
    (out_dir / "review.json").write_text(json.dumps(review_payload, ensure_ascii=False, indent=2) + "\n")
    (out_dir / "review.md").write_text(markdown)

    truth = load_ground_truth(truth_source)
    score = score_review(
        truth,
        review_payload,
        judge_provider=judge_provider,
        judge_model=judge_model,
        judge_effort=judge_effort,
        timeout=min(timeout, 600),
        include_suggestions=include_suggestions,
    )
    (out_dir / "score.json").write_text(json.dumps(score, ensure_ascii=False, indent=2) + "\n")
    return score


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="local-reviewer-eval",
        description="Run and score local-reviewer against local planted-bug ground truth or Martian benchmark PRs.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def add_review_flags(p: argparse.ArgumentParser) -> None:
        p.add_argument("--provider", choices=("auto", "claude", "codex", "gemini"), default="auto")
        p.add_argument("--mode", choices=("ultra", "standard"), default="ultra")
        p.add_argument("--model", help="Override review/lens model.")
        p.add_argument("--effort", choices=("low", "medium", "high", "xhigh", "max"))
        p.add_argument("--verify-model", help="Override ultra verifier model.")
        p.add_argument("--verify-effort", choices=("low", "medium", "high", "xhigh", "max"))
        p.add_argument("--ultra-passes", type=int, default=4)
        p.add_argument("--max-parallel", type=int, default=4)
        p.add_argument("--timeout", type=int, default=1500)

    def add_judge_flags(p: argparse.ArgumentParser) -> None:
        p.add_argument("--judge-provider", choices=("auto", "claude", "codex", "gemini"), default="auto")
        p.add_argument("--judge-model", help="Override judge model.")
        p.add_argument("--judge-effort", choices=("low", "medium", "high", "xhigh", "max"), default="medium")
        p.add_argument("--blockers-only", action="store_true", help="Score only blockers, ignoring suggestions.")

    run_cmd = sub.add_parser("run", help="Run local-reviewer on a git range and score it against truth.json.")
    run_cmd.add_argument("--repo", type=Path, required=True)
    run_cmd.add_argument("--base", required=True)
    run_cmd.add_argument("--head", default="HEAD")
    run_cmd.add_argument("--truth", type=Path, required=True)
    run_cmd.add_argument("--spec", type=Path)
    run_cmd.add_argument("--out", type=Path, required=True)
    add_review_flags(run_cmd)
    add_judge_flags(run_cmd)

    score_cmd = sub.add_parser("score", help="Score an existing review.json against truth.json without re-running review.")
    score_cmd.add_argument("--truth", type=Path, required=True)
    score_cmd.add_argument("--review", type=Path, required=True)
    score_cmd.add_argument("--out", type=Path, help="Optional path to write score.json.")
    add_judge_flags(score_cmd)

    suite_cmd = sub.add_parser("suite", help="Run a multi-case eval suite JSON and aggregate recall/precision/F1.")
    suite_cmd.add_argument("--suite", type=Path, required=True)
    suite_cmd.add_argument("--out", type=Path, required=True)
    add_review_flags(suite_cmd)
    add_judge_flags(suite_cmd)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        judge_provider = available_provider(args.judge_provider)
        include_suggestions = not args.blockers_only

        if args.command == "score":
            truth = load_ground_truth(args.truth)
            review_payload = json.loads(args.review.read_text(encoding="utf-8"))
            score = score_review(
                truth,
                review_payload,
                judge_provider=judge_provider,
                judge_model=args.judge_model,
                judge_effort=args.judge_effort,
                include_suggestions=include_suggestions,
            )
            if args.out:
                args.out.parent.mkdir(parents=True, exist_ok=True)
                args.out.write_text(json.dumps(score, ensure_ascii=False, indent=2) + "\n")
            summary = aggregate_scores([(args.review.stem, score)])
            sys.stdout.write(format_summary_markdown(summary))
            return 0

        provider = available_provider(args.provider)

        if args.command == "run":
            score = run_single_case(
                repo=args.repo,
                base=args.base,
                head=args.head,
                truth_source=args.truth,
                out_dir=args.out,
                provider=provider,
                mode=args.mode,
                model=args.model,
                effort=args.effort,
                verify_model=args.verify_model,
                verify_effort=args.verify_effort,
                judge_provider=judge_provider,
                judge_model=args.judge_model,
                judge_effort=args.judge_effort,
                spec=args.spec,
                max_passes=args.ultra_passes,
                max_parallel=args.max_parallel,
                timeout=args.timeout,
                include_suggestions=include_suggestions,
            )
            summary = aggregate_scores([(args.out.name, score)])
            sys.stdout.write(format_summary_markdown(summary))
            return 0

        if args.command == "suite":
            suite_path = args.suite.expanduser().resolve()
            suite_raw = json.loads(suite_path.read_text(encoding="utf-8"))
            cases = suite_raw.get("cases") if isinstance(suite_raw, dict) else None
            if not isinstance(cases, list) or not cases:
                raise LocalReviewerError("Suite JSON must contain a non-empty 'cases' list.")
            out_root = args.out.expanduser().resolve()
            out_root.mkdir(parents=True, exist_ok=True)
            results: list[tuple[str, dict[str, Any]]] = []
            for idx, item in enumerate(cases, start=1):
                case_id = str(item.get("id") or f"case-{idx:02}")
                repo = Path(str(item["repo"])).expanduser()
                if not repo.is_absolute():
                    repo = (suite_path.parent / repo).resolve()
                spec_val = item.get("spec")
                spec_path = None
                if spec_val:
                    spec_path = Path(str(spec_val)).expanduser()
                    if not spec_path.is_absolute():
                        spec_path = (suite_path.parent / spec_path).resolve()
                truth_entry = item["truth"]
                truth_source: Path | dict[str, Any]
                if isinstance(truth_entry, dict):
                    truth_source = truth_entry
                else:
                    truth_path = Path(str(truth_entry)).expanduser()
                    if not truth_path.is_absolute():
                        truth_path = (suite_path.parent / truth_path).resolve()
                    truth_source = truth_path

                print(f"eval: running suite case {idx}/{len(cases)}: {case_id}", file=sys.stderr)
                score = run_single_case(
                    repo=repo,
                    base=str(item["base"]),
                    head=str(item.get("head", "HEAD")),
                    truth_source=truth_source,
                    out_dir=out_root / case_id,
                    provider=provider,
                    mode=args.mode,
                    model=args.model,
                    effort=args.effort,
                    verify_model=args.verify_model,
                    verify_effort=args.verify_effort,
                    judge_provider=judge_provider,
                    judge_model=args.judge_model,
                    judge_effort=args.judge_effort,
                    spec=spec_path,
                    max_passes=args.ultra_passes,
                    max_parallel=args.max_parallel,
                    timeout=args.timeout,
                    include_suggestions=include_suggestions,
                )
                results.append((case_id, score))

            summary = aggregate_scores(results)
            (out_root / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
            md = format_summary_markdown(summary)
            (out_root / "summary.md").write_text(md)
            sys.stdout.write(md)
            return 0

        raise LocalReviewerError(f"Unsupported command: {args.command}")
    except LocalReviewerError as exc:
        print(f"local-reviewer-eval: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
