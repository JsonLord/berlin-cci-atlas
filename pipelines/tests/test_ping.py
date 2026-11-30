"""Tests for the liveness probe.

The probe's whole value is that it fails when the checkout is unhealthy, so
these tests assert the failures as carefully as the success. A probe that
only ever returns OK is indistinguishable from `print("pong")`.
"""

from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "pipelines" / "src"))

from kiez_atlas import ping  # noqa: E402


class TestProbeOnHealthyCheckout(unittest.TestCase):
    def test_healthy_checkout_passes(self):
        report = ping.probe(REPO)
        self.assertTrue(report.ok, [r for r in report.failed])

    def test_every_check_is_reported(self):
        """A silent check cannot fail loudly, so none may be skipped."""
        report = ping.probe(REPO)
        names = [n for n, _, _ in report.results]
        self.assertTrue(any(n.startswith("python >=") for n in names))
        self.assertIn("required files present", names)
        self.assertIn("index.html matches committed blob", names)
        self.assertTrue(any(n.startswith("import jsonschema") for n in names))
        self.assertTrue(any(n.startswith("import shapely") for n in names))


class TestProbeDetectsBreakage(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_missing_file_fails_the_layout_check(self):
        report = ping.probe(self.tmp)
        self.assertFalse(report.ok)
        layout = [r for r in report.results if r[0] == "required files present"]
        self.assertEqual(1, len(layout))
        self.assertFalse(layout[0][1])
        self.assertIn("index.html", layout[0][2])

    def test_empty_dir_does_not_raise(self):
        """The probe must report, not explode, on a wrong --repo."""
        report = ping.probe(self.tmp)
        self.assertFalse(report.ok)
        self.assertGreater(len(report.results), 0)

    def test_dirty_index_html_fails_the_blob_check(self):
        """The one check that needs git: a modified index.html must be caught."""
        work = self.tmp / "repo"
        work.mkdir()
        shutil.copy(REPO / "index.html", work / "index.html")
        import subprocess

        subprocess.run(["git", "init", "-q"], cwd=work, check=True)
        subprocess.run(["git", "add", "index.html"], cwd=work, check=True)
        subprocess.run(
            ["git", "-c", "user.email=t@example.com", "-c", "user.name=t",
             "commit", "-q", "-m", "init"],
            cwd=work, check=True,
        )
        clean = ping.probe(work)
        blob = [r for r in clean.results if r[0] == "index.html matches committed blob"][0]
        self.assertTrue(blob[1], blob)

        (work / "index.html").write_text("tampered", encoding="utf-8")
        dirty = ping.probe(work)
        blob = [r for r in dirty.results if r[0] == "index.html matches committed blob"][0]
        self.assertFalse(blob[1])


class TestMainExitCode(unittest.TestCase):
    def test_main_returns_zero_on_healthy_checkout(self):
        self.assertEqual(0, ping.main(["--repo", str(REPO)]))

    def test_main_returns_one_on_broken_checkout(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(1, ping.main(["--repo", d]))


if __name__ == "__main__":
    unittest.main()
