import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


class TestChromiumRegressions(unittest.TestCase):
    def test_dashboard_auth_overlay_restart_and_reconnect_in_real_chromium(self):
        """Run actual dashboard/overlay documents in an isolated Chromium.

        Playwright and the Chromium binary are optional test-only dependencies.
        Set TIKTOK_CHROMIUM_PATH to a directory containing playwright-core and
        @sparticuz/chromium. HTTP/SSE is mocked locally; no TikTok or OBS
        process connection is attempted. The reconnect case covers EOF, 429,
        authenticated retry, CRLF framing, and close cleanup. Real same-origin
        pages also verify cross-tab storage login, replacement and logout.
        Browser network emulation covers offline pause and online reconnect.
        """
        modules_path = os.environ.get("TIKTOK_CHROMIUM_PATH")
        if not modules_path:
            self.skipTest(
                "Set TIKTOK_CHROMIUM_PATH to an isolated playwright-core/"
                "@sparticuz/chromium installation to run real browser checks"
            )
        node = shutil.which("node")
        if not node:
            self.skipTest("Node.js is required for real Chromium regression checks")

        repo = Path(__file__).resolve().parent.parent
        script = Path(__file__).with_name("chromium_regressions.mjs")
        with tempfile.TemporaryDirectory(prefix="tiktok-chromium-tests-") as temp_dir:
            temp = Path(temp_dir)
            snapshot_path = temp / "snapshot.json"
            env = os.environ.copy()
            env["TIKTOK_LIVE_DB_PATH"] = str(temp / "stream_data.db")
            env["TIKTOK_BROWSER_SNAPSHOT"] = str(snapshot_path)

            # Generate the input from the real DashboardStore in a separate
            # process so module-level plugin state cannot touch the user's DB.
            snapshot_program = r'''
import json
import os
import sys
sys.path.insert(0, sys.argv[1])
import main
import web_server
client = main.TikTok_Client(db_path=os.environ["TIKTOK_LIVE_DB_PATH"])
try:
    snapshot = web_server.DashboardStore(client).snapshot()
    with open(os.environ["TIKTOK_BROWSER_SNAPSHOT"], "w", encoding="utf-8") as handle:
        json.dump(snapshot, handle)
finally:
    client.stop_TikTok_Thread()
'''
            generated = subprocess.run(
                [sys.executable, "-I", "-c", snapshot_program, str(repo)],
                cwd=repo,
                env=env,
                text=True,
                capture_output=True,
                timeout=60,
                check=False,
            )
            self.assertEqual(
                generated.returncode,
                0,
                msg=f"stdout:\n{generated.stdout}\nstderr:\n{generated.stderr}",
            )
            with snapshot_path.open(encoding="utf-8") as handle:
                self.assertIn("metrics", json.load(handle))

            completed = subprocess.run(
                [node, str(script)],
                cwd=repo,
                env=env,
                text=True,
                capture_output=True,
                timeout=180,
                check=False,
            )
            self.assertEqual(
                completed.returncode,
                0,
                msg=f"stdout:\n{completed.stdout}\nstderr:\n{completed.stderr}",
            )
            self.assertEqual(
                completed.stdout.count("PASS real Chromium"),
                7,
                msg=f"stdout:\n{completed.stdout}\nstderr:\n{completed.stderr}",
            )
            self.assertIn("Chromium version", completed.stdout)


if __name__ == "__main__":
    unittest.main()
