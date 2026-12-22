#!/usr/bin/env python3
"""Tests for scripts/watchdog.py stale-lease backup reaper."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import programlib  # noqa: E402
import supervision  # noqa: E402
import tasklib  # noqa: E402
import watchdog  # noqa: E402

SHA = "a" * 40
OLD = "2026-01-01T00:00:00Z"
NOW = tasklib.parse_time("2026-01-02T01:00:00Z").timestamp()


class FakeApi:
    def __init__(self) -> None:
        self.interrupted: list[str] = []
        self.cancelled: list[str] = []
        self.live: set[str] = set()

    def active_sessions(self) -> dict:
        return {session: {} for session in self.live}

    def interrupt(self, session: str) -> None:
        self.interrupted.append(session)

    def cancel_session_jobs(self, session: str) -> list[str]:
        self.cancelled.append(session)
        return ["job_1"]


class WatchdogTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(dir="/tmp/opencode")
        self.root = Path(self.temp.name)
        self.old_root = tasklib.ROOT
        tasklib.ROOT = self.root
        self.addCleanup(self._cleanup)
        self.api = FakeApi()
        self.killed: list[tuple] = []

    def _cleanup(self) -> None:
        tasklib.ROOT = self.old_root
        self.temp.cleanup()

    def kill_fn(self, pgid, grace_s=2.0):
        self.killed.append((pgid, grace_s))
        return ["SIGTERM"]

    def make_program(self, quest_state: str = "active") -> None:
        repo = self.root / "repo"
        repo.mkdir()
        programlib.init_program("demo", str(repo), "main")
        plan = self.root / "q1.plan.json"
        plan.write_text(
            json.dumps(
                {
                    "task": "ignored",
                    "target": {"repo": str(repo), "ref": "main"},
                    "units": [{"id": "u1", "objective": "x", "owned_paths": ["src/x.py"]}],
                }
            )
        )
        programlib.add_quest("demo", "q1", str(plan))
        program = programlib.load("demo")
        program["quests"][0]["state"] = quest_state
        program["quests"][0]["task"] = "demo-q1"
        programlib.save(program)

    def make_task(self, task: str = "demo-q1", *, started_at: str | None = None) -> None:
        manifest = tasklib.new_manifest(task, str(self.root / "repo"), "main", start_sha=SHA)
        unit = tasklib.unit_template(
            "u1", "x", ["src/x.py"], state="running", session="ses_worker"
        )
        unit["reviewer_sessions"] = ["ses_reviewer"]
        unit["critic_sessions"] = ["ses_critic"]
        unit["started_at"] = started_at
        manifest["units"]["u1"] = unit
        tasklib.ensure_dirs(task)
        tasklib.save(task, manifest)

    def test_stale_child_lease_kills_group_cleans_sessions_and_blocks_program(self) -> None:
        self.make_program()
        self.make_task()
        store = programlib.supervision.LeaseStore(programlib.leases_dir("demo"))
        store.write(
            "child-q1-1",
            {
                "kind": "run-child",
                "program": "demo",
                "quest": "q1",
                "task": "demo-q1",
                "owner_pid": 999999,
                "pid": 54321,
                "pgid": 54321,
                "heartbeat_at": OLD,
                "state": "active",
            },
        )
        result = watchdog.scan(
            self.root,
            now=NOW,
            stale_seconds=60,
            alive_fn=lambda pid: False,
            kill_fn=self.kill_fn,
            api_factory=lambda: self.api,
        )
        self.assertEqual(len(result["actions"]), 1)
        action = result["actions"][0]
        self.assertEqual(action["action"], "killed_process_group")
        self.assertEqual(self.killed[0][0], 54321)
        self.assertIn("ses_worker", self.api.interrupted)
        self.assertIn("ses_reviewer", self.api.interrupted)
        self.assertIn("ses_critic", self.api.interrupted)
        self.assertIn("ses_worker", self.api.cancelled)
        self.assertFalse(store.path_for("child-q1-1").exists())
        program = programlib.load("demo")
        self.assertEqual(program["state"], "blocked")
        self.assertEqual(program["quests"][0]["state"], "blocked")
        self.assertTrue((programlib.program_dir("demo") / "stop-card.json").exists())
        manifest = tasklib.load("demo-q1")
        self.assertEqual(manifest["units"]["u1"]["state"], "blocked")
        self.assertTrue((self.root / "watchdog-events.jsonl").exists())

    def test_stale_session_lease_is_stopped(self) -> None:
        self.make_task("plain")
        store = supervision.LeaseStore(tasklib.task_dir("plain") / "leases")
        store.write(
            "ses_dead",
            {
                "kind": "session",
                "task": "plain",
                "session": "ses_dead",
                "owner_pid": 999999,
                "heartbeat_at": OLD,
                "state": "active",
            },
        )
        result = watchdog.scan(
            self.root,
            now=NOW,
            alive_fn=lambda pid: False,
            kill_fn=self.kill_fn,
            api_factory=lambda: self.api,
        )
        self.assertEqual(result["actions"][0]["action"], "stopped_session")
        self.assertEqual(self.api.interrupted, ["ses_dead"])
        self.assertEqual(self.api.cancelled, ["ses_dead"])

    def test_fresh_lease_is_skipped_and_dry_run_does_not_act(self) -> None:
        self.make_program()
        self.make_task()
        store = programlib.supervision.LeaseStore(programlib.leases_dir("demo"))
        fresh = {
            "kind": "run-child",
            "program": "demo",
            "quest": "q1",
            "task": "demo-q1",
            "owner_pid": 1234,
            "pgid": 1234,
            "heartbeat_at": "2026-01-02T00:59:30Z",
            "state": "active",
        }
        store.write("fresh", fresh)
        result = watchdog.scan(
            self.root,
            now=NOW,
            stale_seconds=60,
            alive_fn=lambda pid: True,
            kill_fn=self.kill_fn,
            api_factory=lambda: self.api,
        )
        self.assertEqual(result["actions"], [])
        self.assertTrue(store.path_for("fresh").exists())

        stale = dict(fresh, owner_pid=999999, heartbeat_at=OLD)
        store.write("stale", stale)
        dry = watchdog.scan(
            self.root,
            now=NOW,
            stale_seconds=60,
            alive_fn=lambda pid: False,
            kill_fn=self.kill_fn,
            api_factory=lambda: self.api,
            dry_run=True,
        )
        self.assertEqual(dry["actions"][0]["action"], "would_reap")
        self.assertEqual(self.killed, [])
        self.assertTrue(store.path_for("stale").exists())

    def test_stale_session_lease_blocks_its_unit(self) -> None:
        self.make_task("plain", started_at=OLD)
        store = supervision.LeaseStore(tasklib.task_dir("plain") / "leases")
        store.write(
            "ses_dead",
            {
                "kind": "session",
                "task": "plain",
                "unit": "u1",
                "session": "ses_dead",
                "owner_pid": 999999,
                "heartbeat_at": OLD,
                "state": "active",
            },
        )
        self.api.live = {"ses_dead"}
        result = watchdog.scan(
            self.root,
            now=NOW,
            stale_seconds=60,
            alive_fn=lambda pid: False,
            kill_fn=self.kill_fn,
            api_factory=lambda: self.api,
        )
        self.assertEqual(result["actions"][0]["action"], "stopped_session")
        manifest = tasklib.load("plain")
        self.assertEqual(manifest["units"]["u1"]["state"], "blocked")
        self.assertIn("watchdog reaped stale", manifest["units"]["u1"]["note"])
        self.assertFalse(store.path_for("ses_dead").exists())

    def test_manifest_ignores_historical_pipeline_session(self) -> None:
        self.make_task("plain", started_at=OLD)
        manifest = tasklib.load("plain")
        manifest["units"]["u1"]["pipeline_sessions"] = ["ses_worker", "ses_old"]
        tasklib.save("plain", manifest)
        self.api.live = {"ses_old"}
        result = watchdog.scan(
            self.root,
            now=NOW,
            stale_seconds=60,
            alive_fn=lambda pid: False,
            kill_fn=self.kill_fn,
            api_factory=lambda: self.api,
        )
        self.assertEqual(result["actions"], [])
        self.assertEqual(tasklib.load("plain")["units"]["u1"]["state"], "running")

    def test_manifest_liveness_failure_fails_closed(self) -> None:
        class BrokenApi(FakeApi):
            def active_sessions(self) -> dict:
                raise RuntimeError("api unavailable")

        self.make_task("plain", started_at=OLD)
        api = BrokenApi()
        result = watchdog.scan(
            self.root,
            now=NOW,
            stale_seconds=60,
            alive_fn=lambda pid: False,
            kill_fn=self.kill_fn,
            api_factory=lambda: api,
        )
        self.assertEqual(result["actions"], [])
        self.assertTrue(
            any(item.get("reason") == "session live check unavailable" for item in result["skipped"])
        )
        self.assertEqual(tasklib.load("plain")["units"]["u1"]["state"], "running")

    def test_fresh_session_lease_covers_recorded_session(self) -> None:
        self.make_task("plain", started_at=OLD)
        store = supervision.LeaseStore(tasklib.task_dir("plain") / "leases")
        store.write(
            "ses_fresh",
            {
                "kind": "session",
                "task": "plain",
                "unit": "u1",
                "session": "ses_worker",
                "owner_pid": 1234,
                "heartbeat_at": "2026-01-02T00:59:30Z",
                "state": "active",
            },
        )
        self.api.live = {"ses_worker"}
        result = watchdog.scan(
            self.root,
            now=NOW,
            stale_seconds=60,
            alive_fn=lambda pid: True,
            kill_fn=self.kill_fn,
            api_factory=lambda: self.api,
        )
        self.assertEqual(result["actions"], [])
        self.assertEqual(self.api.interrupted, [])
        self.assertEqual(tasklib.load("plain")["units"]["u1"]["state"], "running")

    def test_manifest_stop_failure_leaves_unit_active(self) -> None:
        class FailingStopApi(FakeApi):
            def __init__(self) -> None:
                super().__init__()
                self.live = {"ses_worker"}

            def interrupt(self, session: str) -> None:
                raise RuntimeError("interrupt refused")

            def cancel_session_jobs(self, session: str) -> list[str]:
                raise RuntimeError("cancel refused")

        self.make_task("plain", started_at=OLD)
        api = FailingStopApi()
        result = watchdog.scan(
            self.root,
            now=NOW,
            stale_seconds=60,
            alive_fn=lambda pid: False,
            kill_fn=self.kill_fn,
            api_factory=lambda: api,
        )
        self.assertEqual(result["actions"][0]["action"], "stop_failed")
        self.assertEqual(tasklib.load("plain")["units"]["u1"]["state"], "running")

    def test_failed_session_lease_stop_keeps_lease_for_retry(self) -> None:
        class FailingStopApi(FakeApi):
            def interrupt(self, session: str) -> None:
                raise RuntimeError("interrupt refused")

            def cancel_session_jobs(self, session: str) -> list[str]:
                raise RuntimeError("cancel refused")

        self.make_task("plain")
        store = supervision.LeaseStore(tasklib.task_dir("plain") / "leases")
        store.write(
            "ses_dead",
            {
                "kind": "session",
                "task": "plain",
                "session": "ses_dead",
                "owner_pid": 999999,
                "heartbeat_at": OLD,
                "state": "active",
            },
        )
        result = watchdog.scan(
            self.root,
            now=NOW,
            stale_seconds=60,
            alive_fn=lambda pid: False,
            kill_fn=self.kill_fn,
            api_factory=lambda: FailingStopApi(),
        )
        self.assertEqual(result["actions"][0]["action"], "stop_failed")
        self.assertTrue(store.path_for("ses_dead").exists())

    def test_stale_manifest_live_session_without_lease_is_stopped_and_blocked(self) -> None:
        self.make_program()
        self.make_task("demo-q1", started_at=OLD)
        manifest = tasklib.load("demo-q1")
        manifest["quest"] = {"id": "q1", "program": "demo"}
        tasklib.save("demo-q1", manifest)
        self.api.live = {"ses_worker"}
        result = watchdog.scan(
            self.root,
            now=NOW,
            stale_seconds=60,
            alive_fn=lambda pid: False,
            kill_fn=self.kill_fn,
            api_factory=lambda: self.api,
        )
        self.assertEqual(len(result["actions"]), 1)
        action = result["actions"][0]
        self.assertEqual(action["source"], "manifest")
        self.assertEqual(action["action"], "stopped_manifest_sessions")
        self.assertEqual(action["sessions"], ["ses_worker"])
        self.assertEqual(self.api.interrupted, ["ses_worker"])
        self.assertEqual(self.api.cancelled, ["ses_worker"])
        updated = tasklib.load("demo-q1")
        self.assertEqual(updated["units"]["u1"]["state"], "blocked")
        self.assertIn("watchdog reaped stale manifest unit", updated["units"]["u1"]["note"])
        program = programlib.load("demo")
        self.assertEqual(program["state"], "blocked")
        self.assertEqual(program["quests"][0]["state"], "blocked")
        self.assertTrue((self.root / "watchdog-events.jsonl").exists())
        events = (tasklib.task_dir("demo-q1") / "events.jsonl").read_text()
        self.assertIn("watchdog_stop", events)

    def test_manifest_unit_with_idle_sessions_is_skipped(self) -> None:
        self.make_task("plain", started_at=OLD)
        result = watchdog.scan(
            self.root,
            now=NOW,
            stale_seconds=60,
            alive_fn=lambda pid: False,
            kill_fn=self.kill_fn,
            api_factory=lambda: self.api,
        )
        self.assertEqual(result["actions"], [])
        self.assertTrue(any(item.get("reason") == "no live recorded session" for item in result["skipped"]))
        self.assertEqual(tasklib.load("plain")["units"]["u1"]["state"], "running")

    def test_manifest_task_under_fresh_child_lease_is_skipped(self) -> None:
        self.make_program()
        self.make_task("demo-q1", started_at=OLD)
        self.api.live = {"ses_worker", "ses_reviewer", "ses_critic"}
        store = programlib.supervision.LeaseStore(programlib.leases_dir("demo"))
        store.write(
            "child-q1-fresh",
            {
                "kind": "run-child",
                "program": "demo",
                "quest": "q1",
                "task": "demo-q1",
                "owner_pid": 1234,
                "heartbeat_at": "2026-01-02T00:59:30Z",
                "state": "active",
            },
        )
        result = watchdog.scan(
            self.root,
            now=NOW,
            stale_seconds=60,
            alive_fn=lambda pid: True,
            kill_fn=self.kill_fn,
            api_factory=lambda: self.api,
        )
        self.assertEqual(result["actions"], [])
        self.assertEqual(self.api.interrupted, [])
        self.assertTrue(any(item.get("reason") == "covered by active lease" for item in result["skipped"]))

    def test_manifest_dry_run_does_not_stop(self) -> None:
        self.make_task("plain", started_at=OLD)
        self.api.live = {"ses_worker"}
        result = watchdog.scan(
            self.root,
            now=NOW,
            stale_seconds=60,
            alive_fn=lambda pid: False,
            kill_fn=self.kill_fn,
            api_factory=lambda: self.api,
            dry_run=True,
        )
        self.assertEqual(result["actions"][0]["action"], "would_reap")
        self.assertEqual(self.api.interrupted, [])
        self.assertEqual(tasklib.load("plain")["units"]["u1"]["state"], "running")

    def test_done_lease_is_ignored(self) -> None:
        self.make_program()
        store = programlib.supervision.LeaseStore(programlib.leases_dir("demo"))
        store.write(
            "done",
            {
                "kind": "run-child",
                "owner_pid": 999999,
                "pgid": 123,
                "state": "done",
                "heartbeat_at": OLD,
            },
        )
        result = watchdog.scan(
            self.root, now=NOW, alive_fn=lambda pid: False, kill_fn=self.kill_fn
        )
        self.assertEqual(result["actions"], [])
        self.assertTrue(store.path_for("done").exists())


if __name__ == "__main__":
    unittest.main()
