#!/usr/bin/env python3
"""Tests for the task manifest and structured report foundation."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import tasklib  # noqa: E402

SHA = "a" * 40
SHA2 = "b" * 40


def worker_report(unit: str = "u1", sha: str = SHA, status: str = "DONE") -> dict:
    return {
        "version": 1,
        "unit": unit,
        "role": "worker",
        "status": status,
        "sha": sha,
        "files": ["src/x.py"],
        "commands": [{"cmd": "python3 -m unittest", "exit": 0}],
        "acceptance": [{"criterion": "tests pass", "pass": True}],
        "findings": [],
        "usage": {"tokens_in": 1000, "tokens_out": 500},
        "model": "opencode-go/deepseek-v4.1-flash#max",
        "tier": 2,
        "family": "deepseek",
    }


def reviewer_report(
    family: str, sha: str = SHA, status: str = "PASS", findings: list | None = None
) -> dict:
    return {
        "version": 1,
        "unit": "u1",
        "role": "reviewer",
        "status": status,
        "sha": sha,
        "files": ["src/x.py"],
        "commands": [{"cmd": "python3 -m unittest", "exit": 0}],
        "acceptance": [{"criterion": "tests pass", "pass": True}],
        "findings": findings or [],
        "usage": {"tokens_in": 500, "tokens_out": 200},
        "model": f"opencode/{family}-free#max",
        "tier": 0,
        "family": family,
    }


def critic_report(
    family: str = "beam",
    sha: str = SHA,
    status: str = "PASS",
    findings: list | None = None,
) -> dict:
    return {
        "version": 1,
        "unit": "u1",
        "role": "critic",
        "status": status,
        "sha": sha,
        "files": [],
        "findings": findings or [],
        "usage": {"tokens_in": 400, "tokens_out": 150},
        "model": f"opencode/{family}-free#high",
        "tier": 0,
        "family": family,
    }


class TaskLibTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.old_root = tasklib.ROOT
        tasklib.ROOT = self.root
        self.addCleanup(self._cleanup)

    def _cleanup(self) -> None:
        tasklib.ROOT = self.old_root
        self.temp.cleanup()

    def make_manifest(self, policy: str = "default", budget: float | None = 1.0) -> dict:
        return tasklib.new_manifest(
            "t", str(self.root), "main", policy=policy, budget_usd=budget, start_sha=SHA
        )

    def add_unit(self, manifest: dict, uid: str = "u1", **fields) -> dict:
        unit = tasklib.unit_template(
            uid,
            fields.pop("objective", "do the thing"),
            fields.pop("owned_paths", ["src/x.py"]),
            model=fields.pop("model", "opencode/deepseek-v4.1-flash-free#max"),
            implementer_family=fields.pop("implementer_family", "deepseek"),
            state=fields.pop("state", "running"),
            **fields,
        )
        manifest.setdefault("units", {})[uid] = unit
        return unit

    def test_init_save_load_and_validate(self) -> None:
        manifest = self.make_manifest()
        self.add_unit(manifest)
        errors, warnings = tasklib.validate_manifest(manifest)
        self.assertEqual(errors, [])
        self.assertEqual(warnings, [])
        tasklib.save("t", manifest)
        loaded = tasklib.load("t")
        self.assertEqual(loaded["task"], "t")
        self.assertEqual(loaded["policy"]["name"], "default")
        self.assertTrue(tasklib.manifest_path("t").exists())

    def test_manifest_requires_units(self) -> None:
        errors, _ = tasklib.validate_manifest(self.make_manifest())
        self.assertTrue(any("units" in error for error in errors))

    def test_overlapping_owned_paths_fail(self) -> None:
        manifest = self.make_manifest()
        self.add_unit(manifest, "u1", owned_paths=["src"])
        self.add_unit(manifest, "u2", owned_paths=["src/x.py"])
        errors, _ = tasklib.validate_manifest(manifest)
        self.assertTrue(any("overlap" in error for error in errors))

    def test_dependency_cycle_fails(self) -> None:
        manifest = self.make_manifest()
        self.add_unit(manifest, "u1", depends_on=["u2"])
        self.add_unit(manifest, "u2", owned_paths=["src/y.py"], depends_on=["u1"])
        errors, _ = tasklib.validate_manifest(manifest)
        self.assertTrue(any("cycle" in error for error in errors))

    def test_unknown_dependency_fails(self) -> None:
        manifest = self.make_manifest()
        self.add_unit(manifest, "u1", depends_on=["nope"])
        errors, _ = tasklib.validate_manifest(manifest)
        self.assertTrue(any("unknown dependency" in error for error in errors))

    def test_worker_then_reviewer_pass(self) -> None:
        manifest = self.make_manifest()
        self.add_unit(manifest)
        tasklib.save("t", manifest)

        result = tasklib.ingest_report("t", worker_report())
        self.assertEqual(result["state"], "review_ready")
        manifest = tasklib.load("t")
        self.assertEqual(manifest["units"]["u1"]["worker_sha"], SHA)
        self.assertEqual(manifest["budget"]["spent_usd"], 0.00045)

        result = tasklib.ingest_report("t", reviewer_report("beam"))
        self.assertEqual(result["state"], "critiquing")
        manifest = tasklib.load("t")
        self.assertEqual(manifest["units"]["u1"]["reviewed_sha"], SHA)
        self.assertEqual(len(manifest["calls"]), 2)
        reviewer_verdicts = tasklib.unit_verdicts(manifest["units"]["u1"], "reviewer")
        self.assertEqual(len(reviewer_verdicts), 1)
        result = tasklib.ingest_report("t", critic_report("muse"))
        self.assertEqual(result["state"], "passed")
        manifest = tasklib.load("t")
        self.assertEqual(len(manifest["calls"]), 3)
        self.assertEqual(tasklib.approved_critic_families(manifest["units"]["u1"]), ["muse"])

    def test_risk_unit_requires_two_distinct_families(self) -> None:
        manifest = self.make_manifest()
        self.add_unit(manifest, risk="security")
        tasklib.save("t", manifest)

        tasklib.ingest_report("t", worker_report())
        self.assertEqual(tasklib.ingest_report("t", reviewer_report("beam"))["state"], "reviewing")
        self.assertEqual(tasklib.ingest_report("t", reviewer_report("beam"))["state"], "reviewing")
        self.assertEqual(tasklib.ingest_report("t", reviewer_report("glm"))["state"], "critiquing")
        self.assertEqual(tasklib.ingest_report("t", critic_report("muse"))["state"], "passed")
        manifest = tasklib.load("t")
        self.assertEqual(
            sorted(tasklib.approved_review_families(manifest["units"]["u1"])),
            ["beam", "glm"],
        )
        self.assertEqual(tasklib.approved_critic_families(manifest["units"]["u1"]), ["muse"])

    def test_explore_report_with_files_goes_to_review_ready(self) -> None:
        manifest = self.make_manifest()
        self.add_unit(manifest, risk="normal")
        tasklib.save("t", manifest)
        report = {
            "version": 1,
            "unit": "u1",
            "role": "explore",
            "status": "DONE",
            "sha": None,
            "files": ["references/notes.md"],
            "commands": [],
            "acceptance": [],
            "findings": [],
            "model": "opencode/beam-contributor#high",
            "tier": 0,
            "family": "beam",
        }
        result = tasklib.ingest_report("t", report)
        self.assertEqual(result["state"], "review_ready")
        report["files"] = []
        result = tasklib.ingest_report("t", report)
        self.assertEqual(result["state"], "noop")

    def test_reviewer_from_implementer_family_does_not_count(self) -> None:
        manifest = self.make_manifest()
        self.add_unit(manifest)
        tasklib.save("t", manifest)
        tasklib.ingest_report("t", worker_report())
        self.assertEqual(
            tasklib.ingest_report("t", reviewer_report("deepseek"))["state"], "reviewing"
        )

    def test_failed_review_moves_to_changes_requested(self) -> None:
        manifest = self.make_manifest()
        self.add_unit(manifest)
        tasklib.save("t", manifest)
        tasklib.ingest_report("t", worker_report())
        result = tasklib.ingest_report(
            "t",
            reviewer_report(
                "beam", status="FAIL", findings=[{"severity": "major", "message": "bug"}]
            ),
        )
        self.assertEqual(result["state"], "changes_requested")

    def test_report_validation_rejects_missing_evidence(self) -> None:
        report = worker_report()
        report["commands"] = []
        errors = tasklib.validate_report(report)
        self.assertTrue(any("command" in error for error in errors))
        report = reviewer_report("beam")
        report["family"] = ""
        errors = tasklib.validate_report(report)
        self.assertTrue(any("family" in error for error in errors))
        report = worker_report()
        report["acceptance"][0]["method"] = "magic"
        errors = tasklib.validate_report(report)
        self.assertTrue(any("method must be test, manual or command" in error for error in errors))
        report["acceptance"][0]["method"] = "manual"
        self.assertFalse(any("method must be" in error for error in tasklib.validate_report(report)))

    def test_reviewer_fail_requires_blocking_finding(self) -> None:
        report = reviewer_report("beam", status="FAIL", findings=[])
        errors = tasklib.validate_report(report)
        self.assertTrue(any("FAIL needs at least one blocker or major" in error for error in errors))
        report = reviewer_report(
            "beam",
            status="FAIL",
            findings=[{"severity": "minor", "message": "small gap"}],
        )
        errors = tasklib.validate_report(report)
        self.assertTrue(any("FAIL needs at least one blocker or major" in error for error in errors))

    def test_verdicts_store_findings_and_role_metrics(self) -> None:
        manifest = self.make_manifest()
        self.add_unit(manifest)
        tasklib.save("t", manifest)
        tasklib.ingest_report("t", worker_report())
        tasklib.ingest_report(
            "t",
            reviewer_report(
                "beam",
                findings=[
                    {
                        "severity": "minor",
                        "file": "src/x.py",
                        "line": 1,
                        "message": "missing nested retry test",
                    }
                ],
            ),
        )
        tasklib.ingest_report(
            "t",
            critic_report(
                "muse",
                status="FAIL",
                findings=[
                    {
                        "severity": "minor",
                        "file": "src/x.py",
                        "line": 1,
                        "message": "missing nested retry test",
                    },
                    {
                        "severity": "major",
                        "category": "scope",
                        "file": "src/y.py",
                        "line": 2,
                        "message": "dead export duplicates public API",
                    },
                ],
            ),
        )
        manifest = tasklib.load("t")
        unit = manifest["units"]["u1"]
        critic_verdict = tasklib.unit_verdicts(unit, "critic")[-1]
        self.assertEqual(critic_verdict["finding_counts"]["major"], 1)
        self.assertEqual(critic_verdict["finding_counts"]["minor"], 1)
        self.assertEqual(len(critic_verdict["findings"]), 2)
        metrics = tasklib.role_metrics(manifest)
        self.assertEqual(metrics["roles"]["reviewer"]["findings"]["minor"], 1)
        self.assertEqual(metrics["roles"]["critic"]["findings"]["major"], 1)
        self.assertEqual(metrics["roles"]["critic"]["novel_findings"], 1)
        self.assertEqual(metrics["roles"]["critic"]["duplicate_findings"], 1)
        self.assertEqual(metrics["units"]["u1"]["verdicts"]["critic"], 1)
        self.assertEqual(metrics["units"]["u1"]["first_pass_round"]["reviewer"], 1)
        self.assertIn("reviewer", metrics["models"])
        aggregate = tasklib.aggregate_role_metrics([manifest])
        self.assertEqual(aggregate["tasks"], 1)
        self.assertEqual(aggregate["roles"]["critic"]["fail"], 1)
        self.assertIn("reviewer", tasklib.format_role_metrics(aggregate))
        status = tasklib.status(manifest)
        self.assertIn("roles", status)
        self.assertEqual(status["roles"]["roles"]["critic"]["fail"], 1)

    def test_done_with_failing_command_is_rejected(self) -> None:
        report = worker_report()
        report["commands"] = [{"cmd": "false", "exit": 1}]
        errors = tasklib.validate_report(report)
        self.assertTrue(any("exit 0" in error for error in errors))
        report = worker_report()
        report["acceptance"] = [{"criterion": "x", "pass": False}]
        errors = tasklib.validate_report(report)
        self.assertTrue(any("acceptance item" in error for error in errors))

    def test_pass_with_major_or_blocker_is_rejected(self) -> None:
        report = reviewer_report(
            "beam", findings=[{"severity": "major", "message": "bug"}]
        )
        errors = tasklib.validate_report(report)
        self.assertTrue(any("PASS cannot carry" in error for error in errors))

    def test_reviewer_needs_findings_and_files(self) -> None:
        report = reviewer_report("beam")
        del report["findings"]
        del report["files"]
        errors = tasklib.validate_report(report)
        self.assertTrue(any("findings" in error for error in errors))
        self.assertTrue(any("files" in error for error in errors))

    def test_tier2_only_rejects_non_tier2_calls(self) -> None:
        manifest = self.make_manifest(policy="tier2-only")
        with self.assertRaises(ValueError):
            tasklib.add_call(manifest, None, "utility", "opencode/beam-contributor#low", 0, "DONE")
        call = tasklib.add_call(
            manifest, None, "utility", "opencode-go/muse-spark-1.3-contributor#high", 2, "DONE"
        )
        self.assertEqual(call["tier"], 2)

    def test_default_policy_max_tier_is_one(self) -> None:
        manifest = self.make_manifest(policy="default")
        self.assertEqual(manifest["policy"]["max_tier"], 1)
        self.assertTrue(manifest["policy"]["allow_free"])

    def test_default_paid_call_needs_owner_approval(self) -> None:
        manifest = self.make_manifest(policy="default")
        self.add_unit(manifest, model="opencode/beam-contributor#max", implementer_family="beam")
        tasklib.add_call(
            manifest, "u1", "worker", "opencode-go/deepseek-v4.1-flash#max", 2, "DONE"
        )
        _, warnings = tasklib.validate_manifest(manifest)
        self.assertTrue(any("tier 2" in w and "approval" in w for w in warnings))
        manifest["approvals"].append({"at": "now", "scope": "tier 2 hard unit"})
        _, warnings = tasklib.validate_manifest(manifest)
        self.assertFalse(any("tier 2" in w and "approval" in w for w in warnings))

    def test_default_paid_unit_model_needs_owner_approval(self) -> None:
        manifest = self.make_manifest(policy="default")
        self.add_unit(
            manifest,
            model="opencode-go/deepseek-v4.1-flash#max",
            implementer_family="deepseek",
        )
        _, warnings = tasklib.validate_manifest(manifest)
        self.assertTrue(any("tier 2" in w and "approval" in w for w in warnings))

    def test_tier2_only_manifest_rejects_free_unit_model(self) -> None:
        manifest = self.make_manifest(policy="tier2-only")
        self.add_unit(manifest, model="opencode/beam-contributor#max", implementer_family="beam")
        errors, _ = tasklib.validate_manifest(manifest)
        self.assertTrue(any("tier2-only" in error for error in errors))

    def test_budget_is_accumulated_and_checked(self) -> None:
        manifest = self.make_manifest(budget=0.0001)
        tasklib.add_call(
            manifest,
            None,
            "worker",
            "opencode-go/deepseek-v4.1-flash#max",
            2,
            "DONE",
            tokens_in=1000,
            tokens_out=1000,
        )
        errors, _ = tasklib.validate_manifest(manifest)
        self.assertTrue(any("budget exceeded" in error for error in errors))

    def test_owner_check_requires_terminal_units(self) -> None:
        manifest = self.make_manifest()
        self.add_unit(manifest)
        errors, _ = tasklib.owner_check(manifest)
        self.assertTrue(any("not terminal" in error for error in errors))
        unit = manifest["units"]["u1"]
        unit["state"] = "merged"
        unit["reviewed_sha"] = SHA
        unit["merge_sha"] = SHA2
        errors, _ = tasklib.owner_check(manifest)
        self.assertTrue(any("required independent PASS" in error for error in errors))

    def test_price_and_cost(self) -> None:
        self.assertEqual(tasklib.price_for("opencode-go/deepseek-v4.1-flash#max"), (0.15, 0.60))
        self.assertEqual(tasklib.price_for("opencode/beam-contributor#max"), (0.0, 0.0))
        self.assertAlmostEqual(
            tasklib.cost_usd("opencode-go/deepseek-v4.1-flash#max", 1_000_000, 1_000_000),
            0.75,
        )


class TaskCliTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.script = Path(__file__).resolve().parents[1] / "task.py"

    def tearDown(self) -> None:
        self.temp.cleanup()

    def run_cli(self, *args: str) -> subprocess.CompletedProcess:
        env = {**os.environ, "ORCHESTRATE_ROOT": str(self.root)}
        return subprocess.run(
            [sys.executable, str(self.script), *args],
            capture_output=True,
            text=True,
            env=env,
        )

    def test_cli_init_add_status_render_check(self) -> None:
        result = self.run_cli("init", "--task", "cli", "--repo", str(self.root), "--ref", "main")
        self.assertEqual(result.returncode, 0, result.stderr)
        result = self.run_cli(
            "add-unit",
            "--task",
            "cli",
            "--id",
            "u1",
            "--objective",
            "do it",
            "--owned",
            "src/x.py",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        manifest = json.loads((self.root / "cli" / "task.json").read_text())
        self.assertEqual(manifest["policy"]["critic"], "advisory")
        result = self.run_cli("status", "--task", "cli")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("u1", result.stdout)
        result = self.run_cli("metrics", "--task", "cli", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["tasks"], 1)
        self.assertIn("roles", payload)
        self.assertIn("models", payload)
        result = self.run_cli("check", "--task", "cli")
        self.assertEqual(result.returncode, 0, result.stderr)
        result = self.run_cli("render", "--task", "cli")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Orchestration report", result.stdout)

    def test_cli_init_sets_quest_metadata(self) -> None:
        result = self.run_cli(
            "init",
            "--task",
            "cli-quest",
            "--repo",
            str(self.root),
            "--ref",
            "main",
            "--quest-id",
            "q1",
            "--quest-program",
            "release",
            "--quest-spec",
            "/tmp/q1.md",
            "--quest-objective",
            "add retry",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        manifest = json.loads((self.root / "cli-quest" / "task.json").read_text())
        self.assertEqual(
            manifest["quest"],
            {
                "id": "q1",
                "program": "release",
                "spec": "/tmp/q1.md",
                "objective": "add retry",
            },
        )

    def test_status_shows_critic_progress(self) -> None:
        manifest = tasklib.new_manifest(
            "t", str(self.root), "main", critic="required", start_sha=SHA
        )
        manifest["units"]["u1"] = tasklib.unit_template(
            "u1", "x", ["src/x.py"], state="critiquing",
            model="opencode/deepseek-v4.1-flash-free#max", implementer_family="deepseek",
        )
        data = tasklib.status(manifest)
        self.assertEqual(data["units"][0]["critic"], "0/1")
        text = tasklib.format_status(data)
        self.assertIn("CRITIC", text)
        self.assertIn("0/1", text)

    def test_status_shows_advisory_critic_verdict(self) -> None:
        manifest = tasklib.new_manifest(
            "t", str(self.root), "main", critic="advisory", start_sha=SHA
        )
        unit = tasklib.unit_template(
            "u1", "x", ["src/x.py"], state="passed",
            model="opencode/deepseek-v4.1-flash-free#max", implementer_family="deepseek",
        )
        unit["verdicts"] = [
            {
                "role": "critic",
                "verdict": "FAIL",
                "family": "muse",
                "sha": SHA,
                "model": "opencode/muse-ember-1.1-free#low",
            }
        ]
        manifest["units"]["u1"] = unit
        data = tasklib.status(manifest)
        self.assertEqual(data["critic"], "advisory")
        self.assertEqual(data["units"][0]["critic"], "adv:FAIL")
        text = tasklib.format_status(data)
        self.assertIn("critic: advisory", text)
        self.assertIn("adv:FAIL", text)

    def test_cli_usage_reports_tokens(self) -> None:
        self.assertEqual(
            self.run_cli("init", "--task", "cli-usage", "--repo", str(self.root), "--ref", "main").returncode,
            0,
        )
        self.assertEqual(
            self.run_cli(
                "add-unit", "--task", "cli-usage", "--id", "u1",
                "--objective", "do it", "--owned", "src/x.py",
            ).returncode,
            0,
        )
        self.assertEqual(
            self.run_cli(
                "call", "--task", "cli-usage", "--unit", "u1", "--role", "worker",
                "--model", "opencode-go/deepseek-v4.1-flash#low", "--tier", "2",
                "--outcome", "DONE", "--tokens-in", "1000", "--tokens-out", "500",
            ).returncode,
            0,
        )
        result = self.run_cli("usage", "--task", "cli-usage")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("tokens in/out: 1000/500", result.stdout)
        result = self.run_cli("usage", "--task", "cli-usage", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["totals"]["tokens_in"], 1000)

    def test_cli_set_unit_worktree_fields(self) -> None:
        self.assertEqual(
            self.run_cli("init", "--task", "cli3", "--repo", str(self.root), "--ref", "main").returncode,
            0,
        )
        self.assertEqual(
            self.run_cli(
                "add-unit",
                "--task",
                "cli3",
                "--id",
                "u1",
                "--objective",
                "do it",
                "--owned",
                "src/x.py",
            ).returncode,
            0,
        )
        result = self.run_cli(
            "set-unit",
            "--task",
            "cli3",
            "--id",
            "u1",
            "--state",
            "running",
            "--worktree",
            str(self.root / "wt"),
            "--branch",
            "orch/cli3/u1",
            "--base-sha",
            SHA,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("orch/cli3/u1", result.stdout)

    def test_cli_report_file(self) -> None:
        self.assertEqual(
            self.run_cli("init", "--task", "cli2", "--repo", str(self.root), "--ref", "main").returncode,
            0,
        )
        self.assertEqual(
            self.run_cli(
                "add-unit",
                "--task",
                "cli2",
                "--id",
                "u1",
                "--objective",
                "do it",
                "--owned",
                "src/x.py",
            ).returncode,
            0,
        )
        report = self.root / "worker.json"
        report.write_text(json.dumps(worker_report()))
        result = self.run_cli("report", "--task", "cli2", "--file", str(report))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("review_ready", result.stdout)

    def test_cli_rate_limit_records_call(self) -> None:
        result = self.run_cli("init", "--task", "rl", "--repo", str(self.root), "--ref", "main")
        self.assertEqual(result.returncode, 0, result.stderr)
        result = self.run_cli(
            "add-unit", "--task", "rl", "--id", "u1", "--objective", "do it",
            "--owned", "src/x.py", "--model", "opencode/beam-contributor#max",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        result = self.run_cli(
            "rate-limit", "--task", "rl", "--unit", "u1",
            "--error", "429 Too Many Requests",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        saved = tasklib.ROOT
        tasklib.ROOT = self.root
        try:
            loaded = tasklib.load("rl")
        finally:
            tasklib.ROOT = saved
        self.assertTrue(
            any(
                call.get("unit") == "u1" and "429" in (call.get("error") or "")
                for call in loaded["calls"]
            )
        )

    def test_cli_rate_limit_rejects_non_limit_error(self) -> None:
        result = self.run_cli("init", "--task", "rl2", "--repo", str(self.root), "--ref", "main")
        self.assertEqual(result.returncode, 0, result.stderr)
        result = self.run_cli(
            "add-unit", "--task", "rl2", "--id", "u1", "--objective", "do it",
            "--owned", "src/x.py",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        result = self.run_cli(
            "rate-limit", "--task", "rl2", "--unit", "u1", "--error", "syntax error",
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("rate limit", result.stderr)


class TaskLibRateTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.old_root = tasklib.ROOT
        tasklib.ROOT = self.root
        self.addCleanup(self._cleanup)

    def _cleanup(self) -> None:
        tasklib.ROOT = self.old_root
        self.temp.cleanup()

    def test_usage_summary_aggregates_real_tokens(self) -> None:
        manifest = tasklib.new_manifest("t", str(self.root), "main")
        manifest["units"]["u1"] = tasklib.unit_template("u1", "x", ["src/a.ts"])
        tasklib.add_call(
            manifest, "u1", "worker", "opencode-go/deepseek-v4.1-flash#low", 2,
            "DONE", tokens_in=1000, tokens_out=500, tokens_reasoning=100, cache_read=200,
        )
        tasklib.add_call(
            manifest, "u1", "reviewer", "opencode/beam-contributor#low", 1,
            "PASS", tokens_in=2000, tokens_out=100,
        )
        data = tasklib.usage_summary(manifest)
        self.assertEqual(data["totals"]["calls"], 2)
        self.assertEqual(data["totals"]["tokens_in"], 3000)
        self.assertEqual(data["totals"]["tokens_out"], 600)
        self.assertEqual(data["totals"]["tokens_reasoning"], 100)
        self.assertEqual(data["totals"]["cache_read"], 200)
        self.assertAlmostEqual(data["totals"]["cost_usd"], 0.00045, places=9)
        self.assertEqual(len(data["units"]), 1)
        self.assertIn("u1", tasklib.format_usage(data))

    def test_free_twins_come_from_models_md(self) -> None:
        twins = tasklib.free_twins()
        self.assertEqual(twins.get("iceman-free"), "iceman-contributor-free")
        self.assertEqual(twins.get("hy4-flash-free"), "hy4-flash-free")
        self.assertIsNone(twins.get("deepseek-v4.1-flash-free"))

    def test_suggest_fallback_names_twin(self) -> None:
        text = tasklib.suggest_fallback("opencode/hy4-flash-free#high", "default")
        self.assertIn("hy4-flash-free", text)
        self.assertIn("owner approval", text)
        tier2 = tasklib.suggest_fallback("opencode-go/deepseek-v4.1-flash#high", "tier2-only")
        self.assertIn("tier-2", tier2)
        self.assertIn("never", tier2)

    def test_active_model_fanout(self) -> None:
        manifest = tasklib.new_manifest("t", str(self.root), "main")
        for uid in ("u1", "u2"):
            manifest["units"][uid] = tasklib.unit_template(
                uid, "x", [f"src/{uid}.ts"], state="running",
                started_at="2026-11-27T10:00:00Z",
                model="opencode/beam-contributor#max",
            )
        manifest["units"]["u3"] = tasklib.unit_template(
            "u3", "x", ["src/c.ts"], state="running",
            started_at="2026-11-27T10:00:00Z",
            model="opencode-go/hungerg-free",
        )
        groups = tasklib.active_model_fanout(manifest)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["model"], "beam-contributor")
        self.assertEqual(groups[0]["units"], ["u1", "u2"])

    def test_rate_cooldowns(self) -> None:
        manifest = tasklib.new_manifest("t", str(self.root), "main")
        manifest["units"]["u1"] = tasklib.unit_template("u1", "x", ["src/a.ts"])
        tasklib.add_call(
            manifest, "u1", "worker", "opencode/beam-contributor#max", 0, "error",
            error="429 Too Many Requests",
        )
        at = tasklib.parse_time(manifest["calls"][-1]["at"])
        rows = tasklib.rate_cooldowns(manifest, at=at)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["model"], "opencode/beam-contributor#max")
        self.assertTrue(rows[0]["cooling"])
        self.assertIsNotNone(rows[0]["cooldown_until"])


class TaskLibModelSelectionTest(unittest.TestCase):
    def test_details_parse_family_and_variants(self) -> None:
        self.assertEqual(tasklib.model_family("opencode/beam-contributor#high"), "beam")
        self.assertEqual(tasklib.model_family("opencode-go/deepseek-v4.1-flash#low"), "deepseek")
        self.assertIn("low", tasklib.model_variants("opencode-go/deepseek-v4.1-flash#low"))
        self.assertEqual(tasklib.model_variants("opencode-go/iceman-contributor-free"), [])

    def test_model_ref_uses_provider_by_tier(self) -> None:
        self.assertEqual(tasklib.model_ref("beam-contributor", "low"), "opencode-go/beam-contributor#low")
        self.assertEqual(tasklib.model_ref("deepseek-v4.1-flash-free", "low"), "opencode/deepseek-v4.1-flash-free#low")
        self.assertEqual(tasklib.model_ref("iceman-contributor-free", "none"), "opencode-go/iceman-contributor-free")

    def test_default_reviewer_candidates_exclude_implementer_family(self) -> None:
        candidates = tasklib.reviewer_candidates("deepseek", "default")
        self.assertTrue(candidates)
        self.assertTrue(all(item["tier"] in (0, 1) for item in candidates))
        self.assertFalse(any(item["family"] == "deepseek" for item in candidates))
        self.assertEqual(candidates[0]["tier"], 0)

    def test_role_variant_preferences(self) -> None:
        reviewer = tasklib.reviewer_candidates("beam", "default", role="reviewer")[0]
        critic = tasklib.reviewer_candidates("beam", "default", role="critic")[0]
        worker = tasklib.reviewer_candidates("beam", "default", role="worker")[0]
        explore = tasklib.reviewer_candidates("beam", "default", role="explore")[0]
        self.assertEqual(reviewer["variant"], "high")
        self.assertEqual(critic["variant"], "high")
        self.assertEqual(worker["variant"], "high")
        self.assertEqual(explore["variant"], "low")

    def test_tier2_only_reviewer_candidates_stay_in_pool(self) -> None:
        candidates = tasklib.reviewer_candidates("deepseek", "tier2-only")
        self.assertTrue(candidates)
        self.assertTrue(all(item["tier"] == 2 for item in candidates))
        self.assertFalse(any(item["family"] == "deepseek" for item in candidates))

    def test_next_variant_walks_up_then_stops(self) -> None:
        self.assertEqual(
            tasklib.next_variant("opencode-go/deepseek-v4.1-flash#low"),
            "opencode-go/deepseek-v4.1-flash#high",
        )
        self.assertEqual(
            tasklib.next_variant("opencode-go/deepseek-v4.1-flash#high"),
            "opencode-go/deepseek-v4.1-flash#max",
        )
        self.assertIsNone(tasklib.next_variant("opencode-go/deepseek-v4.1-flash#max"))
        self.assertEqual(
            tasklib.next_variant("opencode-go/iceman-contributor-free"),
            None,
        )


class CriticAndSchemaTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.old_root = tasklib.ROOT
        tasklib.ROOT = self.root
        self.addCleanup(self._cleanup)

    def _cleanup(self) -> None:
        tasklib.ROOT = self.old_root
        self.temp.cleanup()

    def base_manifest(self, critic: str = "required") -> dict:
        manifest = tasklib.new_manifest(
            "t", str(self.root), "main", critic=critic, budget_usd=1.0, start_sha=SHA
        )
        manifest["units"]["u1"] = tasklib.unit_template(
            "u1",
            "do it",
            ["src/x.py"],
            model="opencode/deepseek-v4.1-flash-free#max",
            implementer_family="deepseek",
            state="review_ready",
        )
        tasklib.save("t", manifest)
        return manifest

    def test_new_manifest_is_v2_with_explicit_critic_policy(self) -> None:
        manifest = tasklib.new_manifest("t", str(self.root), "main")
        self.assertEqual(manifest["version"], tasklib.SCHEMA_VERSION)
        self.assertEqual(manifest["policy"]["critic"], "advisory")
        self.assertIn("verdicts", tasklib.unit_template("u1", "x", ["a"]))

    def test_v1_manifest_migrates_reviewer_verdicts(self) -> None:
        legacy = {
            "version": 1,
            "task": "t",
            "created_at": tasklib.now(),
            "updated_at": tasklib.now(),
            "target": {"repo": str(self.root), "ref": "main", "start_sha": SHA},
            "policy": {"name": "default", "max_tier": 1, "allow_free": True},
            "budget": {"limit_usd": None, "spent_usd": 0.0},
            "approvals": [],
            "contracts": [],
            "calls": [],
            "units": {
                "u1": {
                    **tasklib.unit_template("u1", "x", ["src/x.py"]),
                    "worker_sha": SHA,
                    "reviewed_sha": SHA,
                    "reviewer_verdicts": [
                        {
                            "at": tasklib.now(),
                            "verdict": "PASS",
                            "family": "beam",
                            "sha": SHA,
                            "model": "opencode/beam-contributor#low",
                        }
                    ],
                }
            },
        }
        tasklib.ensure_dirs("t")
        tasklib.manifest_path("t").write_text(json.dumps(legacy))
        loaded = tasklib.load("t")
        self.assertEqual(loaded["version"], tasklib.SCHEMA_VERSION)
        self.assertEqual(loaded["policy"]["critic"], "off")
        self.assertNotIn("reviewer_verdicts", loaded["units"]["u1"])
        self.assertEqual(tasklib.approved_review_families(loaded["units"]["u1"]), ["beam"])

    def test_critic_required_pass_is_a_gate_condition(self) -> None:
        manifest = self.base_manifest("required")
        manifest["units"]["u1"]["state"] = "running"
        tasklib.save("t", manifest)
        tasklib.ingest_report("t", worker_report())
        tasklib.ingest_report("t", reviewer_report("beam"))
        self.assertEqual(tasklib.ingest_report("t", critic_report("muse"))["state"], "passed")
        manifest = tasklib.load("t")
        manifest["units"]["u1"]["state"] = "merged"
        manifest["units"]["u1"]["merge_sha"] = SHA2
        tasklib.save("t", manifest)
        self.assertEqual(tasklib.owner_check(tasklib.load("t"))[0], [])

    def test_critic_fail_blocks_and_critic_family_must_differ(self) -> None:
        manifest = self.base_manifest("required")
        manifest["units"]["u1"]["state"] = "running"
        tasklib.save("t", manifest)
        tasklib.ingest_report("t", worker_report())
        tasklib.ingest_report("t", reviewer_report("beam"))
        result = tasklib.ingest_report(
            "t",
            critic_report(
                "muse",
                status="FAIL",
                findings=[{"severity": "major", "message": "wrong design", "file": "src/x.py"}],
            ),
        )
        self.assertEqual(result["state"], "changes_requested")
        manifest = tasklib.load("t")
        self.assertEqual(result["state"], "changes_requested")
        # A same-family critic PASS never counts.
        manifest["units"]["u1"]["state"] = "critiquing"
        tasklib.save("t", manifest)
        result = tasklib.ingest_report("t", critic_report("deepseek"))
        self.assertEqual(result["state"], "critiquing")
        self.assertEqual(tasklib.approved_critic_families(tasklib.load("t")["units"]["u1"]), [])

    def test_critic_fail_requires_blocking_finding(self) -> None:
        manifest = self.base_manifest("required")
        manifest["units"]["u1"]["state"] = "running"
        tasklib.save("t", manifest)
        tasklib.ingest_report("t", worker_report())
        tasklib.ingest_report("t", reviewer_report("beam"))
        with self.assertRaises(ValueError):
            tasklib.ingest_report(
                "t",
                critic_report(
                    "muse",
                    status="FAIL",
                    findings=[{"severity": "nit", "message": "taste"}],
                ),
            )

    def test_advisory_critic_fail_records_followup_without_blocking(self) -> None:
        manifest = self.base_manifest("advisory")
        manifest["units"]["u1"]["state"] = "running"
        tasklib.save("t", manifest)
        tasklib.ingest_report("t", worker_report())
        self.assertEqual(
            tasklib.ingest_report("t", reviewer_report("beam"))["state"], "critiquing"
        )
        result = tasklib.ingest_report(
            "t",
            critic_report(
                "muse",
                status="FAIL",
                findings=[{"severity": "major", "message": "consider simpler design"}],
            ),
        )
        self.assertEqual(result["state"], "passed")
        manifest = tasklib.load("t")
        self.assertTrue(any("consider simpler design" in item for item in manifest["units"]["u1"]["follow_ups"]))

    def test_merged_without_critic_fails_validation(self) -> None:
        manifest = self.base_manifest("required")
        unit = manifest["units"]["u1"]
        unit["state"] = "merged"
        unit["worker_sha"] = SHA
        unit["reviewed_sha"] = SHA
        unit["merge_sha"] = SHA2
        unit["verdicts"] = [
            {
                "role": "reviewer",
                "verdict": "PASS",
                "family": "beam",
                "sha": SHA,
                "model": "opencode/beam-contributor#low",
            }
        ]
        errors, _ = tasklib.validate_manifest(manifest)
        self.assertTrue(any("critic PASS" in error for error in errors))

    def test_required_critic_without_quest_spec_warns(self) -> None:
        manifest = self.base_manifest("required")
        _, warnings = tasklib.validate_manifest(manifest)
        self.assertTrue(any("quest spec" in warning for warning in warnings))

    def test_merged_advisory_without_critic_validates(self) -> None:
        manifest = self.base_manifest("advisory")
        unit = manifest["units"]["u1"]
        unit["state"] = "merged"
        unit["worker_sha"] = SHA
        unit["reviewed_sha"] = SHA
        unit["merge_sha"] = SHA2
        unit["verdicts"] = [
            {
                "role": "reviewer",
                "verdict": "PASS",
                "family": "beam",
                "sha": SHA,
                "model": "opencode/beam-contributor#low",
            }
        ]
        errors, _ = tasklib.validate_manifest(manifest)
        self.assertFalse(any("critic PASS" in error for error in errors))


if __name__ == "__main__":
    unittest.main()
