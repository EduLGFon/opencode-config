#!/usr/bin/env python3
"""Tests for scripts/rate_limits.py shared cooldown ledger."""

from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import rate_limits  # noqa: E402


class RateLimitsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="rate-limits-"))
        self.addCleanup(shutil.rmtree, self.root, True)

    def test_record_and_cooling_window(self) -> None:
        row = rate_limits.record_shared_rate_limit(
            self.root,
            "opencode/mimo-v2.6-flash-free#default",
            "mimo",
            "Free usage limit reached. Connect a provider.",
        )
        self.assertIsNotNone(row)
        self.assertEqual(row["model"], "mimo-v2.6-flash-free")
        self.assertEqual(row["count"], 1)
        self.assertEqual(rate_limits.shared_cooling_families(self.root), ["mimo"])
        later = datetime.now(timezone.utc) + timedelta(minutes=11)
        self.assertEqual(rate_limits.shared_cooling_families(self.root, at=later), [])
        rows = rate_limits.shared_rate_rows(self.root)
        self.assertTrue(rows[0]["cooling"])
        self.assertIn("cooldown_until", rows[0])

    def test_non_rate_error_is_ignored(self) -> None:
        row = rate_limits.record_shared_rate_limit(
            self.root, "opencode/mimo-v2.6-flash-free", "mimo", "invalid report"
        )
        self.assertIsNone(row)
        self.assertEqual(rate_limits.shared_rate_rows(self.root), [])

    def test_repeated_hits_increment_count(self) -> None:
        for _ in range(2):
            rate_limits.record_shared_rate_limit(
                self.root, "opencode/flint-v1.1-free", "flint", "429 Too Many Requests"
            )
        rows = rate_limits.shared_rate_rows(self.root)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["count"], 2)
        self.assertEqual(rows[0]["family"], "flint")


if __name__ == "__main__":
    unittest.main()
