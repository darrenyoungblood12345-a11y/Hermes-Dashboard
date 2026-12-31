"""Dashboard-owned projects, stored as markdown files in ~/.hermes/projects/.

The directory intentionally does not exist until Phase 3 writes the first
project — Phase 1 renders an empty state and must NOT create it. Unrelated to
the `hermes project` CLI (workspace/kanban binding). Deleted projects' files
are kept in its .deleted/ folder (delete_project).

File convention:
    ---
    name: ...
    description: ...
    status: on_track | at_risk | blocked | completed
    progress_pct: 40
    next_milestone: ...
    ---
    ## Hermes will:
    - [x] done task
    - [ ] pending task
    ## You will:
    - [ ] user task
"""
from datetime import datetime, timezone
import fcntl
import json
import logging
import math
import os
from pathlib import Path
import re
import stat
import tempfile
import threading
import time
from typing import NamedTuple
import unicodedata
import weakref

import frontmatter
import yaml

from app.config import DASHBOARD_DATA_DIR, PROJECTS_DIR, listable_dir
from app.services.chat_files import strip_trailers

logger = logging.getLogger(__name__)

TASK_RE = re.compile(r"^- \[( |x|X)\] (.+)$", re.MULTILINE)  # GitHub renders [X] as done too
TASK_TEXT_MAX = 200
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,60}$")
# A Quick create name is no longer than its slug (slugify keeps 60
# characters), so two names only clash when they differ in case or
# punctuation, never in letters past the 60th the slug dropped. The New
# Project modal's fields carry the same maxlength (partials/projects*.html).
PROJECT_NAME_MAX = 60
PROJECT_DESCRIPTION_MAX = TASK_TEXT_MAX
PROJECT_BLOCK_RE = re.compile(r"```project\s*\n(.*?)```", re.DOTALL)
# A deleted project's file is moved here (delete_project), not unlinked, and
# its delete is logged here too (DELETED_LOG_NAME, one JSON line per delete),
# which is what Activity > Changes lists it from. Beside the projects, so every
# dashboard sharing ~/.hermes/projects (prod and staging) writes and reads the
# same log; *.md globs of the projects folder don't enter subfolders.
DELETED_DIR_NAME = ".deleted"
DELETED_LOG_NAME = "log.jsonl"
# Where deletes were logged before that: in the dashboard's own data folder,
# which staging has a separate one of (dev-harness/deploy_staging.sh), so a
# delete on staging was missing from prod's Activity. Still read for the
# history it holds; nothing writes to it any more.
OLD_DELETIONS_LOG = DASHBOARD_DATA_DIR / "project_deletions.jsonl"

# A new project starts with both task sections and no tasks: placeholder lines
# like "- [ ] (tasks you own)" counted as real tasks, so progress stuck below
# 100%, and Hermes took them for work to do. The card and the modal show an
# empty section as "—" with its add input.
SKELETON = """## Hermes will:

## You will:
"""


def _progress_pct(value) -> int:
    """progress_pct from hand-/Hermes-edited frontmatter: tolerate "40%",
    40.5 or junk, and keep it within 0–100 for the progress bar."""
    match = re.match(r"\s*(-?\d+(?:\.\d+)?)", str(value if value is not None else ""))
    if not match:
        return 0
    return max(0, min(100, round(float(match.group(1)))))


# These two messages are shown as typed in the New Project modal (actions.py
# _form_error), so they talk about names, not slugs.
def slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:60]
    if not SLUG_RE.match(slug or ""):
        raise ValueError("A project name needs at least one letter or digit (a–z, 0–9).")
    return slug


class ProjectNotFound(ValueError):
    """`<slug>.md` is gone: deleted in another tab or by Hermes while a card or
    modal still showed the project. The views say so in their own words
    (partials_projects.render_project_gone, project_detail.html), not with
    this message."""

    def __init__(self, slug: str):
        super().__init__(f"project '{slug}' not found")


class ProjectUnreadable(ValueError):
    """A project file that is there but can't be read as a project: its
    frontmatter isn't valid YAML (Hermes writing `description: Ship v1: docs`
    unquoted), isn't `key: value` lines, or the file isn't UTF-8 text.

    Such a file used to be skipped by the list and answered as missing, so the
    card said the project had been deleted while the file sat there, and
    nothing was logged. The list now shows it read-only, the card and the modal
    say this message, and every edit refuses it: rewriting a file whose
    frontmatter couldn't be read would drop that frontmatter.
    """

    def __init__(self, file_name: str, problem: str,
                 how_to_fix: str = "Fix its frontmatter (the lines between the --- lines at the top), then reload."):
        self.file_name = file_name
        self.problem = problem
        super().__init__(f"{file_name} can't be read: {problem}. {how_to_fix}")


def _yaml_problem(error: yaml.YAMLError, fm: str, first_line: int) -> str:
    """What is wrong in a project's frontmatter `fm`, with the file line it is
    on (`first_line` is the file line `fm` starts on), and how to fix Hermes'
    usual slips."""
    mark = getattr(error, "problem_mark", None)
    what = getattr(error, "problem", None) or getattr(error, "context", None) or "invalid"
    if mark is None:
        return f"its frontmatter isn't valid YAML ({type(error).__name__})"
    lines = fm.splitlines()
    line = lines[mark.line] if mark.line < len(lines) else ""
    hint = ""
    if "mapping values are not allowed" in what:
        hint = "; a value with a colon in it needs quotes"
    elif "\t" in line:
        hint = "; indent with spaces, not tabs"
    return f"its frontmatter isn't valid YAML on line {first_line + mark.line} ({type(error).__name__}: {what}){hint}"


# The last problem logged per file and kind ("content", or "name" for a file
# name that isn't a slug), so a file that stays broken is logged once, not on
# every page load and poll that lists the projects. A read that succeeds clears
# only its content problem: Activity reads a misnamed file fine.
_LOGGED_PROBLEMS: dict[tuple[str, str], str] = {}


def _note_problem(path: Path, problem: str | None, kind: str = "content") -> None:
    key = (str(path), kind)
    if problem is None:
        _LOGGED_PROBLEMS.pop(key, None)
    elif _LOGGED_PROBLEMS.get(key) != problem:
        _LOGGED_PROBLEMS[key] = problem
        logger.warning("Can't read project file %s: %s", path, problem)


class _Source(NamedTuple):
    """The text a project was read from, around its body, for _file_text to
    write back with only what an edit changed."""
    head: str       # up to the frontmatter's YAML: the opening --- line ("" without frontmatter)
    fm: str         # the frontmatter's YAML, as written
    mid: str        # the closing --- line and the blank lines under it
    tail: str       # the white space after the body
    newline: str    # "\r\n" for a file whose every line ends in it, else "\n"
    metadata: dict  # what `fm` was read as


# The parser python-frontmatter reads frontmatter with: libyaml's, where
# PyYAML has it. The text of a value is found with the same one (its nodes'
# marks are the same as PyYAML's own): PyYAML's refuses YAML that libyaml
# reads, such as a tab after `key:`.
_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
# The dumper python-frontmatter writes with, likewise. It writes every
# character outside the BMP as an escape, so an emoji in a name came out as
# "\U0001F680". PyYAML's own (yaml.SafeDumper) writes it as it is, but writes
# a U+0085 as it is too, which YAML takes for a line break: "A\x85B" read
# back as "A B". So what PyYAML's own writes is read back, and libyaml's is
# used wherever that isn't what was meant (_dump_yaml, _new_file_text).
_YAML_DUMPER = getattr(yaml, "CSafeDumper", yaml.SafeDumper)

# The frontmatter values the cards show as text.
TEXT_KEYS = ("name", "description", "status", "next_milestone")


def _text_as_written(metadata: dict, fm: str) -> dict:
    """`metadata` with the TEXT_KEYS that YAML read as a number, a time, a
    date or a boolean as their lines spell them: `next_milestone: 1.10` is
    "1.10" on the card, not 1.1, `description: 12:30` not 750 and `name: Yes`
    not True. A value left empty stays empty."""
    misread = [key for key in TEXT_KEYS
               if not isinstance(metadata.get(key), (str, list, dict, type(None)))]
    if not misread:
        return metadata
    try:
        root = yaml.compose(fm, Loader=_YAML_LOADER)
    except yaml.YAMLError:  # read by a parser that takes more than this one
        return metadata
    written = {key.value: value.value for key, value in getattr(root, "value", [])
               if isinstance(key, yaml.ScalarNode) and isinstance(value, yaml.ScalarNode)}
    return {**metadata, **{key: written[key] for key in misread if key in written}}


def _read_frontmatter(fm: str):
    """What load_project_file reads a frontmatter's YAML as."""
    metadata = frontmatter.YAMLHandler().load(fm)
    if metadata is None:
        return {}
    return _text_as_written(metadata, fm) if isinstance(metadata, dict) else metadata


def _same_value(a, b) -> bool:
    """Whether two frontmatter values are the same to YAML: 1 isn't true, and
    a NaN is a NaN."""
    if a is b:
        return True
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_same_value(a[key], b[key]) for key in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(map(_same_value, a, b))
    return a == b or (a != a and b != b)


def _dump_yaml(value, indent: str, newline: str) -> str:
    """`value` as block YAML, each line after `indent`, without a last line
    break. By PyYAML's own dumper where that reads back as `value`, else by
    libyaml's (_YAML_DUMPER)."""
    options = {"sort_keys": False, "allow_unicode": True, "default_flow_style": False}
    text = yaml.dump(value, Dumper=yaml.SafeDumper, **options)
    if not _same_value(yaml.load(text, Loader=_YAML_LOADER), value):
        text = yaml.dump(value, Dumper=_YAML_DUMPER, **options)
    return newline.join(indent + line if line else line for line in text.rstrip("\n").split("\n"))


def _line_start(fm: str, index: int) -> int:
    return fm.rfind("\n", 0, index) + 1


def _node_end(fm: str, node: yaml.Node) -> int:
    """Where a YAML node's own text ends in `fm`. A block list's or mapping's
    end mark is where the next token starts, past the comments and blank
    lines after it, so its end is its last entry's; a block scalar's is past
    its trailing blank lines."""
    while isinstance(node, yaml.CollectionNode) and not node.flow_style and node.value:
        last = node.value[-1]
        node = last[1] if isinstance(node, yaml.MappingNode) else last
    if isinstance(node, yaml.ScalarNode) and node.style in ("|", ">"):
        return len(fm[: node.end_mark.index].rstrip())
    return node.end_mark.index


def _key_edit(fm: str, key_node: yaml.Node, value_node: yaml.Node, entry: dict, newline: str):
    """The edit (start, end, text) that rewrites one `key: value` of the
    frontmatter as `entry`, up to the value's end: a comment after it stays.
    None for a key that doesn't start its line (`? key`), or a value that
    ends in an alias, whose marks are those of the value it names."""
    start, end = key_node.start_mark.index, _node_end(fm, value_node)
    indent = fm[_line_start(fm, start): start]
    if indent.strip() or end < key_node.end_mark.index:
        return None
    return start, end, _dump_yaml(entry, indent, newline)[len(indent):]


def _list_edits(fm: str, node: yaml.Node, old, new, newline: str):
    """The edits that turn a block list's text into `new` when that is `old`
    less one entry, or with entries added at its end (what the widget editor
    does), so the other entries stay as written. None for any other change,
    or a list not written as one `- ` line per entry."""
    if not (isinstance(node, yaml.SequenceNode) and not node.flow_style and isinstance(old, list)
            and isinstance(new, list) and old and new and len(node.value) == len(old)):
        return None
    spans = []
    for item in node.value:
        line = _line_start(fm, item.start_mark.index)
        dash = re.fullmatch(r"( *)- +", fm[line: item.start_mark.index])
        end = _node_end(fm, item)
        # Each entry inside the list, after the one before: an alias has
        # the marks of the entry it names, which can be anywhere above.
        if (not dash or end < item.start_mark.index or item.start_mark.index < node.start_mark.index
                or (spans and line < spans[-1][1])):
            return None
        line_end = fm.find("\n", end) + 1 or len(fm)
        spans.append((line, line_end, dash.group(1)))
    same = sum(1 for a, b in zip(old, new) if a is b)
    if len(new) > len(old) and same == len(old):
        _, at, indent = spans[-1]
        ending = "" if fm[:at].endswith("\n") else newline
        return [(at, at, ending + _dump_yaml(new[len(old):], indent, newline) + newline)]
    removed = next((i for i, (a, b) in enumerate(zip(old, new)) if a is not b), len(new))
    if len(new) == len(old) - 1 and all(a is b for a, b in zip(old[removed + 1:], new[removed:])):
        return [(spans[removed][0], spans[removed][1], "")]
    return None


def _patched_frontmatter(source: _Source, metadata: dict) -> str | None:
    """`source.fm` with only the keys an edit changed rewritten, so every
    other line stays as its author wrote it: values YAML reads as something
    else (`1.10`, `12:30`, `yes`), emoji, block text, comments, key order.
    Dumping the whole frontmatter rewrote all of those on every task tick.

    None when the change can't be made in the text (a flow mapping, a key
    removed, a changed key under `? `), or when the result doesn't read back
    as `metadata`, whatever the reason: the caller then dumps the frontmatter
    whole, as every edit used to, so what is written is always what was meant.
    """
    old = source.metadata
    changed = {key: value for key, value in metadata.items() if key not in old or not _same_value(old[key], value)}
    if any(key not in metadata for key in old) or not all(isinstance(key, str) for key in changed):
        return None
    fm, newline = source.fm, source.newline
    try:
        root = yaml.compose(fm, Loader=_YAML_LOADER) if changed else None
        if root is not None and (not isinstance(root, yaml.MappingNode) or root.flow_style):
            return None
        pairs = {key.value: (key, value) for key, value in (root.value if root else [])
                 if isinstance(key, yaml.ScalarNode) and key.tag == "tag:yaml.org,2002:str"}  # a repeated key: the last
        edits, added = [], {}
        for key, value in changed.items():
            if key not in pairs:
                added[key] = value
                continue
            key_node, value_node = pairs[key]
            if value_node.start_mark.index < key_node.end_mark.index:
                return None  # an alias (`key: *other`): its marks are those of the value it names
            key_edits = _list_edits(fm, value_node, old.get(key), value, newline) \
                or [_key_edit(fm, key_node, value_node, {key: value}, newline)]
            if None in key_edits:
                return None
            edits.extend(key_edits)
        for start, end, text in sorted(edits, reverse=True):
            fm = fm[:start] + text + fm[end:]
        if added:
            indent = " " * root.start_mark.column if root else ""
            ending = "" if not fm or fm.endswith("\n") else newline
            fm += ending + "".join(_dump_yaml({key: value}, indent, newline) + newline for key, value in added.items())
        return fm if _same_value(_read_frontmatter(fm), metadata) else None
    except Exception:  # YAML the text can't be changed in, or that no longer reads
        return None


def _file_text(post: frontmatter.Post) -> str:
    """The text to write for an edited project: the text it was read from (a
    post from load_project_file) with only the edit's changes.

    Where the frontmatter can't be changed in place (_patched_frontmatter),
    and for JSON frontmatter, the file is dumped whole, exactly as every edit
    used to be: its keys in the order the file had them (yaml.dump sorts them
    by default), but without its comments and with every value respelled,
    which PyYAML doesn't keep. In the file's own line ends, though.
    """
    source = getattr(post, "source", None)
    fm = _patched_frontmatter(source, post.metadata) if source else None
    if fm is None:
        text = frontmatter.dumps(post, sort_keys=False) + "\n"
        return text.replace("\n", source.newline) if source else text
    newline = source.newline
    body = post.content.replace("\n", newline)
    if source.head:
        # A first body under a frontmatter the file ended with starts after a blank line.
        gap = newline * 2 if body and not source.mid.endswith("\n") else ""
        return source.head + fm + source.mid + gap + body + source.tail
    opening = f"---{newline}{fm}---{newline}{newline}" if fm else ""
    return opening + body + source.tail


def _new_file_text(post: frontmatter.Post) -> str:
    """The text of a new project's file: dumped by PyYAML's own dumper, so an
    emoji in its name is written as it is, unless that text doesn't read back
    (as load_project_file reads a file) as exactly `post`. Then it is dumped
    by libyaml's, as every new file used to be (_YAML_DUMPER)."""
    text = frontmatter.dumps(post, sort_keys=False, Dumper=yaml.SafeDumper) + "\n"
    try:
        fm, content = frontmatter.YAMLHandler().split(text.strip())
        if _same_value(_read_frontmatter(fm), post.metadata) and content.strip() == post.content.strip():
            return text
    except Exception:  # text that doesn't read at all
        pass
    return frontmatter.dumps(post, sort_keys=False) + "\n"


def _file_state(path: Path) -> tuple[int, int, int]:
    """What tells one version of a file from the next: written in place, its
    time or size differs; replaced, its inode."""
    info = path.stat()
    return info.st_mtime_ns, info.st_size, info.st_ino


def load_project_file(path: Path) -> frontmatter.Post:
    """Read a project file, the one way every project read goes.

    Raises ProjectUnreadable for a file that is there but can't be read as a
    project (logged once), and FileNotFoundError for one that is gone.

    A UTF-8 byte order mark is skipped (utf-8-sig): with it, the frontmatter
    wasn't found, the project showed as its slug, and the first edit wrote a
    new frontmatter above the old one, which was left in the body. Frontmatter
    that is YAML but not a mapping (a list), or that never ends, is refused for
    the same reason: python-frontmatter drops it, and an edit wrote the file
    back without it.

    The post carries the text it was read from (`source`), so an edit can be
    written back without touching the rest of the file (_file_text), and its
    content has "\n" line ends whatever the file's are. `file_state` is the
    file's _file_state from just before the read, for _write_project.
    """
    try:
        try:
            file_state = _file_state(path)
            raw = path.read_bytes().decode("utf-8-sig")
        except UnicodeDecodeError:
            raise ProjectUnreadable(path.name, "it isn't UTF-8 text") from None
        except FileNotFoundError:
            raise
        except OSError as e:
            raise ProjectUnreadable(path.name, f"{type(e).__name__}: {e.strerror or e}",
                                    "Check the file's permissions, then reload.") from None
        text = raw.strip()
        # The file line the frontmatter's YAML starts on: after any blank
        # lines strip() took off, the opening --- line's own line.
        lead = len(raw) - len(raw.lstrip())
        first_line = raw[:lead].count("\n") + 1
        newline = "\r\n" if 0 < raw.count("\r\n") == raw.count("\n") else "\n"
        handler = frontmatter.detect_format(text, frontmatter.handlers)
        post = frontmatter.Post(text, handler)
        post.file_state = file_state
        # No frontmatter yet: an edit that sets a key writes one above the body.
        post.source = _Source("", "", "", raw[lead + len(text):], newline, {})
        if handler is not None:
            try:
                fm, content = handler.split(text)
            except ValueError:
                raise ProjectUnreadable(path.name, "its frontmatter has no closing --- line") from None
            try:
                metadata = handler.load(fm)
            except yaml.YAMLError as e:
                raise ProjectUnreadable(path.name, _yaml_problem(e, fm, first_line)) from None
            except Exception as e:  # JSON frontmatter, or YAML a Post can't hold
                raise ProjectUnreadable(path.name, f"its frontmatter can't be read ({type(e).__name__})") from None
            if metadata is None:
                metadata = {}
            if not isinstance(metadata, dict):
                kind = "a list" if isinstance(metadata, list) else "plain text" if isinstance(metadata, str) else \
                    f"a {type(metadata).__name__}"
                raise ProjectUnreadable(path.name, f"its frontmatter is {kind}, not `key: value` lines")
            post.content = content.strip()
            post.source = None  # JSON frontmatter is written back whole
            if isinstance(handler, frontmatter.YAMLHandler):
                metadata = _text_as_written(metadata, fm)
                fm_start = handler.FM_BOUNDARY.match(text).end()
                body_start = len(text) - len(content.lstrip())
                post.source = _Source(raw[: lead + fm_start], fm, text[fm_start + len(fm): body_start],
                                      raw[lead + len(text):], newline, dict(metadata))
            post.metadata.update(metadata)
        if post.source and newline != "\n":
            post.content = post.content.replace(newline, "\n")  # the editors write "\n"; _file_text puts it back
    except ProjectUnreadable as e:
        _note_problem(path, e.problem)
        raise
    _note_problem(path, None)
    return post


def load_project(slug: str) -> frontmatter.Post:
    """`<slug>.md` for an edit: ProjectNotFound when it is gone,
    ProjectUnreadable (whose message the views show) when it can't be read."""
    if not SLUG_RE.match(slug):
        raise ValueError(f"invalid slug: {slug!r}")
    path = PROJECTS_DIR / f"{slug}.md"
    if not path.is_file():
        raise ProjectNotFound(slug)
    try:
        return load_project_file(path)
    except FileNotFoundError:
        raise ProjectNotFound(slug) from None


def _stored_name(slug: str) -> str:
    """The name `<slug>.md` gives the project, or the slug when the file is
    missing or unreadable."""
    try:
        return str(load_project(slug).get("name") or slug)
    except ValueError:
        return slug


def _already_exists(slug: str, name: str, how_to_fix: str) -> ValueError:
    """A new project whose file, `<slug>.md`, is taken.

    The message names the existing project as the list shows it. Naming the
    slug meant nothing when the names differ but slugify alike (another case or
    punctuation, or a project renamed since it was created). A file that can't
    be read is named as the list shows it too, by its file name and problem.
    """
    name = name.strip()
    try:
        existing = str(load_project(slug).get("name") or slug)
    except ProjectUnreadable as e:
        return ValueError(f"“{name}” would be saved as {e.file_name}, which is already there but can't be read "
                          f"({e.problem}); fix or rename that file first. {how_to_fix}")
    except ValueError:
        existing = slug
    if existing.casefold() == name.casefold():
        clash = f"A project called “{existing}” already exists."
    else:
        clash = f"“{name}” clashes with the existing project “{existing}”."
    return ValueError(f"{clash} {how_to_fix}")


# The flock on the projects folder itself (a directory can be flocked, so no
# lock file sits among the projects) keeps other processes out while an edit
# runs. This process's hold on it is shared by its threads: one edit takes it
# and the last to finish lets go. A thread's own flock on a second descriptor
# would wait for the first, so an edit of one project held up every other.
_FOLDER_LOCK_GUARD = threading.Lock()
_folder_lock_fd: int | None = None
_folder_lock_holders = 0


def _hold_folder_lock() -> bool:
    """Join (or take) this process's flock on the projects folder; False when
    there is no folder yet, so no project file another process could write."""
    global _folder_lock_fd, _folder_lock_holders
    with _FOLDER_LOCK_GUARD:
        if not _folder_lock_holders:
            try:
                fd = os.open(PROJECTS_DIR, os.O_RDONLY)
            except FileNotFoundError:
                return False  # a first project's create relies on O_EXCL alone
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
            except BaseException:
                os.close(fd)
                raise
            _folder_lock_fd = fd
        _folder_lock_holders += 1
        return True


def _release_folder_lock() -> None:
    global _folder_lock_fd, _folder_lock_holders
    with _FOLDER_LOCK_GUARD:
        _folder_lock_holders -= 1
        if not _folder_lock_holders:
            fd, _folder_lock_fd = _folder_lock_fd, None
            os.close(fd)  # closing the descriptor releases the flock


class ProjectLock:
    """One project's lock: a thread lock against this process's other
    requests, and while it is held, the projects folder's flock against other
    processes. Staging and prod are separate processes that share
    ~/.hermes/projects (staging only gets its own dashboard data folder), so a
    thread lock alone let each load the same old file and the later
    `os.replace` drop the other's edit. Edits take milliseconds, so one flock
    for the folder costs nothing."""

    def __init__(self):
        self._thread_lock = threading.Lock()
        self._holds_folder = False

    def __enter__(self):
        self._thread_lock.acquire()
        try:
            self._holds_folder = _hold_folder_lock()
        except BaseException:
            self._thread_lock.release()
            raise
        return self

    def __exit__(self, *exc_info):
        try:
            if self._holds_folder:
                _release_folder_lock()
        finally:
            self._holds_folder = False
            self._thread_lock.release()


# Only the locks in use: an entry goes away with its last holder or waiter. A
# plain dict kept one Lock forever for every slug ever asked for, including
# missing and deleted projects.
_PROJECT_LOCKS: "weakref.WeakValueDictionary[str, ProjectLock]" = weakref.WeakValueDictionary()
_PROJECT_LOCKS_GUARD = threading.Lock()


def project_lock(slug: str) -> ProjectLock:
    """The lock every load → modify → write of `<slug>.md` must hold.

    The write routes are sync and run in FastAPI's threadpool, so two quick
    checkbox clicks, two tabs, or a widget add racing a toggle used to read the
    same old file, and the last write silently dropped the other change.
    Callers keep the lock alive while they hold or wait for it (`with
    project_lock(slug):`), so everyone working on a slug gets the same one.
    """
    if not SLUG_RE.match(slug):
        raise ValueError(f"invalid slug: {slug!r}")
    with _PROJECT_LOCKS_GUARD:
        return _PROJECT_LOCKS.setdefault(slug, ProjectLock())


CHANGED_WHILE_SAVING = "The project's file changed while saving, so nothing was saved. Try again."


def _write_project(slug: str, post: frontmatter.Post, *, create: bool = False) -> None:
    """Write `<slug>.md`: atomically over the old file, or with `create` as a
    new file, raising FileExistsError if there is one (see _create_project).

    Hermes writes these files without the lock, so an edit checks last thing
    that the file is still the one it read (`post.file_state`) and is refused
    (CHANGED_WHILE_SAVING) if not: it used to replace Hermes' change. A file
    gone meanwhile is not brought back (ProjectNotFound)."""
    PROJECTS_DIR.mkdir(parents=True, exist_ok=True)
    path = PROJECTS_DIR / f"{slug}.md"
    content = _new_file_text(post) if create else _file_text(post)
    if create:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        try:
            os.write(fd, content.encode())
        except Exception:
            os.close(fd)
            os.unlink(path)
            raise
        os.close(fd)
    else:
        fd, tmp_name = tempfile.mkstemp(dir=PROJECTS_DIR, prefix=f".{slug}.tmp.")
        tmp_path = Path(tmp_name)
        try:
            # Write through mkstemp's descriptor: discarding it leaked one
            # fd per edit until the process hit its open-file limit.
            with os.fdopen(fd, "w", encoding="utf-8") as tmp_file:
                tmp_file.write(content)
            try:
                os.chmod(tmp_path, stat.S_IMODE(path.stat().st_mode))
                now = _file_state(path)
            except FileNotFoundError:
                raise ProjectNotFound(slug) from None
            if getattr(post, "file_state", now) != now:
                raise ValueError(CHANGED_WHILE_SAVING)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise
        os.replace(tmp_path, path)


def _create_project(slug: str, post: frontmatter.Post, how_to_fix: str) -> None:
    """Write a new project's file, never over an existing project's: the check
    names it, and O_EXCL (_write_project) refuses one written since."""
    name = str(post["name"])
    with project_lock(slug):
        if (PROJECTS_DIR / f"{slug}.md").exists():
            raise _already_exists(slug, name, how_to_fix)
        try:
            _write_project(slug, post, create=True)
        except FileExistsError:
            raise _already_exists(slug, name, how_to_fix) from None
        _record_made(slug)


def create_project(name: str, description: str = "") -> str:
    name, description = name.strip(), description.strip()
    if len(name) > PROJECT_NAME_MAX:
        raise ValueError(f"The project name is too long ({len(name)} characters, max {PROJECT_NAME_MAX}).")
    if len(description) > PROJECT_DESCRIPTION_MAX:
        raise ValueError(
            f"The description is too long ({len(description)} characters, max {PROJECT_DESCRIPTION_MAX})."
        )
    slug = slugify(name)
    post = frontmatter.Post(
        SKELETON,
        name=name,
        description=description,
        status="on_track",
        progress_pct=0,
        next_milestone="",
    )
    _create_project(slug, post, "Pick another name.")
    return slug


def deleted_dir() -> Path:
    """Where delete_project keeps deleted projects' files: ~/.hermes/projects/.deleted."""
    return PROJECTS_DIR / DELETED_DIR_NAME


STALE_DELETE = ("Not deleted: this project has changed since the page showed it (it's now “{name}”). "
                "Reload to see it as it is, then try again.")
UNSEEN_DELETE = ("Not deleted: this page is from before the dashboard was updated and doesn't say which project "
                 "it showed. Reload it, then try again.")


def delete_project(slug: str, expected: str | None = None, shown_at: float | None = None) -> None:
    """Delete `<slug>.md`: move it to deleted_dir(), as `<slug>-<UTC time>.md`.
    One already deleted (in another tab, by Hermes) counts as deleted: what was
    asked for is done, so it is no error.

    `expected` is the project name the user confirmed the delete for. The
    project can change under an open card or modal: deleted elsewhere and made
    again, or renamed by Hermes, so a delete that named only the slug deleted
    whichever project had it by then. A name that differs refuses the delete
    (STALE_DELETE). `shown_at` is when the page read the project
    (get_project_detail): one deleted since then was made again, maybe under
    the same name, and is refused too. None checks nothing, for a caller
    that shows no page. A page from before these checks sends neither: the
    route passes an empty name (UNSEEN_DELETE) and a time before any delete.

    The file used to be unlinked, and nothing could bring it back. Moved
    within the folder (os.replace, so the file is either still a project or
    kept, never half of each), it can be restored by moving it back.

    A delete is logged and recorded (deleted_projects) with the project's
    name, read before the file goes: a project that vanished used to leave no
    trace of when or how, in the log or in Activity.
    """
    # Locked (which also validates the slug) so an in-flight edit can't write
    # the file back after it is deleted, nor change it between the check of
    # its name and the move.
    with project_lock(slug):
        path = PROJECTS_DIR / f"{slug}.md"
        if not path.is_file():
            return  # deleted elsewhere: not this delete's to record
        name = _stored_name(slug)
        remade = shown_at is not None and _another_since(slug, shown_at)
        if remade or (expected is not None and name.strip() != expected.strip()):
            raise ValueError(UNSEEN_DELETE if expected == "" else STALE_DELETE.format(name=name))
        now = time.time()
        stamp = datetime.fromtimestamp(now, timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        kept_dir = deleted_dir()
        kept_dir.mkdir(exist_ok=True)
        kept = kept_dir / f"{slug}-{stamp}.md"
        copy = 2
        while kept.exists():  # the same slug deleted twice in a second: keep both
            kept = kept_dir / f"{slug}-{stamp}-{copy}.md"
            copy += 1
        try:
            os.replace(path, kept)
        except FileNotFoundError:
            return  # deleted by something that doesn't take the lock (Hermes)
        logger.warning("Deleted project %s (%r): its file is kept as %s", slug, name, kept)
        _record_deletion(now, slug, name, kept.name)


def _record_deletion(ts: float, slug: str, name: str, kept_as: str) -> None:
    """Append a delete to the log in deleted_dir(). The project is deleted
    either way (its file is kept), so a record that can't be written is
    logged, not raised."""
    # One line, written in one append: json.dumps escapes the line breaks a
    # hand-edited name could hold.
    line = json.dumps({"ts": ts, "slug": slug, "name": name, "file": kept_as}, ensure_ascii=False)
    log_path = deleted_dir() / DELETED_LOG_NAME
    try:
        with log_path.open("a", encoding="utf-8") as log:
            log.write(line + "\n")
    except OSError:
        logger.exception("Couldn't record the delete of project %s in %s", slug, log_path)


def _record_made(slug: str) -> None:
    """Append to that log that a project was made under a slug that had one
    deleted, so it isn't taken for that one restored (_another_since). No
    delete: it has no "ts", which every version reads those by."""
    if not last_deleted_at(slug):
        return
    log_path = deleted_dir() / DELETED_LOG_NAME
    try:
        with log_path.open("a", encoding="utf-8") as log:
            log.write(json.dumps({"made_at": time.time(), "slug": slug}) + "\n")
    except OSError:
        logger.exception("Couldn't record in %s that project %s was made again", log_path, slug)


def _made_records() -> list[tuple[float, str]]:
    """When which slugs were made again (_record_made)."""
    made = []
    for line in _log_lines(deleted_dir() / DELETED_LOG_NAME):
        try:
            record = json.loads(line)
            made.append((float(record["made_at"]), str(record["slug"])))
        except (ValueError, TypeError, KeyError, AttributeError):
            continue
    return made


def _log_lines(log_path: Path) -> list[str]:
    try:
        return log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except FileNotFoundError:
        return []  # nothing deleted yet
    except OSError as e:
        logger.warning("Couldn't read the project delete log %s: %s", log_path, e)
        return []


def _deletion_records(log_path: Path) -> list[dict]:
    records = []
    for line in _log_lines(log_path):
        try:
            record = json.loads(line)
            ts, slug = float(record["ts"]), str(record["slug"])
            name = str(record.get("name") or slug)
            kept_as = str(record.get("file") or "")
        except (ValueError, TypeError, KeyError, AttributeError):
            continue
        if math.isfinite(ts) and SLUG_RE.match(slug):
            records.append({"ts": ts, "slug": slug, "name": name, "file": kept_as})
    return records


def deleted_projects() -> list[dict]:
    """The deletes delete_project recorded, oldest first, as {ts, slug, name,
    file}: `file` is the name its file is kept under in deleted_dir(), "" for
    a delete from before files were kept (OLD_DELETIONS_LOG).

    A line that isn't a whole record (a write cut short, a hand edit) is
    skipped: Activity reads this on every request.
    """
    records = _deletion_records(OLD_DELETIONS_LOG) + _deletion_records(deleted_dir() / DELETED_LOG_NAME)
    return sorted(records, key=lambda record: record["ts"])


def last_deleted_at(slug: str) -> float:
    """When a project under this slug was last deleted, 0 for never."""
    return max((record["ts"] for record in deleted_projects() if record["slug"] == slug), default=0.0)


def _another_since(slug: str, seen_at: float) -> bool:
    """Whether the project under this slug is another one than a page read at
    seen_at (get_project_detail's shown_at), whatever its name: that one was
    deleted since, and hasn't been restored.

    Its file is followed through the log. A delete keeps it as it is, under a
    name of its own in deleted_dir(), and restoring it moves it back out of
    there. So what has the slug after a delete with no record of having been
    made here is that project when its kept file is gone, and one Hermes made
    when it is still there."""
    kept_as = None  # the file of the one that was read, once it is deleted
    here = "it"
    for record in _log_of(slug, seen_at):
        if "made_at" in record:
            here = "another"
            continue
        if here == "it" or (here == "unknown" and _moved_back(kept_as)):
            kept_as = record["file"]
        here = "unknown"
    return here == "another" or (here == "unknown" and not _moved_back(kept_as))


def made_again_at(slug: str) -> float:
    """The last delete under this slug of a project that isn't the one there
    now, 0 for none: a page that read the project before then has another."""
    deletes = [record["ts"] for record in deleted_projects() if record["slug"] == slug]
    return max((at for at in deletes if _another_since(slug, math.nextafter(at, 0))), default=0.0)


def _moved_back(kept_as: str) -> bool:
    """Whether a deleted project's file is no longer where it was kept. One
    from before files were kept ("") is nowhere to come back from."""
    return bool(kept_as) and not (deleted_dir() / kept_as).exists()


def _log_of(slug: str, since: float) -> list[dict]:
    """What the log has of a slug from after `since`, oldest first: its
    deletes, and the projects made here under it once it had one."""
    made = [{"made_at": at} for at, made_slug in _made_records() if made_slug == slug and at > since]
    deleted = [record for record in deleted_projects() if record["slug"] == slug and record["ts"] > since]
    return sorted([*made, *deleted], key=lambda record: record.get("made_at") or record["ts"])


def toggle_task(slug: str, section: str, index: int, done: bool,
                expected: str | None = None, twins: int | None = None) -> None:
    """Flip the Nth checkbox in a section and recompute progress_pct."""
    # Shares the checks the newer task editors use: a stale checkbox for a
    # deleted project used to 500, index=-1 silently toggled the last task, and
    # a stale index ticked whichever task had moved into its place.
    with project_lock(slug):
        post, match = _load_and_find_section(slug, section)
        body = match.group(2)
        box = _task_at(body, index, expected, twins)
        new_line = f"- [{'x' if done else ' '}] {box.group(2)}"
        new_body = body[: box.start()] + new_line + body[box.end():]
        post.content = (
            post.content[: match.start(2)] + new_body + post.content[match.end(2):]
        )
        _recompute_progress(post)
        _write_project(slug, post)


def _validate_section(slug: str, section: str) -> str:
    """Return the heading string for a section name."""
    heading = {"hermes": "Hermes will:", "user": "You will:"}.get(section)
    if heading is None:
        raise ValueError(f"invalid section: {section!r}")
    return heading


_SECTION_RE_CACHE: dict[str, re.Pattern] = {}


def _section_re(heading: str) -> re.Pattern:
    """A task section: its `## <heading>` line (group 1) and body (group 2),
    up to the next `## ` heading.

    The heading matches as people and Hermes write it by hand, in any case and
    with or without its colon ("## You will", "## You Will:"). Matched
    exactly, such a section's tasks were hidden from the card, progress and the
    chat context, and the first add created a second "## You will:" next to it.
    """
    if heading not in _SECTION_RE_CACHE:
        name = re.escape(heading.removesuffix(":"))
        _SECTION_RE_CACHE[heading] = re.compile(
            rf"(^## {name}:?\s*$)(.*?)(?=^## |\Z)", re.MULTILINE | re.DOTALL | re.IGNORECASE
        )
    return _SECTION_RE_CACHE[heading]


def _with_section(content: str, heading: str) -> str:
    """`content` plus an empty `## <heading>` task section where the skeleton
    puts it: "Hermes will:" above "You will:", "You will:" right after the
    Hermes section, otherwise at the end."""
    if heading == "Hermes will:":
        follower = _section_re("You will:").search(content)
        at = follower.start() if follower else len(content)
    else:
        leader = _section_re("Hermes will:").search(content)
        at = leader.end() if leader else len(content)
    parts = (content[:at].rstrip(), f"## {heading}", content[at:])
    return "\n\n".join(part for part in parts if part)


def _load_and_find_section(slug: str, section: str, *,
                           create: bool = False) -> tuple[frontmatter.Post, re.Match]:
    """Load a project and find a named task section.  Raises on invalid slug,
    missing or unreadable file, missing section — unless `create`, which adds
    it empty (in memory: the caller writes the file)."""
    post = load_project(slug)
    heading = _validate_section(slug, section)
    match = _section_re(heading).search(post.content)
    if not match and create:
        post.content = _with_section(post.content, heading)
        match = _section_re(heading).search(post.content)
    if not match:
        raise ValueError(f"section '{heading}' not found in {slug}")
    return post, match


def _recompute_progress(post: frontmatter.Post) -> None:
    # Only the two task sections shown in the UI count; checkboxes in other
    # notes sections used to skew the percentage.
    marks = [
        mark
        for heading in ("Hermes will:", "You will:")
        if (match := _section_re(heading).search(post.content))
        for mark, _ in TASK_RE.findall(match.group(2))
    ]
    if marks:
        done_count = sum(1 for mark in marks if mark.lower() == "x")
        post["progress_pct"] = round(done_count / len(marks) * 100)
    else:
        post["progress_pct"] = 0


def _task_text(text: str) -> str:
    """Validate and strip the text of a task added or renamed in the dashboard.

    The text is written after `- [ ] ` on a line of its own, so it must stay
    one line: a line break (\\n, or \\r, \\u2028 and the like, which other
    readers split lines on) would let it add tasks, `## ` headings and whole
    sections of its own, such as a done task under "You will:".
    """
    clean = str(text).strip()
    if not clean:
        raise ValueError("Task text can't be empty.")
    if any(unicodedata.category(char) in ("Cc", "Zl", "Zp") for char in clean):
        raise ValueError("Task text must be a single line, without line breaks or control characters.")
    if len(clean) > TASK_TEXT_MAX:
        raise ValueError(f"Task text is too long ({len(clean)} characters, max {TASK_TEXT_MAX}).")
    return clean


STALE_TASK = "That task was changed elsewhere; this is the current list, try again."


def _task_at(body: str, index: int, expected: str | None = None, twins: int | None = None) -> re.Match:
    """The Nth task line in a section body.

    `expected` is the task text the user saw. The file can change under an
    open card or modal (Hermes edits it, another tab removes a task), and a
    stale index must not toggle, rename or remove a different task. An index
    past the end is the same stale list (it shrank meanwhile), so it gets the
    same answer; only a negative one, which no page sends, is a bad request.

    `twins` is how many tasks of the section had that text, itself included.
    With one of them gone, its twin can be at its index, so another count is a
    stale list too. Not whether it was done: a saved toggle leaves the page's
    controls as they were, and its next click would be refused.
    """
    boxes = list(TASK_RE.finditer(body))
    if index < 0:
        raise ValueError(f"task index {index} out of range")
    if index >= len(boxes):
        raise ValueError(STALE_TASK)
    box = boxes[index]
    if expected is not None and box.group(2).strip() != expected.strip():
        raise ValueError(STALE_TASK)
    if twins is not None and twins != sum(1 for b in boxes if b.group(2).strip() == box.group(2).strip()):
        raise ValueError(STALE_TASK)
    return box


def add_task(slug: str, section: str, text: str) -> None:
    """Append a pending task to a project section and recompute progress.

    The card and the modal offer an add input for both sections, so a section
    the file lacks (a Hermes plan with only "Hermes will:", a hand-edited file)
    is created on its first add instead of failing every time.
    """
    text = _task_text(text)
    with project_lock(slug):
        post, match = _load_and_find_section(slug, section, create=True)
        boxes = list(TASK_RE.finditer(match.group(2)))
        # Right under the last task (or, in a section without one, under its
        # heading or notes), keeping the blank line before the next heading:
        # appending after it split the list in two.
        if boxes:
            at = match.start(2) + boxes[-1].end()
        else:
            at = len(post.content[: match.end(2)].rstrip())
        post.content = post.content[:at] + f"\n- [ ] {text}" + post.content[at:]
        _recompute_progress(post)
        _write_project(slug, post)


def rename_task(slug: str, section: str, index: int, new_text: str,
                expected: str | None = None, twins: int | None = None) -> None:
    """Change the text of the Nth task in a section, preserving done/undone."""
    new_text = _task_text(new_text)
    with project_lock(slug):
        post, match = _load_and_find_section(slug, section)
        body = match.group(2)
        box = _task_at(body, index, expected, twins)
        new_line = f"- [{'x' if box.group(1).lower() == 'x' else ' '}] {new_text}"
        new_body = body[: box.start()] + new_line + body[box.end():]
        post.content = (
            post.content[: match.start(2)] + new_body + post.content[match.end(2):]
        )
        _recompute_progress(post)
        _write_project(slug, post)


def remove_task(slug: str, section: str, index: int, expected: str | None = None,
                twins: int | None = None) -> None:
    """Delete the Nth task from a section and recompute progress."""
    with project_lock(slug):
        post, match = _load_and_find_section(slug, section)
        body = match.group(2)
        box = _task_at(body, index, expected, twins)
        # Remove the line (plus the trailing newline).
        start = box.start()
        end = box.end()
        if end < len(body) and body[end] == "\n":
            end += 1
        elif start > 0 and body[start - 1] == "\n":
            start -= 1
        new_body = body[:start] + body[end:]
        post.content = (
            post.content[: match.start(2)] + new_body + post.content[match.end(2):]
        )
        _recompute_progress(post)
        _write_project(slug, post)


# The frontmatter keys a plan has (PROJECT_FLOW_PROMPT).
PLAN_KEYS = ("name", "description", "status", "progress_pct", "next_milestone")
# A comment after an unquoted value, as YAML reads one (` #` after whitespace),
# where the `#` is followed by whitespace or nothing: `status: on_track # ok`.
# One right before text is taken as text: `name: C# port #2` (see _plan_post).
_PLAN_COMMENT_RE = re.compile(r"\s+#(?:\s.*)?$", re.S)


def _plan_values_as_written(fm: str) -> dict:
    """The plan's PLAN_KEYS as their lines spell them (see _plan_post).

    Hermes writes the values unquoted, as prose, and YAML reads prose
    wrongly: `next_milestone: Week 1: menu page` isn't valid YAML at all,
    `name: C# port #2` is "C# port" (the rest is a comment), and `name: No` is
    False. A plain value is taken as written, with the lines indented under it
    (YAML's own folding: joined by spaces), less a trailing comment; a quoted
    one is unquoted as YAML would, with the lines it goes on over. Values YAML
    structures (lists, blocks, anchors) are left to YAML.
    """
    lines = fm.splitlines()
    values = {}
    for index, line in enumerate(lines):
        key, sep, value = line.partition(":")
        key, value = key.strip(), value.strip()
        if not sep or line[:1].isspace() or key not in PLAN_KEYS or key in values or not value:
            continue
        more = []
        for following in lines[index + 1:]:
            if not following[:1].isspace() or not following.strip():
                break
            more.append(following.strip())
        if value[0] in "\"'":
            try:
                unquoted = yaml.safe_load("\n".join([value, *more]))
            except yaml.YAMLError:
                unquoted = None
            values[key] = unquoted if isinstance(unquoted, str) else " ".join([value, *more]).strip("\"'")
        elif value[0] not in "|>[{&*!#":
            values[key] = _PLAN_COMMENT_RE.sub("", " ".join([value, *more]))
    return values


def _yaml_misread(key: str, read, written: str) -> bool:
    """Whether YAML's reading of a plan value (`read`) lost what its line says
    (`written`, _plan_values_as_written): text where YAML read a bool, a
    number, a date or nothing (`name: No`, `name: 2026`), or text that goes on
    after an unquoted ` #` YAML took for a comment (`C# port #2`)."""
    if isinstance(read, str):
        rest = written[len(read):] if written.startswith(read) else ""
        return rest[:1].isspace() and rest.lstrip().startswith("#")
    if isinstance(read, (list, dict)):
        return False  # what YAML structures, the lines leave to it
    # A percentage is a number.
    return not (key == "progress_pct" and isinstance(read, (int, float)) and not isinstance(read, bool))


def _plan_post(doc: str) -> frontmatter.Post:
    """A plan's frontmatter and body. YAML that fails to parse (an unquoted
    colon, Hermes' usual slip) no longer refuses the plan: its known keys are
    read from their lines (_plan_values_as_written). YAML that parses has the
    last word, but where it misread a value (_yaml_misread): the lines kept
    only the first line of a quoted value that goes on over the next (valid
    YAML, which reads it whole), so a plan saved cut short."""
    handler = frontmatter.YAMLHandler()
    if not handler.detect(doc):
        return frontmatter.Post(doc)
    try:
        fm, content = handler.split(doc)
    except ValueError:
        return frontmatter.Post(doc)
    try:
        metadata = handler.load(fm)
    except yaml.YAMLError as e:
        logger.info("A plan's frontmatter isn't valid YAML (%s); reading its keys line by line", type(e).__name__)
        metadata = None
    post = frontmatter.Post(content.strip())
    written = _plan_values_as_written(fm)
    if isinstance(metadata, dict):
        post.metadata.update(metadata)
        written = {key: value for key, value in written.items() if _yaml_misread(key, metadata.get(key), value)}
    post.metadata.update(written)
    return post


def save_project_from_markdown(md_text: str) -> str:
    """Extract a ```project fenced block (or treat the whole text as the
    project doc) and persist it. Returns the slug."""
    match = PROJECT_BLOCK_RE.search(md_text)
    doc = (match.group(1) if match else md_text).strip()
    post = _plan_post(doc)
    name = post.get("name")
    # A name YAML read as a number or a date (`name: 2026`) is still a name.
    name = "" if name is None or isinstance(name, bool) else str(name).strip()
    if not name:
        raise ValueError("project plan has no 'name' in frontmatter")
    post["name"] = name
    slug = slugify(name)
    post["status"] = str(post.get("status") or "on_track")
    post["progress_pct"] = _progress_pct(post.get("progress_pct"))
    # The name comes from Hermes' plan, and "Save plan from chat" has no name
    # field, so the fix is in the chat or the list.
    _create_project(slug, post, "Ask Hermes to rename the plan, or delete the existing project first.")
    return slug


def unreadable_entry(slug: str, file_name: str, error: str, misnamed: bool = False) -> dict:
    """A project file the list shows read-only, saying `error`: one that
    can't be read (ProjectUnreadable), or `misnamed`, whose name isn't a slug.
    The views tell it from a project by `unreadable`."""
    return {"slug": slug, "file": file_name, "error": error, "unreadable": True, "misnamed": misnamed}


def _misnamed_error(project_md: Path) -> str:
    """For a *.md file the slug-checked routes can't open (My_Project.md,
    Launch.md): what to rename it to."""
    try:
        suggestion = f" (to {slugify(project_md.stem)}.md, say)"
    except ValueError:
        suggestion = ""
    return (f"{project_md.name} can't be opened here: a project's file name may only have lowercase "
            f"letters, digits and dashes (a–z, 0–9, -). Rename it{suggestion}, then reload.")


def list_projects() -> list[dict]:
    """Every project file, sorted by file name: a project, or one that can't
    be opened here, read-only (unreadable_entry).

    A file that can't be read, or whose name isn't a slug, used to be left
    out without a word: its card vanished as if deleted, and Quick create
    said its name clashed with a project the list didn't show.
    """
    from app.services.widgets import parse_widgets

    # A projects folder that can't be read raises PermissionError: the
    # sections said "No projects yet." and offered to create one there.
    if not listable_dir(PROJECTS_DIR):
        return []
    projects = []
    for project_md in sorted(PROJECTS_DIR.glob("*.md")):
        # Hidden files aren't projects (macOS leaves ._<name>.md beside files
        # on some disks). Deleted projects are in a folder, .deleted, which
        # glob doesn't enter.
        if project_md.name.startswith(".") or project_md.is_dir():
            continue
        # The slug-checked routes can't open, edit or delete such a file, so
        # it is listed read-only, saying what to rename it to.
        if not SLUG_RE.match(project_md.stem):
            _note_problem(project_md, "its file name isn't a slug (a-z, 0-9, -), so it can't be opened", "name")
            projects.append(unreadable_entry(project_md.stem, project_md.name, _misnamed_error(project_md),
                                             misnamed=True))
            continue
        try:
            post = load_project_file(project_md)
        except FileNotFoundError:
            continue  # deleted (or a dangling link) since the glob
        except ProjectUnreadable as e:
            projects.append(unreadable_entry(project_md.stem, project_md.name, str(e)))
            continue
        projects.append({
            "slug": project_md.stem,
            "name": str(post.get("name") or project_md.stem),
            "description": str(post.get("description") or ""),
            "status": str(post.get("status") or "on_track"),
            "progress_pct": _progress_pct(post.get("progress_pct")),
            "next_milestone": str(post.get("next_milestone") or ""),
            "widget_count": len(parse_widgets(post.get("widgets"))),
        })
    return projects


def _parse_task_section(body: str, heading: str) -> list[dict]:
    # The section the editors write to (_section_re), so what is shown is
    # what they edit.
    match = _section_re(heading).search(body)
    if not match:
        return []
    return [
        {"done": mark.lower() == "x", "text": text.strip()}
        for mark, text in TASK_RE.findall(match.group(2))
    ]


def get_project_detail(slug: str) -> dict | None:
    """The project `<slug>.md`, or None when there is none. Raises
    ProjectUnreadable when the file is there but can't be read: answered as
    missing, the card and the modal said the project had been deleted."""
    from app.services.widgets import parse_widgets

    # Slugs come from the ?project= query string — reject anything that could
    # escape PROJECTS_DIR (e.g. "../outside") before joining the path.
    if not SLUG_RE.match(str(slug)):
        return None
    shown_at = time.time()  # before the read: a delete after it is one the page didn't see
    try:
        post = load_project(slug)
    except ProjectNotFound:
        return None
    widgets = parse_widgets(post.get("widgets"))
    return {
        "slug": slug,
        "shown_at": shown_at,
        "name": str(post.get("name") or slug),
        "description": str(post.get("description") or ""),
        "status": str(post.get("status") or "on_track"),
        "progress_pct": _progress_pct(post.get("progress_pct")),
        "next_milestone": str(post.get("next_milestone") or ""),
        "hermes_tasks": _parse_task_section(post.content, "Hermes will:"),
        "user_tasks": _parse_task_section(post.content, "You will:"),
        "widgets": widgets,
        "widget_count": len(widgets),
    }


def chat_project_gone(slug: str, seen_at: float = 0.0) -> str:
    """What became of a chat's project, which its page read at seen_at (0 from
    a page that doesn't say): "deleted", "replaced" by one made again under
    its slug since, or "" while it is there."""
    if not SLUG_RE.match(str(slug)) or not (PROJECTS_DIR / f"{slug}.md").is_file():
        return "deleted"
    return "replaced" if seen_at and _another_since(slug, seen_at) else ""


def get_project_chat_context(slug: str, seen_at: float = 0.0) -> str | None:
    """Return a compact, model-facing context block for a dashboard project
    (None when it is gone, chat_project_gone, or can't be read)."""
    try:
        detail = get_project_detail(slug)
    except ProjectUnreadable:
        return None
    # Asked once it is read: a project made in its place before that is seen.
    if detail is None or chat_project_gone(slug, seen_at):
        return None

    lines = [
        "You are chatting inside the Hermes OS Dashboard about this saved project.",
        "Use this project context when answering the user's message; do not ask the user to repeat it.",
        "",
        f"Project: {detail['name']}",
        f"Slug: {detail['slug']}",
        f"Status: {detail['status']}",
        f"Progress: {detail['progress_pct']}%",
    ]
    if detail["description"]:
        lines.append(f"Description: {detail['description']}")
    if detail["next_milestone"]:
        lines.append(f"Next milestone: {detail['next_milestone']}")

    def add_tasks(label: str, tasks: list[dict]) -> None:
        lines.extend(["", f"{label}:"])
        if not tasks:
            lines.append("- —")
            return
        for task in tasks:
            mark = "x" if task["done"] else " "
            lines.append(f"- [{mark}] {task['text']}")

    add_tasks("Hermes will", detail["hermes_tasks"])
    add_tasks("User will", detail["user_tasks"])
    return "\n".join(lines)


PROJECT_CONTEXT_HEADER = "You are chatting inside the Hermes OS Dashboard about this saved project."
PROJECT_CONTEXT_MARKER = "\n\nUser message:\n"

# The values Hermes fills in are in double quotes: written bare, ordinary
# prose broke the plan's YAML (`next_milestone: Week 1: menu page`) or lost
# words (`name: C# port #2`). _plan_post still reads a plan written without.
PROJECT_FLOW_PROMPT = """You are helping create a project plan that will be \
saved into the Hermes OS dashboard. The user's goal:

{goal}

Ask up to 3 clarifying questions if genuinely needed (one message at a time). \
When you have enough information, output the final plan as a fenced code \
block starting with ```project containing EXACTLY this structure and nothing \
else (it is machine-parsed). Keep the double quotes around the name, \
description and next_milestone values (write a double quote inside one as \\"):

```project
---
name: "<short project name>"
description: "<one sentence>"
status: on_track
progress_pct: 0
next_milestone: "<first milestone>"
---
## Hermes will:
- [ ] <task Hermes owns>

## You will:
- [ ] <task the user owns>
```"""
_FLOW_PREFIX, _FLOW_SUFFIX = PROJECT_FLOW_PROMPT.split("{goal}")
# The prompt's end before the values were quoted: planning chats started with
# it are still in Hermes' history (visible_chat_text).
_FLOW_SUFFIXES = (_FLOW_SUFFIX, """

Ask up to 3 clarifying questions if genuinely needed (one message at a time). \
When you have enough information, output the final plan as a fenced code \
block starting with ```project containing EXACTLY this structure and nothing \
else (it is machine-parsed):

```project
---
name: <short project name>
description: <one sentence>
status: on_track
progress_pct: 0
next_milestone: <first milestone>
---
## Hermes will:
- [ ] <task Hermes owns>

## You will:
- [ ] <task the user owns>
```""")


def apply_project_chat_context(text: str, project_context: str | None) -> str:
    """Attach hidden project context to a user chat turn without changing the
    visible message bubble."""
    clean_text = text.strip()
    clean_context = (project_context or "").strip()
    if not clean_context:
        return clean_text
    return f"{clean_context}{PROJECT_CONTEXT_MARKER}{clean_text}"


def chat_bubble_text(text: str) -> str:
    """A user message as its bubble takes it: without the hidden project
    context or the project-planning prompt, and with the files sent with it
    still named after the text (chat_files.split_user_message reads them)."""
    if text.startswith(PROJECT_CONTEXT_HEADER) and PROJECT_CONTEXT_MARKER in text:
        return text.split(PROJECT_CONTEXT_MARKER, 1)[1]
    if text.startswith(_FLOW_PREFIX):
        for suffix in _FLOW_SUFFIXES:
            if text.endswith(suffix):
                return f"[Project planning] {text[len(_FLOW_PREFIX):len(text) - len(suffix)]}"
    return text


def visible_chat_text(text: str) -> str:
    """What the user actually typed, for history bubbles and session titles.

    Hermes stores the full model-facing prompt, so dashboard-added wrappers
    (hidden project context, the project-planning prompt, the files sent with
    a message and the note on handing files back) are removed here.
    """
    return strip_trailers(chat_bubble_text(text))
