#!/usr/bin/env python3
"""Tests for scripts/supervise.py (live session supervision)."""

from __future__ import annotations

import io
import json
import os
import shutil
import stat
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import supervise  # noqa: E402
import tasklib  # noqa: E402

SES = "ses_AAA11111111111111111111"
PARENT = "ses_PARENT0000000000000000"
CLEAN = "ses_CLEAN2222222222222222"
BUSY = "ses_BUSY33333333333333333"
IDLE = "ses_IDLE44444444444444444"
FOREIGN = "ses_FOREIGN555555555555555"


STUB_TEMPLATE = """#!/usr/bin/env bash
echo "$@" >> "$OPENCODE_STUB_CALLS"
case "$*" in
  *"get /api/session/active"*)
    echo '{"data":{"@@SES@@":{"type":"running"},"@@BUSY@@":{"type":"running"}}}' ;;
  *"session.get"*"sessionID=@@SES@@"*)
    echo '{"data":{"id":"@@SES@@","parentID":"@@PARENT@@","agent":"worker","model":{"id":"beam-contributor","providerID":"opencode","variant":"max"},"time":{"busy":1,"idle":2},"title":"w","cost":0,"outcome":"succeeded"}}' ;;
  *"session.get"*"sessionID=@@CLEAN@@"*)
    echo '{"data":{"id":"@@CLEAN@@","agent":"worker","model":{"id":"hungerg-free","providerID":"opencode-go","variant":"none"},"time":{"busy":1,"idle":1},"title":"c","cost":0,"outcome":"succeeded"}}' ;;
  *"session.get"*"sessionID=@@BUSY@@"*)
    echo '{"data":{"id":"@@BUSY@@","agent":"worker","model":{"id":"beam-contributor","providerID":"opencode","variant":"max"},"time":{"busy":1,"idle":0},"title":"b","cost":0}}' ;;
  *"session.get"*"sessionID=@@IDLE@@"*)
    echo '{"data":{"id":"@@IDLE@@","agent":"reviewer","model":{"id":"beam-contributor","providerID":"opencode","variant":"max"},"time":{"busy":1,"idle":2},"title":"i","cost":0,"outcome":"succeeded"}}' ;;
  *"session.get"*"sessionID=@@FOREIGN@@"*)
    echo '{"data":{"id":"@@FOREIGN@@","agent":"worker","model":{"id":"beam-contributor","providerID":"opencode","variant":"max"},"time":{"busy":1,"idle":2},"title":"f","cost":0,"outcome":"succeeded"}}' ;;
  *"get /api/session/@@SES@@/message"*)
    echo '{"data":[{"id":"m1","type":"assistant","content":[{"type":"text","text":"Rate limit exceeded. Please try again later."}]}]}' ;;
  *"get /api/session/@@CLEAN@@/message"*)
    echo '{"data":[{"id":"m2","type":"assistant","content":[{"type":"text","text":"all good"}]}]}' ;;
  *"post /api/session/"*"/interrupt"*)
    echo '{"interrupted":true}' ;;
  *"get /api/experimental/job"*)
    echo '{"data":[{"id":"sh_1","kind":"shell","status":"running","sessionID":"@@SES@@","time":{"started":@@OLD_TS@@},"command":"git status"},{"id":"sh_idle","kind":"shell","status":"running","sessionID":"@@IDLE@@","time":{"started":@@OLD_TS@@},"command":"flutter test stuck.dart | tail -30"},{"id":"sh_busy","kind":"shell","status":"running","sessionID":"@@BUSY@@","time":{"started":@@NOW_TS@@},"command":"npm test"},{"id":"sh_foreign","kind":"shell","status":"running","sessionID":"@@FOREIGN@@","time":{"started":@@OLD_TS@@},"command":"foreign job"},{"id":"ses_X","kind":"subagent","status":"running","sessionID":"@@PARENT@@","childSessionID":"ses_Y"}]}' ;;
  *"post /api/experimental/job/"*"/cancel"*)
    echo '{}' ;;
  *) echo '{"error":"unexpected call"}' >&2; exit 1;;
esac
"""


class SuperviseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="supervise-", dir="/tmp/opencode"))
        self._old_root = tasklib.ROOT
        tasklib.ROOT = self.root
        self.bin = self.root / "bin"
        self.bin.mkdir()
        stub = self.bin / "opencode"
        from datetime import datetime, timedelta, timezone

        now_ts = int(datetime.now(timezone.utc).timestamp() * 1000)
        old_ts = now_ts - 30 * 60 * 1000
        stub_text = (
            STUB_TEMPLATE.replace("@@SES@@", SES)
            .replace("@@PARENT@@", PARENT)
            .replace("@@CLEAN@@", CLEAN)
            .replace("@@BUSY@@", BUSY)
            .replace("@@IDLE@@", IDLE)
            .replace("@@FOREIGN@@", FOREIGN)
            .replace("@@OLD_TS@@", str(old_ts))
            .replace("@@NOW_TS@@", str(now_ts))
        )
        stub.write_text(stub_text)
        stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
        (self.root / "calls.log").write_text("")
        self.env = {
            "PATH": str(self.bin) + os.pathsep + os.environ["PATH"],
            "OPENCODE_STUB_CALLS": str(self.root / "calls.log"),
            "OPENCODE_LOG": str(self.root / "opencode.log"),
        }
        self._old_env = dict(os.environ)
        os.environ.update(self.env)
        manifest = tasklib.new_manifest("demo", "/tmp/repo", "main")
        manifest["units"]["u1"] = tasklib.unit_template(
            "u1",
            "do work",
            ["src/a.ts"],
            state="running",
            started_at="2026-11-27T10:00:00Z",
            model="opencode/beam-contributor#max",
            session=SES,
        )
        manifest["units"]["u2"] = tasklib.unit_template(
            "u2",
            "other work",
            ["src/b.ts"],
            state="running",
            started_at="2026-11-27T10:00:00Z",
            model="opencode-go/hungerg-free",
            session=CLEAN,
        )
        manifest["units"]["u3"] = tasklib.unit_template(
            "u3",
            "finished reviewer",
            ["src/c.ts"],
            state="merged",
            started_at="2026-11-27T10:00:00Z",
            model="opencode/beam-contributor#max",
            session=IDLE,
        )
        tasklib.save("demo", manifest)
        (self.root / "opencode.log").write_text("")

    def tearDown(self) -> None:
        tasklib.ROOT = self._old_root
        os.environ.clear()
        os.environ.update(self._old_env)
        shutil.rmtree(self.root, ignore_errors=True)

    def run_cli(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = supervise.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def stub_calls(self) -> str:
        return (self.root / "calls.log").read_text()

    # ---------------------------------------------------------------- status

    def test_status_lists_live_rows(self) -> None:
        code, out, err = self.run_cli("status", "--task", "demo")
        self.assertEqual(code, 0, err)
        self.assertIn("u1", out)
        self.assertIn(SES, out)
        self.assertIn("live=running", out)
        self.assertIn("sh_1", out)

    def test_status_json_shape(self) -> None:
        code, out, err = self.run_cli("status", "--task", "demo", "--json")
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["task"], "demo")
        row = next(r for r in payload["rows"] if r["unit"] == "u1")
        self.assertEqual(row["live"], "running")
        self.assertEqual(row["live_model"], "opencode/beam-contributor#max")
        self.assertEqual(len(row["jobs"]), 1)

    def test_status_unknown_unit(self) -> None:
        code, _out, err = self.run_cli("status", "--task", "demo", "--unit", "nope")
        self.assertEqual(code, 2)
        self.assertIn("unknown unit", err)

    def test_status_unrecorded_session(self) -> None:
        manifest = tasklib.load("demo")
        manifest["units"]["u3"] = tasklib.unit_template("u3", "x", ["src/c.ts"])
        tasklib.save("demo", manifest)
        code, out, err = self.run_cli("status", "--task", "demo")
        self.assertEqual(code, 0, err)
        self.assertIn("unrecorded", out)

    # ----------------------------------------------------------------- probe

    def test_probe_clean_exits_zero(self) -> None:
        code, out, err = self.run_cli("probe", "--task", "demo", "--unit", "u2")
        self.assertEqual(code, 0, err)
        self.assertIn("ok", out)

    def test_probe_detects_message_rate_limit(self) -> None:
        code, out, err = self.run_cli("probe", "--task", "demo", "--unit", "u1")
        self.assertEqual(code, 1, err)
        self.assertIn("RATE LIMITED", out)
        self.assertIn("beam-contributor", out)

    def test_probe_detects_log_rate_limit(self) -> None:
        from datetime import datetime, timezone

        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        (self.root / "opencode.log").write_text(
            f"timestamp={stamp} level=ERROR message=\"Failed to drain Session\" "
            f"cause=\"AI.Error.QuotaExceeded: Rate limit exceeded\" role=server sessionID={CLEAN}\n"
        )
        code, _out, err = self.run_cli("probe", "--task", "demo", "--unit", "u2")
        self.assertEqual(code, 1, err)

    def test_probe_record_writes_call(self) -> None:
        code, _out, err = self.run_cli("probe", "--task", "demo", "--unit", "u1", "--record")
        self.assertEqual(code, 1, err)
        manifest = tasklib.load("demo")
        self.assertTrue(
            any(
                call.get("unit") == "u1"
                and call.get("error")
                and tasklib.RATE_RE.search(call["error"])
                for call in manifest["calls"]
            )
        )

    # --------------------------------------------------------------- orphans

    def test_orphans_lists_task_owned_idle_shell_only(self) -> None:
        code, out, err = self.run_cli("orphans", "--task", "demo")
        self.assertEqual(code, 1, err)
        self.assertIn("sh_idle", out)
        self.assertIn("u3", out)
        self.assertNotIn("sh_busy", out)
        self.assertNotIn("sh_foreign", out)

    def test_orphans_json_shape(self) -> None:
        code, out, err = self.run_cli("orphans", "--task", "demo", "--json")
        self.assertEqual(code, 1, err)
        payload = json.loads(out)
        self.assertEqual([row["job"] for row in payload["orphans"]], ["sh_idle"])
        row = payload["orphans"][0]
        self.assertEqual(row["unit"], "u3")
        self.assertEqual(row["session"], IDLE)
        self.assertEqual(row["session_outcome"], "succeeded")
        self.assertGreaterEqual(row["age_min"], 29)
        # Active-but-old shells are suspects, not orphans: sh_1 belongs to SES
        # (still active) and ran 30m, so it must be visible instead of hidden.
        self.assertIn("suspects", payload)
        self.assertEqual([row["job"] for row in payload["suspects"]], ["sh_1"])

    def test_orphans_all_includes_foreign(self) -> None:
        code, out, err = self.run_cli("orphans", "--task", "demo", "--all")
        self.assertEqual(code, 1, err)
        self.assertIn("sh_idle", out)
        self.assertIn("sh_foreign", out)

    def test_orphans_cancel_task_owned(self) -> None:
        code, out, err = self.run_cli(
            "orphans", "--task", "demo", "--cancel", "--reason", "stale test"
        )
        self.assertEqual(code, 0, err)
        self.assertIn("cancelled: sh_idle", out)
        calls = self.stub_calls()
        self.assertIn("post /api/experimental/job/sh_idle/cancel", calls)
        self.assertNotIn("post /api/experimental/job/sh_foreign/cancel", calls)

    def test_orphans_cancel_refuses_foreign_without_allow(self) -> None:
        code, out, err = self.run_cli("orphans", "--task", "demo", "--all", "--cancel")
        self.assertEqual(code, 2, err)
        self.assertIn("refused", out)
        self.assertNotIn("post /api/experimental/job/sh_foreign/cancel", self.stub_calls())

    def test_orphans_none_when_no_idle_jobs(self) -> None:
        manifest = tasklib.load("demo")
        manifest["units"]["u3"]["session"] = BUSY
        tasklib.save("demo", manifest)
        # sh_idle is now foreign (IDLE no longer recorded), so orphans is empty.
        # sh_1 (SES, active, 30m old) is a suspect, so exit is 1 (attention).
        code, out, err = self.run_cli("orphans", "--task", "demo")
        self.assertEqual(code, 1, err)
        payload = json.loads(self.run_cli("orphans", "--task", "demo", "--json")[1])
        self.assertEqual(payload["orphans"], [])
        self.assertEqual([row["job"] for row in payload["suspects"]], ["sh_1"])

    def test_orphans_clean_when_no_old_jobs(self) -> None:
        code, out, err = self.run_cli("orphans", "--task", "demo", "--min-age", "9999")
        self.assertEqual(code, 0, err)
        payload = json.loads(self.run_cli("orphans", "--task", "demo", "--json", "--min-age", "9999")[1])
        self.assertEqual(payload["orphans"], [])
        self.assertEqual(payload["suspects"], [])

    # ------------------------------------------------------------- interrupt

    def test_interrupt_known_session(self) -> None:
        code, out, err = self.run_cli(
            "interrupt", "--task", "demo", "--unit", "u1", "--reason", "rate limited"
        )
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertTrue(payload["result"]["interrupted"])
        self.assertIn("interrupt", self.stub_calls())
        manifest = tasklib.load("demo")
        self.assertTrue(
            any(call.get("outcome") == "interrupted" for call in manifest["calls"])
        )

    def test_interrupt_refuses_foreign_session(self) -> None:
        code, _out, err = self.run_cli(
            "interrupt", "--task", "demo", "--session", "ses_FOREIGN999",
            "--reason", "x",
        )
        self.assertEqual(code, 2)
        self.assertIn("not recorded", err)
        self.assertNotIn("interrupt", self.stub_calls())

    def test_interrupt_allows_caller_subtree(self) -> None:
        code, out, err = self.run_cli(
            "interrupt", "--task", "demo", "--unit", "u1", "--reason", "x",
            "--caller", PARENT,
        )
        self.assertEqual(code, 0, err)
        self.assertIn("interrupted", out)

    def test_interrupt_refuses_outside_caller_subtree(self) -> None:
        code, _out, err = self.run_cli(
            "interrupt", "--task", "demo", "--unit", "u1", "--reason", "x",
            "--caller", CLEAN,
        )
        self.assertEqual(code, 2)
        self.assertIn("subtree", err)
        self.assertNotIn("post /api/session", self.stub_calls())

    def test_known_sessions_includes_reviewers_and_calls(self) -> None:
        manifest = tasklib.load("demo")
        manifest["units"]["u1"]["reviewer_sessions"] = ["ses_REV1"]
        manifest["units"]["u1"]["pipeline_sessions"] = ["ses_ROOT1"]
        manifest["calls"].append({"unit": "u2", "session": "ses_CALL1", "role": "worker"})
        known = supervise.known_sessions(manifest)
        self.assertEqual(known["ses_REV1"], "u1")
        self.assertEqual(known["ses_ROOT1"], "u1")
        self.assertEqual(known["ses_CALL1"], "u2")
        self.assertEqual(supervise.pipeline_sessions(manifest), {"ses_ROOT1"})

    def test_interrupt_pipeline_root_outside_subtree(self) -> None:
        manifest = tasklib.load("demo")
        manifest["units"]["u1"]["pipeline_sessions"] = [SES]
        tasklib.save("demo", manifest)
        code, out, err = self.run_cli(
            "interrupt", "--task", "demo", "--unit", "u1", "--reason", "x",
            "--caller", CLEAN,
        )
        self.assertEqual(code, 0, err)
        self.assertIn("interrupted", out)

    def test_interrupt_unit_without_session(self) -> None:
        manifest = tasklib.load("demo")
        manifest["units"]["u1"]["session"] = None
        tasklib.save("demo", manifest)
        code, _out, err = self.run_cli(
            "interrupt", "--task", "demo", "--unit", "u1", "--reason", "x"
        )
        self.assertEqual(code, 2)
        self.assertIn("no recorded session", err)

    # ------------------------------------------------------------ cancel job

    def test_cancel_job(self) -> None:
        code, out, err = self.run_cli("cancel-job", "--task", "demo", "--job", "sh_1")
        self.assertEqual(code, 0, err)
        self.assertIn("sh_1", out)
        self.assertIn("cancel", self.stub_calls())

    def test_cancel_job_refuses_unowned_job(self) -> None:
        code, _out, err = self.run_cli(
            "cancel-job", "--task", "demo", "--job", "sh_unknown"
        )
        self.assertEqual(code, 2)
        self.assertIn("not found", err)
        self.assertNotIn("cancel", self.stub_calls())


if __name__ == "__main__":
    unittest.main()
