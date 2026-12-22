#!/usr/bin/env python3
"""Tests for scripts/validate-models.py agent default policy checks."""

from __future__ import annotations

import importlib.util
import shutil
import tempfile
import unittest
from pathlib import Path

MODULE_PATH = Path(__file__).resolve().parents[1] / "validate-models.py"


def load_module():
    spec = importlib.util.spec_from_file_location("validate_models", MODULE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ValidateModelsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.module = load_module()
        self.temp = Path(tempfile.mkdtemp(prefix="validate-models-"))
        self.old_agents = self.module.AGENTS_DIR
        self.module.AGENTS_DIR = self.temp
        self.addCleanup(shutil.rmtree, self.temp, True)
        self.addCleanup(setattr, self.module, "AGENTS_DIR", self.old_agents)

    def test_agent_default_paid_tier_is_rejected(self) -> None:
        (self.temp / "paid.md").write_text("---\nmodel: opencode-go/deepseek-v4.1-flash#low\n---\n")
        live = {"opencode": set(), "opencode-go": {"deepseek-v4.1-flash"}}
        variants = {("opencode-go", "deepseek-v4.1-flash"): {"low", "high", "max"}}
        errors = self.module.validate_agent_rows(live, variants)
        self.assertTrue(any("tier 2 paid" in error for error in errors))

    def test_agent_default_free_tier_with_valid_variant_passes(self) -> None:
        (self.temp / "free.md").write_text("---\nmodel: opencode/muse-ember-1.1-free#low\n---\n")
        live = {"opencode": {"muse-ember-1.1-free"}, "opencode-go": set()}
        variants = {
            ("opencode", "muse-ember-1.1-free"): {
                "minimal",
                "low",
                "medium",
                "high",
                "xhigh",
                "max",
            }
        }
        errors = self.module.validate_agent_rows(live, variants)
        self.assertEqual(errors, [])

    def test_agent_default_unknown_variant_is_rejected(self) -> None:
        (self.temp / "variant.md").write_text("---\nmodel: opencode/muse-ember-1.1-free#warp\n---\n")
        live = {"opencode": {"muse-ember-1.1-free"}, "opencode-go": set()}
        variants = {("opencode", "muse-ember-1.1-free"): {"low", "high"}}
        errors = self.module.validate_agent_rows(live, variants)
        self.assertTrue(any("variant" in error and "warp" in error for error in errors))


if __name__ == "__main__":
    unittest.main()
