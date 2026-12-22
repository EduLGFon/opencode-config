#!/usr/bin/env python3
"""Tests for scripts/programlib.py and program.py."""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import programlib  # noqa: E402
import tasklib  # noqa: E402

SHA1 = "1" * 40
SHA2 = "2" * 40
SCRIPTS = str(Path(__file__).resolve().parents[1])


class ProgramTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(dir="/tmp/opencode")
        self.root = Path(self.temp.name)
        self.old_root = tasklib.ROOT
        tasklib.ROOT = self.root / "orch"
        self.addCleanup(self._cleanup)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        subprocess.run(
            "git init -q -b main && git config user.email test@example.com "
            "&& git config user.name test && echo hi > app.txt && git add . "
            "&& git commit -qm init",
            shell=True,
            cwd=self.repo,
            check=True,
        )
        self.base = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=self.repo, text=True
        ).strip()
        self.plans = self.root / "plans"
        self.plans.mkdir()
        self.fake_pipeline = self.root / "fake_pipeline.py"
        self.fake_pipeline.write_text(
            "import argparse, json, sys, time\n"
            "from pathlib import Path\n"
            f"sys.path.insert(0, {SCRIPTS!r})\n"
            "import tasklib\n"
            "parser = argparse.ArgumentParser()\n"
            "parser.add_argument('--task', required=True)\n"
            "parser.add_argument('--plans', required=True)\n"
            "parser.add_argument('--resume', action='store_true')\n"
            "parser.add_argument('--cleanup', action='store_true')\n"
            "args, _unknown = parser.parse_known_args()\n"
            "(Path(args.plans) / f'{args.task.rsplit(chr(45), 1)[-1]}.cleanup.txt').write_text(str(args.cleanup))\n"
            "qid = args.task.rsplit('-', 1)[-1]\n"
            "behavior = json.loads((Path(args.plans) / f'{qid}.behavior.json').read_text())\n"
            "log = Path(args.plans) / 'order.log'\n"
            "with log.open('a') as handle:\n"
            "    handle.write(args.task)\n"
            "    handle.write(chr(10))\n"
            "if behavior.get('sleep'):\n"
            "    time.sleep(behavior['sleep'])\n"
            "manifest = tasklib.load(args.task)\n"
            "if behavior.get('block'):\n"
            "    for unit in manifest['units'].values():\n"
            "        unit['state'] = 'blocked'\n"
            "        unit['note'] = 'fake blocked'\n"
            "    tasklib.save(args.task, manifest)\n"
            "    sys.exit(1)\n"
            "end = behavior['final']\n"
            "for index, unit in enumerate(manifest['units'].values()):\n"
            "    unit['state'] = 'noop' if behavior.get('noop') else 'merged'\n"
            "    if not behavior.get('noop'):\n"
            "        unit['worker_sha'] = end\n"
            "        unit['reviewed_sha'] = end\n"
            "        unit['merge_sha'] = end\n"
            "    unit['follow_ups'] = behavior.get('follow_ups', [])\n"
            "manifest['target']['final_sha'] = end\n"
            "tasklib.save(args.task, manifest)\n"
            "if behavior.get('stderr'):\n"
            "    sys.stderr.write(str(behavior['stderr']) + chr(10))\n"
            "sys.exit(int(behavior.get('exit_code', 0)))\n"
        )

    def _cleanup(self) -> None:
        tasklib.ROOT = self.old_root
        self.temp.cleanup()

    def write_plan_file(self, qid: str, owned: str = "src/a.py") -> str:
        plan_path = self.plans / f"{qid}.plan.json"
        plan_path.write_text(
            json.dumps(
                {
                    "task": "ignored",
                    "target": {"repo": str(self.repo), "ref": "main"},
                    "policy": "default",
                    "units": [
                        {
                            "id": "u1",
                            "objective": f"implement {qid}",
                            "owned_paths": [owned],
                            "acceptance": ["true"],
                        }
                    ],
                }
            )
        )
        return str(plan_path)

    def write_spec_file(self, qid: str, sections: dict[str, str] | None = None) -> str:
        values = sections or {
            "Objective": "implement the quest",
            "Constraints": "keep compatibility",
            "Non-goals": "no unrelated refactors",
            "Acceptance": "true",
            "Contracts": "none",
            "Risks": "none",
        }
        text = f"# Quest spec: {qid}\n\n" + "\n\n".join(
            f"## {name}\n{body}" for name, body in values.items()
        )
        path = self.root / f"{qid}.spec.md"
        path.write_text(text + "\n")
        return str(path)

    def add_plan(self, qid: str, owned: str = "src/a.py", **behavior) -> None:
        plan_path = self.write_plan_file(qid, owned)
        (self.plans / f"{qid}.behavior.json").write_text(json.dumps(behavior))
        programlib.add_quest("demo", qid, str(plan_path), objective=f"objective {qid}")

    def runner(self, **kwargs) -> programlib.ProgramRunner:
        defaults = {
            "pipeline_cmd": [
                sys.executable,
                str(self.fake_pipeline),
                "--task",
                "{task}",
                "--plans",
                str(self.plans),
            ],
            "child_soft_s": 5,
            "child_hard_s": 10,
        }
        defaults.update(kwargs)
        return programlib.ProgramRunner("demo", **defaults)

    def test_ordered_quests_chain_target_sha_and_write_handoffs(self) -> None:
        programlib.init_program("demo", str(self.repo), "main")
        self.assertEqual(programlib.load("demo")["policy"]["critic"], "advisory")
        self.add_plan("q1", final=SHA1, follow_ups=["cleanup doc"])
        self.add_plan("q2", final=SHA2)
        result = self.runner().run()
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["state"], "done")
        self.assertEqual(result["done"], 2)
        order = (self.plans / "order.log").read_text().splitlines()
        self.assertEqual(order, ["demo-q1", "demo-q2"])
        manifest2 = tasklib.load("demo-q2")
        self.assertEqual(manifest2["target"]["start_sha"], SHA1)
        self.assertEqual(manifest2["target"]["final_sha"], SHA2)
        handoff1 = json.loads((programlib.quest_dir("demo", "q1") / "handoff.json").read_text())
        self.assertEqual(handoff1["state"], "done")
        self.assertEqual(handoff1["final_sha"], SHA1)
        self.assertEqual(handoff1["units"][0]["state"], "merged")
        self.assertEqual(handoff1["follow_ups"], ["cleanup doc"])
        status = programlib.load("demo")
        self.assertEqual(status["state"], "done")
        summary = programlib.status_summary_lines(status)
        self.assertIn("q2 done", summary[2])

    def test_required_critic_program_requires_valid_quest_spec(self) -> None:
        programlib.init_program("demo", str(self.repo), "main", critic="required")
        plan = self.write_plan_file("q1")
        with self.assertRaises(ValueError) as missing:
            programlib.add_quest("demo", "q1", plan, objective="q1")
        self.assertIn("quest spec is required", str(missing.exception))
        invalid = self.root / "invalid.spec.md"
        invalid.write_text("# Quest spec\n\n## Objective\nDo it.\n")
        with self.assertRaises(ValueError) as bad:
            programlib.add_quest("demo", "q1", plan, spec_path=str(invalid), objective="q1")
        self.assertIn("invalid quest spec", str(bad.exception))
        valid = self.write_spec_file("q1")
        quest = programlib.add_quest("demo", "q1", plan, spec_path=valid, objective="q1")
        self.assertEqual(quest["spec"], str(Path(valid).resolve()))

    def test_blocked_quest_stops_program_and_writes_stop_card(self) -> None:
        programlib.init_program("demo", str(self.repo), "main")
        self.add_plan("q1", block=True)
        self.add_plan("q2", final=SHA2)
        result = self.runner().run()
        self.assertFalse(result["ok"])
        self.assertEqual(result["state"], "blocked")
        program = programlib.load("demo")
        states = {quest["id"]: quest["state"] for quest in program["quests"]}
        self.assertEqual(states, {"q1": "blocked", "q2": "planned"})
        self.assertIn("fake blocked", program["quests"][0]["note"])
        stop_card = programlib.program_dir("demo") / "stop-card.json"
        self.assertTrue(stop_card.exists())
        card = json.loads(stop_card.read_text())
        self.assertEqual(card["quest"], "q1")
        handoff = json.loads((programlib.quest_dir("demo", "q1") / "handoff.json").read_text())
        self.assertEqual(handoff["state"], "blocked")
        self.assertEqual(handoff["blocked_reason"], "u1: fake blocked")

    def test_nonzero_child_exit_blocks_even_when_units_merged(self) -> None:
        programlib.init_program("demo", str(self.repo), "main")
        self.add_plan("q1", final=SHA1, exit_code=1, stderr="owner gate failed")
        result = self.runner().run()
        self.assertFalse(result["ok"])
        self.assertEqual(result["state"], "blocked")
        program = programlib.load("demo")
        quest = program["quests"][0]
        self.assertEqual(quest["state"], "blocked")
        self.assertIn("pipeline exited 1", quest["note"])
        self.assertIn("owner gate failed", quest["note"])
        card = json.loads((programlib.program_dir("demo") / "stop-card.json").read_text())
        self.assertEqual(card["child"]["exit"], 1)
        self.assertIn("pipeline exited 1", card["reason"])
        self.assertIn("owner gate failed", card["child"]["stderr_tail"])
        handoff = json.loads((programlib.quest_dir("demo", "q1") / "handoff.json").read_text())
        self.assertEqual(handoff["state"], "blocked")
        self.assertIn("pipeline exited 1", handoff["blocked_reason"])
        manifest = tasklib.load("demo-q1")
        self.assertEqual(manifest["units"]["u1"]["state"], "merged")

    def test_nonzero_child_exit_blocks_even_when_units_noop(self) -> None:
        programlib.init_program("demo", str(self.repo), "main")
        self.add_plan("q1", final=SHA1, noop=True, exit_code=1, stderr="owner gate failed")
        result = self.runner().run()
        self.assertFalse(result["ok"])
        self.assertEqual(result["state"], "blocked")
        quest = programlib.load("demo")["quests"][0]
        self.assertEqual(quest["state"], "blocked")
        self.assertIn("pipeline exited 1", quest["note"])
        manifest = tasklib.load("demo-q1")
        self.assertEqual(manifest["units"]["u1"]["state"], "noop")

    def test_skip_rejects_active_quest_and_active_runner_lock(self) -> None:
        programlib.init_program("demo", str(self.repo), "main")
        self.add_plan("q1", final=SHA1)
        program = programlib.load("demo")
        program["quests"][0]["state"] = "active"
        programlib.save(program)
        with self.assertRaises(programlib.ProgramError):
            programlib.skip("demo", "q1", "owner dropped it")
        program = programlib.load("demo")
        program["quests"][0]["state"] = "planned"
        programlib.save(program)
        lock_path = programlib.program_dir("demo") / "program.lock"
        handle = lock_path.open("a+")
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            with self.assertRaises(programlib.ProgramError):
                programlib.skip("demo", "q1", "owner dropped it")
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            handle.close()

    def test_dependent_quest_is_blocked_when_dependency_blocked(self) -> None:
        programlib.init_program("demo", str(self.repo), "main")
        self.add_plan("q1", block=True)
        plan2 = self.plans / "q2.plan.json"
        plan2.write_text(
            json.dumps(
                {
                    "task": "ignored",
                    "target": {"repo": str(self.repo), "ref": "main"},
                    "units": [
                        {
                            "id": "u1",
                            "objective": "q2",
                            "owned_paths": ["src/b.py"],
                        }
                    ],
                }
            )
        )
        (self.plans / "q2.behavior.json").write_text(json.dumps({"final": SHA2}))
        # dependency quests must already exist; add q2 after q1 and point at it
        programlib.add_quest("demo", "q2", str(plan2), depends_on=["q1"])
        result = self.runner(continue_independent=True).run()
        self.assertFalse(result["ok"])
        program = programlib.load("demo")
        self.assertEqual(program["quests"][1]["state"], "blocked")
        self.assertIn("dependency not done", program["quests"][1]["note"])

    def test_silent_pipeline_child_is_killed_by_supervisor(self) -> None:
        programlib.init_program("demo", str(self.repo), "main")
        self.add_plan("q1", sleep=30, final=SHA1)
        result = self.runner(child_soft_s=0.25, child_hard_s=2).run()
        self.assertFalse(result["ok"])
        self.assertEqual(result["state"], "blocked")
        card = json.loads((programlib.program_dir("demo") / "stop-card.json").read_text())
        self.assertTrue(card["child"]["timed_out"])
        self.assertIn("no progress", card["child"]["reason"])
        manifest = tasklib.load("demo-q1")
        self.assertEqual(manifest["units"]["u1"]["state"], "blocked")
        self.assertIn("no progress", manifest["units"]["u1"]["note"].lower())

    def test_approval_is_copied_to_task_manifest(self) -> None:
        programlib.init_program("demo", str(self.repo), "main")
        programlib.approve("demo", "tier 2 reviewer", "owner ok")
        self.add_plan("q1", final=SHA1)
        result = self.runner().run()
        self.assertTrue(result["ok"], result)
        manifest = tasklib.load("demo-q1")
        self.assertTrue(any(a["scope"] == "tier 2 reviewer" for a in manifest["approvals"]))

    def test_skip_and_cancel_mark_quests_and_unblock_program(self) -> None:
        programlib.init_program("demo", str(self.repo), "main")
        self.add_plan("q1", block=True)
        plan2 = self.plans / "q2.plan.json"
        plan2.write_text(
            json.dumps(
                {
                    "task": "ignored",
                    "target": {"repo": str(self.repo), "ref": "main"},
                    "units": [{"id": "u1", "objective": "q2", "owned_paths": ["src/b.py"]}],
                }
            )
        )
        (self.plans / "q2.behavior.json").write_text(json.dumps({"final": SHA2}))
        programlib.add_quest("demo", "q2", str(plan2), depends_on=["q1"])
        result = self.runner().run()
        self.assertFalse(result["ok"])
        skipped = programlib.skip("demo", "q1", "owner dropped it")
        self.assertEqual(skipped["state"], "skipped")
        self.assertEqual(programlib.load("demo")["state"], "planned")
        cancelled = programlib.cancel("demo", "q2", "not needed")
        self.assertEqual(cancelled["state"], "cancelled")
        program = programlib.load("demo")
        self.assertEqual(program["state"], "done")
        with self.assertRaises(ValueError):
            programlib.cancel("demo", "missing", "x")

    def test_run_passes_cleanup_flag_to_pipeline(self) -> None:
        programlib.init_program("demo", str(self.repo), "main")
        self.add_plan("q1", final=SHA1)
        result = self.runner(cleanup=True).run()
        self.assertTrue(result["ok"], result)
        self.assertEqual((self.plans / "q1.cleanup.txt").read_text(), "True")

    def test_next_brief_includes_plan_and_handoff_paths(self) -> None:
        programlib.init_program("demo", str(self.repo), "main", start_sha=self.base)
        self.add_plan("q1", final=SHA1)
        brief = programlib.next_brief(programlib.load("demo"))
        self.assertEqual(brief["next"], "q1")
        self.assertEqual(brief["task"], "demo-q1")
        self.assertEqual(brief["start_sha"], self.base)
        self.assertTrue(Path(brief["plan"]).exists())


if __name__ == "__main__":
    unittest.main()
