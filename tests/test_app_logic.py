"""Runs the browser app's step-logic tests (tests/js/app_logic.test.js) with Node, if it's installed."""
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NODE = shutil.which("node")


@unittest.skipUnless(NODE, "Node.js is not installed")
class AppLogicTests(unittest.TestCase):
    def test_step_logic(self):
        res = subprocess.run([NODE, "--test", str(ROOT / "tests" / "js" / "app_logic.test.js")],
                             cwd=ROOT, capture_output=True, text=True, timeout=120)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)


if __name__ == "__main__":
    unittest.main()
