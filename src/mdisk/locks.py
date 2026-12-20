"""Keeps two runs of mdisk from working on the same files at once. The locks end with the process."""

import fcntl
from contextlib import contextmanager
from pathlib import Path

from mdisk.cloud import MdiskError


@contextmanager
def one_at_a_time(out: Path):
    """For a whole command: two imports at once would bring every photo twice."""
    out.mkdir(parents=True, exist_ok=True)
    with (out / "command.lock").open("a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise MdiskError("Another ./mdisk command is still running. Wait until it is done, or stop it.") from None
        yield


@contextmanager
def short_wait(path: Path):
    """For reading a file, changing it and writing it back."""
    with path.open("a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield
