"""Brings the downloaded files into iCloud Photos and iCloud Drive. Never changes what is there already."""

import json
import os
import shutil
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from itertools import zip_longest
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Iterable

from osxphotos.image_file_utils import is_image_file, is_video_file

from mdisk import fetch
from mdisk.cloud import CloudFile, MdiskError, album_for, mailru_hash
from mdisk.decisions import (BEFORE_IMPORT_JSON, Decision, choices, decide_all, for_photos, new_import_matches,
                             read_before_import)
from mdisk.fetch import (DRIVE_FALLBACK, DRIVE_RESTORE, RECOVERY_DETAIL, RECOVERY_PENDING, NoRoom, discard, drive_only,
                         import_may_have_run, is_downloaded, is_good_download, local_copy)
from mdisk.rules import LibraryIndex, Plan, load_plan, recheck_copies
from mdisk.tables import write_table
from ydisk import library, paths
from ydisk.drive_cmd import _in_the_way
from ydisk.library import LibItem
from ydisk.photos_cmd import (DELETED_BEFORE_FILING, IMPORT_CHUNK, MAX_UPLOAD_BACKLOG, NOT_FOUND_AFTER_IMPORT, PhotosOnlyLinks,
                              _import_chunk)
from ydisk.space import SAFETY_MARGIN, disk_free, human, least_free
from ydisk.state import Ledger

ALBUM = library.ALBUM = "From Mail.ru Cloud"  # ydisk's add_to_albums puts every import into library.ALBUM
DRIVE_FOLDER = "Mail.ru Cloud"
WRONG_TIMES_CSV = "wrong-times.csv"
DAMAGED = "damaged on this Mac; ./mdisk fetch gets it again"
TOLERANCE_SECONDS = 2


@dataclass(frozen=True)
class WrongTime:
    file: CloudFile
    uuid: str
    shown: datetime  # naive UTC, as is file.capture
    hours: float


def to_import(out: Path, plans: list[Plan], items: list[LibItem], ledger: Ledger) -> list[CloudFile]:
    chosen = choices(out, plans, items, ledger)
    return [p.file for p in plans if chosen.get(p.file.key) == "import" and ledger.status(p.file.key) != "dateless"]


def for_drive(out: Path, plans: list[Plan], ledger: Ledger) -> list[CloudFile]:
    """Unfinished Drive jobs whose downloads are present."""
    return [p.file for p in plans if (p.action == "drive" or drive_only(p.file.key, ledger))
            and not ledger.done(p.file.key) and is_downloaded(out, p.file)]


def _settle(out: Path, plans: list[Plan], items: list[LibItem], ledger: Ledger) -> None:
    """What Photos has by now. A file that a stopped import brought there itself becomes unfiled."""
    open_files = [p.file for p in plans if for_photos(p, ledger)]
    waiting = for_drive(out, plans, ledger)
    recover_interrupted(out, open_files, items, ledger, waiting=waiting)
    untried = [f for f in open_files if not ledger.done(f.key) and not import_may_have_run(f.key, ledger)]
    fetch.settle_known(out, untried, {i.fingerprint: i.uuid for i in items if i.fingerprint}, ledger, waiting=waiting)


def recover_interrupted(out: Path, files: list[CloudFile], items: list[LibItem], ledger: Ledger, *,
                        waiting: list[CloudFile]) -> None:
    traced = [f for f in files if import_may_have_run(f.key, ledger)]
    if traced:
        _recover_reports(out, traced, items, ledger, waiting=waiting)
        unsettled = [f for f in traced if not ledger.done(f.key)]
        fetch.settle_known(out, unsettled, {i.fingerprint: i.uuid for i in items if i.fingerprint}, ledger, waiting=waiting)
        _hold_unconfirmed(out, unsettled, items, ledger)


def _recover_reports(out: Path, files: list[CloudFile], items: list[LibItem], ledger: Ledger, *,
                     waiting: list[CloudFile]) -> None:
    """An osxphotos import report names the source path and the UUID Photos gave it."""
    traced = {library._same_file_key(local_copy(out, f)): f for f in files}
    present = {item.uuid for item in items}
    found = defaultdict(set)
    for report in (out / "photos/reports").glob("batch-*.json"):
        for row in _report_rows(report):
            if row.get("imported") is not True:
                continue
            path, uuid = row.get("filepath"), row.get("uuid")
            if isinstance(path, str) and isinstance(uuid, str) and uuid in present:
                source = library._same_file_key(path)
                if source in traced:
                    found[source].add(uuid)
    recovered = []
    for path, f in traced.items():
        if len(found[path]) == 1:
            uuid, = found[path]
            ledger.record(f.key, "unfiled", uuid)
            recovered.append(f)
    keep = fetch.held_downloads(out, waiting, ledger)
    for f in recovered:
        discard(out, f, keep=keep)


def _report_rows(report: Path) -> list[dict]:
    try:
        rows = json.loads(report.read_text(encoding="utf-8"))
    except (OSError, ValueError):  # the report may have been interrupted too
        return []
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


class _PhotosAttempt:
    """Track explicit rejections in this batch's report while ydisk verifies and files the imports."""

    def __init__(self, lib):
        self.lib = lib
        self.rejected = set()

    def __getattr__(self, name):
        return getattr(self.lib, name)

    def import_files(self, files, report, *, skip_dups):
        results = self.lib.import_files(files, report, skip_dups=skip_dups)
        self.rejected = {library._same_file_key(row["filepath"]) for row in _report_rows(report)
                         if row.get("error") is True and row.get("imported") is False and not row.get("uuid")
                         and not row.get("skipped") and isinstance(row.get("filepath"), str)}
        return results


def _note_before(out: Path, chunk: list[CloudFile], items: list[LibItem]) -> None:
    """Saves which library items of a file's size were there before this attempt."""
    before = read_before_import(out)
    for f in chunk:
        before[f.key] = [item.uuid for item in items if item.size == f.size]
    tmp = out / (BEFORE_IMPORT_JSON + ".tmp")
    tmp.write_text(json.dumps(before, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, out / BEFORE_IMPORT_JSON)


def _hold_unconfirmed(out: Path, files: list[CloudFile], items: list[LibItem], ledger: Ledger) -> None:
    """An unverified match after an interrupted import needs a fresh review decision."""
    traced = [f for f in files if not ledger.done(f.key) and ledger.status(f.key) != RECOVERY_PENDING]
    if not traced:
        return
    before, index = read_before_import(out), LibraryIndex(items)
    waiting = [f for f in traced if new_import_matches(f, index, before)]
    if waiting:
        decide_all(out, {f.key: Decision("", "owner", "") for f in waiting})
        for f in waiting:
            fetch.note_recovery(f.key, ledger)


def _file_unfiled(lib, ledger: Ledger) -> None:
    """Adds photos to their albums that an earlier run stopped before adding. One deleted in Photos since
    goes back to the files to import."""
    unfiled = ledger.details("unfiled")
    present = lib.existing_uuids(list(set(unfiled.values()))) if unfiled else set()
    by_album = defaultdict(list)
    for key, uuid in unfiled.items():
        if uuid in present:
            by_album[album_for(key.rpartition("#")[0])].append((key, uuid))
        else:
            ledger.record(key, "failed", DELETED_BEFORE_FILING)
    for album, pairs in by_album.items():
        lib.open_photos()
        lib.add_to_albums([uuid for _, uuid in pairs], album)
        for key, uuid in pairs:
            ledger.record(key, "imported", uuid)


def _prepare(out: Path, f: CloudFile, lib, ledger: Ledger) -> bool:
    """Whether Photos can take this download, and will know when it was taken."""
    path = local_copy(out, f)
    if not is_good_download(out, f):
        discard(out, f)
        fetch.note(f, DAMAGED, ledger)
    elif f.kind == "video" and not lib.playable(path):
        ledger.record(f.key, DRIVE_FALLBACK, "macOS can't play this video, so Photos won't take it")
    elif not (is_image_file(path) or is_video_file(path)):
        ledger.record(f.key, DRIVE_FALLBACK, "the Photos importer does not accept this file type")
    elif f.capture:  # for a file with no date inside, such as a screenshot, Photos takes the file's own
        stamp = f.capture.replace(tzinfo=timezone.utc).timestamp()
        os.utime(path, (stamp, stamp))
        return True
    elif lib.has_capture_date(path):
        return True
    else:
        ledger.record(f.key, "dateless", "no date on Mail.ru or inside; Photos would show it under today")
    return False


def _check_backlog(lib) -> None:
    if (backlog := lib.upload_backlog()) > MAX_UPLOAD_BACKLOG:
        raise MdiskError(f"Photos is still uploading {backlog:,} items to iCloud. Leave Photos open and run this "
                         f"again later.")


def _next_chunk(out: Path, files: list[CloudFile], lib, free) -> list[CloudFile]:
    """The next files that fit on the disk together, as Photos makes its own copies. Passes over one that has no
    room even alone. Each import frees the room of its downloads for the next."""
    room, chunk = least_free(free, out, lib.library_path()) - SAFETY_MARGIN, []
    for f in files:
        if f.size > room and not chunk:
            continue
        if f.size > room or len(chunk) == IMPORT_CHUNK:
            break
        chunk.append(f)
        room -= f.size
    return chunk


def _import_group(out: Path, chunk: list[CloudFile], items: list[LibItem], lib, ledger: Ledger, keep: set[str]) -> None:
    """Files of one album."""
    lib.open_photos()
    prints = {f.key: lib.fingerprint_file(local_copy(out, f)) or "" for f in chunk}
    _note_before(out, chunk, items)
    attempt = _PhotosAttempt(lib)
    sources = {local_copy(out, f): f for f in chunk}
    _import_chunk(out, sources, chunk[0].album, attempt, ledger, prints, set(), skip_dups=False)
    for path, f in sources.items():
        if ledger.in_photos(f.key):
            discard(out, f, keep=keep)
        elif ledger.detail(f.key) == NOT_FOUND_AFTER_IMPORT and library._same_file_key(path) in attempt.rejected:
            ledger.record(f.key, DRIVE_FALLBACK, "Photos rejected this file")


def _import_photos(out: Path, files: list[CloudFile], items: list[LibItem], lib, ledger: Ledger, free,
                   keep: set[str]) -> None:
    by_album = defaultdict(list)
    for f in files:
        by_album[f.album].append(f)
    for album, left in by_album.items():
        while chunk := _next_chunk(out, left, lib, free):
            left = [f for f in left if f not in chunk]
            if ready := [f for f in chunk if _prepare(out, f, lib, ledger)]:
                _check_backlog(lib)
                _import_group(out, ready, items, lib, ledger, keep)
                print(f"  {sum(ledger.status(f.key) == 'imported' for f in files)} of {len(files)} are in Photos", flush=True)
        by_album[album] = left
    if no_room := [f for left in by_album.values() for f in left]:
        raise NoRoom(f"Not enough free disk space for {_size(no_room)}: {human(SAFETY_MARGIN)} are kept free. Free up "
                     f"space on this Mac, then run this again.")


def _same_in_drive(files: list[CloudFile], root: Path) -> dict[tuple[int, str], Path]:
    """Size and checksum → a file anywhere in iCloud Drive with this content. Links and files that iCloud doesn't
    upload don't count. Only files of the same size are read, as reading one that is only in iCloud downloads it."""
    sizes, found = {f.size for f in files}, {}
    if not sizes:
        return found
    for folder, _, names in os.walk(root):
        for path in (Path(folder, name) for name in names):
            try:
                if path.is_symlink() or paths.drive_exclusion(str(path.relative_to(root))):
                    continue
                if path.is_file() and (size := path.stat().st_size) in sizes:
                    found[size, mailru_hash(path)] = path
            except OSError:  # gone or unreadable; then the file is copied as a new one
                continue
    return found


def _place_in_drive(source: Path, dest: Path) -> None:
    """Publish a complete, independent copy, leaving any existing destination in place."""
    with NamedTemporaryFile(dir=dest.parent, prefix=".", suffix=".part") as part:
        shutil.copy2(source, part.name)
        os.link(part.name, dest)


def copy_to_drive(out: Path, files: list[CloudFile], root: Path, ledger: Ledger, *,
                  waiting: Iterable[CloudFile] = (), free=disk_free) -> None:
    if not files:
        return
    if not root.is_dir():
        raise MdiskError("iCloud Drive is not on this Mac. Turn it on in System Settings, then run this again.")
    there = _same_in_drive([f for f in files if ledger.status(f.key) != DRIVE_RESTORE], root)
    pending = {f.key: f for f in (*files, *waiting) if not ledger.done(f.key)}
    remaining = Counter(fetch.staged_name(out, f) for f in pending.values())
    for f in files:
        restoring = ledger.status(f.key) == DRIVE_RESTORE
        dest = fetch.drive_restore(f.key, ledger)[0] if restoring else root / DRIVE_FOLDER / f.local_path

        def blocked(status: str, why: str) -> None:
            if restoring:
                fetch.note_drive_restore(f.key, dest, ledger, why)
            else:
                ledger.record(f.key, DRIVE_FALLBACK if ledger.status(f.key) == DRIVE_FALLBACK else status, why)

        if restoring and (not dest.is_relative_to(root) or ".." in dest.parts
                          or not dest.parent.resolve().is_relative_to(root.resolve())):
            blocked("conflict", f"the recorded destination is outside iCloud Drive: {dest}")
            continue
        if restoring:
            same = dest if not dest.is_symlink() and fetch.verified_copy(dest, f) else None
        else:
            same = there.get(f.content)
        if why := paths.drive_exclusion(str(dest.relative_to(root))):
            blocked("excluded", why)
        elif same:
            ledger.record(f.key, "exists", str(same))
        elif blocker := _in_the_way(root, dest) or (dest if dest.exists() else None):
            blocked("conflict", f"another file is there: {blocker}")
        elif not is_good_download(out, f):
            discard(out, f)
            fetch.note(f, DAMAGED, ledger)
        else:
            if free(root)[1] - f.size < SAFETY_MARGIN:
                raise NoRoom(f"Not enough free disk space to copy {f.path} to iCloud Drive. "
                             f"Free up space on this Mac so {human(SAFETY_MARGIN)} can stay in reserve.")
            dest.parent.mkdir(parents=True, exist_ok=True)
            try:
                _place_in_drive(local_copy(out, f), dest)
            except FileExistsError:
                blocked("conflict", f"another file is there: {dest}")
                continue
            ledger.record(f.key, "copied", str(dest))
            there[f.content] = dest  # for the same file in another Cloud folder, which shares this download

        # Several jobs can need the same staged file, including ones outside an import limit.
        if ledger.done(f.key):
            name = fetch.staged_name(out, f)
            remaining[name] -= 1
            if remaining[name] == 0:
                discard(out, f)


def wrong_times(files: list[CloudFile], items: list[LibItem], ledger: Ledger) -> list[WrongTime]:
    """Imported files that Photos shows at another time than Mail.ru had, as with no time zone inside."""
    by_uuid, wrong = {item.uuid: item for item in items}, []
    for f in files:
        item = by_uuid.get(ledger.detail(f.key)) if ledger.status(f.key) == "imported" else None
        if item and f.capture and abs(seconds := (item.capture - f.capture).total_seconds()) > TOLERANCE_SECONDS:
            wrong.append(WrongTime(f, item.uuid, item.capture, round(seconds / 3600, 2)))
    return wrong


def _save_wrong_times(out: Path, wrong: list[WrongTime]) -> None:
    write_table(out / WRONG_TIMES_CSV, ["path", "mailru_utc", "photos_utc", "hours", "uuid"],
                ([w.file.path, w.file.capture, w.shown, w.hours, w.uuid] for w in wrong))
    if wrong:
        print(f"{len(wrong)} imported files show another time in Photos than on Mail.ru. See {out / WRONG_TIMES_CSV}")


def _size(files: list[CloudFile]) -> str:
    return f"{len(files)} files ({human(sum(f.size for f in files))})"


def _show(out: Path, plans: list[Plan], items: list[LibItem], photos: list[CloudFile], drive: list[CloudFile],
          ledger: Ledger) -> None:
    waiting = sum(choice == "" for choice in choices(out, plans, items, ledger).values())
    print(f"To iCloud Photos: {_size(photos)}, album {ALBUM!r}")
    for album in sorted({f.album for f in photos if f.album}):
        print(f"  also in album {album!r}: {sum(f.album == album for f in photos)}")
    print(f"To iCloud Drive, folder {DRIVE_FOLDER!r}: {_size(drive)}")
    if waiting:
        print(f"Waiting for your decision, not imported: {waiting}. Run ./mdisk review.")
    print("Nothing was changed. Run with --apply to import.")


def _apply(out: Path, plans: list[Plan], items: list[LibItem], limit: int | None, lib, ledger: Ledger, free) -> int:
    files = [p.file for p in plans]
    lib.open_photos()
    _settle(out, plans, items, ledger)
    _file_unfiled(lib, ledger)
    plans = recheck_copies(plans, items, ledger)
    waiting_drive = for_drive(out, plans, ledger)
    photos, drive = _pending(out, plans, items, limit, ledger)
    print(f"Importing {_size(photos)} into Photos", flush=True)
    _import_photos(out, photos, items, lib, ledger, free, fetch.held_downloads(out, waiting_drive, ledger))
    refused = [f for f in photos if ledger.status(f.key) == DRIVE_FALLBACK]
    tried = photos + drive
    waiting_photos = [p.file for p in plans if for_photos(p, ledger) and is_downloaded(out, p.file)]
    copy_to_drive(out, drive + refused, paths.ICLOUD_DRIVE, ledger, waiting=waiting_drive + waiting_photos, free=free)
    items = lib.load_library()
    _save_wrong_times(out, wrong_times(files, items, ledger))
    failed = [f for f in tried if ledger.status(f.key) in ("failed", "conflict", "excluded", DRIVE_RESTORE, DRIVE_FALLBACK)]
    recovering = [p for p in plans if for_photos(p, ledger) and ledger.status(p.file.key) == RECOVERY_PENDING]
    chosen = choices(out, recovering, items, ledger) if recovering else {}
    waiting = sum(chosen.get(p.file.key) in ("", None) for p in recovering)
    print(f"Done: {sum(ledger.done(f.key) for f in tried)} of {len(tried)} files."
          + (f" {len(failed)} did not get there; ./mdisk status says why." if failed else ""))
    if waiting:
        print(f"{waiting} interrupted imports need review. {RECOVERY_DETAIL}")
    return 1 if failed or waiting else 0


def _mixed(files: list[CloudFile]) -> list[CloudFile]:
    """One file of each type and album in turn, so that a small first try shows how every kind comes out."""
    groups = defaultdict(list)
    for f in files:
        groups[f.album, f.name.rpartition(".")[2].casefold()].append(f)
    return [f for turn in zip_longest(*groups.values()) for f in turn if f]


def _pending(out: Path, plans: list[Plan], items: list[LibItem], limit: int | None,
             ledger: Ledger) -> tuple[list[CloudFile], list[CloudFile]]:
    """The files for Photos and for iCloud Drive, together at most `limit`."""
    photos = to_import(out, plans, items, ledger)
    if limit is not None:
        photos = _mixed(photos)[:limit]
    return photos, for_drive(out, plans, ledger)[:None if limit is None else limit - len(photos)]


def run_import(out: Path, apply: bool, limit: int | None, lib, ledger: Ledger, free=disk_free) -> int:
    plans, items = load_plan(out), lib.load_library()
    plans = recheck_copies(plans, items, ledger)
    if not apply:
        _show(out, plans, items, *_pending(out, plans, items, limit, ledger), ledger)
        return 0
    try:
        return _apply(out, plans, items, limit, lib, ledger, free)
    except PhotosOnlyLinks as e:
        raise MdiskError("Stopped: Photos only links to files instead of storing them. In Photos → Settings → General, "
                         "turn on Copy items to the Photos library. In the album Imports, delete the items of this run, as "
                         "they are only links. Then run this again.") from e
    except RuntimeError as e:  # Photos doesn't answer
        raise MdiskError(str(e)) from e
