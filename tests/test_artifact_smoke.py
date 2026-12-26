import os
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from scripts import smoke_artifact as smoke
from TPPEntry import PLUGIN_FOLDER, PLUGIN_NAME


def required_members():
    prefix = f"{PLUGIN_FOLDER}/"
    members = {
        f"{prefix}{smoke.EXECUTABLE_NAME}": b"test executable",
        f"{prefix}entry.tp": b"{}",
        f"{prefix}start.sh": b"#!/bin/sh\n",
        f"{prefix}{PLUGIN_NAME}.png": b"png",
    }
    for name in smoke.REQUIRED_DOCS:
        members[f"{prefix}docs/{name}"] = b"test content"
    members[f"{prefix}docs/nested/extra.js"] = b"extra"
    return members


def write_archive(path, members):
    with ZipFile(path, "w") as archive:
        for name, content in members.items():
            archive.writestr(name, content)


class TestArtifactArchive(unittest.TestCase):
    def test_find_artifact_requires_one_unambiguous_archive(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            with self.assertRaises(smoke.SmokeError):
                smoke.find_artifact(directory=root)

            first = root / "first.tpp"
            first.write_bytes(b"first")
            self.assertEqual(smoke.find_artifact(directory=root), first.resolve())

            (root / "second.tpp").write_bytes(b"second")
            with self.assertRaises(smoke.SmokeError):
                smoke.find_artifact(directory=root)
            self.assertEqual(smoke.find_artifact(first), first.resolve())
            with self.assertRaises(smoke.SmokeError):
                smoke.find_artifact(root / "missing.tpp")

    def test_extracts_executable_and_complete_external_docs(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            archive_path = root / "plugin.tpp"
            write_archive(archive_path, required_members())
            destination = root / "extracted"

            executable, plugin_dir = smoke.extract_artifact(archive_path, destination)

            self.assertEqual(executable.read_bytes(), b"test executable")
            self.assertEqual(plugin_dir, (destination / PLUGIN_FOLDER).resolve())
            self.assertTrue((plugin_dir / "entry.tp").is_file())
            self.assertTrue((plugin_dir / "start.sh").is_file())
            self.assertTrue((plugin_dir / "docs" / "nested" / "extra.js").is_file())
            for name in smoke.REQUIRED_DOCS:
                self.assertTrue((plugin_dir / "docs" / name).is_file(), name)
            if os.name != "nt":
                self.assertTrue(executable.stat().st_mode & 0o111)

    def test_missing_runtime_file_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            archive_path = root / "plugin.tpp"
            members = required_members()
            del members[f"{PLUGIN_FOLDER}/docs/overlay.html"]
            write_archive(archive_path, members)

            with self.assertRaisesRegex(smoke.SmokeError, "overlay.html"):
                smoke.extract_artifact(archive_path, root / "extracted")

    def test_unsafe_and_duplicate_member_paths_are_rejected(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            archive_path = root / "plugin.tpp"
            members = required_members()
            members["../outside.txt"] = b"unsafe"
            write_archive(archive_path, members)
            with self.assertRaisesRegex(smoke.SmokeError, "Unsafe"):
                smoke.extract_artifact(archive_path, root / "extracted")
            self.assertFalse((root / "outside.txt").exists())

            members = required_members()
            members[f"{PLUGIN_FOLDER}\\docs\\app.js"] = b"duplicate"
            write_archive(archive_path, members)
            with self.assertRaisesRegex(smoke.SmokeError, "Duplicate"):
                smoke.extract_artifact(archive_path, root / "extracted")

    def test_environment_does_not_forward_credentials_or_proxies(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch.dict(
                os.environ,
                {
                    "PATH": "/usr/bin",
                    "HTTP_PROXY": "http://proxy.invalid",
                    "AWS_SECRET_ACCESS_KEY": "do-not-forward",
                    "LD_LIBRARY_PATH": "/host/libraries",
                    "TIKTOK_DASHBOARD_TOKEN": "secret",
                },
            ):
                env = smoke._isolated_env(temp_dir)

            self.assertEqual(env["PATH"], "/usr/bin")
            self.assertNotIn("HTTP_PROXY", env)
            self.assertNotIn("AWS_SECRET_ACCESS_KEY", env)
            self.assertNotIn("LD_LIBRARY_PATH", env)
            self.assertEqual(env["TIKTOK_DASHBOARD_TOKEN"], "")
            self.assertEqual(env["HOME"], str(Path(temp_dir) / "home"))
            self.assertEqual(env["TMPDIR"], str(Path(temp_dir) / "tmp"))
            self.assertEqual(
                env["TIKTOK_LIVE_DB_PATH"], str(Path(temp_dir) / "help.db")
            )

    def test_occupied_touchportal_port_fails_before_process_start(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with socket.socket() as occupied:
                occupied.bind(("127.0.0.1", 0))
                occupied.listen(1)
                port = occupied.getsockname()[1]
                with patch.object(smoke, "TP_PORT", port), patch.object(
                    smoke.subprocess, "Popen"
                ) as popen:
                    with self.assertRaisesRegex(smoke.SmokeError, "ensure it is free"):
                        smoke._run_live_smoke(
                            Path(temp_dir) / "unused-executable",
                            Path(temp_dir),
                            smoke._isolated_env(temp_dir),
                            temp_dir,
                        )
                popen.assert_not_called()


if __name__ == "__main__":
    unittest.main()
