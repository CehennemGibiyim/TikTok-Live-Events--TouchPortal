#!/usr/bin/env python3
"""Smoke-test the packaged .tpp without real TikTok, OBS, or TouchPortal."""

import argparse
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from zipfile import ZipFile

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from TPPEntry import PLUGIN_FOLDER, PLUGIN_ID, PLUGIN_NAME

TP_PORT = 12136
EXECUTABLE_NAME = f"{PLUGIN_NAME}_Plugin{'.exe' if os.name == 'nt' else ''}"
REQUIRED_DOCS = (
    "index.html",
    "overlay.html",
    "app.js",
    "overlay.js",
    "sse.js",
    "style.css",
    "overlay.css",
    "TikTokLive.png",
    "data/plugin-catalog.json",
)
STATIC_ASSETS = (
    "/app.js",
    "/overlay.js",
    "/sse.js",
    "/style.css",
    "/overlay.css",
    "/TikTokLive.png",
)


class SmokeError(RuntimeError):
    pass


def find_artifact(explicit=None, directory=None):
    if explicit is not None:
        archive = Path(explicit).resolve()
        if not archive.is_file():
            raise SmokeError(f"Artifact does not exist: {archive}")
        return archive

    root = Path(directory) if directory is not None else Path.cwd()
    archives = sorted(root.glob("*.tpp"))
    if len(archives) != 1:
        raise SmokeError(
            f"Expected exactly one .tpp in {root}, found {len(archives)}; "
            "pass --tpp PATH to select one explicitly"
        )
    return archives[0].resolve()


def _member_path(name):
    normalized = name.replace("\\", "/")
    path = PurePosixPath(normalized)
    if (
        not normalized
        or path.is_absolute()
        or not path.parts
        or ".." in path.parts
        or ":" in path.parts[0]
    ):
        raise SmokeError(f"Unsafe artifact member path: {name!r}")
    return path


def _extract_member(archive, info, name, destination):
    target = destination.joinpath(*PurePosixPath(name).parts)
    target.parent.mkdir(parents=True, exist_ok=True)
    with archive.open(info) as source, target.open("wb") as output:
        shutil.copyfileobj(source, output)
    return target


def extract_artifact(archive_path, destination):
    """Validate and extract the executable plus its external runtime files."""
    destination = Path(destination).resolve()
    destination.mkdir(parents=True, exist_ok=True)
    prefix = f"{PLUGIN_FOLDER}/"
    executable_name = f"{prefix}{EXECUTABLE_NAME}"
    required = {
        executable_name,
        f"{prefix}entry.tp",
        f"{prefix}start.sh",
        f"{prefix}{PLUGIN_NAME}.png",
        *(f"{prefix}docs/{name}" for name in REQUIRED_DOCS),
    }

    with ZipFile(archive_path) as archive:
        members = {}
        for info in archive.infolist():
            if info.is_dir():
                continue
            name = _member_path(info.filename).as_posix()
            if name in members:
                raise SmokeError(f"Duplicate artifact member: {name}")
            members[name] = info

        missing = sorted(required - members.keys())
        if missing:
            raise SmokeError("Artifact is missing: " + ", ".join(missing))

        for name, info in members.items():
            if name in required or name.startswith(f"{prefix}docs/"):
                _extract_member(archive, info, name, destination)

    executable = destination.joinpath(*PurePosixPath(executable_name).parts)
    if os.name != "nt":
        executable.chmod(0o755)
    plugin_dir = destination / PLUGIN_FOLDER
    return executable, plugin_dir


def _isolated_env(temp_dir):
    # Preserve only OS runtime basics; do not forward user credentials/proxies.
    names = (
        "PATH",
        "HOME",
        "LANG",
        "LC_ALL",
        "TZ",
        "PROGRAMDATA",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "SYSTEMROOT",
        "SystemRoot",
        "SYSTEMDRIVE",
        "WINDIR",
        "COMSPEC",
        "PATHEXT",
    )
    env = {name: os.environ[name] for name in names if name in os.environ}
    root = Path(temp_dir)
    home = root / "home"
    tmp = root / "tmp"
    appdata = root / "appdata"
    local_appdata = root / "local-appdata"
    for directory in (home, tmp, appdata, local_appdata):
        directory.mkdir(parents=True, exist_ok=True)
    env.update(
        {
            "HOME": str(home),
            "USERPROFILE": str(home),
            "TEMP": str(tmp),
            "TMP": str(tmp),
            "TMPDIR": str(tmp),
            "APPDATA": str(appdata),
            "LOCALAPPDATA": str(local_appdata),
            "XDG_CACHE_HOME": str(home / ".cache"),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "TIKTOK_LIVE_DB_PATH": str(root / "help.db"),
            "TIKTOK_DASHBOARD_TOKEN": "",
            "TIKTOK_DASHBOARD_TRUSTED_PROXIES": "",
            "NO_PROXY": "127.0.0.1,localhost",
            "no_proxy": "127.0.0.1,localhost",
            "PYTHONIOENCODING": "utf-8",
        }
    )
    return env


def _output(completed):
    return (completed.stdout or "") + (completed.stderr or "")


def _run_help(executable, plugin_dir, env):
    completed = subprocess.run(
        [str(executable), "--help"],
        cwd=plugin_dir,
        env=env,
        text=True,
        capture_output=True,
        timeout=60,
        check=False,
    )
    output = _output(completed)
    if completed.returncode != 0:
        raise SmokeError(f"Executable --help exited {completed.returncode}:\n{output}")
    if "Traceback" in output:
        raise SmokeError(f"Executable --help raised an exception:\n{output}")
    # Windowed PyInstaller builds do not expose console output on Windows.
    if os.name != "nt" and ("--web" not in output or "--web-port" not in output):
        raise SmokeError(f"Executable help is missing dashboard options:\n{output}")


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _collect_process(process):
    if process.poll() is None:
        process.terminate()
    try:
        output, _ = process.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        output, _ = process.communicate(timeout=5)
    return output or ""


def _accept_pair(listener, process):
    deadline = time.monotonic() + 20
    while True:
        try:
            connection, _ = listener.accept()
            return connection
        except socket.timeout:
            if process.poll() is not None:
                raise SmokeError("Executable exited before TouchPortal pair")
            if time.monotonic() >= deadline:
                raise SmokeError("Timed out waiting for TouchPortal pair")


def _read_pair(connection):
    connection.settimeout(5)
    data = b""
    while b"\n" not in data:
        chunk = connection.recv(4096)
        if not chunk:
            raise SmokeError("TouchPortal peer closed before pair message")
        data += chunk
    pair = json.loads(data.split(b"\n", 1)[0])
    if pair.get("type") != "pair" or pair.get("id") != PLUGIN_ID:
        raise SmokeError(f"Unexpected TouchPortal pair message: {pair!r}")


def _wait_for_health(port, process):
    deadline = time.monotonic() + 25
    url = f"http://127.0.0.1:{port}/api/health"
    while True:
        try:
            with urllib.request.urlopen(url, timeout=1) as response:
                payload = json.load(response)
            if payload.get("ok") is True and payload.get("mode") == "live-server":
                return payload
            raise SmokeError(f"Unexpected health response: {payload!r}")
        except (OSError, ValueError):
            if process.poll() is not None:
                raise SmokeError("Executable exited before dashboard became healthy")
            if time.monotonic() >= deadline:
                raise SmokeError("Timed out waiting for dashboard health")
            time.sleep(0.1)


def _fetch(url):
    with urllib.request.urlopen(url, timeout=5) as response:
        return response.status, response.headers, response.read()


def _run_live_smoke(executable, plugin_dir, env, temp_dir):
    env = env.copy()
    env["TIKTOK_LIVE_DB_PATH"] = str(Path(temp_dir) / "live.db")
    web_port = _free_port()
    listener = socket.socket()
    connection = None
    process = None
    output = ""
    try:
        if os.name != "nt":
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind(("127.0.0.1", TP_PORT))
        except OSError as exc:
            raise SmokeError(
                f"Cannot bind fake TouchPortal port {TP_PORT}; ensure it is free: {exc}"
            ) from exc
        listener.listen(1)
        listener.settimeout(0.5)
        process = subprocess.Popen(
            [
                str(executable),
                "--web",
                "--web-port",
                str(web_port),
                "-l",
                "none",
                "-s",
                "stdout",
            ],
            cwd=plugin_dir,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        connection = _accept_pair(listener, process)
        _read_pair(connection)
        health = _wait_for_health(web_port, process)
        if health.get("authRequired") is not False:
            raise SmokeError(f"Smoke dashboard unexpectedly requires auth: {health!r}")

        base = f"http://127.0.0.1:{web_port}"
        for path in ("/", "/overlay.html"):
            status, headers, body = _fetch(base + path)
            if status != 200 or headers.get_content_type() != "text/html":
                raise SmokeError(f"Packaged document failed: {path} status={status}")
            if len(body) < 100 or b"<html" not in body.lower():
                raise SmokeError(f"Packaged document is invalid: {path}")

        for path in STATIC_ASSETS:
            status, headers, body = _fetch(base + path)
            if status != 200 or not body:
                raise SmokeError(f"Packaged static asset failed: {path} status={status}")
            if path.endswith(".png"):
                if headers.get_content_type() != "image/png" or not body.startswith(
                    b"\x89PNG\r\n\x1a\n"
                ):
                    raise SmokeError(f"Packaged icon is not a PNG: {path}")
            elif headers.get_content_type() == "text/html":
                raise SmokeError(f"Packaged static asset returned HTML: {path}")

        status, headers, body = _fetch(base + "/data/plugin-catalog.json")
        catalog = json.loads(body)
        expected_types = {
            "plugin": dict,
            "settings": list,
            "categories": list,
            "stats": dict,
        }
        if (
            status != 200
            or headers.get_content_type() != "application/json"
            or not isinstance(catalog, dict)
            or any(
                not isinstance(catalog.get(key), kind)
                for key, kind in expected_types.items()
            )
            or not catalog["settings"]
            or not catalog["categories"]
            or catalog["plugin"].get("id") != PLUGIN_ID
        ):
            raise SmokeError("Packaged plugin catalog is incomplete or has the wrong schema")

        connection.sendall(b'{"type":"closePlugin"}\n')
        output, _ = process.communicate(timeout=30)
        if process.returncode != 0:
            raise SmokeError(f"Executable exited {process.returncode} after closePlugin")
        if "Traceback" in output:
            raise SmokeError("Executable emitted a traceback during live smoke")
    except Exception as exc:
        if process is not None and (not output or process.poll() is None):
            output += _collect_process(process)
        detail = str(exc) or exc.__class__.__name__
        if output:
            detail += f"\nProcess output:\n{output}"
        raise SmokeError(detail) from exc
    finally:
        if connection is not None:
            connection.close()
        listener.close()
        if process is not None and process.poll() is None:
            process.kill()
            process.communicate()


def run_smoke(archive_path):
    archive_path = Path(archive_path).resolve()
    with tempfile.TemporaryDirectory(prefix="tiktok-artifact-smoke-") as temp_dir:
        executable, plugin_dir = extract_artifact(archive_path, temp_dir)
        env = _isolated_env(temp_dir)
        _run_help(executable, plugin_dir, env)
        _run_live_smoke(executable, plugin_dir, env, temp_dir)
    print(
        "ARTIFACT_SMOKE_PASS "
        f"archive={archive_path.name} executable={EXECUTABLE_NAME} "
        "pair=ok health=ok docs=ok shutdown=ok"
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tpp", help="Path to the .tpp (default: exactly one in cwd)")
    opts = parser.parse_args(argv)
    try:
        archive = find_artifact(opts.tpp)
        run_smoke(archive)
    except Exception as exc:
        print(f"ARTIFACT_SMOKE_FAIL: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
