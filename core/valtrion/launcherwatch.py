"""Notice on Windows that the process that started a `unity run` is gone (#183).

On POSIX a launcher that stops a run sends a signal, and a launcher that disappears closes the run's terminal (SIGHUP). A Windows
launcher is often stopped with `TerminateProcess`, which delivers nothing to the processes it started: the run goes on without anyone to
read its result, with Unity and its leases, until Unity ends by itself or `--timeout-sec` expires.

The launcher is the first ancestor that is not part of how Valtrion itself was started: a pipx console script is `valtrion.exe`, which
starts a `python.exe`, which may start the real one. The run keeps a handle to that process (a handle keeps the identity of a process;
a process id can be reused) and polls it. When it has ended the run is interrupted like by Ctrl+C: Unity and its process tree are
stopped and the leases are given back. The check is Windows only and is switched off with `--no-watch-launcher`, for a run that is
meant to outlive the shell that started it (`start /b`, a scheduled task).
"""

from __future__ import annotations

import os
import threading
from typing import Callable, Mapping

#: Image names of the processes that start Valtrion's own interpreter; the launcher is the first ancestor that is not one of them.
SHIMS = frozenset({"valtrion.exe", "python.exe", "pythonw.exe", "py.exe"})
POLL_SEC = 1.0

#: pid -> (parent pid, image name in lower case)
Snapshot = Mapping[int, tuple[int, str]]


def find_launcher(snapshot: Snapshot, pid: int, shims: frozenset[str] | set[str] = SHIMS) -> int | None:
    """The process id of the launcher of `pid`, or None (no parent is known, or every ancestor is a shim)."""
    seen = {pid}
    entry = snapshot.get(pid)
    while entry is not None:
        parent = entry[0]
        if parent in seen or parent not in snapshot:
            return None
        seen.add(parent)
        if snapshot[parent][1] not in shims:
            return parent
        entry = snapshot[parent]
    return None


def snapshot_windows() -> Snapshot:  # pragma: no cover - needs Windows (exercised by a test that skips elsewhere)
    """Every process of the machine with its parent and image name (Toolhelp snapshot)."""
    import ctypes
    from ctypes import wintypes

    class ProcessEntry(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_void_p), ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD),
                    ("szExeFile", ctypes.c_wchar * 260)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessEntry)]
    kernel.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessEntry)]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if handle in (None, wintypes.HANDLE(-1).value):
        return {}
    result: dict[int, tuple[int, str]] = {}
    try:
        entry = ProcessEntry()
        entry.dwSize = ctypes.sizeof(ProcessEntry)
        more = kernel.Process32FirstW(handle, ctypes.byref(entry))
        while more:
            result[int(entry.th32ProcessID)] = (int(entry.th32ParentProcessID), entry.szExeFile.lower())
            more = kernel.Process32NextW(handle, ctypes.byref(entry))
    finally:
        kernel.CloseHandle(handle)
    return result


class ProcessHandle:  # pragma: no cover - needs Windows
    """A handle to a process: `ended()` is true once the process has exited, whatever happened to its id since."""

    def __init__(self, pid: int) -> None:
        import ctypes
        from ctypes import wintypes

        self._kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self._kernel.OpenProcess.restype = wintypes.HANDLE
        self._kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self._kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        self._kernel.WaitForSingleObject.restype = wintypes.DWORD
        self._kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        self._handle = self._kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not self._handle:
            raise OSError(f"process {pid} cannot be opened")

    def ended(self) -> bool:
        return self._kernel.WaitForSingleObject(self._handle, 0) == 0  # WAIT_OBJECT_0

    def close(self) -> None:
        if self._handle:
            self._kernel.CloseHandle(self._handle)
            self._handle = None


def watch(stop: threading.Event, ended: Callable[[str], None], note: Callable[[str], None] | None = None, pid: int | None = None,
          snapshot: Callable[[], Snapshot] | None = None, opener: Callable[[int], object] | None = None,
          poll_sec: float = POLL_SEC, shims: frozenset[str] | set[str] = SHIMS) -> bool:
    """Look for the launcher of this process and, when there is one, wait until it ends or `stop` is set; then call `ended(text)` with
    the sentence that says what happened. `snapshot` and `opener` are replaced in tests. Returns False when no launcher can be watched
    (nothing then happens), True when it ran to the end of the launcher or `stop`."""
    own = os.getpid() if pid is None else pid
    take = snapshot or snapshot_windows
    try:
        processes = take()
        launcher = find_launcher(processes, own, shims)
        if launcher is None:
            return False
        handle = (opener or ProcessHandle)(launcher)
    except OSError:
        return False
    name = processes[launcher][1]
    try:
        if note is not None:
            note(f"note: this run stops when its launcher ({name}, process {launcher}) ends; --no-watch-launcher turns that off")
        while not stop.wait(poll_sec):
            if handle.ended():  # type: ignore[attr-defined]
                ended(f"the launcher of this run ({name}, process {launcher}) has ended")
                return True
        return True
    finally:
        close = getattr(handle, "close", None)
        if close is not None:
            close()
