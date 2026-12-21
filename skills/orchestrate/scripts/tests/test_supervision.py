#!/usr/bin/env python3
"""Tests for scripts/supervision.py: leases, process groups, bounded waits."""

from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import supervision  # noqa: E402


class FakeClock:
    def __init__(self, start: float = 0.0) -> None:
        self.value = start

    def monotonic(self) -> float:
        return self.value

    def wall(self) -> float:
        return 1000.0 + self.value

    def sleep(self, seconds: float) -> None:
        self.value += max(0.0, seconds)


class WaitForSessionTests(unittest.TestCase):
    def wait(self, **overrides):
        clock = FakeClock()
        kwargs = {
            "session": "ses_1",
            "active_fn": lambda: {"ses_1": {}},
            "info_fn": lambda: {"id": "ses_1", "outcome": None},
            "soft_s": 5,
            "hard_s": 100,
            "grace_s": 2,
            "poll_s": 1,
            "clock": clock.monotonic,
            "wall_clock": clock.wall,
            "sleep": clock.sleep,
        }
        kwargs.update(overrides)
        return supervision.wait_for_session(**kwargs), clock

    def test_returns_idle_when_session_not_active(self) -> None:
        outcome, _clock = self.wait(active_fn=lambda: {})
        self.assertEqual(outcome, "idle")

    def test_returns_terminal_outcome(self) -> None:
        outcome, _clock = self.wait(info_fn=lambda: {"outcome": "failed"})
        self.assertEqual(outcome, "failed")

    def test_silent_session_stalls_after_soft_plus_grace(self) -> None:
        with self.assertRaises(supervision.SessionStalled) as caught:
            self.wait()
        self.assertIn("no progress", str(caught.exception))
        self.assertEqual(caught.exception.session, "ses_1")

    def test_hard_deadline_stalls_even_with_activity(self) -> None:
        state = {"active": True}

        def info():
            return {"outcome": None, "time": {"updated": 1000.0 + 100.0 + clock.value}}

        clock_holder = []
        clock = FakeClock()

        def active():
            return {"ses_1": {}} if state["active"] else {}

        clock_holder.append(clock)
        with self.assertRaises(supervision.SessionStalled) as caught:
            supervision.wait_for_session(
                session="ses_1",
                active_fn=active,
                info_fn=info,
                messages_fn=lambda: [{"time": {"updated": 1000.0 + clock.value}}],
                soft_s=100,
                hard_s=3,
                grace_s=5,
                poll_s=1,
                clock=clock.monotonic,
                wall_clock=clock.wall,
                sleep=clock.sleep,
            )
        self.assertIn("hard deadline", str(caught.exception))

    def test_rate_limit_probe_classifies_instead_of_stall(self) -> None:
        with self.assertRaises(supervision.SessionRateLimited) as caught:
            self.wait(rate_limit_probe=lambda: "429 Too Many Requests")
        self.assertIn("429", str(caught.exception))

    def test_progress_resets_soft_window(self) -> None:
        clock = FakeClock()
        calls = {"active": 0}

        def active():
            calls["active"] += 1
            if calls["active"] >= 6:
                return {}
            return {"ses_1": {}}

        def info():
            return {"outcome": None, "time": {"updated": 1000.0 + clock.value}}

        outcome = supervision.wait_for_session(
            session="ses_1",
            active_fn=active,
            info_fn=info,
            soft_s=2,
            hard_s=100,
            grace_s=2,
            poll_s=1,
            clock=clock.monotonic,
            wall_clock=clock.wall,
            sleep=clock.sleep,
        )
        self.assertEqual(outcome, "idle")
        self.assertGreaterEqual(clock.value, 5.0)


class LeaseTests(unittest.TestCase):
    def test_lease_write_update_list_remove(self) -> None:
        with tempfile.TemporaryDirectory(dir="/tmp/opencode") as directory:
            store = supervision.LeaseStore(directory)
            store.write("run/a", {"kind": "run-child", "pid": 123})
            store.update("run/a", heartbeat_at="2026-01-01T00:00:00Z")
            loaded = store.read("run/a")
            self.assertEqual(loaded["kind"], "run-child")
            self.assertEqual(loaded["heartbeat_at"], "2026-01-01T00:00:00Z")
            self.assertEqual(len(store.list()), 1)
            store.remove("run/a")
            self.assertEqual(store.list(), [])


class ProcessGroupTests(unittest.TestCase):
    def test_output_capture_and_exit_code(self) -> None:
        result = supervision.run_process_group(
            "printf 'hello'; printf 'warn' >&2; exit 3",
            shell=True,
            timeout_s=5,
            poll_s=0.01,
        )
        self.assertEqual(result["exit"], 3)
        self.assertFalse(result["timed_out"])
        self.assertEqual(result["stdout"], "hello")
        self.assertEqual(result["stderr"], "warn")

    def test_timeout_kills_process_group_including_grandchild(self) -> None:
        with tempfile.TemporaryDirectory(dir="/tmp/opencode") as directory:
            pidfile = Path(directory) / "child.pid"
            result = supervision.run_process_group(
                f"sleep 30 & echo $! > {pidfile}; wait",
                shell=True,
                timeout_s=0.25,
                grace_s=0.2,
                poll_s=0.02,
            )
            self.assertTrue(result["timed_out"])
            self.assertEqual(result["exit"], 124)
            child_pid = int(pidfile.read_text().strip())
            deadline = time.monotonic() + 1.0
            alive = True
            while time.monotonic() < deadline:
                try:
                    os.kill(child_pid, 0)
                except ProcessLookupError:
                    alive = False
                    break
                time.sleep(0.02)
            self.assertFalse(alive, "grandchild survived process group timeout")

    def test_supervised_process_times_out_silent_child(self) -> None:
        with tempfile.TemporaryDirectory(dir="/tmp/opencode") as directory:
            root = Path(directory)
            child = supervision.SupervisedProcess(
                ["/bin/sh", "-c", "sleep 30"],
                cwd=root,
                log_dir=root / "logs",
                heartbeat=root / "heartbeat",
                soft_s=0.25,
                hard_s=5,
                poll_s=0.02,
            )
            child.start()
            result = child.wait()
            self.assertTrue(result["timed_out"])
            self.assertEqual(result["exit"], 124)
            self.assertIn("no progress", result["reason"])

    def test_supervised_process_heartbeat_progress_avoids_soft_timeout(self) -> None:
        with tempfile.TemporaryDirectory(dir="/tmp/opencode") as directory:
            root = Path(directory)
            script = root / "tick.py"
            script.write_text(
                "import os, time\n"
                "from pathlib import Path\n"
                "hb = Path(os.environ['ORCHESTRATE_HEARTBEAT'])\n"
                "for _ in range(4):\n"
                "    hb.write_text('tick')\n"
                "    time.sleep(0.12)\n"
            )
            child = supervision.SupervisedProcess(
                [sys.executable, str(script)],
                cwd=root,
                log_dir=root / "logs",
                heartbeat=root / "heartbeat",
                soft_s=0.25,
                hard_s=5,
                poll_s=0.02,
            )
            child.start()
            result = child.wait()
            self.assertFalse(result["timed_out"], result)
            self.assertEqual(result["exit"], 0)

    def test_supervised_process_lease_is_registered_and_removed(self) -> None:
        with tempfile.TemporaryDirectory(dir="/tmp/opencode") as directory:
            root = Path(directory)
            store = supervision.LeaseStore(root / "leases")
            child = supervision.SupervisedProcess(
                [sys.executable, "-c", "print('ok')"],
                cwd=root,
                log_dir=root / "logs",
                heartbeat=root / "heartbeat",
                soft_s=5,
                hard_s=10,
                lease_store=store,
                lease_id="child-1",
                lease_fields={"task": "demo"},
                poll_s=0.01,
            )
            child.start()
            self.assertIsNotNone(store.read("child-1"))
            result = child.wait()
            self.assertEqual(result["exit"], 0)
            self.assertIsNone(store.read("child-1"))


class StopSessionTests(unittest.TestCase):
    def test_stop_session_interrupts_and_cancels_jobs(self) -> None:
        calls = []

        class Api:
            def interrupt(self, session):
                calls.append(("interrupt", session))

            def cancel_session_jobs(self, session):
                calls.append(("cancel", session))
                return ["job_1", "job_2"]

        result = supervision.stop_session(Api(), "ses_1", "stalled")
        self.assertEqual(
            calls, [("interrupt", "ses_1"), ("cancel", "ses_1")]
        )
        self.assertEqual(result["cancelled_jobs"], ["job_1", "job_2"])
        self.assertIn("cancel_jobs", result["actions"])
        self.assertEqual(result["errors"], [])


if __name__ == "__main__":
    unittest.main()
