#!/usr/bin/env python3
"""Check that the dashboard starts on the Python running this script.

    python scripts/check_starts.py

Imports every module of the app, then runs `python -m app serve` on a free
port with an empty home folder, opens the main pages and stops it. Needs no
Hermes, touches nothing of yours, and exits 1 with the reason if anything
fails. GitHub runs it on every pull request (.github/workflows/tests.yml): a
module that can't be imported on the oldest Python the project supports shows
up there instead of on the machine being updated.
"""
import importlib
import os
import pkgutil
import socket
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PAGES = ("/healthz", "/", "/hermes", "/projects", "/repos", "/board", "/economics", "/static/css/app.css")
START_SECONDS = 60
PAGE_SECONDS = 30


def import_failures() -> list[str]:
    """Every app module that can't be imported, with its error."""
    import app

    failures: list[str] = []
    names = (module.name for module in pkgutil.walk_packages(app.__path__, "app.", onerror=lambda name: None))
    for name in names:
        if name.rsplit(".", 1)[-1] == "__main__":
            continue  # importing it runs the command line
        try:
            importlib.import_module(name)
        except Exception:
            failures.append(f"{name} can't be imported:\n{traceback.format_exc(limit=-3)}")
    return failures


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def status_of(url: str) -> int:
    try:
        with urllib.request.urlopen(url, timeout=PAGE_SECONDS) as answer:
            return answer.status
    except urllib.error.HTTPError as error:
        return error.code


def wait_until_up(server: subprocess.Popen, base: str) -> str:
    """"" once the server answers, else why it never did."""
    deadline = time.monotonic() + START_SECONDS
    while time.monotonic() < deadline:
        if server.poll() is not None:
            return f"serve stopped with exit code {server.returncode}"
        try:
            if status_of(f"{base}/healthz") == 200:
                return ""
        except OSError:
            pass
        time.sleep(0.2)
    return f"serve did not answer within {START_SECONDS} seconds"


def page_failures(env: dict[str, str], log_path: Path) -> list[str]:
    """Pages that don't answer 200, or why the server never started."""
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    with log_path.open("wb") as log:
        server = subprocess.Popen(
            [sys.executable, "-m", "app", "serve", "--port", str(port)],
            cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT,
        )
        try:
            reason = wait_until_up(server, base)
            if reason:
                return [reason]
            answers = {page: status_of(base + page) for page in PAGES}
            return [f"{page} answered {status}" for page, status in answers.items() if status != 200]
        finally:
            server.terminate()
            try:
                server.wait(timeout=15)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait()


def main() -> int:
    print(f"Python {sys.version.split()[0]}")
    with tempfile.TemporaryDirectory(prefix="dashboard-start-") as folder:
        home = Path(folder)
        kept = {name: value for name, value in os.environ.items() if not name.startswith("HERMES_")}
        env = {**kept, "HOME": str(home)}
        # Before the app is imported here too: its modules read the home folder at import.
        os.environ.clear()
        os.environ.update(env)
        os.chdir(ROOT)
        sys.path.insert(0, str(ROOT))
        log_path = home / "serve.log"
        failures = import_failures() + page_failures(env, log_path)
        if failures:
            print("\n".join(["The dashboard does not start cleanly:", *failures]))
            print("--- the end of the server's log\n" + log_path.read_text(errors="replace")[-4000:])
            return 1
    print(f"Every app module imports, and {len(PAGES)} pages answer 200.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
