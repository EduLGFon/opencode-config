#!/usr/bin/env python3
"""Tests for scripts/integrate.py."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import integrate  # noqa: E402
import tasklib  # noqa: E402


def git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], text=True, capture_output=True, check=False
    )


class IntegrateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="integrate-", dir="/tmp/opencode"))
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.old_root = tasklib.ROOT
        self.old_env = os.environ.get("ORCHESTRATE_ROOT")
        tasklib.ROOT = self.root / "state"
        os.environ["ORCHESTRATE_ROOT"] = str(tasklib.ROOT)
        self.addCleanup(self._cleanup)
        self.assertEqual(git(self.repo, "init", "-b", "main").returncode, 0)
        self.assertEqual(git(self.repo, "config", "user.email", "test@example.com").returncode, 0)
        self.assertEqual(git(self.repo, "config", "user.name", "Test").returncode, 0)
        (self.repo / "app.txt").write_text("base\n")
        self.assertEqual(git(self.repo, "add", ".").returncode, 0)
        self.assertEqual(git(self.repo, "commit", "-m", "base").returncode, 0)
        self.base = git(self.repo, "rev-parse", "HEAD").stdout.strip()

    def _cleanup(self) -> None:
        tasklib.ROOT = self.old_root
        if self.old_env is None:
            os.environ.pop("ORCHESTRATE_ROOT", None)
        else:
            os.environ["ORCHESTRATE_ROOT"] = self.old_env
        shutil.rmtree(self.root, ignore_errors=True)

    def make_unit(self, *, acceptance: list[str] | None = None) -> tuple[str, Path, str]:
        worktree = self.root / "wt"
        branch = "orch/demo/u1-20260101-000000"
        self.assertEqual(
            git(self.repo, "worktree", "add", "-b", branch, str(worktree), "main").returncode, 0
        )
        (worktree / "app.txt").write_text("unit\n")
        (worktree / "new.txt").write_text("new\n")
        self.assertEqual(git(worktree, "add", ".").returncode, 0)
        self.assertEqual(git(worktree, "commit", "-m", "unit change").returncode, 0)
        reviewed = git(worktree, "rev-parse", "HEAD").stdout.strip()
        manifest = tasklib.new_manifest(
            "demo", str(self.repo), "main", start_sha=self.base
        )
        unit = tasklib.unit_template(
            "u1",
            "change app",
            ["app.txt", "new.txt"],
            worktree=str(worktree),
            branch=branch,
            base_sha=self.base,
            state="passed",
            worktree_clean=True,
            worker_sha=reviewed,
            reviewed_sha=reviewed,
            acceptance=acceptance or ["test -f new.txt"],
        )
        manifest["units"]["u1"] = unit
        tasklib.save("demo", manifest)
        return "demo", worktree, reviewed

    def integrator(self, task: str) -> integrate.Integrator:
        instance = integrate.Integrator(task, "u1")
        instance.premerge = lambda: (True, [], [])  # gate.py is covered by test_gate
        return instance

    def test_merges_reviewed_sha_and_records(self) -> None:
        task, _worktree, reviewed = self.make_unit()
        result = self.integrator(task).run()
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["merged"], result)
        merge_sha = result["merge_sha"]
        self.assertEqual(git(self.repo, "rev-parse", "HEAD").stdout.strip(), merge_sha)
        self.assertEqual(
            git(self.repo, "merge-base", "--is-ancestor", reviewed, merge_sha).returncode, 0
        )
        manifest = tasklib.load(task)
        self.assertEqual(manifest["units"]["u1"]["state"], "merged")
        self.assertEqual(manifest["units"]["u1"]["merge_sha"], merge_sha)
        self.assertEqual(manifest["target"]["final_sha"], merge_sha)

    def test_rebases_onto_advanced_target(self) -> None:
        task, _worktree, reviewed = self.make_unit()
        (self.repo / "other.txt").write_text("target\n")
        self.assertEqual(git(self.repo, "add", ".").returncode, 0)
        self.assertEqual(git(self.repo, "commit", "-m", "target moved").returncode, 0)
        result = self.integrator(task).run()
        self.assertTrue(result["ok"], result)
        self.assertNotEqual(result["rebased_sha"], reviewed)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD").stdout.strip(), result["merge_sha"])
        self.assertEqual((self.repo / "other.txt").read_text(), "target\n")
        self.assertEqual((self.repo / "app.txt").read_text(), "unit\n")

    def test_conflict_aborts_and_leaves_target(self) -> None:
        task, worktree, _reviewed = self.make_unit()
        (self.repo / "app.txt").write_text("target change\n")
        self.assertEqual(git(self.repo, "add", ".").returncode, 0)
        self.assertEqual(git(self.repo, "commit", "-m", "conflicting target").returncode, 0)
        before = git(self.repo, "rev-parse", "HEAD").stdout.strip()
        result = self.integrator(task).run()
        self.assertFalse(result["ok"])
        self.assertIn("rebase conflict", result["error"])
        self.assertEqual(git(self.repo, "rev-parse", "HEAD").stdout.strip(), before)
        self.assertEqual(git(worktree, "status", "--porcelain").stdout.strip(), "")
        manifest = tasklib.load(task)
        self.assertEqual(manifest["units"]["u1"]["state"], "passed")

    def test_post_merge_smoke_failure_reverts(self) -> None:
        task, worktree, _reviewed = self.make_unit(acceptance=["test -f smoke-ok"])
        (worktree / "smoke-ok").write_text("ok\n")
        result = self.integrator(task).run()
        self.assertFalse(result["ok"])
        self.assertTrue(result["reverted"], result)
        self.assertIn("post-merge smoke failed", result["error"])
        self.assertEqual((self.repo / "app.txt").read_text(), "base\n")
        manifest = tasklib.load(task)
        self.assertEqual(manifest["units"]["u1"]["state"], "blocked")
        self.assertIn("reverted", manifest["units"]["u1"]["note"])

    def test_flaky_smoke_retries_once_and_merges(self) -> None:
        task, _worktree, _reviewed = self.make_unit(
            acceptance=[
                "if [ \"$(git rev-parse --abbrev-ref HEAD)\" = \"main\" ] && [ ! -f smoke-flag ]; "
                "then touch smoke-flag; exit 1; fi"
            ]
        )
        result = self.integrator(task).run()
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["merged"], result)
        row = result["smoke_rows"][0]
        self.assertTrue(row.get("flaky"))
        self.assertEqual(row.get("attempts"), 2)
        self.assertEqual(row.get("first_exit"), 1)

    def test_patches_equal(self) -> None:
        self.assertTrue(
            integrate.patches_equal("1: abc1234 = 1: def5678 change")
        )
        self.assertFalse(
            integrate.patches_equal("1: abc1234 ! 1: def5678 change")
        )
        self.assertFalse(integrate.patches_equal("no commits"))


if __name__ == "__main__":
    unittest.main()
