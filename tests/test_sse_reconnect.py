from pathlib import Path
import shutil
import subprocess
import unittest


class TestSSEReconnectRegressions(unittest.TestCase):
    def test_reconnect_backoff_retry_after_cleanup_and_frame_parsing(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("Node.js is required for SSE reconnect regressions")
        script = Path(__file__).with_name("sse_reconnect_regressions.mjs")
        completed = subprocess.run(
            [node, "--test", str(script)],
            cwd=script.parent.parent,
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
        self.assertIn("# pass 7", completed.stdout)


if __name__ == "__main__":
    unittest.main()
