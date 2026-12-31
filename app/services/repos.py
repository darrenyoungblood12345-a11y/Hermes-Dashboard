"""The Repos tab: the GitHub repos you own, listed live with Hermes's token, each
joined with what Hermes's repo-bug-scan cron job wrote about it.

- The list comes from GitHub's GraphQL API with GITHUB_TOKEN from
  ~/.hermes/.env. The token stays server-side: it is never put in a page, a
  log line or an error message.
- What Hermes found is in ~/.hermes/repo-scans/<owner>/<repo>.json (a summary,
  a Markdown description, and the bugs it found). Hermes writes those files;
  the dashboard only reads them. deploy/REPO_SCAN.md has the format and the
  prompt that sets up the cron job.
- A repo whose default branch has moved past the commit Hermes scanned is
  "changed": the next 11:30 pm / 5 am run rescans it.
- When GitHub can't be asked (no token, a rejected token, no network), the tab
  still shows the repos Hermes has scan files for, and says why.
"""
import hashlib
import json
import re
import time
from datetime import datetime
from pathlib import Path

import httpx

from app.cache import swr_cache
from app.config import GITHUB_GRAPHQL_URL, HERMES_HOME, REPO_SCANS_DIR, listable_dir
from app.markdown import render_memory_markdown
from app.services.platforms import env_value
from app.services.skills import skill_files

ENV_PATH = HERMES_HOME / ".env"
# The Hermes home as the page and the fix prompt write it.
HOME_SHOWN = "~/.hermes" if HERMES_HOME == Path.home() / ".hermes" else str(HERMES_HOME)
TOKEN_KEY = "GITHUB_TOKEN"
# GitHub owner and repo names: letters, digits, "-", "_" and ".".
NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
# An owner (a user or org login) starts with a letter or digit. Hermes keeps
# its own working files beside the scans, e.g. repo-scans/.review-drafts/
# <repo>.json: read as an owner, those listed every drafted repo a second time.
OWNER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,99}$")
TIMEOUT_S = 10
# 10,000 repos: only a stop for a list that never ends. A list cut short has
# Scan now say that every repo is scanned (repo_scan.py).
MAX_PAGES = 100
# The GitHub list is served as is for LIST_FRESH_S, then at once while it is
# refreshed in the background, but never past LIST_MAX_AGE_S: nothing polls
# the Repos page, and the first visit after a quiet spell showed the list of
# days before (repos missing, "changed since scan" long after the scans),
# which stayed until a reload. Older, the page waits for GitHub, and it says
# when its list is from.
LIST_FRESH_S = 300
LIST_MAX_AGE_S = 15 * 60
# While GitHub fails (down, unreachable, a rejected token) and no list is
# cached, the failure is the answer for this long: every expand, tab click and
# collapse asked GitHub again and waited up to TIMEOUT_S for it.
LIST_ERROR_S = 60
# A token is printable ASCII with no spaces. Its non-ASCII (curly quotes
# TextEdit typed, a zero-width space) is stripped on reading, as Hermes strips
# it (platforms._as_loaded), so this is for what's left: a space or a control
# character, which GitHub would only reject as a bad token, if the request's
# header could be sent at all.
TOKEN_RE = re.compile(r"[\x21-\x7e]+")
SCAN_TIMES = "11:30 pm and 5 am"
SCANS_PER_RUN = 2
# A run took this many before 2026-12-24, and does while the scan's skill is
# the one of then.
OLD_SCANS_PER_RUN = 5
# The skill that has the scan's procedure, and its step 2: "take at most 2."
SCAN_SKILL = "repo-bug-scan"
SCAN_LIMIT_RE = re.compile(r"\btake at most\W+(\d{1,2})\b", re.IGNORECASE)

QUERY = """
query($after: String) {
  viewer {
    repositories(ownerAffiliations: OWNER, first: 100, after: $after,
                 orderBy: {field: PUSHED_AT, direction: DESC}) {
      nodes {
        name owner { login } url description isPrivate isArchived isFork pushedAt
        primaryLanguage { name }
        defaultBranchRef { name target { oid } }
      }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""

# status: (label, badge class)
STATUSES = {
    "current": ("scanned", "badge-green"),
    "changed": ("changed since scan", "badge-yellow"),
    "not_scanned": ("not scanned yet", "badge-muted"),
    "archived": ("archived · not scanned", "badge-muted"),
    "empty": ("empty repo", "badge-muted"),
    "unreadable": ("scan file unreadable", "badge-red"),
    # GitHub couldn't be asked: what Hermes scanned, but not whether it changed since.
    "offline": ("scanned", "badge-muted"),
}
MAJOR_WORDS = {"major", "critical", "high"}
RESOLVED_WORDS = {"resolved", "fixed", "closed"}


class GitHubError(Exception):
    """GitHub couldn't list the repos. The message is safe to show: a status
    and GitHub's own words, with the token scrubbed out."""


def github_token() -> str:
    return env_value(TOKEN_KEY, ENV_PATH)


def valid_name(value: str) -> bool:
    return bool(NAME_RE.match(value or "")) and value not in {".", ".."}


def _scrub(text: str, token: str) -> str:
    return text.replace(token, "…") if token else text


def _repo_from_node(node: dict) -> dict | None:
    owner = ((node.get("owner") or {}).get("login") or "").strip()
    name = (node.get("name") or "").strip()
    if not (valid_name(owner) and valid_name(name)):
        return None
    ref = node.get("defaultBranchRef") or {}
    return {
        "owner": owner,
        "name": name,
        "url": node.get("url") or f"https://github.com/{owner}/{name}",
        "description": (node.get("description") or "").strip(),
        "private": bool(node.get("isPrivate")),
        "archived": bool(node.get("isArchived")),
        "fork": bool(node.get("isFork")),
        "language": ((node.get("primaryLanguage") or {}).get("name") or "").strip(),
        "pushed_at": node.get("pushedAt") or "",
        "default_branch": (ref.get("name") or "").strip(),
        "head": ((ref.get("target") or {}).get("oid") or "").strip(),
    }


def fetch_owned_repos(token: str) -> list[dict]:
    """Every repo the token's account owns, most recently pushed first."""
    if not TOKEN_RE.fullmatch(token):
        raise GitHubError(f"{TOKEN_KEY} in {HOME_SHOWN}/.env has a space or a control character in it, which a "
                          "token can't have. Retype it on one line with no spaces.")
    repos: list[dict] = []
    after = None
    headers = {"Authorization": f"bearer {token}", "User-Agent": "hermes-os-dashboard"}
    with httpx.Client(timeout=TIMEOUT_S, headers=headers) as client:
        for _ in range(MAX_PAGES):
            try:
                response = client.post(GITHUB_GRAPHQL_URL, json={"query": QUERY, "variables": {"after": after}})
            except httpx.HTTPError as exc:
                raise GitHubError(f"GitHub couldn't be reached ({type(exc).__name__}).") from None
            if response.status_code == 401:
                raise GitHubError(f"GitHub rejected the token (401). Check {TOKEN_KEY} in {HOME_SHOWN}/.env.")
            try:
                body = response.json()
            except ValueError:
                body = {}
            if response.status_code != 200:
                said = str(body.get("message") or "").strip() if isinstance(body, dict) else ""
                raise GitHubError(_scrub(f"GitHub answered {response.status_code}" + (f": {said}" if said else "")
                                         + ".", token)[:300])
            errors = body.get("errors") if isinstance(body, dict) else None
            if errors or not isinstance(body, dict):
                said = "; ".join(str(e.get("message", e)) for e in errors or [] if e) or "an unexpected answer"
                raise GitHubError(_scrub(f"GitHub: {said}", token)[:300])
            try:
                connection = body["data"]["viewer"]["repositories"]
                nodes = connection["nodes"] or []
                page = connection["pageInfo"]
            except (KeyError, TypeError):
                raise GitHubError("GitHub: an unexpected answer.") from None
            repos += [repo for repo in map(_repo_from_node, (n for n in nodes if isinstance(n, dict))) if repo]
            if not page.get("hasNextPage"):
                break
            after = page.get("endCursor")
    return repos


@swr_cache(LIST_FRESH_S, LIST_MAX_AGE_S, error_seconds=LIST_ERROR_S, max_age=LIST_MAX_AGE_S)
def _owned_repos(token: str) -> dict:
    """The owned repos, and when GitHub listed them (the cache may serve
    the list for a while)."""
    return {"repos": fetch_owned_repos(token), "listed_at": time.time()}


def _when(value) -> str:
    """An ISO 8601 time as local "YYYY-MM-DD HH:MM", or as written."""
    text = str(value or "").strip()
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text[:40]
    if moment.tzinfo is not None:
        moment = moment.astimezone()
    return moment.strftime("%Y-%m-%d %H:%M")


def _text(value, limit: int = 20_000) -> str:
    return str(value).strip()[:limit] if isinstance(value, (str, int, float)) else ""


def _line(value) -> int | None:
    try:
        line = int(value)
    except (TypeError, ValueError):
        return None
    return line if line > 0 else None


def _bug(raw: dict, scanned_commit: str = "") -> dict:
    """One bug of a scan file. A re-check that found it still there leaves
    checked_commit, checked_at and check_note; `checked_now` says that
    re-check read the commit the scan is at (an older one was a scan ago)."""
    severity = _text(raw.get("severity")).lower()
    status = _text(raw.get("status")).lower()
    file = _text(raw.get("file"), 300)
    line = _line(raw.get("line"))
    resolved = status in RESOLVED_WORDS
    checked = _text(raw.get("checked_commit"), 64)
    if resolved or len(checked) < 7:  # a resolved bug's last "still there" is history, not its state
        checked = ""
    return {
        "id": _text(raw.get("id"), 120),
        "severity": "major" if severity in MAJOR_WORDS else "minor",
        "status": "resolved" if resolved else "open",
        "title": _text(raw.get("title"), 300) or "Untitled bug",
        "file": file,
        "line": line,
        "location": f"{file}:{line}" if file and line else file,
        "details_html": render_memory_markdown(_text(raw.get("details"))),
        "fix_html": render_memory_markdown(_text(raw.get("suggested_fix"))),
        "found_at": _when(raw.get("found_at")),
        "found_commit": _text(raw.get("found_commit"), 64)[:7],
        "checked_commit": checked[:7],
        "checked_at": _when(raw.get("checked_at")) if checked else "",
        "checked_now": bool(checked) and scanned_commit.lower().startswith(checked.lower()),
        "check_note_html": render_memory_markdown(_text(raw.get("check_note"), 1500)) if checked else "",
        "resolved_at": _when(raw.get("resolved_at")),
        "resolved_note_html": render_memory_markdown(_text(raw.get("resolved_note"), 600)) if resolved else "",
        "fix_pr": _text(raw.get("fix_pr"), 500),
    }


def scan_path(owner: str, name: str) -> Path:
    return REPO_SCANS_DIR / owner / f"{name}.json"


def load_scan(owner: str, name: str) -> dict | None:
    """What Hermes wrote about one repo: None when it hasn't scanned it, or
    {"unreadable": True} for a file that can't be read or isn't a scan."""
    try:
        raw = json.loads(scan_path(owner, name).read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {"unreadable": True}
    # An object without these is no scan: read as one, it said "no bugs".
    if not isinstance(raw, dict) or not isinstance(raw.get("bugs"), list) or not _text(raw.get("scanned_commit"), 64):
        return {"unreadable": True}
    commit = _text(raw.get("scanned_commit"), 64)
    bugs = [_bug(b, commit) for b in raw["bugs"] if isinstance(b, dict)]
    tech = raw.get("tech") if isinstance(raw.get("tech"), list) else []
    open_bugs = [b for b in bugs if b["status"] == "open"]
    return {
        "unreadable": False,
        "default_branch": _text(raw.get("default_branch"), 200),
        "scanned_commit": commit,
        "scanned_short": commit[:7],
        "scanned_at": _when(raw.get("scanned_at")),
        # As Hermes wrote it, to compare with a run's times (repo_scan_outcome.py).
        "scanned_at_written": _text(raw.get("scanned_at"), 40),
        "scan_kind": "full" if _text(raw.get("scan_kind")).lower() == "full" else "major-only",
        "summary": _text(raw.get("summary"), 500),
        "description_html": render_memory_markdown(_text(raw.get("description"))),
        "tech": [t for t in (_text(t, 40) for t in tech[:20]) if t],
        "major": [b for b in open_bugs if b["severity"] == "major"],
        "minor": [b for b in open_bugs if b["severity"] == "minor"],
        "resolved": [b for b in bugs if b["status"] == "resolved"],
    }


def scan_skill() -> tuple[str, float] | None:
    """The scan's procedure as Hermes has it (its SKILL.md), and when that
    file was last changed. None when it isn't among the skills here, or can't
    be read."""
    try:
        path = next((path for path in skill_files() if path.parent.name == SCAN_SKILL), None)
        return (path.read_text(encoding="utf-8", errors="replace"), path.stat().st_mtime) if path else None
    except OSError:
        return None


def scan_limit(started_at: float) -> int | None:
    """How many repos the scan that began at `started_at` was to take at most,
    by the procedure it followed. None when nothing tells: there is no such
    skill here, it names no number, or it was changed since."""
    skill = scan_skill()
    if skill is None or skill[1] > started_at:
        return None
    named = SCAN_LIMIT_RE.search(skill[0])
    return int(named.group(1)) if named else None


def scan_skill_works_elsewhere() -> bool:
    """Whether the scan's procedure here still names files of the default
    home, ~/.hermes, that aren't the ones the dashboard reads, while it reads
    another home and both are there: set up without the change REPO_SCAN.md
    asks for then, a scan goes by that home's token and writes its scans
    there. Not when they are the same files after all: a home with its own
    cron jobs and skills can link its .env and repo-scans to the default
    home's."""
    default = Path.home() / ".hermes"
    if not default.is_dir() or default.resolve() == HERMES_HOME.resolve():
        return False
    skill = scan_skill()
    if skill is None:
        return False
    homes = "|".join(re.escape(str(home)) for home in ("~", "$HOME", "${HOME}", Path.home()))
    named = set(re.findall(rf"(?:{homes})/\.hermes/(\.env|repo-scans|repo-cache)\b", skill[0]))
    one_scans = _one_path(default / "repo-scans", REPO_SCANS_DIR)
    shared = {
        # Another file with the same token in it does as well.
        ".env": lambda: _one_path(default / ".env", ENV_PATH) or (
            github_token() != "" and env_value(TOKEN_KEY, default / ".env") == github_token()),
        "repo-scans": lambda: one_scans,
        # Clones only. With one repo-scans there is one lock, so no scan of the
        # other home works in them meanwhile. See clones_shared_without_lock.
        "repo-cache": lambda: one_scans or _one_path(default / "repo-cache", HERMES_HOME / "repo-cache"),
    }
    return not all(shared[name]() for name in named)


def clones_shared_without_lock() -> bool:
    """Whether the scans of this home work in the clones of the default one,
    ~/.hermes, while each home has a scans folder of its own, and so a lock
    the other's scans don't see: one could check out another commit under the
    other's review. Not before that home has scans."""
    default = Path.home() / ".hermes"
    return (default.resolve() != HERMES_HOME.resolve() and (default / "repo-scans").is_dir()
            and _one_path(default / "repo-cache", HERMES_HOME / "repo-cache")
            and not _one_path(default / "repo-scans", REPO_SCANS_DIR))


def _one_path(one: Path, other: Path) -> bool:
    """Whether two paths lead to one file or folder, through links too; where
    neither is there yet, whether both would make the same one."""
    try:
        return one.resolve() == other.resolve()
    except (OSError, RuntimeError):  # a loop of links: Python before 3.13 raises
        return False


def fix_prompt(repo: dict, bug: dict) -> str:
    """The chat prompt "Ask Hermes to fix" fills in (never sends). Short, so
    the link stays small: Hermes reads the details from the scan file."""
    owner, name = repo["owner"], repo["name"]
    branch = repo["default_branch"] or "the default branch"
    # A branch and folder name: git refuses "..", spaces and more in a ref.
    # As long as an id may be (_bug): cut at 60, Hermes's own ids lost the
    # unique suffix REPO_SCAN.md promises in hermes/fix-<bug id>.
    slug = re.sub(r"[^A-Za-z0-9_-]+", "-", bug["id"]).strip("-")[:120].rstrip("-") or "bug"
    named = f"bug {bug['id']}" if bug["id"] else f'the bug "{bug["title"]}"'
    where = f" ({bug['location']})" if bug["location"] else ""
    return (
        f"Fix {named} ({bug['severity']}) in {owner}/{name}: {bug['title']}{where}. "
        f"Full details are in {HOME_SHOWN}/repo-scans/{owner}/{name}.json. "
        f"Use {TOKEN_KEY} from {HOME_SHOWN}/.env (never print it or put it in a remote URL). "
        f"Clone fresh into {HOME_SHOWN}/repo-work/{owner}/{name}-{slug}, create branch hermes/fix-{slug} "
        f"from origin/{branch}, make the smallest correct fix, add or update a test if the repo has tests, "
        f"push the branch and open a pull request against {branch}. Never push to {branch}. "
        f"Then set fix_pr on this bug in the scan file and reply with the PR link."
    )


def _status(repo: dict, scan: dict | None, offline: bool) -> str:
    if scan and scan["unreadable"]:
        return "unreadable"
    if offline:
        return "offline"
    if repo["archived"]:
        return "archived"
    if not repo["head"]:
        return "empty"
    if scan is None:
        return "not_scanned"
    return "current" if scan["scanned_commit"] == repo["head"] else "changed"


def _dom_key(owner: str, name: str) -> str:
    """An id-safe key per repo: "." would read as a class in an htmx target,
    and the hash keeps "a.b" and "a_b" apart."""
    full = f"{owner}/{name}"
    return re.sub(r"[^A-Za-z0-9_-]", "_", f"{owner}--{name}") + "-" + hashlib.sha1(
        full.encode(), usedforsecurity=False).hexdigest()[:6]


def _with_scan(repo: dict, offline: bool = False) -> dict:
    scan = load_scan(repo["owner"], repo["name"])
    if scan and not scan["unreadable"] and not repo["default_branch"]:
        repo = {**repo, "default_branch": scan["default_branch"]}
    status = _status(repo, scan, offline)
    label, badge = STATUSES[status]
    if status == "archived" and scan:
        label = "archived · scanned before"
    readable = scan if scan and not scan["unreadable"] else None
    entry = {
        **repo,
        "full_name": f"{repo['owner']}/{repo['name']}",
        "key": _dom_key(repo["owner"], repo["name"]),
        "head_short": repo["head"][:7],
        "scan": scan,
        "status": status,
        "status_label": label,
        "status_badge": badge,
        "summary": (readable and readable["summary"]) or repo["description"],
        "open_major": len(readable["major"]) if readable else 0,
        "open_minor": len(readable["minor"]) if readable else 0,
    }
    # GitHub takes no pushes or pull requests on an archived repo, so a fix
    # prompt for one can't succeed (repo_tab_bugs.html says why instead).
    if readable and not repo["archived"]:
        for bug in readable["major"] + readable["minor"]:
            bug["fix_prompt"] = fix_prompt(entry, bug)
    return entry


def _is_scan_of(path: Path, full_name: str) -> bool:
    """Whether the file at `path` is the scan of `full_name`, which it names
    itself. Hermes may keep a run's own files in a folder beside the scans
    (runs-2026-12-20/pending.json). One that can't be parsed counts: a damaged
    scan shows as unreadable, not as gone."""
    try:
        raw = json.loads(path.read_text())
    except (OSError, ValueError):
        return True
    return isinstance(raw, dict) and _text(raw.get("repo")).casefold() == full_name.casefold()


def _scanned_repos() -> list[dict]:
    """The repos Hermes has scan files for, for when GitHub can't be asked."""
    if not listable_dir(REPO_SCANS_DIR):
        return []
    repos = []
    for path in sorted(REPO_SCANS_DIR.glob("*/*.json")):
        owner, name = path.parent.name, path.stem
        if OWNER_RE.match(owner) and valid_name(name) and _is_scan_of(path, f"{owner}/{name}"):
            repos.append({
                "owner": owner, "name": name, "url": f"https://github.com/{owner}/{name}",
                "description": "", "private": False, "archived": False, "fork": False,
                "language": "", "pushed_at": "", "default_branch": "", "head": "",
            })
    return repos


def _listed() -> tuple[list[dict], bool, str | None, bool, float | None]:
    """(repos, offline, error, token_missing, listed_at): the owned repos from
    GitHub and when it listed them, or, when it can't be asked, the ones
    Hermes has scan files for."""
    # An unreadable scans folder is the section's error card, not "not scanned".
    listable_dir(REPO_SCANS_DIR)
    token = github_token()
    if not token:
        return _scanned_repos(), True, None, True, None
    try:
        owned = _owned_repos(token)
    except GitHubError as exc:
        return _scanned_repos(), True, str(exc), False, None
    return owned["repos"], False, None, False, owned["listed_at"]


def _listed_when(listed_at: float | None) -> dict | None:
    """When GitHub's list is from, for the page: its local time and, past a
    minute, its age in minutes."""
    if listed_at is None:
        return None
    return {
        "time": datetime.fromtimestamp(listed_at).strftime("%H:%M"),
        "minutes_ago": max(0, int((time.time() - listed_at) // 60)),
    }


def waits_for_scan(repo: dict) -> bool:
    """Whether Hermes's next run scans a listed repo: a new or changed one, or
    one whose scan file can't be read as a scan, which it writes anew. Never
    an archived or empty repo, whatever its file."""
    return (repo["status"] in ("not_scanned", "changed", "unreadable")
            and bool(repo["head"]) and not repo["archived"])


def list_repos() -> dict:
    """The Repos page: every repo with its scan and status, what went wrong
    when GitHub couldn't be asked (`error`, `token_missing`), when GitHub's
    list is from (`listed`), and the counts."""
    listed, offline, error, token_missing, listed_at = _listed()
    repos = [_with_scan(repo, offline) for repo in listed]
    return {
        "repos": repos,
        "token_missing": token_missing,
        "error": error,
        "offline": offline,
        "listed": _listed_when(listed_at),
        # The same as a time to compare with (repo_scan_outcome.py), None offline.
        "listed_at": listed_at,
        # The open bugs that can still be fixed: an archived repo's are only
        # on its card.
        "counts": {
            "repos": len(repos),
            "major": sum(r["open_major"] for r in repos if not r["archived"]),
            "minor": sum(r["open_minor"] for r in repos if not r["archived"]),
            "waiting": sum(waits_for_scan(r) for r in repos),
        },
    }


def find_repo(owner: str, name: str) -> tuple[dict | None, bool]:
    """(the listed repo with its scan or None, offline). Offline, the list is
    only the repos Hermes has scan files for, so a repo missing from it may
    well still be on GitHub."""
    if not (valid_name(owner) and valid_name(name)):
        return None, False
    listed, offline, _, _, _ = _listed()
    wanted = f"{owner}/{name}"
    repo = next((r for r in listed if f"{r['owner']}/{r['name']}" == wanted), None) or next(
        (r for r in listed if f"{r['owner']}/{r['name']}".casefold() == wanted.casefold()), None)
    return (_with_scan(repo, offline) if repo else None), offline


def get_repo(owner: str, name: str) -> dict | None:
    """One listed repo with its scan, or None when it isn't (any longer) listed."""
    return find_repo(owner, name)[0]
