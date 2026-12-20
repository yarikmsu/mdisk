"""What became of each file, and whether this Mac is ready."""

import shutil
from collections import defaultdict
from pathlib import Path
from typing import Iterator

from mdisk import cloud
from mdisk.cloud import CloudError, CloudFile
from mdisk.decisions import choices, valid_decisions
from mdisk.fetch import (DRIVE_DONE, DRIVE_FALLBACK, DRIVE_RESTORE, RECOVERY_PENDING, drive_copy_present, drive_restore,
                         is_downloaded)
from mdisk.photos import PhotoItem
from mdisk.rules import Plan, recheck_copies, recorded_imports
from mdisk.tables import write_table
from ydisk import library, paths
from ydisk.drive_cmd import _package_of, upload_problem
from ydisk.space import SAFETY_MARGIN, human
from ydisk.state import Ledger

LEFT_CSV = "left.csv"
FINISHED = ("already there", "copy in the Cloud", "imported", "in iCloud Drive")
DONE = {"imported": "imported", "identical": "already there", "copied": "in iCloud Drive", "exists": "in iCloud Drive",
        "conflict": "conflict", "excluded": "not for iCloud", "unfiled": "to import", "importing": "to import"}
BY_PLAN = {"copy": "copy in the Cloud"}
TROUBLE = {"failed": "failed", "dateless": "no date", "unplayable": "not playable",
           RECOVERY_PENDING: "interrupted import", DRIVE_FALLBACK: "for iCloud Drive"}
PHOTO_GONE = "photo deleted"
PHOTO_NOT_UPLOADED = "iCloud Photos upload unfinished"
DRIVE_MISSING = "iCloud Drive copy missing or changed"
DRIVE_NOT_UPLOADED = "iCloud Drive upload unfinished"
BY_CHOICE = {"import": "to import", "": "to decide", None: "to download"}


def outcome(p: Plan, ledger: Ledger, choice: str | None) -> str:
    """`choice`: see decisions.choices; None for a file not downloaded."""
    status = ledger.status(p.file.key)
    return (DONE.get(status) or BY_PLAN.get(p.action) or ("already there" if choice == "skip" else None)
            or TROUBLE.get(status) or BY_CHOICE[choice])


def outcomes(out: Path, plans: list[Plan], items: list[PhotoItem], ledger: Ledger) -> list[tuple[str, CloudFile, str]]:
    plans = recheck_copies(plans, items, ledger)
    by_uuid = {item.uuid: item for item in items}
    decided = valid_decisions(out, plans, by_uuid, ledger)
    chosen = choices(out, plans, items, ledger, decided=decided)
    chosen |= {p.file.key: "import" for p in plans if p.action == "drive" and is_downloaded(out, p.file)}
    previous = defaultdict(list)
    if any(p.from_previous_import for p in plans):
        for key, uuid in recorded_imports(ledger, by_uuid).items():
            problem = ("to import", uuid) if ledger.status(key) == "unfiled" else _photo_upload(by_uuid.get(uuid))
            previous[key.rpartition("#")[2]].append(problem)
    found = []
    uploads = {}
    for p in plans:
        f = p.file
        status, detail = ledger.status(f.key), ledger.detail(f.key)
        choice = chosen.get(f.key)
        photo_uuid = detail if status in ("imported", "identical") else ""
        if choice == "skip":
            photo_uuid = decided[f.key].lib_uuid
        photo = by_uuid.get(photo_uuid)
        if status == "identical" and photo is None:
            result, detail = PHOTO_GONE, "run ./mdisk match"
        elif status == DRIVE_RESTORE:
            destination, problem = drive_restore(f.key, ledger)
            result, detail = DRIVE_MISSING, problem or f"run ./mdisk fetch and import to restore it at {destination}"
        elif status in DRIVE_DONE:
            result, detail = _drive_outcome(f, Path(detail), paths.ICLOUD_DRIVE, uploads)
        elif problem := _photo_upload(photo):
            result, detail = problem
        elif p.from_previous_import and (problems := previous[f.key.rpartition("#")[2]]) and all(problems):
            result, detail = problems[0]
        else:
            result = outcome(p, ledger, choice)
        found.append((result, f, detail))
    return found


def _photo_upload(photo: PhotoItem | None) -> tuple[str, str] | None:
    if photo is not None and photo.incloud is not True:
        why = "waiting to sync to iCloud Photos" if photo.incloud is False else "iCloud Photos has no sync status for this item"
        return PHOTO_NOT_UPLOADED, f"{why} ({photo.uuid})"
    return None


def _drive_outcome(f: CloudFile, destination: Path, root: Path,
                   uploads: dict[Path, str | None]) -> tuple[str, str]:
    if not drive_copy_present(f, root, destination):
        return DRIVE_MISSING, "run ./mdisk fetch and import to restore it"
    if destination not in uploads:
        if why := paths.drive_exclusion(str(destination.relative_to(root))):
            return DRIVE_NOT_UPLOADED, f"{why}: {destination}"
        problem = upload_problem(destination)
        uploads[destination] = upload_problem(package) if problem and (package := _package_of(destination, root)) else problem
    if problem := uploads[destination]:
        return DRIVE_NOT_UPLOADED, f"{problem}: {destination}"
    return "in iCloud Drive", str(destination)


def save_left(out: Path, found: list[tuple[str, CloudFile, str]]) -> int:
    """Writes the files that are not finished to left.csv, and returns how many there are."""
    left = [(name, f.path, f.size, detail) for name, f, detail in found if name not in FINISHED]
    write_table(out / LEFT_CSV, ["outcome", "path", "size", "why"],
                left)
    return len(left)


def _check_mailru() -> tuple[bool, str]:
    try:
        cloud.run_rclone(["lsjson", cloud.REMOTE, "--files-only"])
    except CloudError as e:
        return False, f"Mail.ru: {e}"
    return True, "Mail.ru answers"


def check(out: Path) -> Iterator[tuple[bool, str]]:
    """What the other steps need: whether it is all right, and a line about it."""
    yield _check_mailru()
    try:
        photos = library._all_photos()
    except Exception as e:  # osxphotos raises many kinds
        yield False, f"The Photos library can't be read: {type(e).__name__}: {e}"
    else:
        yield True, f"The Photos library can be read: {len(photos):,} items"
        on = library.icloud_photos_on(photos)
        yield bool(on), (f"iCloud Photos is on; {library.upload_backlog(photos):,} items still to upload" if on
                         else "iCloud Photos seems to be off: no item of the library is in iCloud")
    out.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(out).free
    yield free > SAFETY_MARGIN, f"Free disk space: {human(free)}; {human(SAFETY_MARGIN)} of it are never used"
