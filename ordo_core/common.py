"""Shared helpers: localized errors, safe course paths, atomic writes, and lock files."""

import contextlib
import datetime
import json
import os
import stat
import tempfile
import time
from contextvars import ContextVar
from pathlib import Path

# Message language of the current command; cli sets it from --ui-lang or course.json.
ui_language = ContextVar("ui_language", default="en")


def localized(turkish, english):
    """Return the Turkish or English text, depending on the current message language."""
    return english if ui_language.get() == "en" else turkish


class Error(ValueError):
    """Ordo error that names the JSON field or file it refers to.

    A message written as "Turkish / English" keeps only the part in the current message language.
    """

    def __init__(self, path, message):
        if " / " in message:
            message = localized(*message.split(" / ", 1))
        self.path = str(path)
        self.message = message
        super().__init__(message)


def now():
    """Return the local time as an ISO 8601 string with seconds and the UTC offset."""
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def safe(root, relative):
    """Join a course-relative path to root, refusing any path that could leave the course.

    Rejects absolute paths, "..", colons (drive letters and alternate data streams), Windows
    reserved names, names ending in a dot or space, and any existing part of the path that is a
    symbolic link or junction. The returned path may not exist yet.
    """
    root = Path(root)
    rel = Path(relative)
    if rel.is_absolute() or rel.drive or rel.root or ".." in rel.parts:
        raise Error(relative, "Ders kökü dışında yol / path outside course")

    # Check root itself ("") and then each part as the path grows.
    path = root
    for part in ("", *rel.parts):
        if ":" in part or (
            os.name == "nt" and (part.endswith((".", " ")) or Path(part).is_reserved())
        ):
            raise Error(relative, "Geçersiz yol / invalid path")
        path = path / part
        try:
            info = path.lstat()
        except FileNotFoundError:
            # A part that does not exist yet cannot be a link.
            continue
        if (
            stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise Error(relative, "Sembolik bağ veya junction / linked path")
    return path


def read_json(path):
    """Read a UTF-8 JSON file; a byte order mark is accepted.

    Raises:
        Error: The file is not valid UTF-8 JSON. FileNotFoundError is not caught.
    """
    try:
        with Path(path).open(encoding="utf-8-sig") as stream:
            return json.load(stream)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise Error(path, f"Geçersiz JSON / invalid JSON: {exc}") from exc


def atomic_write(path, data):
    """Write bytes so that readers see either the old file or the complete new one.

    The data goes to a temporary file in the same folder, is flushed to disk, and then replaces the
    target.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
    try:
        with tmp.open("wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())

        # On Windows, replacing a file that another process has open raises
        # PermissionError, so retry a few times before giving up.
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.04)
    finally:
        tmp.unlink(missing_ok=True)


def write_json(path, value):
    """Write a value as indented UTF-8 JSON, atomically."""
    atomic_write(path, (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode())


def alive(pid):
    """Return whether the process that holds a lock may still be running.

    An invalid PID counts as running, so a malformed lock file is never removed.
    """
    if type(pid) is not int or pid <= 0:
        return True

    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        api = ctypes.WinDLL("kernel32", use_last_error=True)
        api.OpenProcess.restype = wintypes.HANDLE
        # 0x1000 is PROCESS_QUERY_LIMITED_INFORMATION. Error 87 (invalid parameter) means
        # that no process has this PID; other errors leave the process possibly running.
        handle = api.OpenProcess(0x1000, False, pid)
        if not handle:
            return ctypes.get_last_error() != 87
        try:
            code = wintypes.DWORD()
            # Exit code 259 is STILL_ACTIVE.
            return (
                not api.GetExitCodeProcess(wintypes.HANDLE(handle), ctypes.byref(code))
                or code.value == 259
            )
        finally:
            api.CloseHandle(wintypes.HANDLE(handle))

    # Signal 0 only checks that the process exists. PermissionError means that it exists
    # but belongs to another user.
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def _reap(root, path, holder):
    """Serialize recovery so concurrent contenders cannot unlink a replacement lock."""
    guard = safe(root, ".ordo/recovery.guard")
    guard.parent.mkdir(parents=True, exist_ok=True)
    with guard.open("a+b") as stream:
        if os.name == "nt":
            import msvcrt

            stream.seek(0)
            try:
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                return False
        else:
            import fcntl

            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
        # Closing this descriptor releases its OS lock, including after process exit.
        if read_json(path) != holder:
            return False
        path.unlink()
        return True


@contextlib.contextmanager
def lock(root, relative, command, warnings):
    """Hold a lock file for the duration of a with block.

    The lock file is created exclusively and records the owner's PID, command, and start time. A
    lock left by a process that is no longer running is removed with a warning. If the lock is still
    busy after 10 attempts (about half a second), Error is raised.
    """
    path = safe(root, relative)
    path.parent.mkdir(parents=True, exist_ok=True)

    # Create the lock file exclusively. If it exists, remove it when its owner has exited;
    # otherwise wait and try again.
    holder = {}
    for _ in range(10):
        try:
            stream = path.open("x", encoding="utf-8")
        except FileExistsError:
            try:
                holder = read_json(path)
                if (
                    isinstance(holder, dict)
                    and not alive(holder.get("pid"))
                    and _reap(root, path, holder)
                ):
                    warnings.append(
                        f"{localized('Bayat kilit kaldırıldı', 'Stale lock removed')}: {holder}"
                    )
                    continue
            except (Error, FileNotFoundError):
                # The lock file is being written or was just removed; try again.
                pass
            time.sleep(0.05)
        else:
            break
    else:
        raise Error(relative, f"{localized('Kilit kullanımda', 'Lock busy')}: {holder}")

    try:
        with stream:
            json.dump(dict(pid=os.getpid(), command=command, started=now()), stream)
            stream.flush()
            os.fsync(stream.fileno())
        yield
    finally:
        path.unlink(missing_ok=True)
