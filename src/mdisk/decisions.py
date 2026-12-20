"""Cloud files that look like a library item: the pairs, and what was decided about each."""

import json
import os
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable

from mdisk.cloud import CloudFile
from mdisk.dates import taken_inside
from mdisk.fetch import RECOVERY_PENDING, WORKERS, drive_only, is_downloaded, local_copy
from mdisk.locks import short_wait
from mdisk.pictures import Difference, LibPicture, difference, pixels, same_picture, single_frame, small_picture
from mdisk.rules import LibraryIndex, Plan, candidates
from mdisk.tables import read_table, write_table
from ydisk.library import LibItem
from ydisk.matching import name_key
from ydisk.parallel import run_parallel
from ydisk.state import Ledger

PAIRS_CSV = "pairs.csv"
DECISIONS_JSON = "decisions.json"
BEFORE_IMPORT_JSON = "before-import.json"
CHOICES = ("skip", "import", "")  # "": taken back by the owner, so not marked automatically again


@dataclass(frozen=True)
class Pair:
    key: str
    lib_uuid: str
    mean: float | None  # None if the two can't be compared; see pictures.Difference
    worst: float | None
    shape: float | None
    bigger: bool  # the Cloud version has more pixels than the library's original, or it isn't known

    @property
    def same(self) -> bool:
        return self.mean is not None and same_picture(Difference(self.mean, self.worst, self.shape))


@dataclass(frozen=True)
class Decision:
    choice: str
    by: str  # "auto" or "owner"
    lib_uuid: str


def _read(out: Path) -> dict[str, Decision]:
    path = out / DECISIONS_JSON
    if not path.exists():
        return {}
    return {key: Decision(**d) for key, d in json.loads(path.read_text(encoding="utf-8")).items()}


def _write(out: Path, decisions: dict[str, Decision]) -> None:
    tmp = out / (DECISIONS_JSON + ".tmp")
    tmp.write_text(json.dumps({key: asdict(d) for key, d in decisions.items()}, ensure_ascii=False, indent=0),
                   encoding="utf-8")
    os.replace(tmp, out / DECISIONS_JSON)


def _changing(out: Path):
    """The review page saves choices while fetch marks the sure pairs: neither may write over the other's."""
    return short_wait(out / "decisions.lock")


def decide_all(out: Path, new: dict[str, Decision]) -> None:
    with _changing(out):
        _write(out, _read(out) | new)


def decide(out: Path, key: str, choice: str, by: str, lib_uuid: str) -> None:
    decide_all(out, {key: Decision(choice, by, lib_uuid)})


def _holds(d: Decision, library_uuids: set[str]) -> bool:
    """ "Already there" was about one library item: with that item deleted the file may be the only copy."""
    return d.choice != "skip" or d.lib_uuid in library_uuids


def load_decisions(out: Path, library_uuids: set[str]) -> dict[str, Decision]:
    return {key: d for key, d in _read(out).items() if d.choice and _holds(d, library_uuids)}


def load_pairs(out: Path) -> dict[str, Pair]:
    if not (out / PAIRS_CSV).exists():
        return {}

    def number(text: str) -> float | None:
        return float(text) if text else None

    return {row["key"]: Pair(row["key"], row["lib_uuid"], number(row["mean"]), number(row["worst"]),
                             number(row["shape"]), row["bigger"] == "yes") for row in read_table(out / PAIRS_CSV)}


def _save_pairs(out: Path, pairs: list[Pair]) -> None:
    def text(value: float | None) -> str:
        return "" if value is None else repr(value)

    write_table(out / PAIRS_CSV, ["key", "lib_uuid", "mean", "worst", "shape", "bigger"],
                ([p.key, p.lib_uuid, text(p.mean), text(p.worst), text(p.shape), "yes" if p.bigger else "no"]
                 for p in pairs))


def taken_utc(out: Path, f: CloudFile) -> datetime | None:
    """When it was taken: as Mail.ru says in the camera folder, else as written inside the downloaded file."""
    if f.capture or not is_downloaded(out, f):
        return f.capture
    return taken_inside(local_copy(out, f), f.kind)


def for_photos(p: Plan, ledger: Ledger) -> bool:
    return p.action == "fetch" and not ledger.done(p.file.key) and not drive_only(p.file.key, ledger)


def read_before_import(out: Path) -> dict[str, list[str]]:
    path = out / BEFORE_IMPORT_JSON
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def new_import_matches(f: CloudFile, index: LibraryIndex, before: dict[str, list[str]]) -> list[LibItem]:
    previous, name = set(before.get(f.key, ())), name_key(f.name)
    return [item for item in index.by_size.get(f.size, ())
            if item.uuid not in previous and item.kind == f.kind and name_key(item.name) == name]


class Similar:
    """Finds the library items a file may be. What this tool imported itself is left out unless asked for: two
    new shots of one moment would otherwise wait for each other."""

    def __init__(self, out: Path, library: list[LibItem], ledger: Ledger, with_ours: bool = False):
        self.out = out
        self.ours = set((ledger.details("imported") | ledger.details("unfiled")).values())
        self.index = LibraryIndex([item for item in library if with_ours or item.uuid not in self.ours])

    def __call__(self, p: Plan) -> list[LibItem]:
        found = {item.uuid: item for item in candidates(taken_utc(self.out, p.file), self.index)}
        for item in self.index.by_size.get(p.file.size, ()):  # at whatever time: the zone or the date may be wrong
            if item.kind == p.file.kind:
                found.setdefault(item.uuid, item)
        return list(found.values())


def cloud_picture(out: Path, f: CloudFile) -> Path | None:
    dest = out / "pictures" / f"{f.md5}.jpg"
    return dest if dest.exists() or small_picture(local_copy(out, f), dest) else None


def _closest(out: Path, f: CloudFile, items: list[LibItem], shown: dict[str, LibPicture], ours: set[str]) -> Pair | None:
    """The library item that looks most like the file; the first one if none can be compared. One that this tool
    imported counts only if it looks the same or can't be compared: otherwise it is another shot of that moment."""
    small = cloud_picture(out, f)
    size = pixels(local_copy(out, f)) if f.kind == "photo" else None

    def pair(item: LibItem) -> Pair:
        theirs = shown.get(item.uuid)
        d = difference(small, theirs.thumbnail) if small and theirs and theirs.thumbnail else None
        bigger = not (size and theirs and theirs.pixels) or size > theirs.pixels
        return Pair(f.key, item.uuid, *((d.mean, d.worst, d.shape) if d else (None, None, None)), bigger)

    pairs = [p for p in map(pair, items) if p.lib_uuid not in ours or p.same or p.mean is None]
    return min(pairs, key=lambda p: (p.mean is None, p.mean or 0), default=None)


def _claims(out: Path, pairs: list[Pair], ledger: Ledger) -> Counter:
    """Library item → how many Cloud files it is, or may be, also counting those that are done by now."""
    claims = {(p.key, p.lib_uuid) for p in pairs}
    for status in ("identical", "imported", "unfiled"):
        claims |= set(ledger.details(status).items())
    claims |= {(key, d.lib_uuid) for key, d in _read(out).items() if ledger.done(key)}
    return Counter(uuid for _, uuid in claims)


def _may_auto_skip(out: Path, p: Plan, item: LibItem, library: dict[str, LibItem], recovering: set[str]) -> bool:
    hint = library.get(p.lib_uuid)
    return (p.file.kind == item.kind == "photo" and p.file.key not in recovering
            and p.file.size != item.size and (hint is None or p.file.size != hint.size)
            and single_frame(local_copy(out, p.file)))


def valid_decisions(out: Path, plans: list[Plan], library: dict[str, LibItem], ledger: Ledger) -> dict[str, Decision]:
    saved = load_decisions(out, set(library))
    recovering = set(ledger.details(RECOVERY_PENDING))
    index = LibraryIndex(list(library.values())) if recovering.intersection(saved) else None
    before = read_before_import(out) if index is not None else {}
    found = {}
    for p in plans:
        key = p.file.key
        if not for_photos(p, ledger) or not (d := saved.get(key)):
            continue
        if d.by == "owner":
            if index is not None and key in recovering:
                new = new_import_matches(p.file, index, before)
                if new and all(item.uuid != d.lib_uuid for item in new):
                    continue
        elif d.lib_uuid not in library or not _may_auto_skip(out, p, library[d.lib_uuid], library, recovering):
            continue
        found[key] = d
    return found


def _sure(out: Path, pairs: list[Pair], plans: list[Plan], library: list[LibItem], claims: Counter,
          ledger: Ledger) -> set[str]:
    """Keys of the photos that are already there without asking: the same picture, with no more pixels, and
    no other Cloud file belongs to that library item. Frames of a burst look alike, so with one library item
    for two files the second may be a photo the library lacks."""
    by_key, by_uuid = {p.file.key: p for p in plans}, {item.uuid: item for item in library}
    recovering = set(ledger.details(RECOVERY_PENDING))
    return {p.key for p in pairs if p.same and not p.bigger and claims[p.lib_uuid] == 1
            and _may_auto_skip(out, by_key[p.key], by_uuid[p.lib_uuid], by_uuid, recovering)}


def compare(out: Path, plans: list[Plan], library: list[LibItem],
            photos: Callable[[list[str]], dict[str, LibPicture]], ledger: Ledger) -> list[Pair]:
    """Pairs each downloaded file with the library item most like it, and marks the sure ones. A file with
    nothing similar gets no pair: it is new."""
    find = Similar(out, library, ledger, with_ours=True)
    recovering = set(ledger.details(RECOVERY_PENDING))
    before = read_before_import(out) if recovering else {}

    def matches(p: Plan) -> list[LibItem]:
        if p.file.key in recovering and (new := new_import_matches(p.file, find.index, before)):
            return new
        return find(p)

    similar = [(p.file, items) for p in plans if for_photos(p, ledger)
               and is_downloaded(out, p.file) and (items := matches(p))]
    shown = photos(sorted({item.uuid for _, items in similar for item in items})) if similar else {}

    def closest(found: tuple[CloudFile, list[LibItem]]) -> Pair | None:
        file, items = found
        ours = set() if file.key in recovering else find.ours
        return _closest(out, file, items, shown, ours)

    pairs = [pair for pair in run_parallel(closest, similar, WORKERS) if pair]
    _save_pairs(out, pairs)
    _mark(out, pairs, _sure(out, pairs, plans, library, _claims(out, pairs, ledger), ledger),
          {item.uuid for item in library})
    return pairs


def _mark(out: Path, pairs: list[Pair], sure: set[str], library_uuids: set[str]) -> None:
    """Automatic marks are made anew each time; what the owner decided stays. A choice about an item that isn't
    in the library is kept too, as the item may come back, but it gives way to a mark about another item."""
    with _changing(out):
        owners = {key: d for key, d in _read(out).items() if d.by == "owner"}
        marks = {p.key: Decision("skip", "auto", p.lib_uuid) for p in pairs if p.key in sure}
        _write(out, owners | marks | {key: d for key, d in owners.items() if _holds(d, library_uuids)})


def choices(out: Path, plans: list[Plan], library: list[LibItem], ledger: Ledger, *,
            decided: dict[str, Decision] | None = None) -> dict[str, str]:
    """Key → "import", "skip" or "" (waits for the owner), for each downloaded file that isn't done. Looks for
    similar items now, so a file that was never compared can't pass for a new one. Look-alikes among this tool's
    own imports come from the last comparison: new files that were fetched together don't wait for each other."""
    find, by_uuid = Similar(out, library, ledger), {item.uuid: item for item in library}
    if decided is None:
        decided = valid_decisions(out, plans, by_uuid, ledger)
    recovering = set(ledger.details(RECOVERY_PENDING))
    recovery_find = Similar(out, library, ledger, with_ours=True) if recovering else find
    like_ours = {key for key, pair in load_pairs(out).items() if pair.lib_uuid in find.ours and pair.lib_uuid in by_uuid}
    found = {}
    for p in plans:
        key = p.file.key
        if for_photos(p, ledger) and is_downloaded(out, p.file):
            if decision := decided.get(key):
                found[key] = decision.choice
            else:
                similar = recovery_find(p) if key in recovering else find(p)
                found[key] = "" if key in like_ours or similar else "import"
    return found
