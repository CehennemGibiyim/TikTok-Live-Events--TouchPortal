import os
from pathlib import Path
import shutil
import subprocess
import unittest


class TestBrowserRegressions(unittest.TestCase):
    def test_dashboard_auth_and_overlay_restart_in_jsdom(self):
        """Run real dashboard scripts against the real HTML in an isolated DOM.

        jsdom is intentionally not a plugin/runtime dependency. Set
        TIKTOK_JSDOM_PATH to its isolated installation to enable this test.
        """
        jsdom_path = os.environ.get("TIKTOK_JSDOM_PATH")
        if not jsdom_path:
            self.skipTest(
                "Set TIKTOK_JSDOM_PATH to an isolated jsdom installation "
                "to run dashboard browser regressions"
            )
        node = shutil.which("node")
        if not node:
            self.skipTest("Node.js is required for browser regression checks")
        script = Path(__file__).with_name("browser_regressions.mjs")
        env = os.environ.copy()
        env["TIKTOK_JSDOM_PATH"] = jsdom_path
        completed = subprocess.run(
            [node, "--test", str(script)],
            cwd=script.parent.parent,
            env=env,
            text=True,
            capture_output=True,
            timeout=90,
            check=False,
        )
        self.assertEqual(
            completed.returncode,
            0,
            msg=f"stdout:\n{completed.stdout}\nstderr:\n{completed.stderr}",
        )
        # Accept both Node's TAP and spec reporter summaries.
        self.assertRegex(completed.stdout, r"(?:#|ℹ)\s+pass 23\b")


if __name__ == "__main__":
    unittest.main()
