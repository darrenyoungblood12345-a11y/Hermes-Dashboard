"""The room on the dashboard's disk, shared by what writes a lot to it: chat
uploads (chat_files), mirror pulls (agent_sync) and profile exports
(hermes_side_commands). Each measures the disk of the folder it writes into,
and only what is written to that disk counts there (same_disk): room held on
one disk is none of another's.

Hermes's state.db and the dashboard's own store are on that disk too, so
MIN_FREE_BYTES stays free whatever is written. The room is given out one
writer at a time, under space_lock, by what is free at that moment: a writer
measures and writes under the lock, so two (two uploads, two mirrors, or one
of each) can never each write into the room the other saw. An export can't
write under it (Hermes copies the profile and packs its archive, for
minutes, both in the export's folder), so the room it was let in by is held
for it (hold) until it is measured again, and every writer's room_for leaves
that room alone. Its folder is measured against that room while it runs
(over_hold), and an export that writes more is stopped: the room held is
all the room it gets. The temporary copy a mirror of a local folder starts
with is made by another program too, and held for the same way (agent_sync).
The dashboard is one process; its handlers and pulls
use threads.
"""
import os
import shutil
import threading
from pathlib import Path

MIN_FREE_BYTES = 1024 ** 3
# Two folders whose disks have the same room left, to this much, share it.
SAME_ROOM_BYTES = 8 * 1024 ** 2

# Held while the room is measured and the bytes it was measured for are
# written (and flushed: what sits in a buffer isn't on the disk yet).
# Nothing waits for the dashboard's store under it: a Board write takes it
# inside its store transaction (board._require_room).
space_lock = threading.Lock()

# The room held for a writer that writes outside space_lock: the bytes it
# was let in for, by the folder it writes them into. Changed under space_lock.
_held: dict[Path, int] = {}


def hold(folder: Path, size: int) -> None:
    """Hold *size* bytes for what is about to be written into *folder*, until
    release(folder): room_for counts them as taken. Call it under space_lock,
    with the room_for that let the writer in."""
    _held[folder] = size


def release(folder: Path) -> None:
    """Let go of the room held for *folder*, if any. Call it under space_lock."""
    _held.pop(folder, None)


def _bytes_in(folder: Path) -> int:
    """What the files under *folder* hold, through no link inside it. What
    goes, or can't be read, meanwhile counts for nothing."""
    total = 0
    for root, _, names in os.walk(folder):
        for name in names:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                continue
    return total


def over_hold(folder: Path) -> int | None:
    """What *folder* holds, when that is more than the room held for it
    (hold): a writer let in for that room has taken room nobody gave it.
    None while it holds no more (as much is not more), or nothing is held
    for it. The folder is walked before space_lock is taken, and the lock is
    held only to read the hold: uploads and Board writes don't wait for the
    walk of a big folder."""
    written = _bytes_in(folder)
    with space_lock:
        held = _held.get(folder)
    return written if held is not None and written > held else None


def _there(path) -> Path:
    """*path*, or the nearest folder over it that is there: the disk it will
    be on once it is made."""
    path = Path(path).absolute()
    return next((place for place in (path, *path.parents) if place.exists()), path)


def _device(path: Path) -> int:
    return os.stat(path).st_dev


def same_disk(one, other) -> bool:
    """Whether what is written to the one takes room from the other. Volumes
    with device numbers of their own can share one disk's room (APFS, btrfs,
    ZFS): all of them then have the same bytes free. Two disks that happen to
    are taken for one, and so is what can't be read: room too many is left
    alone then, never too little."""
    one, other = _there(one), _there(other)
    try:
        return _device(one) == _device(other) or abs(
            shutil.disk_usage(one).free - shutil.disk_usage(other).free) <= SAME_ROOM_BYTES
    except OSError:
        return True


def _held_bytes(path) -> int:
    """What the holds may still write to the disk *path* is on: each one's
    bytes, less what is in its folder already (the disk's free room shows
    those)."""
    return sum(max(0, size - _bytes_in(folder)) for folder, size in _held.items() if same_disk(folder, path))


def spare(path, promised: int = 0, floor: int = MIN_FREE_BYTES) -> int:
    """The bytes that may still be written to the disk *path* is on, leaving
    *floor* free over *promised* (bytes of that disk already given to writers
    that have yet to write them: the unfinished uploads) and over the room
    held there for a writer still writing (hold). Below 0 when less than that
    is free. Call it under space_lock, with the write or the hold it is for."""
    # The holds first, then the disk: what an export writes in between is
    # counted twice, never missed.
    held = _held_bytes(path)
    return shutil.disk_usage(path).free - promised - held - floor


def room_for(path, size: int, promised: int = 0) -> bool:
    """Whether *size* more bytes fit on that disk (spare). Call it under
    space_lock, with the write it is for."""
    return spare(path, promised) >= size
