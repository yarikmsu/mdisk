"""Small CSV tables in out/."""

import csv
import os
from pathlib import Path
from typing import Iterable


def write_table(path: Path, columns: list[str], rows: Iterable[Iterable]) -> None:
    """Replaces the file in one step, so a run stopped here leaves the old table, not half of a new one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(columns)
        writer.writerows(rows)
    os.replace(tmp, path)


def read_table(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))
