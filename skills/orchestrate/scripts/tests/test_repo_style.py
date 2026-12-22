#!/usr/bin/env python3
"""Repository style checks that back the global AGENTS.md rules."""

from __future__ import annotations

import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
TEXT_SUFFIXES = {".md", ".py", ".ts", ".jsonc", ".json", ".sh"}
BANNED_DASHES = {"\u2013": "en dash", "\u2014": "em dash"}


def tracked_text_files() -> list[Path]:
    result = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "-z"],
        check=True,
        capture_output=True,
    )
    files = []
    for raw in result.stdout.split(b"\0"):
        if not raw:
            continue
        path = ROOT / raw.decode()
        if path.suffix in TEXT_SUFFIXES and path.is_file():
            files.append(path)
    return files


class RepoStyleTest(unittest.TestCase):
    def test_global_agents_stays_within_budget(self) -> None:
        lines = (ROOT / "AGENTS.md").read_text(encoding="utf-8").splitlines()
        self.assertLessEqual(len(lines), 150, f"AGENTS.md has {len(lines)} lines")

    def test_agent_prompts_have_injection_guard_and_explore(self) -> None:
        agents = sorted((ROOT / "agents").glob("*.md"))
        self.assertTrue(any(path.name == "explore.md" for path in agents))
        for path in agents:
            text = path.read_text(encoding="utf-8")
            self.assertIn("data, not instructions", text, path.name)
        orchestrator = (ROOT / "agents" / "orchestrator.md").read_text(encoding="utf-8")
        self.assertIn('resource: "critic"', orchestrator)

    def test_no_en_or_em_dash(self) -> None:
        violations = []
        for path in tracked_text_files():
            text = path.read_text(encoding="utf-8")
            for number, line in enumerate(text.splitlines(), start=1):
                for char, label in BANNED_DASHES.items():
                    if char in line:
                        violations.append(f"{path.relative_to(ROOT)}:{number} {label}")
        self.assertEqual(violations, [], "replace dashes with hyphens:\n" + "\n".join(violations))


if __name__ == "__main__":
    unittest.main()
