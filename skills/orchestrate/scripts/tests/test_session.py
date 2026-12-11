#!/usr/bin/env python3
"""Tests for the session model drift helper."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import session  # noqa: E402


class SessionModelTest(unittest.TestCase):
    def test_agent_model_reads_frontmatter(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            old = session.AGENTS_DIR
            session.AGENTS_DIR = Path(directory)
            self.addCleanup(setattr, session, "AGENTS_DIR", old)
            (Path(directory) / "orchestrator.md").write_text(
                "---\nmodel: opencode-go/deepseek-v4.1-flash#low\n---\n"
            )
            self.assertEqual(
                session.agent_model("orchestrator"),
                "opencode-go/deepseek-v4.1-flash#low",
            )

    def test_session_id_prefers_argument_then_environment(self) -> None:
        self.assertEqual(session.session_id("ses_explicit"), "ses_explicit")
        old = os.environ.get("OPENCODE_SESSION_ID")
        os.environ["OPENCODE_SESSION_ID"] = "ses_env"
        self.addCleanup(self._restore, old)
        self.assertEqual(session.session_id(None), "ses_env")

    def test_missing_session_is_an_error(self) -> None:
        old = os.environ.get("OPENCODE_SESSION_ID")
        os.environ.pop("OPENCODE_SESSION_ID", None)
        self.addCleanup(self._restore, old)
        with self.assertRaises(ValueError):
            session.session_id(None)

    @staticmethod
    def _restore(value: str | None) -> None:
        if value is None:
            os.environ.pop("OPENCODE_SESSION_ID", None)
        else:
            os.environ["OPENCODE_SESSION_ID"] = value


if __name__ == "__main__":
    unittest.main()
