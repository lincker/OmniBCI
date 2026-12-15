"""Shared filesystem locking, atomic writes, and strict JSON parsing."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
import errno
import json
import os
from pathlib import Path
import tempfile
import time
from typing import Iterable

from omnibci.application.configuration.definitions import MODULES


_WORKER_EXIT_GRACE_S = 3.0


class ControllerOwnershipError(RuntimeError):
    """A controller or managed worker still owns a requested root."""


@contextmanager
def _root_locks(roots: Iterable[Path], name: str, conflict: str, *, deadline: float | None = None):
    ordered_roots = sorted({Path(root).resolve() for root in roots if root is not None}, key=str)
    if deadline is None:
        deadline = time.monotonic()  # A new owner must acquire its own locks immediately.
    with ExitStack() as stack:
        for root in ordered_roots:
            path = root / "locks" / f"{name}.lock"
            try:
                stack.enter_context(file_lock(path, deadline=deadline, timeout_message=f"{conflict} {root}"))
            except TimeoutError as exc:
                raise ControllerOwnershipError(str(exc)) from exc
        yield


def worker_root_locks(roots: Iterable[Path], module: str, *, deadline: float | None = None):
    """Hold this module's locks until its device and plugin cleanup has returned."""
    if module not in MODULES:
        raise ValueError(f"Unknown worker module: {module}")
    return _root_locks(roots, f"worker-{module}", f"A managed {module} worker still owns", deadline=deadline)


def acquire_controller_locks(roots: Iterable[Path]) -> ExitStack:
    """Exclude other controllers and check for surviving workers before takeover."""
    roots = tuple(roots)
    with ExitStack() as owned:
        owned.enter_context(_root_locks(roots, "controller", "Another OmniBCI server already owns"))
        deadline = time.monotonic() + _WORKER_EXIT_GRACE_S
        for module in MODULES:
            with worker_root_locks(roots, module, deadline=deadline):
                pass
        return owned.pop_all()


@contextmanager
def file_lock(
    path: Path,
    *,
    timeout_s: float | None = 5.0,
    deadline: float | None = None,
    timeout_message: str = "Timed out waiting for the file lock",
):
    """Serialize cooperating writers. A shared monotonic deadline takes precedence over timeout_s."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.parent.is_symlink() or path.is_symlink():
        raise OSError("Lock path must not contain symlinks")
    with path.open("a+b") as stream:
        if os.name == "nt":
            import msvcrt

            locking = getattr(msvcrt, "locking")
            lk_lock = getattr(msvcrt, "LK_LOCK")
            lk_nblck = getattr(msvcrt, "LK_NBLCK")
            lk_unlck = getattr(msvcrt, "LK_UNLCK")

            stream.seek(0, os.SEEK_END)
            if stream.tell() == 0:
                stream.write(b"\0")
                stream.flush()

            def acquire(*, blocking: bool) -> None:
                stream.seek(0)
                mode = lk_lock if blocking else lk_nblck
                locking(stream.fileno(), mode, 1)

            def release() -> None:
                stream.seek(0)
                locking(stream.fileno(), lk_unlck, 1)
        else:
            import fcntl

            flock = getattr(fcntl, "flock")
            lock_ex = getattr(fcntl, "LOCK_EX")
            lock_nb = getattr(fcntl, "LOCK_NB")
            lock_un = getattr(fcntl, "LOCK_UN")

            def acquire(*, blocking: bool) -> None:
                flags = lock_ex if blocking else (lock_ex | lock_nb)
                flock(stream.fileno(), flags)

            def release() -> None:
                flock(stream.fileno(), lock_un)

        if deadline is None and timeout_s is not None:
            deadline = time.monotonic() + timeout_s
        if deadline is None:
            acquire(blocking=True)
        else:
            while True:
                try:
                    acquire(blocking=False)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                        raise
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError(timeout_message) from exc
                    time.sleep(min(0.01, remaining))
        try:
            yield
        finally:
            release()


def atomic_write(path: Path, content: str, *, prefix: str | None = None) -> None:
    """Replace *path* atomically using fsync and os.replace."""
    temporary = None
    temp_prefix = prefix if prefix is not None else f".{path.name}."
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="", dir=path.parent,
            prefix=temp_prefix, delete=False,
        ) as stream:
            temporary = Path(stream.name)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def strict_json_loads(
    raw: str | bytes,
    *,
    error_cls: type[Exception] = ValueError,
    reject_non_finite: bool = False,
):
    """Parse JSON while rejecting duplicate object keys and optional NaN/Inf."""
    def unique_object(pairs: list[tuple[str, object]]) -> dict:
        result = {}
        for key, value in pairs:
            if key in result:
                raise error_cls(f"Duplicate JSON key: {key}")
            result[key] = value
        return result

    def reject_constant(value: str):
        raise error_cls(f"Non-finite JSON value is forbidden: {value}")

    try:
        if reject_non_finite:
            return json.loads(raw, object_pairs_hook=unique_object, parse_constant=reject_constant)
        return json.loads(raw, object_pairs_hook=unique_object)
    except error_cls:
        raise
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise error_cls(str(exc)) from exc
