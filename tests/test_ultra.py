from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from local_reviewer.cli import parser as cli_parser
from local_reviewer.context import ReviewContext
from local_reviewer.errors import LocalReviewerError
from local_reviewer.ultra import (
    LENSES,
    ReviewPart,
    _apply_verdicts,
    _build_lens_prompt,
    lenses_for,
    run_ultra_review,
    split_into_parts,
)


def context(*, changed_files=("apps/api/service.ts", "apps/web/page.tsx", "apps/api/service.spec.ts"), spec_text=None) -> ReviewContext:
    return ReviewContext(
        repository="repo",
        root="/tmp/nonexistent-repo-for-unit-test",
        target_kind="pull_request",
        base_ref="origin/main",
        base_sha="base",
        head_ref="feature",
        head_sha="head",
        branch="feature",
        merge_base="base",
        title="Critical change",
        description="",
        pull_request=1,
        pull_request_url="https://example.test/pull/1",
        author="reviewer",
        changed_files=changed_files,
        diff_stat="3 files changed",
        commit_summary="change",
        memory_path=None,
        spec_text=spec_text,
    )


def review(files, *, blockers=None, suggestions=None, verdict="approve"):
    return {
        "summary": "reviewed",
        "blockers": blockers or [],
        "suggestions": suggestions or [],
        "compliance": [],
        "coverage": {"files_reviewed": files, "limitations": []},
        "verdict": verdict,
    }


class UltraTests(unittest.TestCase):
    def test_split_into_parts_groups_by_app_and_honors_max_parts(self):
        files = (
            "apps/shops-backend/src/order.ts",
            "apps/shops-backend/src/order.spec.ts",
            "apps/shops-app/src/page.tsx",
            "libs/shared/src/types.ts",
        )
        parts = split_into_parts(files)
        self.assertEqual([p.name for p in parts], ["apps/shops-app", "apps/shops-backend", "libs/shared"])

        capped = split_into_parts(files, max_parts=2)
        self.assertEqual(len(capped), 2)
        assigned = [path for part in capped for path in part.files]
        self.assertCountEqual(assigned, files)

    def test_lenses_for_selects_domain_appropriate_lenses(self):
        backend = ReviewPart("apps/api", ("apps/api/order.ts", "apps/api/order.spec.ts"))
        self.assertEqual(
            [lens.name for lens in lenses_for(backend)],
            ["general", "impact", "rules", "data", "tests"],
        )

        ui_only = ReviewPart("apps/web", ("apps/web/card.tsx",))
        self.assertEqual(
            [lens.name for lens in lenses_for(ui_only, has_spec=True)],
            ["general", "impact", "rules", "client", "spec"],
        )

        docs_only = ReviewPart("docs", ("docs/guide.md",))
        self.assertEqual([lens.name for lens in lenses_for(docs_only)], ["rules"])

        root_tests = ReviewPart("tests", ("tests/test_ultra.py",))
        self.assertEqual(
            [lens.name for lens in lenses_for(root_tests)],
            ["general", "impact", "rules", "tests"],
        )

    def test_ultra_runs_lenses_in_parallel_and_filters_only_refuted_or_valid_duplicates(self):
        p1_confirmed = {
            "severity": "P1",
            "title": "Race condition in stock reserve",
            "path": "apps/api/service.ts",
            "line": 42,
            "explanation": "Check-then-act without lock.",
            "recommendation": "Use atomic UPDATE ... WHERE.",
        }
        p1_duplicate = {
            "severity": "P2",
            "title": "Duplicate stock race",
            "path": "apps/api/service.ts",
            "line": 44,
            "explanation": "Same missing lock.",
            "recommendation": "Lock row.",
        }
        p2_refuted = {
            "severity": "P2",
            "title": "Missing null guard",
            "path": "apps/api/service.ts",
            "line": 10,
            "explanation": "Could be null.",
            "recommendation": "Check null.",
        }
        p1_unverifiable = {
            "severity": "P1",
            "title": "Possible webhook retry duplication",
            "path": "apps/api/service.ts",
            "line": 88,
            "explanation": "No idempotency key on handler.",
            "recommendation": "Add unique key.",
        }

        calls: list[tuple[str, str]] = []

        def fake_provider(provider, *, root, prompt, schema_path, model, timeout, effort=None, role="review", additional_read_paths=()):
            calls.append((role, schema_path.name))
            if role == "verify":
                return {
                    "summary": "Se confirmaron dos problemas reales de concurrencia e idempotencia.",
                    "verdicts": [
                        {"index": 0, "verdict": "confirmed", "duplicate_of": None, "adjusted_severity": None, "evidence": "apps/api/service.ts:42"},
                        {"index": 1, "verdict": "unverifiable", "duplicate_of": None, "adjusted_severity": None, "evidence": "caller externo no presente"},
                        {"index": 2, "verdict": "duplicate", "duplicate_of": 0, "adjusted_severity": None, "evidence": "misma causa que 0"},
                        {"index": 3, "verdict": "refuted", "duplicate_of": None, "adjusted_severity": None, "evidence": "guard en DTO línea 5"},
                    ],
                    "cross_cutting_blockers": [],
                    "compliance": ["Reglas verificadas."],
                    "limitations": [],
                }
            if "data integrity" in prompt:
                return review(["apps/api/service.ts"], blockers=[p1_confirmed, p1_unverifiable], verdict="request_changes")
            if "logic and refactor" in prompt:
                return review(["apps/api/service.ts"], blockers=[p1_duplicate, p2_refuted], verdict="request_changes")
            return review(["apps/api/service.ts"])

        ctx = context(changed_files=("apps/api/service.ts",))
        with patch("local_reviewer.ultra.run_review_provider", side_effect=fake_provider):
            result, discarded, pass_count = run_ultra_review(
                "claude",
                context=ctx,
                model=None,
                timeout=10,
                max_passes=4,
                max_parallel=4,
                additional_read_paths=(Path("/tmp/memory"),),
            )

        # 4 lenses for backend single file (general, impact, rules, data) + 1 verify call
        self.assertEqual(pass_count, 5)
        self.assertEqual([role for role, _ in calls].count("review"), 4)
        self.assertEqual([role for role, _ in calls].count("verify"), 1)
        titles = [item["title"] for item in result["blockers"]]
        self.assertEqual(titles, ["Race condition in stock reserve", "Possible webhook retry duplication"])
        self.assertEqual(result["verdict"], "request_changes")
        self.assertEqual(discarded, [])
        self.assertIn("1 refutado(s), 1 duplicado(s)", result["compliance"][-1])

    def test_ultra_keeps_candidates_when_verifier_fails_and_records_failed_lens(self):
        blocker = {
            "severity": "P1",
            "title": "Missing transaction",
            "path": "apps/api/service.ts",
            "line": 20,
            "explanation": "Two writes without transaction.",
            "recommendation": "Wrap in transaction.",
        }

        def fake_provider(provider, *, root, prompt, schema_path, model, timeout, effort=None, role="review", additional_read_paths=()):
            if role == "verify":
                raise LocalReviewerError("verifier timed out")
            if "repository rules" in prompt:
                raise LocalReviewerError("transient json error")
            if "data integrity" in prompt:
                return review(["apps/api/service.ts"], blockers=[blocker], verdict="request_changes")
            return review(["apps/api/service.ts"])

        ctx = context(changed_files=("apps/api/service.ts",))
        with patch("local_reviewer.ultra.run_review_provider", side_effect=fake_provider):
            result, _, _ = run_ultra_review(
                "codex",
                context=ctx,
                model=None,
                timeout=10,
                max_passes=4,
                max_parallel=2,
            )

        self.assertEqual(result["blockers"], [blocker])
        self.assertEqual(result["verdict"], "request_changes")
        limitations_text = " ".join(result["coverage"]["limitations"])
        self.assertIn("verificador falló", limitations_text)
        self.assertIn("Fallaron 1 lente(s)", limitations_text)

    def test_cli_defaults_to_ultra_and_lenses_share_cacheable_prefix(self):
        args = cli_parser().parse_args([])
        self.assertEqual(args.mode, "ultra")

        ctx = context(changed_files=("apps/api/service.ts",))
        part = ReviewPart("apps/api", ("apps/api/service.ts",))
        active = [LENSES["general"], LENSES["impact"]]
        p1 = _build_lens_prompt(ctx, part, active[0], part_lenses=active, file_diffs={"apps/api/service.ts": "diff"})
        p2 = _build_lens_prompt(ctx, part, active[1], part_lenses=active, file_diffs={"apps/api/service.ts": "diff"})
        marker = "# Your lens:"
        self.assertEqual(p1.split(marker, 1)[0], p2.split(marker, 1)[0])
        self.assertIn("<numbered_diff>", p1.split(marker, 1)[0])

    def test_only_spec_lens_receives_the_full_spec(self):
        spec = "Intent line.\n" + "x" * 5_000 + "\nTAIL-REQUIREMENT"
        ctx = context(changed_files=("apps/api/service.ts",), spec_text=spec)
        part = ReviewPart("apps/api", ("apps/api/service.ts",))
        active = [LENSES["general"], LENSES["spec"]]
        diffs = {"apps/api/service.ts": "diff"}
        general = _build_lens_prompt(ctx, part, active[0], part_lenses=active, file_diffs=diffs)
        spec_prompt = _build_lens_prompt(ctx, part, active[1], part_lenses=active, file_diffs=diffs)
        self.assertIn("Intent line.", general)
        self.assertNotIn("TAIL-REQUIREMENT", general)
        self.assertIn("TAIL-REQUIREMENT", spec_prompt)

    def test_ultra_skips_lockfiles_and_generated_files(self):
        ctx = context(changed_files=("apps/api/service.ts", "pnpm-lock.yaml", "apps/api/gen.ts"))
        diffs = {
            "apps/api/service.ts": "+ real change",
            "pnpm-lock.yaml": "+ lock",
            "apps/api/gen.ts": "// @generated by codegen\n+ x",
        }
        prompts: list[str] = []

        def fake_provider(provider, *, prompt, role="review", **kwargs):
            prompts.append(prompt)
            return review(["apps/api/service.ts"])

        with patch("local_reviewer.ultra.collect_file_diffs", return_value=diffs), patch(
            "local_reviewer.ultra.run_review_provider", side_effect=fake_provider
        ):
            result, _, _ = run_ultra_review("codex", context=ctx, model=None, timeout=10, enabled_lenses=("general",))

        self.assertEqual(len(prompts), 1)
        self.assertNotIn("pnpm-lock.yaml", prompts[0].split("# Your lens:")[0].split("<numbered_diff>")[1])
        self.assertEqual(result["verdict"], "approve")

    def test_ultra_batches_verifier_calls_and_isolates_batch_failures(self):
        blockers = [
            {
                "severity": "P1",
                "title": f"Bug {idx}",
                "path": "apps/api/service.ts",
                "line": idx + 1,
                "explanation": "Concrete bug.",
                "recommendation": "Fix it.",
            }
            for idx in range(3)
        ]
        verify_calls = 0

        def fake_provider(provider, *, root, prompt, schema_path, model, timeout, effort=None, role="review", additional_read_paths=()):
            nonlocal verify_calls
            if role == "verify":
                verify_calls += 1
                if verify_calls == 2:
                    raise LocalReviewerError("second batch timed out")
                return {
                    "summary": "Batch 1 ok.",
                    "verdicts": [
                        {"index": 0, "verdict": "confirmed", "duplicate_of": None, "adjusted_severity": None, "evidence": "ok"},
                        {"index": 1, "verdict": "refuted", "duplicate_of": None, "adjusted_severity": None, "evidence": "guard"},
                    ],
                    "cross_cutting_blockers": [],
                    "compliance": [],
                    "limitations": [],
                }
            if "logic and refactor" in prompt:
                return review(["apps/api/service.ts"], blockers=blockers, verdict="request_changes")
            return review(["apps/api/service.ts"])

        ctx = context(changed_files=("apps/api/service.ts",))
        with patch("local_reviewer.ultra.run_review_provider", side_effect=fake_provider):
            result, _, pass_count = run_ultra_review(
                "claude",
                context=ctx,
                model=None,
                timeout=10,
                max_passes=4,
                max_parallel=1,
                verify_batch_size=2,
            )

        self.assertEqual(verify_calls, 2)
        self.assertEqual(pass_count, 6)  # 4 lenses + 2 verify batches
        self.assertEqual([item["title"] for item in result["blockers"]], ["Bug 0", "Bug 2"])
        self.assertIn("verificador falló", " ".join(result["coverage"]["limitations"]))

    def test_ultra_raises_when_every_lens_fails(self):
        ctx = context(changed_files=("apps/api/service.ts",))
        with patch("local_reviewer.ultra.run_review_provider", side_effect=LocalReviewerError("quota exceeded")):
            with self.assertRaises(LocalReviewerError) as exc:
                run_ultra_review("gemini", context=ctx, model=None, timeout=10, max_passes=4, max_parallel=2)
        self.assertIn("All 4 ultra lens call(s) failed", str(exc.exception))

    def test_ultra_reuses_cached_lenses_on_rerun(self):
        ctx = context(changed_files=("apps/api/service.ts",))
        diffs = {"apps/api/service.ts": "+ real change"}
        calls: list[str] = []

        def fake_provider(provider, *, prompt, role="review", **kwargs):
            calls.append(role)
            return review(["apps/api/service.ts"])

        with tempfile.TemporaryDirectory() as tmp, patch(
            "local_reviewer.ultra.collect_file_diffs", return_value=diffs
        ), patch("local_reviewer.ultra.run_review_provider", side_effect=fake_provider):
            for _ in (1, 2):
                run_ultra_review(
                    "claude", context=ctx, model=None, timeout=10, enabled_lenses=("general",), cache_dir=Path(tmp)
                )

        self.assertEqual(calls, ["review"])

    def test_a_duplicate_of_a_duplicate_is_removed_but_one_of_a_refuted_finding_is_kept(self):
        candidates = [
            {"_category": "blocker", "severity": "P1", "title": title, "path": "a.ts", "line": line,
             "explanation": "", "recommendation": ""}
            for line, title in enumerate(("root", "copy", "copy of copy", "refuted", "copy of refuted"), 1)
        ]
        verdicts = [
            {"index": 0, "verdict": "confirmed"},
            {"index": 1, "verdict": "duplicate", "duplicate_of": 0},
            {"index": 2, "verdict": "duplicate", "duplicate_of": 1},
            {"index": 3, "verdict": "refuted"},
            {"index": 4, "verdict": "duplicate", "duplicate_of": 3},
        ]

        blockers, _, refuted, duplicates = _apply_verdicts(candidates, verdicts)

        self.assertEqual([item["title"] for item in blockers], ["root", "copy of refuted"])
        self.assertEqual((refuted, duplicates), (1, 2))


if __name__ == "__main__":
    unittest.main()
