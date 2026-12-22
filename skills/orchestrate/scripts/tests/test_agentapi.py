#!/usr/bin/env python3
"""Tests for scripts/agentapi.py."""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import agentapi  # noqa: E402
import supervision  # noqa: E402


class ModelParsingTests(unittest.TestCase):
    def test_parse_model(self) -> None:
        self.assertEqual(
            agentapi.parse_model("opencode-go/deepseek-v4.1-flash#high"),
            {"id": "deepseek-v4.1-flash", "providerID": "opencode-go", "variant": "high"},
        )
        self.assertEqual(
            agentapi.parse_model("opencode/iceman-free"),
            {"id": "iceman-free", "providerID": "opencode"},
        )
        self.assertEqual(
            agentapi.parse_model("beam-contributor"),
            {"id": "beam-contributor", "providerID": "opencode"},
        )

    def test_format_model(self) -> None:
        self.assertEqual(
            agentapi.format_model(
                {"id": "deepseek-v4.1-flash", "providerID": "opencode-go", "variant": "low"}
            ),
            "opencode-go/deepseek-v4.1-flash#low",
        )
        self.assertIsNone(agentapi.format_model(None))


class FakeApi(agentapi.AgentApi):
    def __init__(self, messages=None, info=None) -> None:
        super().__init__()
        self._messages = messages or []
        self._info = info or {}

    def messages(self, session: str) -> list[dict]:
        return self._messages

    def session(self, session: str) -> dict:
        return self._info


class SessionTests(unittest.TestCase):
    def test_last_assistant_text_uses_final_text_message(self) -> None:
        api = FakeApi(
            messages=[
                {
                    "type": "assistant",
                    "content": [{"type": "text", "text": "final report"}],
                },
                {
                    "type": "assistant",
                    "content": [
                        {"type": "reasoning", "text": "think"},
                        {"type": "text", "text": "first"},
                    ],
                },
                {"type": "user", "content": [{"type": "text", "text": "hi"}]},
            ]
        )
        self.assertEqual(api.last_assistant_text("ses"), "final report")

    def test_last_assistant_text_prefers_json_report(self) -> None:
        fence = chr(96) * 3
        report = fence + "json\n{\"version\":1,\"role\":\"worker\"}\n" + fence
        api = FakeApi(
            messages=[
                {"type": "assistant", "content": [{"type": "text", "text": "newest note"}]},
                {"type": "assistant", "content": [{"type": "text", "text": report}]},
            ]
        )
        self.assertEqual(api.last_assistant_text("ses"), report)

    def test_usage_reads_token_shape(self) -> None:
        api = FakeApi(
            info={
                "cost": 0.25,
                "model": {"id": "beam-contributor", "providerID": "opencode-go", "variant": "low"},
                "tokens": {
                    "input": 1200,
                    "output": 300,
                    "reasoning": 40,
                    "cache": {"read": 900, "write": 100},
                },
            }
        )
        usage = api.usage("ses")
        self.assertEqual(usage["tokens_in"], 1200)
        self.assertEqual(usage["tokens_out"], 300)
        self.assertEqual(usage["reasoning"], 40)
        self.assertEqual(usage["cache_read"], 900)
        self.assertEqual(usage["model"], "opencode-go/beam-contributor#low")


class CliWiringTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.bin = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)

    def fake(self, body: str) -> None:
        path = self.bin / "opencode"
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        self.old_path = os.environ.get("PATH", "")
        os.environ["PATH"] = f"{self.bin}:{self.old_path}"
        self.addCleanup(self._restore_path)

    def _restore_path(self) -> None:
        os.environ["PATH"] = self.old_path

    def test_call_unwraps_data(self) -> None:
        self.fake('echo \'{"data":{"id":"ses_x"}}\'')
        self.assertEqual(agentapi.AgentApi(timeout=5).call("get", "/api/session/x"), {"id": "ses_x"})

    def test_call_raises_on_failure(self) -> None:
        self.fake("echo boom >&2; exit 3")
        with self.assertRaises(agentapi.ApiError) as caught:
            agentapi.AgentApi(timeout=5).call("get", "/api/session/x")
        self.assertIn("boom", str(caught.exception))

    def test_wait_returns_when_session_finished(self) -> None:
        body = """case "$*" in
  *"/api/session/active"*) echo '{"data":{"ses_x":{}}}' ;;
  *"/api/session/ses_x"*) echo '{"data":{"id":"ses_x","outcome":"succeeded"}}' ;;
  *) echo '{}' ;;
esac"""
        self.fake(body)
        self.assertEqual(agentapi.AgentApi(timeout=5).wait("ses_x"), "succeeded")

    def test_wait_event_reads_idle_stream(self) -> None:
        body = """case "$*" in
  *"/api/session/active"*) echo '{"data":{"ses_x":{}}}' ;;
  *"/api/event"*) printf 'data: {"type":"session.idle","data":{"sessionID":"ses_x"}}\n' ;;
  *) echo '{}' ;;
esac"""
        self.fake(body)
        agentapi.AgentApi(timeout=5).wait_event("ses_x")

    def test_wait_event_handles_coalesced_idle_lines(self) -> None:
        body = """case "$*" in
  *"/api/session/active"*) echo '{"data":{"ses_x":{}}}' ;;
  *"/api/event"*) printf 'data: {"type":"session.idle","data":{"sessionID":"other"}}\\ndata: {"type":"session.idle","data":{"sessionID":"ses_x"}}\\n'; exec sleep 5 ;;
  *) echo '{}' ;;
esac"""
        self.fake(body)
        agentapi.AgentApi(timeout=5).wait_event("ses_x", timeout=0.3)

    def test_wait_event_rejects_unbounded_line_buffer(self) -> None:
        body = '''case "$*" in
  *"/api/session/active"*) echo '{"data":{"ses_x":{}}}' ;;
  *"/api/event"*) exec python3 -c 'import sys,time; sys.stdout.write("a"*300000); sys.stdout.flush(); time.sleep(5)' ;;
  *) echo '{}' ;;
esac'''
        self.fake(body)
        with self.assertRaises(agentapi.ApiError) as caught:
            agentapi.AgentApi(timeout=5).wait_event("ses_x", timeout=2)
        self.assertIn("exceeded", str(caught.exception))

    def test_wait_event_times_out_instead_of_blocking(self) -> None:
        body = """case "$*" in
  *"/api/session/active"*) echo '{"data":{"ses_x":{}}}' ;;
  *"/api/event"*) exec sleep 5 ;;
  *) echo '{}' ;;
esac"""
        self.fake(body)
        with self.assertRaises(supervision.SessionStalled):
            agentapi.AgentApi(timeout=5).wait_event("ses_x", timeout=0.05)

    def test_create_session_sends_model_and_location(self) -> None:
        capture = self.bin / "args.json"
        self.fake(f'printf \'%s\' "$@" > {capture}; echo \'{{"data":{{"id":"ses_new"}}}}\'')
        session = agentapi.AgentApi(timeout=5).create_session(
            agent="worker",
            model="opencode-go/deepseek-v4.1-flash#low",
            directory=self.bin,
            title="u1 worker",
        )
        self.assertEqual(session["id"], "ses_new")
        argv = capture.read_text()
        self.assertIn("post", argv)
        self.assertIn("/api/session", argv)
        self.assertIn('"agent": "worker"', argv)
        self.assertIn('"variant": "low"', argv)


if __name__ == "__main__":
    unittest.main()
