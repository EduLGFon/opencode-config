#!/usr/bin/env python3
"""Tests for scripts/pipeline.py with fake sessions and a fake integrator."""

from __future__ import annotations

import copy
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pipeline  # noqa: E402
import rate_limits  # noqa: E402
import supervision  # noqa: E402
import tasklib  # noqa: E402

SHA = "a" * 40
SHA2 = "b" * 40
MERGE = "c" * 40
SHA3 = "d" * 40
FENCE = chr(96) * 3


def worker_report(status: str = "DONE", sha: str = SHA, exit_code: int = 0) -> dict:
    return {
        "version": 1,
        "unit": "u1",
        "role": "worker",
        "status": status,
        "sha": sha,
        "files": ["src/x.py"],
        "commands": [{"cmd": "test", "exit": exit_code}],
        "acceptance": [{"criterion": "works", "evidence": "ok", "pass": exit_code == 0}],
        "findings": [],
        "notes": status.lower(),
    }


def reviewer_report(status: str = "PASS", findings: list | None = None, exit_code: int = 0) -> dict:
    return {
        "version": 1,
        "unit": "u1",
        "role": "reviewer",
        "status": status,
        "sha": None,
        "files": [],
        "commands": [{"cmd": "test", "exit": exit_code}],
        "acceptance": [{"criterion": "works", "evidence": "ok", "pass": exit_code == 0}],
        "findings": findings or [],
        "family": "placeholder",
        "notes": "",
    }


def critic_report(status: str = "PASS", findings: list | None = None) -> dict:
    return {
        "version": 1,
        "unit": "u1",
        "role": "critic",
        "status": status,
        "sha": None,
        "files": [],
        "findings": findings or [],
        "family": "placeholder",
        "notes": "",
    }


class ScriptedApi:
    def __init__(self, workers: list[dict], reviewers: list[dict], critics: list[dict] | None = None) -> None:
        self.workers = list(workers)
        self.reviewers = list(reviewers)
        self.critics = list(critics or [])
        self.sessions: dict[str, dict] = {}
        self.prompts: list[tuple[str, str]] = []
        self.switches: list[tuple[str, str]] = []
        self.worker_sha: str | None = None
        self.launched_reviewers = 0
        self.launched_critics = 0
        self.fail_models: set[str] = set()
        self.interrupted: list[str] = []
        self.counter = 0

    def create_session(self, *, agent, model, directory, title, parent=None, permissions=None):
        self.counter += 1
        session = f"ses_{self.counter}"
        self.sessions[session] = {
            "id": session,
            "agent": agent,
            "model": model,
            "directory": str(directory),
            "text": "",
            "failed": model in self.fail_models,
        }
        return {"id": session}

    def session(self, session: str) -> dict:
        info = self.sessions[session]
        return {"id": session, "outcome": "failed" if info.get("failed") else "succeeded"}

    def failure(self, session: str) -> dict | None:
        if self.sessions[session].get("failed"):
            return {"message": "Model is unavailable."}
        return None

    def prompt(self, session: str, text: str) -> None:
        info = self.sessions[session]
        self.prompts.append((session, text))
        if info["agent"] == "reviewer":
            self.launched_reviewers += 1
        if info["agent"] == "critic":
            self.launched_critics += 1
        if info.get("failed"):
            info["text"] = ""
            return
        if info["agent"] == "worker":
            report = copy.deepcopy(self.workers.pop(0))
            self.worker_sha = report.get("sha")
        elif info["agent"] == "critic":
            report = copy.deepcopy(self.critics.pop(0) if self.critics else critic_report())
            report["sha"] = self.worker_sha
            report["family"] = tasklib.model_family(info["model"]) or report["family"]
        else:
            report = copy.deepcopy(self.reviewers.pop(0))
            report["sha"] = self.worker_sha
            report["family"] = tasklib.model_family(info["model"]) or report["family"]
        info["text"] = FENCE + "json\n" + json.dumps(report) + "\n" + FENCE

    def wait(self, session: str, **kwargs) -> None:
        return None

    def cancel_session_jobs(self, session: str) -> list[str]:
        return []

    def last_assistant_text(self, session: str) -> str:
        return self.sessions[session]["text"]

    def usage(self, session: str) -> dict:
        info = self.sessions[session]
        return {
            "tokens_in": 100,
            "tokens_out": 50,
            "reasoning": 5,
            "cache_read": 0,
            "cache_write": 0,
            "cost_usd": 0.0,
            "model": info["model"],
        }

    def switch_model(self, session: str, model: str) -> None:
        self.switches.append((session, model))
        self.sessions[session]["model"] = model

    def interrupt(self, session: str) -> None:
        self.interrupted.append(session)


class FakeIntegrator:
    def __init__(self, store, task: str, uid: str) -> None:
        self.store = store
        self.task = task
        self.uid = uid
        self.calls = 0

    def run(self) -> dict:
        self.calls += 1

        def record(manifest: dict) -> None:
            unit = manifest["units"][self.uid]
            unit["state"] = "merged"
            unit["merge_sha"] = MERGE
            manifest.setdefault("target", {})["final_sha"] = MERGE

        self.store.update(record)
        return {"ok": True, "merged": True, "merge_sha": MERGE}


class PipelineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="pipeline-", dir="/tmp/opencode"))
        self.old_root = tasklib.ROOT
        tasklib.ROOT = self.root
        self.addCleanup(self._cleanup)
        self.brief_path = self.root / "brief.md"
        self.brief_path.write_text("brief\n")
        self.integrators: list[FakeIntegrator] = []

    def _cleanup(self) -> None:
        tasklib.ROOT = self.old_root
        shutil.rmtree(self.root, ignore_errors=True)

    def test_summary_is_compact(self) -> None:
        result = {
            "task": "demo",
            "ok": True,
            "merged": 1,
            "target": "a" * 40,
            "owner_ok": True,
            "units": {
                "u1": {"unit": "u1", "action": "merged", "merge_sha": "b" * 40},
                "u2": {"unit": "u2", "action": "blocked", "error": "missing context"},
            },
        }
        lines = pipeline.summary_lines(result)
        self.assertEqual(lines[0], "demo: ok merged=1 target=" + "a" * 12)
        self.assertIn("u1 merged merge=" + "b" * 12, lines)
        self.assertIn("u2 blocked: missing context", lines)
        self.assertNotIn("checks", "\n".join(lines))

    def make_manifest(self, *, units: dict | None = None, critic: str = "required") -> None:
        manifest = tasklib.new_manifest(
            "demo", str(self.root / "repo"), "main", start_sha=SHA, critic=critic
        )
        if units is None:
            units = {
                "u1": tasklib.unit_template(
                    "u1",
                    "change x",
                    ["src/x.py"],
                    state="planned",
                    model="opencode/beam-contributor#low",
                    implementer_family="beam",
                    acceptance=["true"],
                )
            }
        manifest["units"] = units
        tasklib.save("demo", manifest)

    def build(
        self, api: ScriptedApi, *, max_rounds: int = 3, contract_checker="fake"
    ) -> pipeline.Pipeline:
        def worktree_builder(store, task, uid):
            def record(manifest):
                unit = manifest["units"][uid]
                unit["worktree"] = str(self.root / "wt" / uid)
                unit["branch"] = f"orch/demo/{uid}"
                unit["base_sha"] = SHA
                unit["state"] = "ready"

            store.update(record)
            return store.load()["units"][uid]

        def brief_builder(task, uid, role, model, family):
            path = self.root / f"{uid}.{role}.md"
            path.write_text(f"{role} brief for {uid}\n")
            return path

        def integrator_factory(task, uid, store):
            instance = FakeIntegrator(store, task, uid)
            self.integrators.append(instance)
            return instance

        return pipeline.Pipeline(
            "demo",
            api=api,
            worktree_builder=worktree_builder,
            brief_builder=brief_builder,
            gate_runner=lambda task, uid: (True, ""),
            integrator_factory=integrator_factory,
            owner_gate=lambda task: (True, ""),
            contract_checker=(
                (lambda uid, previous_sha: [])
                if contract_checker == "fake"
                else contract_checker
            ),
            max_rounds=max_rounds,
            lock=False,
        )

    def test_happy_path_merges_and_keeps_worker_session(self) -> None:
        self.make_manifest()
        api = ScriptedApi([worker_report()], [reviewer_report()])
        result = self.build(api).run_unit("u1")
        self.assertEqual(result["action"], "merged", result)
        manifest = tasklib.load("demo")
        unit = manifest["units"]["u1"]
        self.assertEqual(unit["state"], "merged")
        self.assertEqual(unit["merge_sha"], MERGE)
        self.assertTrue(unit["session"].startswith("ses_"))
        self.assertEqual(len(unit["reviewer_sessions"]), 1)
        self.assertNotEqual(unit["session"], unit["reviewer_sessions"][0])
        self.assertEqual(len(manifest["calls"]), 3)
        self.assertTrue(all(call["tokens_in"] == 100 for call in manifest["calls"]))
        self.assertEqual(len(unit["critic_sessions"]), 1)
        self.assertTrue(tasklib.approved_critic_families(unit))

    def test_blocked_worker_stops_without_review(self) -> None:
        self.make_manifest()
        api = ScriptedApi([worker_report("BLOCKED", exit_code=1)], [])
        result = self.build(api).run_unit("u1")
        self.assertEqual(result["action"], "blocked")
        self.assertEqual(tasklib.load("demo")["units"]["u1"]["state"], "blocked")
        self.assertEqual(len(api.prompts), 1)

    def test_noop_worker_does_not_review_or_merge(self) -> None:
        self.make_manifest()
        api = ScriptedApi([worker_report("NO-OP")], [])
        result = self.build(api).run_unit("u1")
        self.assertEqual(result["action"], "noop")
        self.assertEqual(tasklib.load("demo")["units"]["u1"]["state"], "noop")
        self.assertEqual(len(api.prompts), 1)

    def test_review_failure_is_forwarded_to_same_worker(self) -> None:
        self.make_manifest()
        finding = {
            "severity": "major",
            "file": "src/x.py",
            "line": 4,
            "message": "wrong result",
        }
        api = ScriptedApi(
            [worker_report(), worker_report(sha=SHA2)],
            [reviewer_report("FAIL", findings=[finding], exit_code=1), reviewer_report()],
        )
        result = self.build(api).run_unit("u1")
        self.assertEqual(result["action"], "merged", result)
        worker_prompts = [text for _session, text in api.prompts if "Findings:" in text]
        self.assertTrue(any("wrong result" in text for text in worker_prompts))
        manifest = tasklib.load("demo")
        self.assertEqual(manifest["units"]["u1"]["attempts"], 2)
        self.assertEqual(len(manifest["units"]["u1"]["reviewer_sessions"]), 2)
        self.assertEqual(manifest["units"]["u1"]["worker_sha"], SHA2)

    def test_worker_blocked_after_fix_stops_review(self) -> None:
        self.make_manifest()
        finding = {
            "severity": "major",
            "file": "src/x.py",
            "line": 4,
            "message": "wrong result",
        }
        api = ScriptedApi(
            [worker_report(), worker_report("BLOCKED", sha=SHA2, exit_code=1)],
            [reviewer_report("FAIL", findings=[finding], exit_code=1)],
        )
        result = self.build(api).run_unit("u1")
        self.assertEqual(result["action"], "blocked")
        self.assertEqual(tasklib.load("demo")["units"]["u1"]["state"], "blocked")
        self.assertEqual(api.launched_reviewers, 1)

    def test_unavailable_reviewer_falls_back_to_next_family(self) -> None:
        self.make_manifest()
        api = ScriptedApi([worker_report()], [reviewer_report()])
        first = tasklib.reviewer_candidates("beam", "default")[0]["model"]
        api.fail_models = {first}
        result = self.build(api).run_unit("u1")
        self.assertEqual(result["action"], "merged", result)
        self.assertGreaterEqual(api.launched_reviewers, 2)

    def test_unavailable_worker_model_falls_back(self) -> None:
        self.make_manifest()
        api = ScriptedApi([worker_report()], [reviewer_report()])
        api.fail_models = {"opencode-go/beam-contributor#low"}
        result = self.build(api).run_unit("u1")
        self.assertEqual(result["action"], "merged", result)
        manifest = tasklib.load("demo")
        self.assertNotEqual(manifest["units"]["u1"]["model"], "opencode-go/beam-contributor#low")

    def test_risk_unit_needs_two_independent_families(self) -> None:
        unit = tasklib.unit_template(
            "u1",
            "security change",
            ["src/x.py"],
            state="planned",
            risk="security",
            model="opencode/beam-contributor#low",
            implementer_family="beam",
            acceptance=["true"],
        )
        self.make_manifest(units={"u1": unit})
        api = ScriptedApi([worker_report()], [reviewer_report(), reviewer_report()])
        result = self.build(api).run_unit("u1")
        self.assertEqual(result["action"], "merged", result)
        manifest = tasklib.load("demo")
        families = [
            verdict["family"]
            for verdict in tasklib.unit_verdicts(manifest["units"]["u1"], "reviewer")
        ]
        self.assertEqual(len(families), 2)
        self.assertEqual(len(set(families)), 2)
        self.assertNotIn("beam", families)

    def test_missing_report_blocks_and_records_error(self) -> None:
        self.make_manifest()

        class NoReport(ScriptedApi):
            def prompt(self, session: str, text: str) -> None:
                self.prompts.append((session, text))
                self.sessions[session]["text"] = "I forgot the report."

        api = NoReport([], [])
        result = self.build(api).run_unit("u1")
        self.assertEqual(result["action"], "blocked")
        manifest = tasklib.load("demo")
        self.assertTrue(any(call.get("error") for call in manifest["calls"]))
        self.assertEqual(manifest["units"]["u1"]["state"], "blocked")

    def test_unapproved_tier2_model_stops_before_launch(self) -> None:
        unit = tasklib.unit_template(
            "u1",
            "paid change",
            ["src/x.py"],
            state="planned",
            model="opencode-go/deepseek-v4.1-flash#low",
            implementer_family="deepseek",
            acceptance=["true"],
        )
        self.make_manifest(units={"u1": unit})
        api = ScriptedApi([worker_report()], [reviewer_report()])
        result = self.build(api).run_unit("u1")
        self.assertEqual(result["action"], "blocked")
        self.assertIn("approval", result["error"])
        self.assertEqual(api.prompts, [])

    def test_run_task_waits_for_dependency(self) -> None:
        units = {
            "u1": tasklib.unit_template(
                "u1", "first", ["src/a.py"], state="planned",
                model="opencode/beam-contributor#low", implementer_family="beam",
                acceptance=["true"],
            ),
            "u2": tasklib.unit_template(
                "u2", "second", ["src/b.py"], state="planned",
                model="opencode/beam-contributor#low", implementer_family="beam",
                acceptance=["true"], depends_on=["u1"],
            ),
        }
        self.make_manifest(units=units)
        api = ScriptedApi(
            [worker_report(sha=SHA), worker_report(sha=SHA2)],
            [reviewer_report(), reviewer_report()],
        )
        result = self.build(api).run_task(max_concurrency=2)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["units"]["u1"]["action"], "merged")
        self.assertEqual(result["units"]["u2"]["action"], "merged")
        manifest = tasklib.load("demo")
        self.assertEqual(manifest["units"]["u2"]["state"], "merged")

    def test_default_worktree_builder_records_and_creates(self) -> None:
        repo = self.root / "repo"
        repo.mkdir()
        import subprocess

        def git(*args):
            return subprocess.run(
                ["git", "-C", str(repo), *args], text=True, capture_output=True, check=False
            )

        self.assertEqual(git("init", "-b", "main").returncode, 0)
        self.assertEqual(git("config", "user.email", "test@example.com").returncode, 0)
        self.assertEqual(git("config", "user.name", "Test").returncode, 0)
        (repo / "a.txt").write_text("a\n")
        self.assertEqual(git("add", ".").returncode, 0)
        self.assertEqual(git("commit", "-m", "base").returncode, 0)
        base = git("rev-parse", "HEAD").stdout.strip()
        manifest = tasklib.new_manifest("demo", str(repo), "main", start_sha=base)
        manifest["units"]["u1"] = tasklib.unit_template(
            "u1", "x", ["a.txt"], state="planned"
        )
        tasklib.save("demo", manifest)
        store = pipeline.ManifestStore("demo")
        unit = pipeline.default_worktree_builder(store, "demo", "u1")
        self.assertTrue(Path(unit["worktree"]).is_dir())
        self.assertTrue(unit["branch"].startswith("orch/demo/u1-"))
        self.assertEqual(unit["base_sha"], base)
        self.assertEqual(unit["state"], "ready")
        self.assertEqual(git("worktree", "list").returncode, 0)

    def test_run_task_blocks_dependents_of_a_blocked_unit(self) -> None:
        units = {
            "u1": tasklib.unit_template(
                "u1", "first", ["src/a.py"], state="planned",
                model="opencode/beam-contributor#low", implementer_family="beam",
                acceptance=["true"],
            ),
            "u2": tasklib.unit_template(
                "u2", "second", ["src/b.py"], state="planned",
                model="opencode/beam-contributor#low", implementer_family="beam",
                acceptance=["true"], depends_on=["u1"],
            ),
        }
        self.make_manifest(units=units)
        api = ScriptedApi([worker_report("BLOCKED", exit_code=1)], [])
        result = self.build(api).run_task(max_concurrency=2)
        self.assertFalse(result["ok"])
        self.assertEqual(result["units"]["u1"]["action"], "blocked")
        self.assertEqual(result["units"]["u2"]["action"], "blocked")
        manifest = tasklib.load("demo")
        self.assertEqual(manifest["units"]["u2"]["state"], "blocked")
        self.assertEqual(manifest["units"]["u2"]["note"], "dependency not merged")

    def test_resume_adopts_an_idle_active_worker(self) -> None:
        self.make_manifest()
        manifest = tasklib.load("demo")
        unit = manifest["units"]["u1"]
        unit["state"] = "running"
        unit["worktree"] = str(self.root / "wt" / "u1")
        unit["branch"] = "orch/demo/u1"
        unit["base_sha"] = SHA
        unit["session"] = "ses_existing"
        tasklib.save("demo", manifest)
        api = ScriptedApi([], [reviewer_report()])
        api.sessions["ses_existing"] = {
            "id": "ses_existing",
            "agent": "worker",
            "model": "opencode/beam-contributor#low",
            "directory": unit["worktree"],
            "text": FENCE + "json\n" + json.dumps(worker_report()) + "\n" + FENCE,
        }
        api.worker_sha = SHA
        result = self.build(api).run_unit("u1", resume=True)
        self.assertEqual(result["action"], "merged", result)
        manifest = tasklib.load("demo")
        self.assertEqual(manifest["units"]["u1"]["worker_sha"], SHA)

    def test_cleanup_requires_approval_then_moves_worktree(self) -> None:
        self.make_manifest()
        worktree = self.root / "wt" / "u1"
        worktree.mkdir(parents=True)
        manifest = tasklib.load("demo")
        manifest["units"]["u1"]["state"] = "merged"
        manifest["units"]["u1"]["worktree"] = str(worktree)
        manifest["approvals"] = [{"scope": "worktree cleanup", "at": tasklib.now()}]
        tasklib.save("demo", manifest)
        instance = pipeline.Pipeline("demo", lock=False, cleanup=True)
        result = instance.cleanup_worktree("u1")
        self.assertTrue(result["cleaned"], result)
        self.assertFalse(worktree.exists())
        self.assertTrue(Path(result["trashed_to"]).is_dir())
        self.assertEqual(tasklib.load("demo")["units"]["u1"]["worktree_trashed"], result["trashed_to"])

    def test_cleanup_skips_without_approval(self) -> None:
        self.make_manifest()
        worktree = self.root / "wt" / "u1"
        worktree.mkdir(parents=True)
        manifest = tasklib.load("demo")
        manifest["units"]["u1"]["state"] = "merged"
        manifest["units"]["u1"]["worktree"] = str(worktree)
        tasklib.save("demo", manifest)
        result = pipeline.Pipeline("demo", lock=False, cleanup=True).cleanup_worktree("u1")
        self.assertFalse(result["cleaned"])
        self.assertTrue(worktree.exists())

    def test_unavailable_families_are_remembered(self) -> None:
        manifest = tasklib.new_manifest("demo", str(self.root / "repo"), "main", start_sha=SHA)
        manifest["calls"] = [
            {
                "model": "opencode/flint-v1.1-free#low",
                "error": "flint-v1.1-free unavailable: Model is unavailable.",
            }
        ]
        self.assertEqual(pipeline.unavailable_families(manifest), ["flint"])

    def test_budget_and_paid_caps_stop_launches(self) -> None:
        manifest = tasklib.new_manifest("demo", str(self.root / "repo"), "main", start_sha=SHA)
        manifest["budget"] = {"limit_usd": 1.0, "spent_usd": 1.0}
        self.assertIn("budget exceeded", pipeline.check_budget(manifest))
        manifest["budget"] = {"limit_usd": None, "spent_usd": 0.0}
        manifest["calls"] = [
            {"unit": "u1", "role": "worker", "tier": 2},
            {"unit": "u1", "role": "worker", "tier": 2},
            {"unit": "u1", "role": "worker", "tier": 2},
        ]
        self.assertIn("unit (3)", pipeline.paid_call_caps(manifest, "u1"))
        manifest["calls"] = [{"unit": "u1", "role": "worker", "tier": 0}]
        self.assertIsNone(pipeline.paid_call_caps(manifest, "u1"))

    def test_extract_report_uses_last_valid_block(self) -> None:
        text = (
            "example\n" + FENCE + "json\n" + json.dumps({"version": 1, "role": "worker"})
            + "\n" + FENCE + "\nreal\n" + FENCE + "json\n"
            + json.dumps(worker_report()) + "\n" + FENCE + "\n"
        )
        report = pipeline.extract_report(text)
        self.assertEqual(report["status"], "DONE")
        self.assertIsNone(pipeline.extract_report("prose only"))

    def test_normalize_model_fixes_provider_by_tier(self) -> None:
        self.assertEqual(
            pipeline.normalize_model("opencode/beam-contributor#low"),
            "opencode-go/beam-contributor#low",
        )
        self.assertEqual(
            pipeline.normalize_model("opencode-go/deepseek-v4.1-flash#high"),
            "opencode-go/deepseek-v4.1-flash#high",
        )

    def test_fix_prompt_includes_findings_and_failing_commands(self) -> None:
        report = reviewer_report(
            "FAIL",
            findings=[{"severity": "major", "file": "x.py", "line": 2, "message": "bug"}],
            exit_code=1,
        )
        text = pipeline.fix_prompt(
            report,
            acceptance=["npm test", "npm run lint"],
            report_path="/tmp/reports/u1-reviewer.json",
        )
        self.assertIn("Findings:", text)
        self.assertIn("x.py:2", text)
        self.assertIn("Failing commands:", text)
        self.assertIn("exit 1", text)
        self.assertIn("Review report: /tmp/reports/u1-reviewer.json", text)
        self.assertIn("Acceptance commands (rerun before DONE):", text)
        self.assertIn("- npm test", text)
        self.assertIn("report BLOCKED with", text)
        self.assertIn("new HEAD SHA", text)


    def test_critic_failure_is_forwarded_and_re_reviewed(self) -> None:
        self.make_manifest()
        finding = {
            "severity": "major",
            "file": "src/x.py",
            "line": 7,
            "message": "design misses quest intent",
        }
        api = ScriptedApi(
            [worker_report(), worker_report(sha=SHA2)],
            [reviewer_report(), reviewer_report()],
            [critic_report("FAIL", findings=[finding]), critic_report("PASS")],
        )
        result = self.build(api).run_unit("u1")
        self.assertEqual(result["action"], "merged", result)
        self.assertEqual(api.launched_critics, 2)
        worker_prompts = [
            text for session, text in api.prompts if api.sessions[session]["agent"] == "worker"
        ]
        self.assertTrue(any("design misses quest intent" in text for text in worker_prompts))
        manifest = tasklib.load("demo")
        unit = manifest["units"]["u1"]
        self.assertEqual(unit["state"], "merged")
        self.assertEqual(len(unit["critic_sessions"]), 2)
        self.assertEqual(len(tasklib.unit_verdicts(unit, "critic")), 2)

    def test_critic_family_differs_from_implementer_and_prefers_reviewer(self) -> None:
        self.make_manifest()
        api = ScriptedApi([worker_report()], [reviewer_report()])
        result = self.build(api).run_unit("u1")
        self.assertEqual(result["action"], "merged", result)
        implementer = tasklib.model_family("opencode-go/beam-contributor#low")
        reviewer_families = {
            tasklib.model_family(info["model"])
            for info in api.sessions.values()
            if info["agent"] == "reviewer"
        }
        critic_families = {
            tasklib.model_family(info["model"])
            for info in api.sessions.values()
            if info["agent"] == "critic"
        }
        self.assertTrue(critic_families)
        self.assertNotIn(implementer, critic_families)
        self.assertTrue(critic_families.isdisjoint(reviewer_families))

    def test_advisory_critic_failure_merges_and_records_followup(self) -> None:
        self.make_manifest()
        finding = {"severity": "major", "message": "consider simpler design"}
        api = ScriptedApi(
            [worker_report()],
            [reviewer_report()],
            [critic_report("FAIL", findings=[finding])],
        )
        manifest = tasklib.load("demo")
        manifest["policy"]["critic"] = "advisory"
        tasklib.save("demo", manifest)
        result = self.build(api).run_unit("u1")
        self.assertEqual(result["action"], "merged", result)
        unit = tasklib.load("demo")["units"]["u1"]
        self.assertTrue(any("consider simpler design" in item for item in unit["follow_ups"]))

    def test_advisory_critic_runs_on_resume_from_critiquing(self) -> None:
        self.make_manifest(critic="advisory")
        manifest = tasklib.load("demo")
        unit = manifest["units"]["u1"]
        unit["state"] = "critiquing"
        unit["worker_sha"] = SHA
        unit["reviewed_sha"] = SHA
        unit["verdicts"] = [
            {
                "role": "reviewer",
                "verdict": "PASS",
                "family": "deepseek",
                "sha": SHA,
                "model": "opencode/deepseek-v4.1-flash-free#low",
            }
        ]
        tasklib.save("demo", manifest)
        finding = {"severity": "major", "message": "consider simpler design"}
        api = ScriptedApi([], [], [critic_report("FAIL", findings=[finding])])
        api.worker_sha = SHA
        result = self.build(api).run_unit("u1")
        self.assertEqual(result["action"], "merged", result)
        self.assertEqual(api.launched_reviewers, 0)
        self.assertEqual(api.launched_critics, 1)
        unit = tasklib.load("demo")["units"]["u1"]
        self.assertTrue(any("consider simpler design" in item for item in unit["follow_ups"]))

    def test_contract_violation_repairs_worker_before_review(self) -> None:
        self.make_manifest()
        checks = {"n": 0}

        def checker(uid: str, previous_sha: str | None) -> list[str]:
            checks["n"] += 1
            if checks["n"] == 1:
                return ["worktree dirty: 1 change(s)"]
            return []

        api = ScriptedApi(
            [worker_report(), worker_report(sha=SHA2)],
            [reviewer_report()],
        )
        result = self.build(api, contract_checker=checker).run_unit("u1")
        self.assertEqual(result["action"], "merged", result)
        self.assertEqual(api.launched_reviewers, 1)
        worker_prompts = [
            text
            for session, text in api.prompts
            if api.sessions[session]["agent"] == "worker"
        ]
        self.assertTrue(
            any("violated the mechanical worker contract" in text for text in worker_prompts)
        )
        manifest = tasklib.load("demo")
        self.assertEqual(manifest["units"]["u1"]["worker_sha"], SHA2)
        events = (tasklib.task_dir("demo") / "events.jsonl").read_text()
        self.assertIn("worker_contract", events)

    def test_contract_violation_persisting_blocks_before_review(self) -> None:
        self.make_manifest()

        def checker(uid: str, previous_sha: str | None) -> list[str]:
            return ["worktree dirty: 1 change(s)"]

        api = ScriptedApi([worker_report(), worker_report(sha=SHA2)], [])
        result = self.build(api, contract_checker=checker).run_unit("u1")
        self.assertEqual(result["action"], "blocked", result)
        self.assertEqual(api.launched_reviewers, 0)
        self.assertEqual(api.launched_critics, 0)
        self.assertIn("worker contract still violated", result["error"])

    def test_worker_contract_problems_detects_dirty_and_stale_sha(self) -> None:
        repo = self.root / "contract-repo"
        repo.mkdir()
        self.assertEqual(pipeline.git(repo, "init", "-b", "main")[0], 0)
        self.assertEqual(pipeline.git(repo, "config", "user.email", "test@example.com")[0], 0)
        self.assertEqual(pipeline.git(repo, "config", "user.name", "Test")[0], 0)
        (repo / "a.txt").write_text("a\n")
        self.assertEqual(pipeline.git(repo, "add", ".")[0], 0)
        self.assertEqual(pipeline.git(repo, "commit", "-m", "base")[0], 0)
        head = pipeline.git(repo, "rev-parse", "HEAD")[1].strip()
        self.make_manifest()
        manifest = tasklib.load("demo")
        unit = manifest["units"]["u1"]
        unit["worktree"] = str(repo)
        unit["worker_sha"] = head
        tasklib.save("demo", manifest)
        instance = pipeline.Pipeline("demo", lock=False)
        self.assertEqual(instance.worker_contract_problems("u1"), [])
        (repo / "untracked.txt").write_text("x\n")
        problems = instance.worker_contract_problems("u1")
        self.assertTrue(any("dirty" in item for item in problems))
        unit["worker_sha"] = "a" * 40
        tasklib.save("demo", manifest)
        problems = instance.worker_contract_problems("u1")
        self.assertTrue(any("HEAD" in item for item in problems))
        problems = instance.worker_contract_problems("u1", previous_sha="a" * 40)
        self.assertTrue(any("no new commit" in item for item in problems))

    def test_cooling_families_skip_rate_limited_providers(self) -> None:
        manifest = tasklib.new_manifest("demo", str(self.root / "repo"), "main", start_sha=SHA)
        manifest["calls"] = [
            {
                "at": tasklib.now(),
                "role": "reviewer",
                "model": "opencode/deepseek-v4.1-flash-free#low",
                "outcome": "error",
                "error": "Free usage limit reached. Connect a provider or subscribe.",
            }
        ]
        self.assertIn("deepseek", pipeline.cooling_families(manifest))
        unit = tasklib.unit_template(
            "u1",
            "x",
            ["src/x.py"],
            model="opencode-go/beam-contributor#low",
            implementer_family="beam",
        )
        reviewer = pipeline.choose_reviewer(manifest, unit, [])
        self.assertIsNotNone(reviewer)
        self.assertNotEqual(reviewer["family"], "deepseek")
        critic = pipeline.choose_critic(manifest, unit, [])
        self.assertIsNotNone(critic)
        self.assertNotEqual(critic["family"], "deepseek")
        unit["model"] = "opencode/deepseek-v4.1-flash-free#low"
        unit["implementer_family"] = "deepseek"
        implementer = pipeline.choose_implementer(manifest, unit)
        self.assertIsNotNone(implementer)
        self.assertNotEqual(pipeline.tasklib.model_family(implementer), "deepseek")

    def test_shared_rate_limit_cooldown_skips_family_across_tasks(self) -> None:
        rate_limits.record_shared_rate_limit(
            tasklib.ROOT,
            "opencode/mimo-v2.6-flash-free#default",
            "mimo",
            "Free usage limit reached. Connect a provider.",
        )
        manifest = tasklib.new_manifest(
            "other", str(self.root / "repo"), "main", start_sha=SHA
        )
        self.assertIn("mimo", pipeline.cooling_families(manifest))
        unit = tasklib.unit_template(
            "u1",
            "x",
            ["src/x.py"],
            model="opencode-go/beam-contributor#low",
            implementer_family="beam",
        )
        reviewer = pipeline.choose_reviewer(manifest, unit, [])
        self.assertIsNotNone(reviewer)
        self.assertNotEqual(reviewer["family"], "mimo")

    def test_persisted_review_round_cap_blocks_before_review(self) -> None:
        self.make_manifest()
        manifest = tasklib.load("demo")
        unit = manifest["units"]["u1"]
        unit["state"] = "review_ready"
        unit["review_rounds"] = 3
        unit["worker_sha"] = SHA
        tasklib.save("demo", manifest)
        api = ScriptedApi([], [])
        result = self.build(api).run_unit("u1")
        self.assertEqual(result["action"], "blocked", result)
        self.assertIn("review round cap reached", result["error"])
        self.assertEqual(api.launched_reviewers, 0)

    def test_persisted_resume_cap_blocks_before_prompt(self) -> None:
        self.make_manifest()
        manifest = tasklib.load("demo")
        unit = manifest["units"]["u1"]
        unit["state"] = "changes_requested"
        unit["session"] = "ses_worker"
        unit["resume_calls"] = 2
        tasklib.save("demo", manifest)
        api = ScriptedApi([], [])
        instance = self.build(api)
        report = reviewer_report(
            "FAIL",
            findings=[
                {"severity": "major", "file": "src/x.py", "line": 1, "message": "bug"}
            ],
        )
        with self.assertRaises(pipeline.PipelineError) as raised:
            instance.fix_worker("u1", report)
        self.assertIn("resume cap reached", str(raised.exception))
        self.assertEqual(api.prompts, [])

    def test_repeated_findings_escalate_then_block(self) -> None:
        self.make_manifest(critic="off")
        finding = {
            "severity": "major",
            "file": "src/x.py",
            "line": 1,
            "message": "same bug",
        }
        api = ScriptedApi(
            [worker_report(), worker_report(sha=SHA2), worker_report(sha=SHA3)],
            [
                reviewer_report("FAIL", findings=[finding]),
                reviewer_report("FAIL", findings=[finding]),
                reviewer_report("FAIL", findings=[finding]),
            ],
        )
        result = self.build(api, max_rounds=6).run_unit("u1")
        self.assertEqual(result["action"], "blocked", result)
        self.assertIn("repeated identical review findings", result["error"])
        self.assertEqual(api.launched_reviewers, 3)
        manifest = tasklib.load("demo")
        unit = manifest["units"]["u1"]
        self.assertEqual(unit["repeat_failures"], 2)
        self.assertEqual(unit["resume_calls"], 2)

    def test_critic_blocked_retries_next_family(self) -> None:
        self.make_manifest()
        api = ScriptedApi([worker_report()], [reviewer_report()], [critic_report("BLOCKED")])
        result = self.build(api).run_unit("u1")
        self.assertEqual(result["action"], "merged", result)
        self.assertGreaterEqual(api.launched_critics, 2)

    def test_worker_stall_is_interrupted_and_retried_once(self) -> None:
        class StallOnceApi(ScriptedApi):
            def wait(self, session: str, **kwargs):
                if self.sessions[session]["agent"] == "worker" and not getattr(self, "_stalled", False):
                    self._stalled = True
                    raise supervision.SessionStalled("no progress", session=session)
                return None

        self.make_manifest()
        api = StallOnceApi([worker_report(), worker_report(sha=SHA2)], [reviewer_report()])
        result = self.build(api).run_unit("u1")
        self.assertEqual(result["action"], "merged", result)
        manifest = tasklib.load("demo")
        unit = manifest["units"]["u1"]
        self.assertEqual(unit["stall_retries"], 1)
        self.assertEqual(len(unit["stalls"]), 1)
        self.assertTrue(any(call.get("outcome") == "stalled" for call in manifest["calls"]))
        self.assertTrue(api.interrupted)
        self.assertNotEqual(unit["session"], api.interrupted[0])

    def test_worker_stall_cap_blocks_after_two_retries(self) -> None:
        class AlwaysStallWorker(ScriptedApi):
            def wait(self, session: str, **kwargs):
                if self.sessions[session]["agent"] == "worker":
                    raise supervision.SessionStalled("still stuck", session=session)
                return None

        self.make_manifest()
        api = AlwaysStallWorker(
            [worker_report(), worker_report(), worker_report()], [reviewer_report()]
        )
        result = self.build(api).run_unit("u1")
        self.assertEqual(result["action"], "blocked", result)
        unit = tasklib.load("demo")["units"]["u1"]
        self.assertEqual(unit["stall_retries"], 2)
        self.assertEqual(len(unit["stalls"]), 3)
        self.assertIn("stall retry cap", unit["note"])

    def test_worker_rate_limit_switches_model(self) -> None:
        class RateLimitedOnce(ScriptedApi):
            def wait(self, session: str, **kwargs):
                if self.sessions[session]["agent"] == "worker" and not getattr(self, "_limited", False):
                    self._limited = True
                    raise supervision.SessionRateLimited("429 Too Many Requests", session=session)
                return None

        self.make_manifest()
        api = RateLimitedOnce([worker_report(), worker_report()], [reviewer_report()])
        result = self.build(api).run_unit("u1")
        self.assertEqual(result["action"], "merged", result)
        manifest = tasklib.load("demo")
        self.assertTrue(any("rate limit" in str(call.get("error") or "") for call in manifest["calls"]))
        self.assertNotEqual(manifest["units"]["u1"]["model"], "opencode-go/beam-contributor#low")

    def test_critic_cannot_pass_from_implementer_family(self) -> None:
        self.make_manifest()
        api = ScriptedApi([worker_report()], [reviewer_report()])
        result = self.build(api).run_unit("u1")
        self.assertEqual(result["action"], "merged", result)
        manifest = tasklib.load("demo")
        unit = manifest["units"]["u1"]
        critic_families = tasklib.approved_critic_families(unit)
        self.assertTrue(critic_families)
        self.assertNotIn("beam", critic_families)


    def test_stalled_worker_fix_retries_in_fresh_session(self) -> None:
        class StallOnFixApi(ScriptedApi):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.worker_waits = 0

            def wait(self, session: str, **kwargs):
                if self.sessions[session]["agent"] == "worker":
                    self.worker_waits += 1
                    if self.worker_waits == 2:
                        raise supervision.SessionStalled("fix stalled", session=session)
                return None

        self.make_manifest()
        finding = {"severity": "major", "message": "wrong result", "file": "src/x.py"}
        api = StallOnFixApi(
            [worker_report(), worker_report(sha=SHA2), worker_report(sha=SHA2)],
            [reviewer_report("FAIL", findings=[finding], exit_code=1), reviewer_report()],
        )
        result = self.build(api).run_unit("u1")
        self.assertEqual(result["action"], "merged", result)
        manifest = tasklib.load("demo")
        unit = manifest["units"]["u1"]
        self.assertEqual(unit["stall_retries"], 1)
        self.assertEqual(len(unit["stalls"]), 1)
        worker_sessions = [
            sid for sid, info in api.sessions.items() if info["agent"] == "worker"
        ]
        self.assertGreaterEqual(len(worker_sessions), 2)
        self.assertNotEqual(worker_sessions[0], unit["session"])


    def _seed_running_unit(self) -> dict:
        self.make_manifest()
        manifest = tasklib.load("demo")
        unit = manifest["units"]["u1"]
        unit["state"] = "running"
        unit["worktree"] = str(self.root / "wt" / "u1")
        unit["branch"] = "orch/demo/u1"
        unit["base_sha"] = SHA
        unit["session"] = "ses_existing"
        tasklib.save("demo", manifest)
        return unit

    def test_resume_active_stall_retries_in_fresh_session(self) -> None:
        class ResumeStallApi(ScriptedApi):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.resume_stalled = False

            def wait(self, session: str, **kwargs):
                if session == "ses_existing" and not self.resume_stalled:
                    self.resume_stalled = True
                    raise supervision.SessionStalled("resume stalled", session=session)
                return None

        self._seed_running_unit()
        api = ResumeStallApi([worker_report()], [reviewer_report()])
        result = self.build(api).run_unit("u1", resume=True)
        self.assertEqual(result["action"], "merged", result)
        unit = tasklib.load("demo")["units"]["u1"]
        self.assertEqual(unit["stall_retries"], 1)
        self.assertEqual(len(unit["stalls"]), 1)
        self.assertIn("ses_existing", api.interrupted)
        self.assertNotEqual(unit["session"], "ses_existing")

    def test_resume_active_rate_limit_switches_model_and_retries(self) -> None:
        class ResumeLimitedApi(ScriptedApi):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.limited = False

            def wait(self, session: str, **kwargs):
                if session == "ses_existing" and not self.limited:
                    self.limited = True
                    raise supervision.SessionRateLimited("429 Too Many Requests", session=session)
                return None

        initial = self._seed_running_unit()
        old_model = initial["model"]
        api = ResumeLimitedApi([worker_report()], [reviewer_report()])
        result = self.build(api).run_unit("u1", resume=True)
        self.assertEqual(result["action"], "merged", result)
        manifest = tasklib.load("demo")
        unit = manifest["units"]["u1"]
        self.assertNotEqual(unit["model"], old_model)
        self.assertEqual(unit["stalls"], [])
        self.assertIn("ses_existing", api.interrupted)
        self.assertTrue(
            any("rate limit" in str(call.get("error") or "") for call in manifest["calls"])
        )

    def test_fix_worker_rate_limit_switches_model_and_retests(self) -> None:
        class FixLimitedApi(ScriptedApi):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.worker_waits = 0

            def wait(self, session: str, **kwargs):
                if self.sessions[session]["agent"] == "worker":
                    self.worker_waits += 1
                    if self.worker_waits == 2:
                        raise supervision.SessionRateLimited(
                            "429 Too Many Requests", session=session
                        )
                return None

        self.make_manifest()
        old_model = tasklib.load("demo")["units"]["u1"]["model"]
        finding = {
            "severity": "major",
            "file": "src/x.py",
            "line": 4,
            "message": "wrong result",
        }
        api = FixLimitedApi(
            [worker_report(), worker_report(sha=SHA2), worker_report(sha=SHA2)],
            [reviewer_report("FAIL", findings=[finding], exit_code=1), reviewer_report()],
        )
        result = self.build(api).run_unit("u1")
        self.assertEqual(result["action"], "merged", result)
        manifest = tasklib.load("demo")
        unit = manifest["units"]["u1"]
        self.assertNotEqual(unit["model"], old_model)
        self.assertEqual(unit["stalls"], [])
        self.assertTrue(
            any("rate limit" in str(call.get("error") or "") for call in manifest["calls"])
        )
        self.assertGreaterEqual(
            len([sid for sid, info in api.sessions.items() if info["agent"] == "worker"]), 2
        )


if __name__ == "__main__":
    unittest.main()