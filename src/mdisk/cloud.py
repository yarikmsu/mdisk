"""Mail.ru Cloud: the list of its files, and the only two rclone commands this tool may run."""

import hashlib
import json
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable

from ydisk.inventory import YFile, kind_of, read_files_csv, write_files_csv

REMOTE = "mailru:"
CAMERA_FOLDER = "Camera Uploads"
FILES_CSV = "files.csv"
LIST_FLAGS = ("-R", "--files-only", "--hash", "--fast-list")
COPY_FLAGS = ("--no-traverse",)
COPY_OPTIONS = ("--files-from-raw", "--transfers", "--retries")  # each with a value
TINY = 20  # bytes: up to this size Mail.ru's checksum is the content itself


class MdiskError(Exception):
    """Something to tell the owner in one line, without a traceback."""


class CloudError(MdiskError):
    pass


@dataclass(frozen=True)
class CloudFile(YFile):
    """A file on Mail.ru. `md5` holds Mail.ru's own checksum; the field keeps the name ydisk's code reads."""

    @property
    def content(self) -> tuple[int, str]:
        return self.size, self.md5

    @property
    def key(self) -> str:
        """With the checksum: a file changed on Mail.ru is a new file, with nothing decided about it."""
        return f"{self.local_path}#{self.size}:{self.md5}"

    @property
    def name(self) -> str:
        return self.local_path.rsplit("/", 1)[-1]

    @property
    def in_camera_folder(self) -> bool:
        return self.local_path.split("/", 1)[0] == CAMERA_FOLDER

    @property
    def album(self) -> str | None:
        return album_for(self.local_path)


def album_for(path: str) -> str | None:
    folder, slash, _ = path.partition("/")
    return folder if slash and folder != CAMERA_FOLDER else None


def mailru_hash(path: Path) -> str:
    size = path.stat().st_size
    with path.open("rb") as f:
        if size <= TINY:
            return f.read().ljust(TINY, b"\0").hex()
        digest = hashlib.sha1(b"mrCloud")
        while piece := f.read(1 << 20):
            digest.update(piece)
    digest.update(str(size).encode())
    return digest.hexdigest()


def _is_allowed(args: list[str]) -> bool:
    """Listing, or copying from Mail.ru to a folder on this Mac. Nothing that could change the Cloud."""
    if args[:2] == ["lsjson", REMOTE]:
        return all(flag in LIST_FLAGS for flag in args[2:])
    if args[:2] != ["copy", REMOTE] or len(args) < 3 or not args[2].startswith("/"):
        return False
    rest = iter(args[3:])
    return all(arg in COPY_FLAGS or (arg in COPY_OPTIONS and next(rest, None) is not None) for arg in rest)


def _last_line(stderr: str) -> str:
    """rclone's own reason. Web addresses lose their query, which holds the account's access token."""
    lines = stderr.strip().splitlines() or ["no reason given"]
    return re.sub(r"\?[^\s\"']*", "", lines[-1])


def run_rclone(args: list[str], run=subprocess.run) -> str:
    if not _is_allowed(args):
        raise CloudError(f"Refused: rclone {' '.join(args[:1])} is not a command this tool may run.")
    try:
        done = run(["rclone", *args], capture_output=True, text=True)
    except FileNotFoundError:
        raise CloudError("rclone is not installed. Install it with: brew install rclone") from None
    if done.returncode != 0:
        raise CloudError(f"rclone {args[0]} failed: {_last_line(done.stderr)}")
    return done.stdout


def _capture(path: str, modified: str) -> datetime | None:
    """Naive UTC. In the camera folder Mail.ru's modified time is when the photo was taken; elsewhere it is
    more likely the upload. A few files have a time before digital photos, which means none was known."""
    when = datetime.fromisoformat(modified).astimezone(timezone.utc).replace(tzinfo=None, microsecond=0)
    return when if path.split("/", 1)[0] == CAMERA_FOLDER and when.year >= 2000 else None


def list_cloud(rclone: Callable[[list[str]], str] = run_rclone) -> list[CloudFile]:
    files = [CloudFile(area="mailru", path=row["Path"], size=row["Size"],
                       md5=(row.get("Hashes") or {}).get("mailru", "").lower(), kind=kind_of(row["Path"]),
                       capture=_capture(row["Path"], row["ModTime"]))
             for row in json.loads(rclone(["lsjson", REMOTE, *LIST_FLAGS]))]
    # One folder can hold a file twice, with й spelled in two ways: the same name and content, so one file
    return list({f.key: f for f in files}.values())


def save_list(out: Path, files: Iterable[CloudFile]) -> None:
    write_files_csv(out / FILES_CSV, files)


def load_list(out: Path) -> list[CloudFile]:
    if not (out / FILES_CSV).exists():
        raise CloudError("No list of Cloud files yet. Run ./mdisk list first.")
    return [CloudFile(f.area, f.path, f.size, f.md5, f.kind, f.capture) for f in read_files_csv(out / FILES_CSV)]
