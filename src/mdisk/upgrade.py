"""Upgrade the saved file keys before replacing the inventory that identifies them."""

import json
from collections import defaultdict
from pathlib import Path

from mdisk.cloud import FILES_CSV, TINY, CloudFile, load_list
from mdisk.decisions import BEFORE_IMPORT_JSON, DECISIONS_JSON, PAIRS_CSV
from mdisk.fetch import DRIVE_DONE, drive_copy_present, verified_copy
from mdisk.locks import short_wait
from mdisk.rules import PLAN_CSV, _copies
from mdisk.tables import read_table, write_table
from ydisk import paths
from ydisk.state import Ledger, _whole_rows

KEY_VERSION = "file-keys-v2"


def pending(out: Path) -> bool:
    if (out / KEY_VERSION).exists() or not (out / FILES_CSV).exists():
        return False
    for name in (PLAN_CSV, "state.csv", PAIRS_CSV, DECISIONS_JSON, BEFORE_IMPORT_JSON):
        path = out / name
        if path.exists() and _legacy_keys(out, name):
            return True
    return False


def _legacy_keys(out: Path, name: str) -> bool:
    path = out / name
    if path.suffix == ".json":
        keys = json.loads(path.read_text(encoding="utf-8"))
    elif name == "state.csv":
        rows, _ = _whole_rows(path.read_bytes())
        keys = [row[0] for row in rows[1:] if row]
    else:
        keys = [row["key"] for row in read_table(path)]
    return any("#" in key and ":" not in key.rpartition("#")[2] for key in keys)


def file_keys(out: Path) -> None:
    if (out / KEY_VERSION).exists() or not (out / FILES_CSV).exists():
        return
    if not pending(out):
        (out / KEY_VERSION).touch()
        return
    candidates = defaultdict(list)
    files = load_list(out)
    for f in files:
        candidates[f"{f.local_path}#{f.md5[:12]}"].append(f)
    known = {key: files[0] for key, files in candidates.items() if len(files) == 1}
    with short_wait(out / "decisions.lock"):
        _ledger(out / "state.csv", known)
        ledger = Ledger(out / "state.csv")
        copies = _copies(files, ledger.details("imported") | ledger.details("unfiled"))
        for name in (PLAN_CSV, PAIRS_CSV):
            path = out / name
            if path.exists() and (rows := read_table(path)):
                for row in rows:
                    if f := known.get(row["key"]):
                        row["key"] = f.key
                        if name == PLAN_CSV:
                            if reason := copies.get(f.key):
                                row.update(action="copy", reason=reason, lib_uuid="")
                            elif row["action"] == "copy":
                                row.update(action="fetch", reason="compare after download", lib_uuid="")
                write_table(path, list(rows[0]), (row.values() for row in rows))
        for name in (DECISIONS_JSON, BEFORE_IMPORT_JSON):
            path = out / name
            if path.exists():
                saved = json.loads(path.read_text(encoding="utf-8"))
                updated = {f.key: saved[key] for key, f in known.items()
                           if key in saved and f.key not in saved and f.size > TINY and f.md5}
                if updated:
                    tmp = path.with_suffix(".upgrade.tmp")
                    tmp.write_text(json.dumps(saved | updated, ensure_ascii=False), encoding="utf-8")
                    tmp.replace(path)
    (out / KEY_VERSION).touch()


def _ledger(path: Path, known: dict[str, CloudFile]) -> None:
    if not path.exists():
        return
    rows, _ = _whole_rows(path.read_bytes())
    if not rows:
        return
    modern = {row[0] for row in rows[1:] if row and ":" in row[0].rpartition("#")[2]}
    for row in rows[1:]:
        if len(row) != 4 or not (f := known.get(row[0])) or f.key in modern:
            continue
        if f.md5 and (f.size > TINY or _verified_drive(f, row[1], Path(row[2]))):
            row[0] = f.key
    write_table(path, rows[0], rows[1:])


def _verified_drive(f: CloudFile, status: str, path: Path) -> bool:
    # For short files the old prefix could belong to a different version of an ordinary file.
    try:
        return status in DRIVE_DONE and drive_copy_present(f, paths.ICLOUD_DRIVE, path) and verified_copy(path, f)
    except OSError:
        return False
