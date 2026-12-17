"""Hermes version info via the CLI.

Passive `--version` output (examples):
    Hermes Agent v0.18.2 (2026.7.7.2) · upstream 3a394210
    Hermes Agent v0.21.5+7438.gf102b16 (2026.9.24) · upstream f102b16c
    Up to date           <-- may follow; IGNORED in passive mode

Explicit `hermes update --check` output (authoritative for availability),
progress lines first and the verdict last:
    → Fetching updates from origin…
    ✓ Up to date (v0.21.5)
    -- or --
    Already up to date.          /  No update available.
    -- or --
    Update available: v0.20.0
    -- or, on a release-pinned channel (v0.23 update_cmd_check.py) --
    ✓ No newer release: stable v0.24.0; this checkout is newer and waits …
    → Selected release available: stable v0.24.0 (0123456789ab)
    → Holding at this build: stable v0.24.0 (…) predates the gateway runtime …
    → This checkout is newer than the selected release: stable v0.23.0 (…).

States surfaced to the UI:
  - checking         check is in flight
  - current          last explicit check says up to date
  - available        last explicit check found an update (target version
                     in check_detail when the CLI names one)
  - unknown          last explicit check ran but its output was not
                     recognised (the CLI's last line is in check_detail)
  - error            last explicit check failed
"""
import re
import threading
from datetime import datetime

from app.agent_context import current_agent
from app.cache import ttl_cache
from app.hermes_cli import run_hermes

# -- module-level state ------------------------------------------------

_last_checked: str | None = None         # HH:MM:SS when last check finished
_check_in_flight: bool = False            # prevents concurrent checks
_last_check_result: str | None = None     # "current" | "available" | "unknown" | None
_last_check_detail: str = ""              # target version, or the unrecognised line
_last_check_success: bool = False         # did the last explicit check succeed?
_last_success_ts: str | None = None       # HH:MM:SS of last *successful* check
_check_error: str | None = None           # last check error message (if any)

_CHECK_LOCK = threading.Lock()
_CHECK_TIMEOUT = 60  # seconds

# X.Y.Z with any pre-release suffix, then optional "+" build metadata such as
# the git install's "+7438.gf102b16".
_VERSION_CORE = r"\d+\.\d+\.\d+[0-9A-Za-z.-]*"
_VERSION_LOCAL = r"\+[0-9A-Za-z.-]+"

# Verdict phrases of `hermes update --check`, tried on one line at a time. Each
# negation comes before the phrase it negates: "No update available." contains
# "update available" and "not up to date" contains "up to date".
# A release-pinned channel's verdicts (v0.23): no newer release, one to
# install, or none `hermes update` would move to (it holds at this build, or
# this checkout is past the release: an update would only move it back).
_CHECK_VERDICTS = (
    ("current", re.compile(r"\bno (?:new )?updates?\b", re.IGNORECASE)),
    ("current", re.compile(r"\bno newer release\b", re.IGNORECASE)),
    ("current", re.compile(r"\bholding at this build\b", re.IGNORECASE)),
    ("current", re.compile(r"\bthis checkout is newer than\b", re.IGNORECASE)),
    ("available", re.compile(r"\bnot up[ -]to[ -]date\b", re.IGNORECASE)),
    ("available", re.compile(r"\b(?:updates?|release) (?:is |are )?available\b", re.IGNORECASE)),
    ("current", re.compile(r"\bup[ -]to[ -]date\b", re.IGNORECASE)),
)
# "Update available: v0.20.0", or the release's "<channel> v0.24.0 (<commit>)".
_UPDATE_TARGET = re.compile(
    rf"\b(?:updates? (?:is |are )?available\W*|release available:\s*\S+\s+)v?"
    rf"({_VERSION_CORE}(?:{_VERSION_LOCAL})?)",
    re.IGNORECASE,
)
# The `hermes --version` line naming the installed Hermes ("Hermes Agent v…").
_VERSION_LINE = re.compile(rf"\bv{_VERSION_CORE}")


def _parse_installed_version(output: str) -> tuple[str, str]:
    """Return (version, build) from passive `hermes --version` output.

    'v0.21.5+7438.gf102b16 (2026.9.24)' -> ('0.21.5', '2026.9.24 · +7438.gf102b16'):
    the "+" metadata joins the build line so the version stays plain X.Y.Z.
    """
    version_match = re.search(
        rf"v({_VERSION_CORE})({_VERSION_LOCAL})?\s*(?:\(([^)]+)\))?", output
    )
    if not version_match:
        return "unknown", ""
    version, local, build_date = version_match.groups()
    return version, " · ".join(part for part in (build_date, local) if part)


def _parse_check_output(output: str) -> tuple[str, str]:
    """Parse explicit `hermes update --check` output for availability verdict.

    Returns (verdict, detail): ('current', ''), ('available', target version
    or '' when the CLI names none), or ('unknown', last output line) when no
    line is recognised, so the UI can still quote what the CLI printed.

    The CLI prints progress ("→ Fetching updates from origin…") before its
    verdict, so lines are read from the last one up.
    """
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    for line in reversed(lines):
        for verdict, phrase in _CHECK_VERDICTS:
            if phrase.search(line):
                target = _UPDATE_TARGET.search(line) if verdict == "available" else None
                return verdict, target.group(1) if target else ""
    return "unknown", (lines[-1] if lines else "")[:160]


@ttl_cache(300)
def _version_output() -> str:
    agent = current_agent()
    if agent.is_mirror:
        # What its own `hermes --version` printed, kept by the last sync.
        try:
            return (agent.home / "version.txt").read_text(encoding="utf-8", errors="replace")
        except OSError as error:
            raise RuntimeError(f"No version was synced from {agent.label} yet") from error
    return run_hermes("--version", timeout=15)


def _installed_version() -> tuple[str, str]:
    # Passive read never claims update status from --version's own "Up to date"
    # line.  That opinion is stale; only explicit checks are authoritative.
    return _parse_installed_version(_version_output())


def installed_hermes() -> str | None:
    """The installed Hermes, as the `hermes --version` line that names it:
    version, build and commit (the "Hermes Agent v…" line). None when the CLI
    fails or prints no such line.

    Read through the Version card's cache, so the two agree. A `hermes acp`
    child keeps running the Hermes it started with: chat compares this with
    what it was when the child started, to restart it after an update.
    """
    try:
        output = _version_output()
    except RuntimeError:
        return None
    return next((line.strip() for line in output.splitlines() if _VERSION_LINE.search(line)), None)


def get_version_info() -> dict:
    """Passive read: installed metadata (cached 5 min) plus the live
    update-check state — the 'checking' flag must never come from a cache."""
    try:
        version, build = _installed_version()
        version_error = None
    except RuntimeError as e:
        version, build = "unknown", ""
        version_error = str(e)[:200]

    # The update check is the local agent's: a mirror shows none of its state.
    local = not current_agent().is_mirror
    return {
        "version": version,
        "build": build,
        "version_error": version_error,
        "checking": _check_in_flight if local else False,
        "check_result": _last_check_result if local else None,      # None, "current", "available", "unknown"
        "check_detail": _last_check_detail if local else "",
        "check_error": _check_error if local else None,
        "last_success": _last_success_ts if local else None,
        "last_checked": _last_checked if local else None,
        "version_raw": version,
        "build_raw": build,
    }


# Callers (and tests) reset the installed-version cache through this name.
get_version_info.cache_clear = _version_output.cache_clear


def check_for_updates() -> dict:
    """Explicit re-check via `hermes update --check`.

    Parses the check output as the authoritative source for update
    availability, then re-reads installed version metadata.
    """
    global _last_checked, _check_in_flight, _last_check_result, _last_check_detail
    global _check_error, _last_check_success, _last_success_ts

    with _CHECK_LOCK:
        if _check_in_flight:
            return {
                **get_version_info(),
                "check_result": "checking",
            }
        _check_in_flight = True
        _check_error = None  # clear stale error

    try:
        output = run_hermes("update", "--check", timeout=_CHECK_TIMEOUT)
        verdict, detail = _parse_check_output(output)
        now = datetime.now().strftime("%H:%M:%S")
        _last_checked = now
        _last_check_result = verdict
        _last_check_detail = detail
        _last_check_success = True
        _last_success_ts = now
        _check_error = None
    except Exception as e:
        _check_error = f"update check failed: {str(e)[:200]}"
        _last_checked = datetime.now().strftime("%H:%M:%S")
        _last_check_result = None
        _last_check_detail = ""
        _last_check_success = False
        # _last_success_ts NOT updated on failure
    finally:
        _check_in_flight = False

    # Re-read installed version (fresh after check)
    get_version_info.cache_clear()
    return get_version_info()