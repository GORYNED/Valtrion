"""`subprocess.run` with a timeout that holds.

`subprocess.run` alone does not keep it: after the timeout it kills the child and then waits for it without a limit, and on macOS a
process in uninterruptible sleep (state U, seen on an overloaded machine) does not die until the kernel lets it go. The caller then
hangs with it: a finished test run gave no result for more than 20 minutes.

Here the wait after the kill is limited too. A child that is still there is left behind (it has been killed, so it does nothing more
once the kernel releases it, and is reaped by a later call), and the caller gets `TimeoutExpired`. While one is left behind, the same
command in the same folder is not started again for `RETRY_SEC`, so stuck processes do not pile up.
"""

from __future__ import annotations

import os
import subprocess
import threading
import time
from typing import Sequence

#: Time for a killed child to end before it is left behind.
GRACE_SEC = 2.0
#: How long a command with a left-behind child is answered with `TimeoutExpired` at once before it is tried again.
RETRY_SEC = 60.0

_stuck: dict[tuple[str, ...], list[tuple[float, subprocess.Popen]]] = {}
_lock = threading.Lock()


def run(argv: Sequence[str], *, timeout: float, input=None, capture_output: bool = False, check: bool = False,
        **options) -> subprocess.CompletedProcess:
    """Like `subprocess.run`, and raises `TimeoutExpired` at most about `GRACE_SEC` after the timeout."""
    key = (str(options.get("cwd") or ""), *map(str, argv))
    with _lock:
        left = [(since, child) for since, child in _stuck.pop(key, []) if child.poll() is None]
        if left:
            _stuck[key] = left
    if left and time.monotonic() - left[-1][0] < RETRY_SEC:
        raise subprocess.TimeoutExpired(list(argv), timeout)
    if capture_output:
        options["stdout"] = options["stderr"] = subprocess.PIPE
    if input is not None:
        options["stdin"] = subprocess.PIPE
    process = subprocess.Popen(argv, **options)
    try:
        output, errors = process.communicate(input, timeout=timeout)
    except subprocess.TimeoutExpired as expired:
        output, errors = _end(key, process) or (expired.stdout, expired.stderr)
        raise subprocess.TimeoutExpired(list(argv), timeout, output, errors) from None
    except BaseException:
        _end(key, process)  # an interrupt: the child goes with the call
        raise
    if check and process.returncode:
        raise subprocess.CalledProcessError(process.returncode, list(argv), output, errors)
    return subprocess.CompletedProcess(list(argv), process.returncode, output, errors)


def _end(key: tuple[str, ...], process: subprocess.Popen):
    """Kill the child and collect its output. None when it did not end within `GRACE_SEC` and was left behind."""
    process.kill()
    try:
        return process.communicate(timeout=GRACE_SEC)
    except (subprocess.TimeoutExpired, OSError, ValueError):
        for pipe in (process.stdin, process.stdout, process.stderr):
            # On Windows a thread of `communicate` may still be reading the pipe, and closing it would wait for that read: the thread
            # keeps it.
            if pipe is not None and os.name != "nt":
                try:
                    pipe.close()
                except OSError:
                    pass
        if process.poll() is None:
            with _lock:
                _stuck.setdefault(key, []).append((time.monotonic(), process))
        return None
