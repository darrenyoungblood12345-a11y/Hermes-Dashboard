"""Tiny in-memory caches: TTL-based and file-mtime-based invalidation.

Every key starts with the agent being read (agent_context.cache_scope()), so
what one Hermes agent's home holds is never served as another's.
"""
import contextvars
import copy
import logging
import threading
import time
from functools import wraps
from pathlib import Path
from typing import Callable

from app.agent_context import cache_scope

logger = logging.getLogger(__name__)

# One per cached function: drops what it holds for one agent.
_scope_droppers: list[Callable[[str], None]] = []


def _key(args: tuple, kwargs: dict) -> tuple:
    return (cache_scope(), args, tuple(sorted(kwargs.items())))


def drop_scope(scope: str) -> None:
    """Forget everything cached for one agent (a mirror, once a new copy of
    its home is in place). A result already being computed may still land."""
    for drop in _scope_droppers:
        drop(scope)


def _drops(*stores) -> Callable[[str], None]:
    def drop(scope: str) -> None:
        for store in stores:
            for key in [key for key in list(store) if key[0] == scope]:
                # A set or a dict: both take discard-like removal this way.
                store.discard(key) if isinstance(store, set) else store.pop(key, None)
    return drop


def ttl_cache(seconds: float, none_seconds: float | None = None):
    """Cache a function's result per-args for `seconds`. With `none_seconds`,
    a None result (a failed fetch) is kept only that long, so one failure
    doesn't blank the data for the whole TTL."""
    none_ttl = seconds if none_seconds is None else none_seconds

    def decorator(fn):
        store: dict[tuple, tuple[float, object]] = {}

        @wraps(fn)
        def wrapper(*args, **kwargs):
            key = _key(args, kwargs)
            hit = store.get(key)
            if hit and time.monotonic() - hit[0] < (none_ttl if hit[1] is None else seconds):
                return hit[1]
            result = fn(*args, **kwargs)
            store[key] = (time.monotonic(), result)
            return result

        wrapper.cache_clear = store.clear
        _scope_droppers.append(_drops(store))
        return wrapper
    return decorator


def swr_cache(fresh: float, max_stale: float, error_seconds: float = 0, max_age: float | None = None):
    """Cache a function's result per-args, stale-while-revalidate style.

    A result younger than `fresh` seconds is returned as is. An older one is
    still returned at once, however old, while a background thread recomputes
    it, so callers only wait on `fn` when nothing is cached yet: a result that
    sat unused through a quiet spell is as good as one that a poll keeps
    refreshing. A failed background refresh keeps the old result; once that
    is older than `max_stale`, the next call runs `fn` itself and sees the
    error, until a call succeeds again.
    With `max_age`, no result older than that is served, refreshing or not:
    the call runs `fn` itself, as with nothing cached. For data nothing polls,
    whose page would otherwise show what it got days ago and keep it.
    With `error_seconds`, a call that fails is the answer for that long: the
    calls that would run `fn` themselves (nothing usable cached) re-raise its
    error at once instead of each waiting on a slow or refused upstream. Each
    gets its own copy of the error (one that won't copy isn't kept).
    `cache_clear()` also discards results of calls already in flight, so a
    refresh that started before a change can't put pre-change data back.
    """
    def decorator(fn):
        store: dict[tuple, tuple[float, object]] = {}
        refreshing: set[tuple] = set()
        failing: set[tuple] = set()  # keys whose last refresh raised
        errors: dict[tuple, tuple[float, Exception]] = {}  # for error_seconds
        lock = threading.Lock()
        generation = [0]

        def compute_and_store(key, args, kwargs):
            started_in = generation[0]
            try:
                result = fn(*args, **kwargs)
            except Exception as exc:
                if error_seconds:
                    # A copy, which has no traceback: the error itself would
                    # keep fn's frames (the token in its locals) alive, and
                    # re-raising one object adds every caller's frames to it.
                    try:
                        kept = copy.copy(exc)
                    except Exception:  # one that won't copy just isn't kept
                        kept = None
                    with lock:
                        if kept is not None and generation[0] == started_in:
                            errors[key] = (time.monotonic(), kept)
                raise
            with lock:
                if generation[0] == started_in:
                    store[key] = (time.monotonic(), result)
                    failing.discard(key)
                    errors.pop(key, None)
            return result

        def refresh(key, args, kwargs):
            try:
                compute_and_store(key, args, kwargs)
            except Exception:
                # Keep serving the old result until it is too stale, but leave a
                # record of why it is not being refreshed.
                with lock:
                    failing.add(key)
                logger.warning(
                    "Background refresh of %s.%s failed",
                    fn.__module__, fn.__qualname__, exc_info=True,
                )
            finally:
                with lock:
                    refreshing.discard(key)

        @wraps(fn)
        def wrapper(*args, **kwargs):
            key = _key(args, kwargs)
            with lock:
                hit = store.get(key)
                age = time.monotonic() - hit[0] if hit else None
                if hit and age < fresh:
                    return hit[1]
                if hit and (max_age is None or age < max_age) and (age < max_stale or key not in failing):
                    if key not in refreshing:
                        refreshing.add(key)
                        # A new thread starts with no context of its own: run
                        # the refresh in this call's, or a mirror's key would
                        # be refilled with the local agent's data.
                        threading.Thread(
                            target=contextvars.copy_context().run, args=(refresh, key, args, kwargs),
                            name=f"swr-refresh:{fn.__name__}", daemon=True,
                        ).start()
                    return hit[1]
                failed = errors.get(key)
                if failed and time.monotonic() - failed[0] < error_seconds:
                    raise copy.copy(failed[1])
            return compute_and_store(key, args, kwargs)

        def cache_clear():
            with lock:
                generation[0] += 1
                store.clear()
                failing.clear()
                errors.clear()

        def drop(scope: str) -> None:
            with lock:
                _drops(store, failing, errors)(scope)

        wrapper.cache_clear = cache_clear
        _scope_droppers.append(drop)
        return wrapper
    return decorator


def mtime_cache(path_fn: Callable[[], Path | list[Path]]):
    """Cache a function's result until the watched path(s) mtime changes."""
    def decorator(fn):
        store: dict[tuple, tuple[float, object]] = {}

        def current_mtime() -> float:
            paths = path_fn()
            if isinstance(paths, Path):
                paths = [paths]
            return max((p.stat().st_mtime for p in paths if p.exists()), default=0.0)

        @wraps(fn)
        def wrapper(*args, **kwargs):
            key = _key(args, kwargs)
            mtime = current_mtime()
            hit = store.get(key)
            if hit and hit[0] == mtime:
                return hit[1]
            result = fn(*args, **kwargs)
            store[key] = (mtime, result)
            return result

        wrapper.cache_clear = store.clear
        _scope_droppers.append(_drops(store))
        return wrapper
    return decorator
