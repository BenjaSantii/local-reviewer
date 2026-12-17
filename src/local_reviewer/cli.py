from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import __version__
from .context import ReviewContext, collect_context
from .diff import render_numbered_diff
from .errors import LocalReviewerError
from .github import publish_comment
from .providers import available_provider, resolve_effort, resolve_model, run_review_provider
from .render import render_markdown
from .schema import normalize_review
from .ultra import DEFAULT_LENSES, LENSES, build_ultra_preview, format_spec_block, run_ultra_review

PLUGIN_ROOT = Path(__file__).resolve().parents[2]
PROMPT_PATH = PLUGIN_ROOT / "prompts" / "technical-review.md"
SCHEMA_PATH = PLUGIN_ROOT / "schemas" / "review.schema.json"


def positive_int(value: str) -> int:
    parsed = int(value)
    if parsed < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return parsed


def _parse_lenses(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return DEFAULT_LENSES
    selected = tuple(item.strip().lower() for item in raw.split(",") if item.strip())
    if not selected:
        raise LocalReviewerError("--lenses must name at least one lens.")
    unknown = [name for name in selected if name not in LENSES]
    if unknown:
        valid = ", ".join(sorted(LENSES))
        raise LocalReviewerError(f"Unknown lens(es): {', '.join(unknown)}. Valid lenses: {valid}.")
    return selected


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(
        prog="local-reviewer",
        description="Run a read-only deep code review with Claude Code (default: claude-opus-5-5), Codex, or Gemini CLI.",
    )
    result.add_argument("--version", action="version", version=__version__)
    result.add_argument("--repo", type=Path, default=Path.cwd(), help="Repository checkout to review.")
    result.add_argument(
        "--provider",
        choices=("auto", "claude", "codex", "gemini"),
        default="auto",
        help="Review provider (default: auto, prefers claude -> codex -> gemini).",
    )
    result.add_argument(
        "--mode",
        choices=("standard", "ultra"),
        default="ultra",
        help="Review mode: ultra (default, parallel focused lenses + verifier) or standard (fast single pass).",
    )
    result.add_argument(
        "--ultra-passes",
        type=positive_int,
        default=4,
        help="Maximum app/domain file parts in ultra mode (default: 4, maximum: 8).",
    )
    result.add_argument(
        "--max-parallel",
        type=positive_int,
        default=4,
        help="Maximum concurrent lens calls in ultra mode (default: 4).",
    )
    result.add_argument(
        "--lenses",
        help="Comma-separated lenses for ultra mode (default: all applicable from general,impact,rules,data,client,tests,spec).",
    )
    result.add_argument(
        "--model",
        help="Model override (defaults: claude=claude-opus-5-5, codex=gpt-6.1-terra, gemini=gemini-4-neon-high via agy).",
    )
    result.add_argument(
        "--effort",
        choices=("low", "medium", "high", "xhigh", "max"),
        help="Reasoning effort override (default: high).",
    )
    result.add_argument(
        "--verify-model",
        help="Verifier model override in ultra mode (defaults: claude=claude-opus-5-5, codex=gpt-6.1-sol, gemini=gemini-4-neon-high via agy).",
    )
    result.add_argument(
        "--verify-effort",
        choices=("low", "medium", "high", "xhigh", "max"),
        help="Verifier reasoning effort override in ultra mode (default: high).",
    )
    result.add_argument("--base", help="Comparison branch or ref for a local branch review.")
    result.add_argument("--head", default="HEAD", help="Head ref for a local branch review.")
    result.add_argument("--pr", type=int, help="GitHub pull request number. Defaults to the current branch PR.")
    result.add_argument("--no-auto-pr", action="store_true", help="Do not auto-detect the current branch PR.")
    result.add_argument("--uncommitted", action="store_true", help="Review tracked and untracked working-tree changes.")
    result.add_argument("--memory", type=Path, help="Optional operational-memory directory available to the reviewer.")
    result.add_argument("--spec", type=Path, help="Optional specification or Linear contract markdown file.")
    result.add_argument("--cache-dir", type=Path, help="Ultra mode: save each finished lens here and reuse it on a rerun with the same diff.")
    result.add_argument("--timeout", type=positive_int, default=1500, help="Provider timeout in seconds (default: 1500).")
    result.add_argument("--format", choices=("markdown", "json"), default="markdown")
    result.add_argument("--save", type=Path, help="Also save the rendered result to this path.")
    result.add_argument("--show-prompt", action="store_true", help="Print the assembled prompt without invoking a provider.")
    result.add_argument("--publish", action="store_true", help="Create or update an idempotent GitHub PR comment.")
    return result


def build_prompt(context: ReviewContext) -> str:
    numbered_diff, _ = render_numbered_diff(
        Path(context.root),
        context.diff_args,
        context.changed_files,
        untracked_files=context.untracked_files,
    )
    return (
        PROMPT_PATH.read_text()
        .replace("{{REVIEW_CONTEXT}}", context.prompt_payload())
        .replace("{{SPEC_BLOCK}}", format_spec_block(context.spec_text))
        .replace("{{NUMBERED_DIFF}}", numbered_diff)
    )


def _json_output(
    review: dict[str, object],
    context: ReviewContext,
    *,
    provider: str,
    mode: str,
    model: str,
    verify_model: str | None,
    effort: str,
    discarded: list[str],
) -> str:
    payload: dict[str, object] = {
        "provider": provider,
        "mode": mode,
        "model": model,
        "effort": effort,
        "context": json.loads(context.prompt_payload()),
        "review": review,
        "discarded_findings": discarded,
    }
    if verify_model and verify_model != model:
        payload["verify_model"] = verify_model
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        context = collect_context(
            args.repo,
            base=args.base,
            head=args.head,
            pull_request=args.pr,
            auto_pull_request=not args.no_auto_pr,
            uncommitted=args.uncommitted,
            memory=args.memory,
            spec=args.spec,
        )
        if args.ultra_passes > 8:
            raise LocalReviewerError("--ultra-passes cannot exceed 8.")
        lenses = _parse_lenses(args.lenses)
        prompt = (
            build_ultra_preview(context, max_parts=args.ultra_passes, enabled_lenses=lenses)
            if args.mode == "ultra"
            else build_prompt(context)
        )
        if args.show_prompt:
            sys.stdout.write(prompt)
            return 0
        provider = available_provider(args.provider)
        resolved_model = resolve_model(provider, args.model, role="review")
        resolved_verify_model = resolve_model(
            provider,
            args.verify_model if args.verify_model is not None else args.model,
            role="verify",
        )
        resolved_effort = resolve_effort(provider, args.effort, role="review")
        additional_paths = (Path(context.memory_path),) if context.memory_path else ()
        if args.mode == "ultra":
            review, discarded, pass_count = run_ultra_review(
                provider,
                context=context,
                model=args.model,
                effort=args.effort,
                verify_model=args.verify_model,
                verify_effort=args.verify_effort,
                timeout=args.timeout,
                max_passes=args.ultra_passes,
                max_parallel=args.max_parallel,
                enabled_lenses=lenses,
                additional_read_paths=additional_paths,
                progress=lambda message: print(f"local-reviewer: {message}", file=sys.stderr),
                cache_dir=args.cache_dir,
            )
        else:
            raw = run_review_provider(
                provider,
                root=Path(context.root),
                prompt=prompt,
                schema_path=SCHEMA_PATH,
                model=args.model,
                effort=args.effort,
                role="review",
                timeout=args.timeout,
                additional_read_paths=additional_paths,
            )
            review, discarded = normalize_review(raw, context.changed_files)
            pass_count = 1
        markdown = render_markdown(
            review,
            context,
            provider=provider,
            mode=args.mode,
            pass_count=pass_count,
            discarded=discarded,
            model=resolved_model,
            verify_model=resolved_verify_model if args.mode == "ultra" else None,
            effort=resolved_effort,
        )
        output = (
            _json_output(
                review,
                context,
                provider=provider,
                mode=args.mode,
                model=resolved_model,
                verify_model=resolved_verify_model if args.mode == "ultra" else None,
                effort=resolved_effort,
                discarded=discarded,
            )
            if args.format == "json"
            else markdown
        )
        if args.save:
            args.save.expanduser().resolve().write_text(output)
        sys.stdout.write(output)
        if args.publish:
            url = publish_comment(context, markdown, provider=provider)
            print(f"Published: {url}", file=sys.stderr)
        return 0
    except LocalReviewerError as exc:
        print(f"local-reviewer: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
