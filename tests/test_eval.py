from __future__ import annotations

import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from local_reviewer.eval_harness import (
    aggregate_scores,
    compute_score,
    extract_review_comments,
    format_summary_markdown,
    load_ground_truth,
    main as eval_main,
)


def git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=root,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
    ).stdout.strip()


class EvalHarnessTests(unittest.TestCase):
    def test_loads_local_and_martian_ground_truth_formats(self):
        local = load_ground_truth(
            {
                "bugs": [
                    {"id": "B01", "file": "a.ts", "lines": [10], "categories": ["data"], "description": "No tx"},
                ],
                "decoys": [{"id": "D01", "file": "b.ts", "description": "Intentional"}],
                "non_planted": [{"file": "c.ts", "description": "Known issue"}],
            }
        )
        self.assertEqual(len(local.bugs), 1)
        self.assertEqual(local.bugs[0]["categories"], ["data"])
        self.assertEqual(len(local.decoys), 1)
        self.assertEqual(len(local.known_issues), 1)

        martian = load_ground_truth(
            {
                "golden_comments": [
                    {"file": "apps/web/x.ts", "line": 42, "tags": ["concurrency"], "comment": "Race on update"},
                ]
            }
        )
        self.assertEqual(len(martian.bugs), 1)
        self.assertEqual(martian.bugs[0]["id"], "M01")
        self.assertEqual(martian.bugs[0]["categories"], ["concurrency"])
        self.assertEqual(martian.bugs[0]["description"], "Race on update")

    def test_compute_score_and_aggregate_metrics(self):
        truth = load_ground_truth(
            {
                "bugs": [
                    {"id": "B01", "file": "a.ts", "categories": ["data"], "description": "Missing tx"},
                    {"id": "B02", "file": "b.ts", "categories": ["cross-file"], "description": "Broken consumer"},
                ],
                "decoys": [{"id": "D01", "file": "c.ts", "description": "Guard exists"}],
            }
        )
        comments = extract_review_comments(
            {
                "review": {
                    "blockers": [
                        {"severity": "P1", "title": "No tx", "path": "a.ts", "line": 5, "explanation": "Two writes", "recommendation": "Wrap"},
                        {"severity": "P2", "title": "Flag decoy", "path": "c.ts", "line": 2, "explanation": "No guard", "recommendation": "Add guard"},
                        {"severity": "P2", "title": "Real extra", "path": "a.ts", "line": 9, "explanation": "Null deref", "recommendation": "Check null"},
                    ],
                    "suggestions": [],
                }
            }
        )
        verdicts = [
            {"id": "C01", "match": "B01", "valid": None, "why": "matches B01"},
            {"id": "C02", "match": "D01", "valid": None, "why": "hit decoy"},
            {"id": "C03", "match": "other", "valid": True, "why": "valid extra bug"},
        ]

        score = compute_score(truth, comments, verdicts)
        self.assertEqual(score["bugs_found"], 1)
        self.assertEqual(score["bugs_total"], 2)
        self.assertEqual(score["recall"], 0.5)
        self.assertEqual(score["useful_comments"], 2)
        self.assertEqual(score["false_positives"], 1)
        self.assertEqual(score["decoys_hit"], ["D01"])
        self.assertEqual(score["missed_bug_ids"], ["B02"])
        self.assertEqual(score["by_category"]["data"]["recall"], 1.0)
        self.assertEqual(score["by_category"]["cross-file"]["recall"], 0.0)

        summary = aggregate_scores([("case-1", score)])
        md = format_summary_markdown(summary)
        self.assertIn("1/2 (50.0%)", md)
        self.assertIn("`cross-file`", md)
        self.assertIn("B02", md)

    def test_eval_run_writes_review_and_score_artifacts(self):
        with tempfile.TemporaryDirectory() as raw_tmp:
            tmp = Path(raw_tmp)
            repo = tmp / "repo"
            repo.mkdir()
            git(repo, "init", "-b", "main")
            git(repo, "config", "user.email", "eval@example.com")
            git(repo, "config", "user.name", "Eval")
            (repo / "service.py").write_text("def pay(x):\n    return x\n")
            git(repo, "add", "service.py")
            git(repo, "commit", "-m", "init")
            git(repo, "switch", "-c", "feature")
            (repo / "service.py").write_text("def pay(x):\n    return x - 1\n")
            git(repo, "add", "service.py")
            git(repo, "commit", "-m", "buggy pay")

            truth_path = tmp / "truth.json"
            truth_path.write_text(
                json.dumps(
                    {
                        "bugs": [
                            {"id": "B01", "file": "service.py", "lines": [2], "categories": ["logic"], "description": "Subtracts 1 from payment"}
                        ]
                    }
                )
            )
            out_dir = tmp / "out"

            def fake_provider(provider, *, root, prompt, schema_path, model, timeout, effort=None, role="review", additional_read_paths=()):
                if schema_path.name == "eval-score.schema.json":
                    return {"comments": [{"id": "C01", "match": "B01", "valid": None, "why": "exact match"}]}
                return {
                    "summary": "Found off-by-one.",
                    "blockers": [
                        {
                            "severity": "P1",
                            "title": "Off-by-one in pay",
                            "path": "service.py",
                            "line": 2,
                            "explanation": "Subtracts 1.",
                            "recommendation": "Return x.",
                        }
                    ],
                    "suggestions": [],
                    "compliance": [],
                    "coverage": {"files_reviewed": ["service.py"], "limitations": []},
                    "verdict": "request_changes",
                }

            buf = io.StringIO()
            with patch("local_reviewer.eval_harness.available_provider", return_value="claude"), patch(
                "local_reviewer.eval_harness.run_review_provider", side_effect=fake_provider
            ), redirect_stdout(buf):
                exit_code = eval_main(
                    [
                        "run",
                        "--repo",
                        str(repo),
                        "--base",
                        "main",
                        "--head",
                        "HEAD",
                        "--truth",
                        str(truth_path),
                        "--out",
                        str(out_dir),
                        "--mode",
                        "standard",
                    ]
                )

            self.assertEqual(exit_code, 0)
            self.assertIn("1/1 (100.0%)", buf.getvalue())
            self.assertTrue((out_dir / "review.json").is_file())
            self.assertTrue((out_dir / "review.md").is_file())
            score = json.loads((out_dir / "score.json").read_text())
            self.assertEqual(score["bugs_found"], 1)
            self.assertEqual(score["recall"], 1.0)
            self.assertEqual(score["false_positives"], 0)


if __name__ == "__main__":
    unittest.main()
