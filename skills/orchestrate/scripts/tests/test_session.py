#!/usr/bin/env python3
"""Tests for the session model drift helper."""

from __future__ import annotations

import contextlib
import io
import json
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

    def test_context_usage_labels_cumulative_tokens_as_approximate(self) -> None:
        info = {
            "tokens": {
                "input": 100_000,
                "output": 15_000,
                "reasoning": 2_000,
                "cache": {"read": 2_500, "write": 1_000},
            }
        }
        report = session.context_usage(info)
        self.assertEqual(report["used"], 120_500)
        self.assertTrue(report["approximate"])
        self.assertEqual(report["source"], "cumulative_tokens")
        self.assertEqual(report["level"], "warn")

    def test_context_usage_uses_explicit_server_context_when_present(self) -> None:
        report = session.context_usage({"contextTokens": 180_000, "tokens": {"input": 1}})
        self.assertEqual(report["used"], 180_000)
        self.assertFalse(report["approximate"])
        self.assertEqual(report["source"], "server")
        self.assertEqual(report["level"], "handoff")

    def test_context_usage_thresholds_and_custom_flags(self) -> None:
        self.assertEqual(session.context_usage({"tokens": {"input": 10}})['level'], "ok")
        self.assertEqual(session.context_usage({"tokens": {"input": 180_000}})['level'], "handoff")
        self.assertEqual(session.context_usage({"tokens": {"input": 300_000}})['level'], "limit")
        report = session.context_usage(
            {"tokens": {"input": 150}},
            warn_tokens=100,
            handoff_tokens=200,
            limit_tokens=300,
        )
        self.assertEqual(report["level"], "warn")

    def test_context_cli_uses_fake_api_and_returns_level_exit_codes(self) -> None:
        class FakeApi:
            def __init__(self, info):
                self.info = info

            def session(self, session_id):
                return self.info

        old_api = session.agentapi.AgentApi
        self.addCleanup(setattr, session.agentapi, "AgentApi", old_api)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            session.agentapi.AgentApi = lambda: FakeApi({"tokens": {"input": 130_000}})
            code = session.main(["context", "--session", "ses_x"])
        self.assertEqual(code, 1)
        self.assertIn("approximation from cumulative session tokens", output.getvalue())
        self.assertIn("level: warn", output.getvalue())

        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            session.agentapi.AgentApi = lambda: FakeApi({"tokens": {"input": 300_000}})
            code = session.main(["context", "--session", "ses_x", "--json"])
        payload = json.loads(output.getvalue())
        self.assertEqual(code, 3)
        self.assertEqual(payload["level"], "limit")
        self.assertEqual(payload["session"], "ses_x")

        class BrokenApi:
            def session(self, session_id):
                raise ValueError("bad token shape")

        with contextlib.redirect_stderr(io.StringIO()):
            session.agentapi.AgentApi = lambda: BrokenApi()
            code = session.main(["context", "--session", "ses_x"])
        self.assertEqual(code, 4)

    @staticmethod
    def _restore(value: str | None) -> None:
        if value is None:
            os.environ.pop("OPENCODE_SESSION_ID", None)
        else:
            os.environ["OPENCODE_SESSION_ID"] = value


if __name__ == "__main__":
    unittest.main()
