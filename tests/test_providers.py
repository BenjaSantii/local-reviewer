from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from local_reviewer.providers import (
    available_provider,
    resolve_effort,
    resolve_model,
    run_claude,
    run_codex,
    run_gemini,
)


REVIEW = {
    "summary": "ok",
    "blockers": [],
    "suggestions": [],
    "compliance": [],
    "coverage": {"files_reviewed": [], "limitations": []},
    "verdict": "approve",
}


class ProviderTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.schema = self.root / "schema.json"
        self.schema.write_text('{"type":"object"}')

    def tearDown(self):
        self.temp.cleanup()

    def _executable(self, name: str, body: str) -> None:
        path = self.root / name
        path.write_text("#!/bin/sh\nset -eu\n" + body)
        path.chmod(0o755)

    def test_auto_provider_prefers_claude_then_codex_then_gemini(self):
        with patch("local_reviewer.providers.shutil.which", side_effect=lambda name: f"/bin/{name}"):
            self.assertEqual(available_provider("auto"), "claude")
        with patch(
            "local_reviewer.providers.shutil.which",
            side_effect=lambda name: f"/bin/{name}" if name in {"codex", "gemini"} else None,
        ):
            self.assertEqual(available_provider("auto"), "codex")
        with patch(
            "local_reviewer.providers.shutil.which",
            side_effect=lambda name: f"/bin/{name}" if name == "agy" else None,
        ):
            self.assertEqual(available_provider("auto"), "gemini")

    def test_pinned_default_models_and_aliases(self):
        self.assertEqual(resolve_model("claude", None), "claude-opus-5-6")
        self.assertEqual(resolve_model("claude", "opus5.5"), "claude-opus-5-5")
        self.assertEqual(resolve_model("claude", "opus"), "claude-opus-5-6")
        self.assertEqual(resolve_model("claude", None, role="verify"), "claude-opus-5-6")
        self.assertEqual(resolve_model("codex", None), "gpt-6.1-terra")
        self.assertEqual(resolve_model("codex", None, role="verify"), "gpt-6.1-sol")
        self.assertEqual(resolve_model("gemini", None), "gemini-4-neon-high")
        self.assertEqual(resolve_effort("claude", None), "high")
        self.assertEqual(resolve_effort("codex", None, role="verify"), "high")

    def test_codex_adapter_passes_pinned_model_effort_and_repairs_missing_comma(self):
        args_file = self.root / "codex-args.txt"
        broken_json = '{\n  "summary": "ok"\n  "blockers": [],\n  "suggestions": [],\n  "compliance": [],\n  "coverage": {"files_reviewed": [], "limitations": []},\n  "verdict": "approve"\n}'
        self._executable(
            "codex",
            f"printf '%s\\n' \"$@\" > '{args_file}'\n"
            "out=''\nwhile [ $# -gt 0 ]; do\n"
            "  if [ \"$1\" = '--output-last-message' ]; then out=$2; shift 2; else shift; fi\n"
            "done\n"
            "cat <<'EOF' > \"$out\"\n" + broken_json + "\nEOF\n",
        )
        with patch.dict(os.environ, {"PATH": f"{self.root}:{os.environ['PATH']}"}):
            result = run_codex(
                root=self.root,
                prompt="review",
                schema_path=self.schema,
                model=None,
                timeout=10,
                additional_read_paths=(self.root / "memory",),
            )

        self.assertEqual(result, REVIEW)
        recorded = args_file.read_text().splitlines()
        self.assertIn("gpt-6.1-terra", recorded)
        self.assertIn('model_reasoning_effort="high"', recorded)

    def test_claude_adapter_passes_opus5_5_and_high_effort_by_default(self):
        args_file = self.root / "claude-args.txt"
        env_file = self.root / "claude-env.txt"
        envelope = json.dumps({"structured_output": REVIEW})
        self._executable(
            "claude",
            f"printf '%s\\n' \"$@\" > '{args_file}'\n"
            f"printf '%s' \"${{CLAUDECODE:-unset}}\" > '{env_file}'\n"
            "cat >/dev/null\nprintf '%s' '" + envelope + "'\n",
        )
        with patch.dict(os.environ, {"PATH": f"{self.root}:{os.environ['PATH']}", "CLAUDECODE": "1"}):
            result = run_claude(
                root=self.root,
                prompt="review",
                schema_path=self.schema,
                model=None,
                timeout=10,
                additional_read_paths=(self.root / "memory",),
            )

        self.assertEqual(result, REVIEW)
        recorded = args_file.read_text().splitlines()
        self.assertIn("claude-opus-5-6", recorded)
        self.assertIn("--effort", recorded)
        self.assertIn("high", recorded)
        self.assertEqual(env_file.read_text(), "unset")

    def test_gemini_adapter_invokes_agy_with_sandbox_settings_and_structured_output(self):
        args_file = self.root / "agy-args.txt"
        envelope = json.dumps({"status": "SUCCESS", "structured_output": REVIEW})
        self._executable(
            "agy",
            f"printf '%s\\n' \"$@\" > '{args_file}'\n"
            "printf '%s' '" + envelope + "'\n",
        )
        with patch.dict(os.environ, {"PATH": f"{self.root}:{os.environ['PATH']}"}):
            result = run_gemini(
                root=self.root,
                prompt="review prompt",
                schema_path=self.schema,
                model=None,
                timeout=10,
                additional_read_paths=(self.root / "memory",),
            )

        self.assertEqual(result, REVIEW)
        recorded = args_file.read_text().splitlines()
        self.assertIn("--sandbox", recorded)
        self.assertIn("--settings", recorded)
        self.assertIn("gemini-4-neon-high", recorded)
        self.assertIn("--json-schema", recorded)
        self.assertIn("--add-dir", recorded)
        self.assertIn("--print=review prompt", recorded)


if __name__ == "__main__":
    unittest.main()
