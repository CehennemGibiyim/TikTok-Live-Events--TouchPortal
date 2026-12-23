import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class TestCliIsolation(unittest.TestCase):
    def test_web_server_help_does_not_import_main_or_create_database(self):
        """CLI help must not initialize the plugin's module-level live client."""
        repo = Path(__file__).resolve().parent.parent
        program = r'''
import os
import runpy
import sys

repo = sys.argv[1]
sys.path.insert(0, repo)
os.chdir(sys.argv[2])
sys.argv = [os.path.join(repo, "web_server.py"), "--help"]
try:
    runpy.run_path(sys.argv[0], run_name="__main__")
except SystemExit as exc:
    if exc.code not in (None, 0):
        raise
else:
    raise AssertionError("--help did not exit")

problems = []
if "main" in sys.modules:
    problems.append("main was imported during --help")
db_path = os.path.join(os.getcwd(), "data", "stream_data.db")
if os.path.exists(db_path):
    problems.append("database was created during --help: " + db_path)
assert not problems, "; ".join(problems)
print("CLI_IMPORT_ISOLATION_PASSED")
'''
        with tempfile.TemporaryDirectory(prefix="tiktok-cli-isolation-") as temp_dir:
            env = os.environ.copy()
            env.pop("TIKTOK_LIVE_DB_PATH", None)
            completed = subprocess.run(
                [sys.executable, "-I", "-c", program, str(repo), temp_dir],
                cwd=temp_dir,
                env=env,
                text=True,
                capture_output=True,
                timeout=60,
                check=False,
            )
            self.assertEqual(
                completed.returncode,
                0,
                msg=f"stdout:\n{completed.stdout}\nstderr:\n{completed.stderr}",
            )
            self.assertIn("CLI_IMPORT_ISOLATION_PASSED", completed.stdout)
            self.assertFalse((Path(temp_dir) / "data" / "stream_data.db").exists())

    def test_runtime_attribute_loads_main_lazily_without_caching_globals(self):
        repo = Path(__file__).resolve().parent.parent
        program = r'''
import os
import sys

repo, work_dir, db_path = sys.argv[1:4]
os.chdir(work_dir)
os.environ["TIKTOK_LIVE_DB_PATH"] = db_path
sys.path.insert(0, repo)

import web_server
assert "main" not in sys.modules, "web_server import eagerly loaded main"
first_client = web_server.plugin_main.tk
assert first_client is not None
import main
assert os.path.exists(db_path), "runtime initialization did not use the configured DB"

replacement = object()
main.tk = replacement
assert web_server.plugin_main.tk is replacement, "lazy proxy cached a replaceable global"
print("LAZY_RUNTIME_RESOLUTION_PASSED")
'''
        with tempfile.TemporaryDirectory(prefix="tiktok-lazy-runtime-") as temp_dir:
            db_path = Path(temp_dir) / "runtime.db"
            env = os.environ.copy()
            env.pop("TIKTOK_LIVE_DB_PATH", None)
            completed = subprocess.run(
                [sys.executable, "-I", "-c", program, str(repo), temp_dir, str(db_path)],
                cwd=temp_dir,
                env=env,
                text=True,
                capture_output=True,
                timeout=60,
                check=False,
            )
            self.assertEqual(
                completed.returncode,
                0,
                msg=f"stdout:\n{completed.stdout}\nstderr:\n{completed.stderr}",
            )
            self.assertIn("LAZY_RUNTIME_RESOLUTION_PASSED", completed.stdout)
            self.assertTrue(db_path.exists())


if __name__ == "__main__":
    unittest.main()
