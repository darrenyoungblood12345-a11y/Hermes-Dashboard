"""Files in the chat: what the user attaches to a message, and what Hermes
hands back.

An upload lives in a folder of its own under FILES_DIR (in the dashboard's
data folder, the one place under ~/.hermes this project writes), which Hermes
reads by path: it runs on this machine as this user. It arrives in chunks of
any size, appended to one file (PART_FILE), and the bytes on disk say how far
it got, so a dropped connection or a restart resumes where the file really
is. Whole, it is the one file of a folder inside (PAYLOAD_DIR), under its own
name. There is no size limit; a disk without room says so (NoSpace).
"""
import asyncio
import base64
import errno
import hashlib
import hmac
import html as html_lib
import json
import mimetypes
import os
import re
import secrets
import shutil
import stat
import tempfile
import threading
import time
import unicodedata
from contextlib import suppress
from pathlib import Path

from app import settings
from app.agent_context import current_agent
from app.config import DASHBOARD_DATA_DIR
from app.services import disk_space

FILES_DIR = DASHBOARD_DATA_DIR / "chat-files"
# Room left on the disk whatever is uploaded (or pulled for a mirror agent):
# Hermes's state.db and the dashboard's own store are on it too. One reserve
# for both, kept by disk_space.
MIN_FREE_BYTES = disk_space.MIN_FREE_BYTES
# An upload nobody finished: nothing can name it, so it goes after a week.
STALE_PART_SECONDS = 7 * 24 * 3600
# Request bodies arrive in ~64 KB pieces; they are written a batch at a time,
# each in a worker thread, so a large upload never holds the event loop.
WRITE_BATCH_BYTES = 1024 * 1024
# An upload's folder (its meta says "layout": LAYOUT) holds the store's own
# files, META_FILE and, while the bytes gather, PART_FILE; the user's file is
# alone in PAYLOAD_DIR. So no name a file comes with is one of the store's:
# not meta.json, and not the name of a file still gathering.
LAYOUT = 2
META_FILE = "meta.json"
PART_FILE = "upload.part"
PAYLOAD_DIR = "file"
MAX_FILE_NAME = 120
MAX_DISPLAY_NAME = 200
DEFAULT_TYPE = "application/octet-stream"
# Whether messages tell Hermes how to hand a file over (see file_note).
FILE_NOTE_ENABLED = os.environ.get("HERMES_OS_CHAT_FILE_NOTE", "1") != "0"

ID_RE = re.compile(r"^[0-9a-f]{32}$")
_PATH_SEPARATORS_RE = re.compile(r"[/\\]")
_UNSAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_EXTENSION_RE = re.compile(r"(?:\.[A-Za-z0-9]{1,10}){1,2}$")

# Uploads a request is writing now: a second writer of one is refused.
_writing: set[str] = set()
# The disk's room is given out to one caller at a time, by what is free at
# that moment: an upload is let in, and each batch of its bytes written,
# under disk_space.space_lock, which mirror pulls take for theirs too.


class ChatFileError(Exception):
    """An upload request this store refuses."""


class UnknownUpload(ChatFileError):
    """No such upload, or (for a message's attachments) not a finished one."""


class Busy(ChatFileError):
    """Another request is writing this upload."""


class TooLong(ChatFileError):
    """More bytes than the upload said it has."""


class NoSpace(ChatFileError):
    """The disk has no room for it."""


class OffsetMismatch(ChatFileError):
    """A chunk for another place in the file than where it is: *offset*."""

    def __init__(self, offset: int):
        super().__init__(f"the upload is at byte {offset}")
        self.offset = offset


def display_name(name: str) -> str:
    """The file's name as the user's device gave it, for showing: its last
    path part, on one line."""
    base = _PATH_SEPARATORS_RE.split(name or "")[-1]
    shown = "".join(ch for ch in base if unicodedata.category(ch)[0] != "C").strip()
    return shown[:MAX_DISPLAY_NAME] or "file"


def safe_name(name: str) -> str:
    """The name the file gets on disk: plain ASCII without spaces (Hermes
    names it in shell commands), no leading dot, its extension kept, and no
    way out of its folder."""
    base = _PATH_SEPARATORS_RE.split(name or "")[-1]
    ascii_name = unicodedata.normalize("NFKD", base).encode("ascii", "ignore").decode()
    cleaned = _UNSAFE_NAME_RE.sub("_", ascii_name)
    extension = _EXTENSION_RE.search(cleaned)
    ext = extension.group(0) if extension else ""
    stem = cleaned[:len(cleaned) - len(ext)].lstrip("._") or "file"
    return stem[:MAX_FILE_NAME - len(ext)] + ext


def _folder(upload_id: str) -> Path | None:
    return FILES_DIR / upload_id if isinstance(upload_id, str) and ID_RE.match(upload_id) else None


def _meta(folder: Path) -> dict | None:
    try:
        meta = json.loads((folder / META_FILE).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(meta, dict) or not isinstance(meta.get("file"), str) or not isinstance(meta.get("size"), int):
        return None
    if meta.get("layout") != LAYOUT and meta["file"] == META_FILE:
        # Before LAYOUT a file named meta.json had this file's place: its
        # bytes were never kept, and this file is not the user's.
        return None
    return meta


def _paths(folder: Path, meta: dict) -> tuple[Path, Path]:
    """(the whole file, the file its bytes gather in) of the upload in
    *folder*: it is finished once the first is there."""
    if meta.get("layout") == LAYOUT:
        return folder / PAYLOAD_DIR / meta["file"], folder / PART_FILE
    # Made before LAYOUT, and saved chats name its file by path: both are
    # beside meta.json, under the file's own name.
    return folder / meta["file"], folder / f"{meta['file']}.part"


def upload_status(upload_id: str) -> dict | None:
    """Where an upload is: its name, size and type, how many bytes are on
    disk, and whether that is all of them. None for no such upload."""
    folder = _folder(upload_id)
    meta = _meta(folder) if folder else None
    if meta is None:
        return None
    whole, part = _paths(folder, meta)
    if whole.is_file():
        offset, complete = meta["size"], True
    else:
        try:
            offset, complete = part.stat().st_size, False
        except OSError:
            return None
    return {
        "id": upload_id, "name": meta.get("name") or meta["file"], "size": meta["size"],
        "type": meta.get("type") or DEFAULT_TYPE, "offset": offset, "complete": complete,
    }


def _unfinished() -> list[tuple[Path, dict, os.stat_result]]:
    """(its folder, its meta, the stat of the file its bytes gather in) of
    each upload that is not whole yet. Which file that is, its meta says: a
    finished file may be named anything, "archive.part" too."""
    try:
        folders = [path for path in FILES_DIR.iterdir() if ID_RE.match(path.name)]
    except OSError:
        return []
    found = []
    for folder in folders:
        meta = _meta(folder)
        if meta is None:
            continue
        whole, part = _paths(folder, meta)
        if whole.is_file():
            continue
        with suppress(OSError):
            found.append((folder, meta, part.stat()))
    return found


def _sweep_stale_parts() -> None:
    """Remove the uploads left unfinished for STALE_PART_SECONDS. A finished
    one is its message's file for good: never."""
    cutoff = time.time() - STALE_PART_SECONDS
    for folder, _, part in _unfinished():
        if part.st_mtime < cutoff and folder.name not in _writing:
            shutil.rmtree(folder, ignore_errors=True)


def promised_bytes(path=None) -> int:
    """The bytes the unfinished uploads have yet to bring: room that is
    theirs already, which no other writer may take (agent_sync's pulls
    count it too). Read from the disk each time, so a restart forgets none
    of it, and an upload that is whole or removed holds none. With *path*,
    those that will take room on the disk it is on: none when the uploads
    go to another."""
    if path is not None and not disk_space.same_disk(FILES_DIR, path):
        return 0
    return sum(max(0, meta["size"] - part.st_size) for _, meta, part in _unfinished())


def create_upload(name: str, size: int) -> dict:
    """Start an upload of *size* bytes named *name*; returns its status
    (upload_status). NoSpace when the disk would be left with less than
    MIN_FREE_BYTES once it and the uploads let in before it are whole;
    ValueError for a size that is no byte count."""
    if not isinstance(size, int) or isinstance(size, bool) or size < 0:
        raise ValueError("size must be a whole number of bytes")
    FILES_DIR.mkdir(parents=True, exist_ok=True)
    _sweep_stale_parts()
    # Let in and given its folder in one step: the next one in counts it.
    with disk_space.space_lock:
        if not disk_space.room_for(FILES_DIR, size, promised_bytes()):
            raise NoSpace()
        return _new_upload(name, size)


def _new_upload(name: str, size: int) -> dict:
    """Make the folder of an upload create_upload let in; returns its status."""
    upload_id = secrets.token_hex(16)
    folder = FILES_DIR / upload_id
    shown = display_name(name)
    meta = {
        "name": shown, "file": safe_name(name), "size": size,
        "type": mimetypes.guess_type(shown)[0] or DEFAULT_TYPE, "created": int(time.time()),
        "layout": LAYOUT,
    }
    whole, part = _paths(folder, meta)
    folder.mkdir()
    whole.parent.mkdir()
    (folder / META_FILE).write_text(json.dumps(meta))
    # An empty file has no chunk to send: it is whole as it is.
    (whole if size == 0 else part).touch()
    return upload_status(upload_id)


def _append(handle, data) -> None:
    """Write *data*, unless that leaves the disk less than MIN_FREE_BYTES
    (NoSpace). An upload was let in by the room there was then; what else
    has filled the disk since is only known now. Measured and written under
    one lock, so two uploads (or an upload and a mirror pull) cannot each
    write into the room the other saw."""
    with disk_space.space_lock:
        if not disk_space.room_for(FILES_DIR, len(data)):
            raise NoSpace()
        handle.write(data)
        handle.flush()


async def write_chunk(upload_id: str, offset: int, stream) -> dict:
    """Append the bytes of *stream* (an async iterator) to an upload at
    *offset*; returns its status, complete once the last byte is in.

    OffsetMismatch when the file is somewhere else (the caller starts again
    from there), Busy while another request writes it, TooLong for bytes past
    its size (none of the request's are kept), NoSpace for a disk with no
    room over MIN_FREE_BYTES (what fitted is kept). A stream that breaks
    keeps what arrived."""
    folder = _folder(upload_id)
    if folder is None:
        raise UnknownUpload(upload_id)
    if upload_id in _writing:
        raise Busy(upload_id)
    _writing.add(upload_id)
    try:
        status = await asyncio.to_thread(upload_status, upload_id)
        meta = await asyncio.to_thread(_meta, folder) if status else None
        if meta is None:
            raise UnknownUpload(upload_id)
        if offset != status["offset"]:
            raise OffsetMismatch(status["offset"])
        if status["complete"]:
            return status
        size = meta["size"]
        whole, part = _paths(folder, meta)
        position = offset
        pending = bytearray()
        # Buffered: its close waits for a write a cancelled request left
        # running in its thread, where a raw file's descriptor could be
        # closed (and reused) under it.
        handle = await asyncio.to_thread(open, part, "ab")
        try:
            try:
                async for chunk in stream:
                    pending += chunk
                    if position + len(pending) > size:
                        raise TooLong(upload_id)
                    if len(pending) >= WRITE_BATCH_BYTES:
                        batch, pending = bytes(pending), bytearray()
                        await asyncio.to_thread(_append, handle, batch)
                        position += len(batch)
            except TooLong:
                raise
            except Exception:
                # The stream broke (the client went away): what arrived is
                # the file's next bytes, so keep them.
                if pending:
                    with suppress(OSError, NoSpace):
                        await asyncio.to_thread(_append, handle, bytes(pending))
                raise
            if pending:
                await asyncio.to_thread(_append, handle, bytes(pending))
                position += len(pending)
        except TooLong:
            handle.close()
            await asyncio.to_thread(os.truncate, part, offset)
            raise
        except OSError as e:
            if e.errno == errno.ENOSPC:
                raise NoSpace() from e
            raise
        finally:
            with suppress(OSError):
                handle.close()
        if position == size:
            try:
                await asyncio.to_thread(os.replace, part, whole)
            except FileNotFoundError:
                # Removed while it was being written (its chip's ✕).
                raise UnknownUpload(upload_id) from None
        return {**status, "offset": position, "complete": position == size}
    finally:
        _writing.discard(upload_id)


def delete_upload(upload_id: str) -> bool:
    """Remove an upload and its folder; False when there is none."""
    folder = _folder(upload_id)
    if folder is None or not folder.is_dir():
        return False
    shutil.rmtree(folder, ignore_errors=True)
    return True


def upload_file(upload_id: str) -> tuple[Path, dict] | None:
    """(the file on disk, its status) for a finished upload, else None."""
    status = upload_status(upload_id)
    if status is None or not status["complete"]:
        return None
    folder = FILES_DIR / upload_id
    return _paths(folder, _meta(folder))[0].resolve(), status


def resolve_uploads(upload_ids: list[str]) -> list[dict]:
    """The attachments a message names by upload id, each once and in order:
    {id, name, size, type, path}. UnknownUpload unless every one is a
    finished upload."""
    attachments = []
    for upload_id in dict.fromkeys(upload_ids):
        found = upload_file(upload_id)
        if found is None:
            raise UnknownUpload(upload_id)
        path, status = found
        attachments.append({
            "id": upload_id, "name": status["name"], "size": status["size"],
            "type": status["type"], "path": str(path),
        })
    return attachments


# --- A message's files, in its text -----------------------------------------
#
# Hermes stores a turn's whole prompt, and the chat's queue, retries and
# history all carry a message as its text. So a message's files ride in that
# text, as the project context does (projects.apply_project_chat_context): a
# trailer after what the user typed, which the model reads and every bubble
# and title takes off again. Each trailer the dashboard appends starts with a
# line that opens with TRAILER_PREFIX.
TRAILER_PREFIX = "[Hermes OS Dashboard: "
FILES_HEADER = f"{TRAILER_PREFIX}files attached to this message]"
# How Hermes hands a file back (render_reply): its own MEDIA: tag, which
# nothing tells a model about in an ACP session.
FILE_NOTE = (
    f"{TRAILER_PREFIX}to give the user a file, write MEDIA:/absolute/path on a line of its own; "
    "it becomes a Download button in this chat.]"
)
_TRAILER_RE = re.compile(r"(?:\A|\n\n)" + re.escape(TRAILER_PREFIX))
# A preview Hermes or the jobs list flattened to one line and cut short.
_FLAT_TRAILER_RE = re.compile(r"(?:\A|\s)" + re.escape(TRAILER_PREFIX))
_ATTACHED_FILE_RE = re.compile(
    r"^\[Attached file: (?P<name>[^\]\n]*)\]\nPath: (?P<path>/[^\n]+)$", re.MULTILINE
)
_SIZE_UNITS = ("KB", "MB", "GB", "TB", "PB")


def human_size(size) -> str:
    """A byte count as people read it: 512 B, 1.5 KB, 3.2 GB."""
    if not isinstance(size, int) or isinstance(size, bool) or size < 0:
        return ""
    if size < 1024:
        return f"{size} B"
    amount = float(size)
    for unit in _SIZE_UNITS:
        amount /= 1024
        if amount < 1024 or unit == _SIZE_UNITS[-1]:
            return f"{amount:.0f} {unit}" if amount >= 100 else f"{amount:.1f} {unit}"


def with_attachments(text: str, attachments: list[dict]) -> str:
    """A message's text with its files (resolve_uploads) named after it, for
    Hermes: each by the path it reads the file from."""
    typed = (text or "").strip()
    if not attachments:
        return typed
    lines = [FILES_HEADER]
    for attachment in attachments:
        # The name closes at the first "]" (see _ATTACHED_FILE_RE).
        name = attachment["name"].replace("[", "(").replace("]", ")")
        lines += [
            f"[Attached file: {name}]",
            f"Path: {attachment['path']}",
            f"Size: {human_size(attachment['size'])} · Type: {attachment['type']}",
        ]
    block = "\n".join(lines)
    return f"{typed}\n\n{block}" if typed else block


def with_file_note(text: str) -> str:
    """A message's prompt, ending with how Hermes hands the user a file."""
    return f"{text}\n\n{FILE_NOTE}" if FILE_NOTE_ENABLED and text else text


def strip_trailers(text: str, cut: bool = False) -> str:
    """A message's text without the trailers the dashboard appended to it.

    *cut* is for a one-line preview that may have been flattened and cut
    short (a session's title, the jobs list): a trailer after any whitespace
    goes too, and so does the start of one the cut left at the end."""
    found = (_FLAT_TRAILER_RE if cut else _TRAILER_RE).search(text)
    if found:
        return text[:found.start()]
    if cut:
        opened = text.rfind("[", max(0, len(text) - len(TRAILER_PREFIX)))
        if opened >= 0 and TRAILER_PREFIX.startswith(text[opened:]) and (opened == 0 or text[opened - 1].isspace()):
            return text[:opened].rstrip()
    return text


def _attachment_chip(name: str, path: str) -> dict:
    """What a bubble shows for a file a message named: the upload as it is
    here now, or (another dashboard's upload, a removed one) only its name.
    A mirror's message names a file on its own machine: only the name."""
    if current_agent().is_mirror:
        return {"id": "", "name": name, "size": None, "size_label": "", "available": False, "href": ""}
    try:
        inside = Path(path).relative_to(FILES_DIR.resolve()).parts
    except (OSError, ValueError):
        inside = ()
    # An upload's file is <id>/PAYLOAD_DIR/<name>, or (before LAYOUT) <id>/<name>.
    ours = len(inside) == 2 or (len(inside) == 3 and inside[1] == PAYLOAD_DIR)
    upload_id = inside[0] if ours else ""
    status = upload_status(upload_id)
    if status is None or not status["complete"]:
        return {"id": "", "name": name, "size": None, "size_label": "", "available": False, "href": ""}
    return {
        "id": upload_id, "name": status["name"], "size": status["size"],
        "size_label": human_size(status["size"]), "available": True, "href": f"/chat/files/{upload_id}/download",
    }


def split_user_message(text: str) -> tuple[str, list[dict]]:
    """(what the user typed, the files sent with it) of a message's text."""
    text = text or ""
    typed = strip_trailers(text)
    header = text.find(FILES_HEADER, len(typed))
    if header < 0:
        return typed, []
    block = text[header:]
    # The block ends where the next trailer (the note) starts.
    later = _TRAILER_RE.search(block, len(FILES_HEADER))
    if later:
        block = block[:later.start()]
    return typed, [_attachment_chip(m["name"], m["path"]) for m in _ATTACHED_FILE_RE.finditer(block)]


def carry_attachments(text: str, previous: str) -> str:
    """*text* with the files *previous* names: a message reworded (`/queue
    edit`) still sends what was attached to it."""
    block = previous[len(strip_trailers(previous)):].strip()
    if not block.startswith(FILES_HEADER):
        return text
    return f"{text.strip()}\n\n{block}" if text.strip() else block


def message_label(text: str) -> str:
    """A message on one line of a list (the queue, the jobs card): what was
    typed, or the names of its files when nothing was."""
    typed, files = split_user_message(text)
    if typed.strip() or not files:
        return typed
    names = ", ".join(file["name"] for file in files)
    return f"{'Files' if len(files) > 1 else 'File'}: {names}"


# --- Files Hermes hands back --------------------------------------------------
#
# Hermes gives a file to the person it talks to by writing MEDIA:/absolute/path
# in its reply (its gateways and desktop app deliver the file and hide the
# tag). In this chat a tag becomes a card under the reply with a Download
# link: the file stays where it is on this machine and is only ever fetched
# by that link, which names the path under a signature of the dashboard's
# own, so the route serves nothing the dashboard didn't render a card for.
MEDIA_TAG = "MEDIA:"
_MEDIA_RE = re.compile(
    r"""(?<![A-Za-z0-9_])(?P<open>[`"'*_]{0,3})MEDIA:[ \t]*"""
    r"""(?P<path>"[^"\n]+"|'[^'\n]+'|`[^`\n]+`|(?:~/|/)[^\s`"'<>]*)"""
)
_FENCE_RE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})")
_NEXT_WORD_RE = re.compile(r""" [^\s`"'<>]+""")
_WRAPPERS = "`\"'*_"
_TRAILING = ".,;:!?)]}" + _WRAPPERS
# A name with spaces written without quotes: this many more words are tried.
_MAX_NAME_WORDS = 8
# A name's extension, for a file that can't be looked for. One of digits alone
# is none: "v1.2", "3.5 MB".
_FILE_EXTENSION_RE = re.compile(r"\.(?=[0-9]*[A-Za-z])[A-Za-z0-9]{1,10}$")
# What ends a sentence or a part of one: the words after it are no file name.
_SENTENCE_ENDS = tuple(",.;:!?")
# What a line is once its tag is lifted out, when the tag was all it said.
_EMPTY_LINE = " \t-*•"
# Never offered, whoever asks: where credentials live (Hermes's own list for
# files its gateways may deliver, gateway/media_policy.py, is the model).
_DENIED_ROOTS = ("/etc", "/proc", "/sys", "/dev", "/root", "/boot", "/run", "/var/log", "/var/lib", "/var/run")
_DENIED_HOME_PARTS = frozenset({".ssh", ".aws", ".gnupg", ".kube", ".docker", ".config"})
_DENIED_HOME_FILES = frozenset({".netrc", ".git-credentials"})
_DENIED_HERMES_FILES = frozenset({".env", "auth.json", "config.yaml"})
SECRET_FILE = ".download-secret"
SECRET_BYTES = 32

_secrets: dict[Path, bytes] = {}
# One request at a time makes or loads the key: a second one waits for the
# key itself, and never reads the file while the first is making it.
_secret_lock = threading.Lock()


def _is_file(path: str) -> bool:
    try:
        return os.path.isfile(os.path.expanduser(path))
    except (OSError, ValueError):
        return False


def _unquoted_path(line: str, start: int, raw: str) -> tuple[str, int]:
    """(the path, where it ends in *line*) of a tag written without quotes:
    as written when that is a file; else without the punctuation the sentence
    put after it; else with the next words of the line, for a name that has
    spaces. A file that isn't there is named as written, less the punctuation.

    A mirror's reply names a file of its own machine, which can't be looked
    for from here (one at the same path on this disk is another file): there
    a name with no extension goes on to the next word that ends in one."""
    trimmed = raw.rstrip(_TRAILING)
    if current_agent().is_mirror:
        return _unquoted_path_by_syntax(line, start, raw, trimmed)
    for candidate in dict.fromkeys((raw, trimmed)):
        if _is_file(candidate):
            return candidate, start + len(candidate)
    extended, cursor = raw, start + len(raw)
    for _ in range(_MAX_NAME_WORDS):
        word = _NEXT_WORD_RE.match(line, cursor)
        if word is None or MEDIA_TAG in word.group(0):
            break
        extended += word.group(0)
        cursor = word.end()
        for candidate in dict.fromkeys((extended, extended.rstrip(_TRAILING))):
            if _is_file(candidate):
                return candidate, start + len(candidate)
    return trimmed, start + len(trimmed)


def _unquoted_path_by_syntax(line: str, start: int, raw: str, trimmed: str) -> tuple[str, int]:
    """_unquoted_path's answer from the text alone. A guess: a name with
    spaces and no extension is cut at its first one. A name goes on neither
    past a word that ends in a sentence's punctuation nor into a web address."""
    extended, cursor = raw, start + len(raw)
    for _ in range(_MAX_NAME_WORDS + 1):
        candidate = extended.rstrip(_TRAILING)
        if _FILE_EXTENSION_RE.search(candidate):
            return candidate, start + len(candidate)
        if extended.rstrip(")]}" + _WRAPPERS).endswith(_SENTENCE_ENDS):
            break
        word = _NEXT_WORD_RE.match(line, cursor)
        if word is None or MEDIA_TAG in word.group(0) or "://" in word.group(0):
            break
        extended += word.group(0)
        cursor = word.end()
    return trimmed, start + len(trimmed)


def _lift_tags(line: str) -> tuple[str, list[str]]:
    """(*line* without its MEDIA: tags, the paths they named)."""
    kept, paths = [], []
    while True:
        # What is left of the line each time: a tag glued to the one before
        # it (MEDIA:/a.pngMEDIA:/b.png) starts it.
        tag = _MEDIA_RE.search(line)
        if tag is None:
            break
        raw, end = tag.group("path"), tag.end()
        if raw[:1] in _WRAPPERS:
            candidate = raw[1:-1]
        else:
            glued = raw.find(MEDIA_TAG)
            candidate, end = _unquoted_path(line, tag.start("path"), raw[:glued] if glued > 0 else raw)
        path = os.path.expanduser(candidate.strip())
        if not os.path.isabs(path) or not os.path.basename(path):
            # MEDIA:"notes.txt", MEDIA:/ : no file on this machine is named.
            kept.append(line[:tag.end()])
            line = line[tag.end():]
            continue
        closers = 0
        while end < len(line) and closers < len(tag.group("open")) and line[end] in _WRAPPERS:
            end += 1
            closers += 1
        kept.append(line[:tag.start()])
        paths.append(path)
        line = line[end:]
    kept.append(line)
    return "".join(kept), paths


def extract_reply_files(text: str) -> tuple[str, list[str]]:
    """(a reply without its MEDIA: tags, the paths they named, each once).

    A tag is MEDIA: and an absolute (or ~/) path, bare or in quotes, as Hermes
    writes it. Text in a code block or a quote is shown as written: there a
    tag is being talked about, not used. Prose ("social media: X") is no tag."""
    if MEDIA_TAG not in (text or ""):
        return text, []
    lines, paths, fence = [], [], ""
    for line in text.split("\n"):
        marker = _FENCE_RE.match(line)
        if marker and not fence:
            fence = marker.group(1)[0]
        elif marker and marker.group(1)[0] == fence:
            fence = ""
        elif not fence and MEDIA_TAG in line and not line.lstrip().startswith(">"):
            line, found = _lift_tags(line)
            paths += found
            if found and not line.strip(_EMPTY_LINE):
                continue
        lines.append(line)
    return "\n".join(lines), list(dict.fromkeys(paths))


def _is_hermes_secret(root: Path, path: Path) -> bool:
    """Whether *path* is one of _DENIED_HERMES_FILES of the Hermes home
    *root* or of a profile in it. Compared as files, not by name: the home,
    a profile or the file itself may be a symlink to somewhere else."""
    folders = [root]
    with suppress(OSError):
        folders += (root / "profiles").iterdir()
    for folder in folders:
        for name in _DENIED_HERMES_FILES:
            with suppress(OSError):
                if os.path.samefile(folder / name, path):
                    return True
    return False


def _denied(path: Path) -> bool:
    """Whether *path* (resolved) is somewhere no download link is made for."""
    text = str(path)
    if any(text == root or text.startswith(f"{root}/") for root in _DENIED_ROOTS):
        return True
    home = Path.home().resolve()
    if path.is_relative_to(home):
        parts = path.relative_to(home).parts
        if parts and (parts[0] in _DENIED_HOME_PARTS or (len(parts) == 1 and parts[0] in _DENIED_HOME_FILES)):
            return True
    hermes_home = settings.hermes_home()
    roots = {home / ".hermes", hermes_home}
    # A home that is itself a profile (<base>/profiles/<name>): the base's own too.
    roots.update(folder.parent.parent for folder in (hermes_home, hermes_home.resolve())
                 if folder.parent.name == "profiles")
    if any(_is_hermes_secret(root, path) for root in roots):
        return True
    # The key, and a draft of it (_make_key) a crash left behind.
    return path.name.startswith(SECRET_FILE)


def _offered_file(path: str) -> tuple[Path, os.stat_result] | None:
    """(the real file, its stat) when *path* is a file a link may be made
    for: a regular file, wherever a symlink to it points, outside _denied."""
    try:
        real = Path(os.path.realpath(path))
        result = os.stat(real)
    except (OSError, ValueError):
        return None
    if not os.path.isabs(path) or not stat.S_ISREG(result.st_mode) or _denied(real):
        return None
    return real, result


def _whole_key(key: bytes | None) -> bytes | None:
    """*key* when it is all of a key, else None: with a key cut short (an
    empty file, at worst) anyone could sign a link."""
    return key if key is not None and len(key) == SECRET_BYTES else None


def _stored_key(path: Path) -> bytes | None:
    try:
        return _whole_key(path.read_bytes())
    except FileNotFoundError:
        return None


def _make_key(path: Path) -> bytes:
    """Make the key and put it at *path*, for this user alone. It is written
    and synced under a name of its own first, so the file at *path* is a
    whole key from the moment it is there, whatever interrupts this. A key
    another process put there meanwhile is the key; a file that is no key
    (an interrupted run of an older version left it empty) is replaced."""
    key = secrets.token_bytes(SECRET_BYTES)
    descriptor, draft = tempfile.mkstemp(prefix=f"{SECRET_FILE}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(key)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            # A link is refused where a file is: no key is written over.
            os.link(draft, path)
        except FileExistsError:
            theirs = _stored_key(path)
            if theirs is not None:
                return theirs
            os.replace(draft, path)
        return key
    finally:
        with suppress(OSError):
            os.unlink(draft)


def _secret() -> bytes:
    """The key download links are signed with: made once, kept in FILES_DIR
    for this user alone. Always a whole key: one that is not, on disk or
    remembered here, is never signed or checked with."""
    path = FILES_DIR / SECRET_FILE
    with _secret_lock:
        key = _whole_key(_secrets.get(path))
        if key is None:
            FILES_DIR.mkdir(parents=True, exist_ok=True)
            key = _stored_key(path) or _make_key(path)
            _secrets[path] = key
        return key


def _signature(path_bytes: bytes) -> str:
    return hmac.new(_secret(), path_bytes, hashlib.sha256).hexdigest()


# What a text signature's message starts with: a download link signs a path,
# which never holds a NUL, so neither kind of signature passes for the other.
TEXT_SIGNATURE_MARK = b"text\x00"
_HEX_SIGNATURE_RE = re.compile(r"[0-9a-f]{64}")


def sign_text(*parts: str) -> str:
    """An HMAC-SHA256 (hex) of *parts*, in order, with the download links'
    key: for a link the dashboard makes that no other page may make (the
    chat's autosend links, app/services/autosend.py). OSError when the key
    can't be read or made."""
    message = TEXT_SIGNATURE_MARK + json.dumps(list(parts)).encode("ascii")
    return hmac.new(_secret(), message, hashlib.sha256).hexdigest()


def verify_text(signature: str, *parts: str) -> bool:
    """Whether *signature* is sign_text(*parts)."""
    if not isinstance(signature, str) or not _HEX_SIGNATURE_RE.fullmatch(signature):
        return False
    return hmac.compare_digest(signature, sign_text(*parts))


def file_token(path: Path) -> str:
    """The token a download link names *path* by: the path, signed."""
    encoded = str(path).encode("utf-8", "surrogateescape")
    return f"{base64.urlsafe_b64encode(encoded).decode().rstrip('=')}.{_signature(encoded)}"


def agent_file(token: str) -> tuple[Path, os.stat_result] | None:
    """(the file, its stat) a download link's *token* names, when the link is
    one of ours and the file is still what a card may offer; else None."""
    encoded, _, signature = (token or "").partition(".")
    try:
        path_bytes = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
    except (ValueError, TypeError):
        return None
    if not path_bytes or not hmac.compare_digest(signature, _signature(path_bytes)):
        return None
    path = path_bytes.decode("utf-8", "surrogateescape")
    offered = _offered_file(path)
    # The link was made for the file itself: a symlink put in its place since
    # points somewhere no card was shown for.
    return offered if offered is not None and str(offered[0]) == path else None


def reply_files(paths: list[str]) -> list[dict]:
    """What a reply's cards show for the paths its tags named: a file with
    its size and link, or (gone, a folder, somewhere denied, no key to sign
    its link with) only its name.
    A mirror's reply names files on its agent's own machine: never a link,
    which would be to whatever file sits at the same path on this one."""
    agent = current_agent()
    if agent.is_mirror:
        return [
            {"name": os.path.basename(path), "available": False, "size_label": "", "href": "",
             "note": f"on {agent.place}, not available here"}
            for path in paths
        ]
    files = []
    for path in paths:
        offered = _offered_file(path)
        if offered is None:
            files.append({"name": os.path.basename(path), "available": False, "size_label": "", "href": ""})
            continue
        real, result = offered
        try:
            token = file_token(real)
        except OSError:
            # The signing key can't be read or made (_secret): the reply is
            # still shown, live and in the chat's history.
            files.append({"name": real.name, "available": False, "size_label": "", "href": "",
                          "note": "its download link couldn't be made"})
            continue
        files.append({
            "name": real.name, "available": True, "size_label": human_size(result.st_size),
            "href": f"/chat/files/agent/{token}",
        })
    return files


def _reply_files_html(files: list[dict]) -> str:
    """The cards, as HTML made here from escaped values only (it is added
    after the reply's Markdown was sanitised). Nothing fetches a file but its
    link: hx-boost is off, and chat.js clicks no [data-chat-file]."""
    rows = []
    for file in files:
        name = html_lib.escape(file["name"], quote=True)
        if file["available"]:
            rows.append(
                f'<div class="chat-file"><span class="chat-file-name" title="{name}">{name}</span>'
                f'<span class="chat-file-size">{html_lib.escape(file["size_label"])}</span>'
                f'<a class="copy-btn chat-file-download" href="{html_lib.escape(file["href"], quote=True)}"'
                f' download="{name}" hx-boost="false" data-chat-file>Download</a></div>'
            )
        else:
            rows.append(
                f'<div class="chat-file chat-file-missing"><span class="chat-file-name" title="{name}">{name}</span>'
                f'<span class="chat-file-size">{html_lib.escape(file.get("note") or "no longer available")}</span></div>'
            )
    label = "FILE" if len(files) == 1 else "FILES"
    return (
        f'<div class="reply-files" data-reply-files><div class="reply-files-heading">{label} FROM HERMES</div>'
        f'{"".join(rows)}</div>'
    )


def render_reply(text: str, render) -> str:
    """A reply of Hermes's as HTML (*render* is its Markdown renderer), with
    a card for each file it handed over in place of the tag that named it."""
    clean, paths = extract_reply_files(text)
    if not paths:
        return render(text)
    body = render(clean) if clean.strip() else ""
    return body + _reply_files_html(reply_files(paths))
