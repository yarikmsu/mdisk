"""What to do with each Cloud file, decided from the two lists alone, before any download."""

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Collection

from mdisk.cloud import CloudFile, MdiskError, load_list
from mdisk.tables import read_table, write_table
from ydisk.library import LibItem
from ydisk.matching import _Index as LibraryIndex
from ydisk.matching import Match, _classify
from ydisk.state import Ledger

PLAN_CSV = "plan.csv"
ACTIONS = {"identical": "fetch", "unreadable": "drive", "new": "fetch", "uncertain": "fetch"}
PREVIOUS_IMPORT = "same content as a file imported before"


@dataclass(frozen=True)
class Plan:
    file: CloudFile
    action: str  # "copy" (same content as another Cloud file), "fetch" or "drive"
    reason: str
    lib_uuid: str = ""  # the library item it is, or may be

    @property
    def from_previous_import(self) -> bool:
        return self.action == "copy" and self.reason == PREVIOUS_IMPORT


def _copies(files: list[CloudFile], imported: Collection[str]) -> dict[str, str]:
    """Key → why, of each file whose content another one brings, or has brought. Photos doesn't always keep a
    fingerprint for a video, so a second copy of an import might not be noticed later. Of the others one with a
    known time is kept, as without any it can't be imported, then one in a named folder, for its album."""
    brought, seen, copies = {key.rpartition("#")[2] for key in imported}, set(), {}
    for f in sorted(files, key=lambda f: (f.capture is None, f.album is None, f.path)):
        if f.kind == "other" or not f.md5 or f.key in imported:
            continue
        if f.key.rpartition("#")[2] in brought:
            copies[f.key] = PREVIOUS_IMPORT
        elif f.content in seen:
            copies[f.key] = "same content as another Cloud file"
        seen.add(f.content)
    return copies


def recorded_imports(ledger: Ledger, present: Collection[str]) -> dict[str, str]:
    """Finished imports honor intentional deletions. Unfiled items must still be in Photos."""
    return ledger.details("imported") | {key: uuid for key, uuid in ledger.details("unfiled").items() if uuid in present}


def copies_need_library(plans: list[Plan], ledger: Ledger) -> bool:
    """Only unfinished historical imports need a library check before downloading."""
    previous = [p.file.key.rpartition("#")[2] for p in plans if p.from_previous_import]
    return bool(previous) and not set(previous).issubset(key.rpartition("#")[2] for key in ledger.details("imported"))


def recheck_copies(plans: list[Plan], library: list[LibItem], ledger: Ledger) -> list[Plan]:
    """Replan when a saved copy depended on an unfiled item that's gone."""
    if previous := {p.file.key.rpartition("#")[2] for p in plans if p.from_previous_import}:
        imported = recorded_imports(ledger, {item.uuid for item in library})
        if not previous.issubset(key.rpartition("#")[2] for key in imported):
            return plan([p.file for p in plans], library, imported)
    return plans


def plan(files: list[CloudFile], library: list[LibItem], imported: Collection[str] = frozenset()) -> list[Plan]:
    """`imported`: keys of the files this tool has brought into Photos."""
    copies = _copies(files, imported)
    index = LibraryIndex(library)
    return [Plan(f, "copy", copies[f.key]) if f.key in copies else _plan_one(f, _classify(f, index)) for f in files]


def _plan_one(f: CloudFile, m: Match) -> Plan:
    reason = m.reason.replace("Yandex", "Mail.ru")
    if m.status == "identical":
        reason += "; verify after download"
    return Plan(f, ACTIONS[m.status], reason, m.lib_uuid)


def candidates(capture: datetime | None, index: LibraryIndex) -> list[LibItem]:
    """The library items taken at this time, or whole hours from it, as after a wrong time zone. Those of the
    same hour come first. Several can share a second, such as the photos of a burst."""
    if capture is None:
        return []
    near = [(item, shift) for item, shift in index.near(capture) if shift % 60 == 0]
    return [item for item, _ in sorted(near, key=lambda pair: abs(pair[1]))]


def save_plan(out: Path, plans: list[Plan]) -> None:
    write_table(out / PLAN_CSV, ["key", "action", "reason", "lib_uuid"],
                ([p.file.key, p.action, p.reason, p.lib_uuid] for p in plans))


def load_plan(out: Path) -> list[Plan]:
    files = load_list(out)
    if not (out / PLAN_CSV).exists():
        raise MdiskError("The list is not compared with Photos yet. Run ./mdisk match first.")
    rows = {row["key"]: row for row in read_table(out / PLAN_CSV)}
    if rows.keys() != {f.key for f in files}:
        raise MdiskError("The list of Cloud files changed since the last match. Run ./mdisk match first.")
    plans = []
    for f in files:
        row = rows[f.key]
        # Older plans treated a metadata match as a finished transfer.
        action = "fetch" if row["action"] == "have" else row["action"]
        plans.append(Plan(f, action, row["reason"], row["lib_uuid"]))
    return plans
