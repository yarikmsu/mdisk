"""Downloads from Mail.ru into out/, each one checked, and those Photos has after all removed again."""

import contextlib
import json
import os
import shutil
from pathlib import Path
from stat import S_ISREG
from typing import Collection, Iterable, Iterator

from mdisk.cloud import REMOTE, TINY, CloudError, CloudFile, MdiskError, mailru_hash, run_rclone
from ydisk.library import fingerprint_file
from ydisk.parallel import run_parallel
from ydisk.photos_cmd import MAY_BE_IN_PHOTOS, _import_may_have_run
from ydisk.space import SAFETY_MARGIN, disk_free, human
from ydisk.state import IMPORTING, Ledger

GROUP_FILES = 200
GROUP_BYTES = 10**9
WORKERS = 6
RECOVERY_PENDING = "recovery pending"
RECOVERY_DETAIL = "Photos may already have this file. Run ./mdisk fetch, then ./mdisk review to check."
DRIVE_DONE = ("copied", "exists")
DRIVE_RESTORE = "restore drive"
DRIVE_FALLBACK = "drive fallback"
DOWNLOAD_ERROR = "download: "


class NoRoom(MdiskError):
    pass


def local_copy(out: Path, f: CloudFile) -> Path:
    """In a folder of its own: two Cloud names can be one name on this Mac, whose disk ignores letter case
    and how й is spelled."""
    folder = f"{f.size}-{f.md5}" if f.size <= TINY else f.md5
    return out / "files" / folder / f.name


def staged_name(out: Path, f: CloudFile) -> str:
    return str(local_copy(out, f)).casefold()


def held_downloads(out: Path, files: Iterable[CloudFile], ledger: Ledger) -> set[str]:
    return {staged_name(out, f) for f in files if not ledger.done(f.key)}


def discard(out: Path, f: CloudFile, *, keep: Collection[str] = ()) -> None:
    """Removes this tool's own download."""
    if keep and staged_name(out, f) in keep:
        return
    path = local_copy(out, f)
    path.unlink(missing_ok=True)
    with contextlib.suppress(OSError):  # not there, or another Cloud file has the same content
        path.parent.rmdir()


def verified_copy(path: Path, f: CloudFile) -> bool:
    return path.is_file() and path.stat().st_size == f.size and mailru_hash(path) == f.md5


def is_good_download(out: Path, f: CloudFile) -> bool:
    return verified_copy(local_copy(out, f), f)


def is_downloaded(out: Path, f: CloudFile) -> bool:
    """By size only, which is quick: a file gets to its place here only after its checksum was right."""
    path = local_copy(out, f)
    return path.is_file() and path.stat().st_size == f.size


def _groups(files: Iterable[CloudFile]) -> Iterator[list[CloudFile]]:
    """Small enough to lose little when stopped, with no two files that this Mac would give one name."""
    group, names, size = [], set(), 0
    for f in files:
        name = f.local_path.casefold()
        if group and (len(group) >= GROUP_FILES or size + f.size > GROUP_BYTES or name in names):
            yield group
            group, names, size = [], set(), 0
        group.append(f)
        names.add(name)
        size += f.size
    if group:
        yield group


def _copy_group(out: Path, group: list[CloudFile], rclone) -> str:
    """Returns why rclone failed, if it did. Each file is judged on its own afterwards."""
    wanted = out / "wanted.txt"
    wanted.write_text("".join(f"{f.path}\n" for f in group), encoding="utf-8")
    try:
        rclone(["copy", REMOTE, str((out / "incoming").resolve()), "--files-from-raw", str(wanted.resolve()),
                "--no-traverse", "--transfers", str(WORKERS), "--retries", "2"])
    except CloudError as e:
        return str(e)
    return ""


def _accept(out: Path, f: CloudFile, trouble: str) -> str:
    """Moves a file that arrived whole to its place. Returns what is wrong with it otherwise."""
    arrived = out / "incoming" / f.path
    if not arrived.is_file():
        return f"not received: {trouble or 'Mail.ru no longer has it'}"
    if not verified_copy(arrived, f):
        arrived.unlink()
        return "its checksum differs from Mail.ru's"
    place = local_copy(out, f)
    place.parent.mkdir(parents=True, exist_ok=True)
    os.replace(arrived, place)
    return ""


def note(f: CloudFile, problem: str, ledger: Ledger) -> None:
    key = f.key
    status = ledger.status(key)
    detail = DOWNLOAD_ERROR + problem if problem else ""
    if status == DRIVE_RESTORE:
        destination, previous = drive_restore(key, ledger)
        if detail or previous.startswith(DOWNLOAD_ERROR):
            note_drive_restore(key, destination, ledger, detail)
    elif status == RECOVERY_PENDING:
        if detail or ledger.detail(key).startswith(DOWNLOAD_ERROR):
            ledger.record(key, RECOVERY_PENDING, detail or RECOVERY_DETAIL)
    elif drive_only(key, ledger):
        if detail or ledger.detail(key).startswith(DOWNLOAD_ERROR):
            ledger.record(key, DRIVE_FALLBACK, detail)
    else:
        traced = import_may_have_run(key, ledger)
        if detail:
            ledger.record(key, "failed", (MAY_BE_IN_PHOTOS if traced else "") + detail)
        elif status == "failed":
            if not traced:
                ledger.record(key, "downloaded")
            elif ledger.detail(key).startswith(MAY_BE_IN_PHOTOS + DOWNLOAD_ERROR):
                ledger.record(key, IMPORTING)


def download_failed(key: str, ledger: Ledger) -> bool:
    status = ledger.status(key)
    if status == DRIVE_RESTORE:
        return drive_restore(key, ledger)[1].startswith(DOWNLOAD_ERROR)
    return status == "failed" or (status in (RECOVERY_PENDING, DRIVE_FALLBACK)
                                  and ledger.detail(key).startswith(DOWNLOAD_ERROR))


def drive_only(key: str, ledger: Ledger) -> bool:
    return ledger.status(key) in (DRIVE_RESTORE, DRIVE_FALLBACK, "conflict", "excluded")


def import_may_have_run(key: str, ledger: Ledger) -> bool:
    return ledger.status(key) == RECOVERY_PENDING or _import_may_have_run(key, ledger)


def note_recovery(key: str, ledger: Ledger) -> None:
    detail = ledger.detail(key).removeprefix(MAY_BE_IN_PHOTOS)
    ledger.record(key, RECOVERY_PENDING, detail if detail.startswith(DOWNLOAD_ERROR) else RECOVERY_DETAIL)


def download(out: Path, files: list[CloudFile], ledger: Ledger, rclone=run_rclone, free=disk_free) -> None:
    missing = []
    for f, is_good in zip(files, run_parallel(lambda f: is_good_download(out, f), files, WORKERS), strict=True):
        if not is_good:
            missing.append(f)
        elif download_failed(f.key, ledger):
            note(f, "", ledger)
    left = len(missing)
    (out / "incoming").mkdir(parents=True, exist_ok=True)
    for group in _groups(missing):
        size = sum(f.size for f in group)
        if free(out)[1] - size < SAFETY_MARGIN:
            raise NoRoom(f"Not enough free disk space: the next {human(size)} would use the {human(SAFETY_MARGIN)} "
                         f"kept free. Free up space on this Mac, then run this again.")
        print(f"Downloading {len(group)} files ({human(size)}), {left} left", flush=True)
        trouble = _copy_group(out, group, rclone)
        problems = list(run_parallel(lambda f: _accept(out, f, trouble), group, WORKERS))
        for f, problem in zip(group, problems):
            note(f, problem, ledger)
        if trouble and len(group) > 1 and all(problems):  # e.g. no network: the next groups would fail too
            raise CloudError(f"Stopped, as nothing arrived. {trouble}")
        left -= len(group)
    shutil.rmtree(out / "incoming")


def settle_known(out: Path, files: list[CloudFile], fingerprints: dict[str, str], ledger: Ledger, *,
                 waiting: Iterable[CloudFile] = ()) -> int:
    """Files the library has, byte for byte, need no import. One that a stopped import brought there itself
    still has to go into its albums."""
    here = [f for f in files if is_downloaded(out, f)]
    settled = []
    for f, fingerprint in zip(here, run_parallel(lambda f: fingerprint_file(local_copy(out, f)), here, WORKERS)):
        if (uuid := fingerprints.get(fingerprint)) and is_good_download(out, f):
            ledger.record(f.key, "unfiled" if import_may_have_run(f.key, ledger) else "identical", uuid)
            settled.append(f)
    keep = held_downloads(out, waiting, ledger)
    for f in settled:
        discard(out, f, keep=keep)
    return len(settled)


def reopen_deleted(ledger: Ledger, library_uuids: set[str]) -> int:
    """A file was done because the library had it. With that item deleted it is open again. What this tool
    imported stays done: the owner deleted it on purpose."""
    gone = [key for key, uuid in ledger.details("identical").items() if uuid not in library_uuids]
    for key in gone:
        ledger.record(key, "gone", "the same file in Photos was deleted")
    return len(gone)


def drive_copy_present(f: CloudFile, root: Path, destination: str | Path) -> bool:
    """Check the file's metadata without downloading an iCloud placeholder."""
    path = Path(destination)
    if not path.is_relative_to(root) or ".." in path.parts:
        return False
    try:
        info = path.stat(follow_symlinks=False)
    except OSError:
        return False
    return S_ISREG(info.st_mode) and info.st_size == f.size


def drive_restore(key: str, ledger: Ledger) -> tuple[Path, str]:
    destination, problem = json.loads(ledger.detail(key))
    return Path(destination), problem


def note_drive_restore(key: str, destination: Path, ledger: Ledger, problem: str = "") -> None:
    ledger.record(key, DRIVE_RESTORE, json.dumps([str(destination), problem], ensure_ascii=False))


def reopen_missing_drive(files: Iterable[CloudFile], root: Path, ledger: Ledger) -> None:
    if root.is_dir():
        for f in files:
            if ledger.status(f.key) in DRIVE_DONE:
                destination = Path(ledger.detail(f.key))
                if not drive_copy_present(f, root, destination):
                    note_drive_restore(f.key, destination, ledger)
