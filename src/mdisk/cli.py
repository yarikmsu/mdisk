"""The commands of ./mdisk."""

import argparse
import sys
from collections import defaultdict
from pathlib import Path
from typing import Iterable

from mdisk import cloud, decisions, fetch, importing, photos, pictures, review, rules, upgrade
from mdisk.cloud import CloudFile, MdiskError
from mdisk.locks import one_at_a_time
from mdisk.status import LEFT_CSV, check, outcomes, save_left
from ydisk import library, paths
from ydisk.space import human
from ydisk.state import Ledger

OUT = Path(__file__).resolve().parents[2] / "out"
ONE_AT_A_TIME = ("list", "match", "fetch")


def print_totals(groups: Iterable[tuple[str, CloudFile]]) -> None:
    """One line per group, in the order they first appear, then the sum."""
    totals = defaultdict(lambda: [0, 0])
    for name, f in groups:
        totals[name][0] += 1
        totals[name][1] += f.size
    totals["Total"] = [sum(count for count, _ in totals.values()), sum(size for _, size in totals.values())]
    for name, (count, size) in totals.items():
        print(f"{name:<28}{count:>8,} files  {human(size):>10}")


def cmd_list(args) -> int:
    files = cloud.list_cloud()
    cloud.save_list(args.out, files)
    print_totals((f.local_path.partition("/")[0] if "/" in f.path else "(no folder)", f) for f in files)
    return 0


def read_library() -> list[photos.PhotoItem]:
    try:
        return photos.load_library()
    except Exception as e:  # osxphotos raises many kinds, such as after a macOS update changed the database
        raise MdiskError(f"The Photos library can't be read: {type(e).__name__}: {e}") from e


ACTION_TEXTS = {"copy": "copy of another Cloud file", "fetch": "to download and compare",
                "drive": "for iCloud Drive"}


def cmd_match(args) -> int:
    items = read_library()
    ledger = Ledger(args.out / "state.csv")
    present = {item.uuid for item in items}
    plans = rules.plan(cloud.load_list(args.out), items, rules.recorded_imports(ledger, present))
    fetch.reopen_deleted(ledger, present)
    rules.save_plan(args.out, plans)
    print_totals((ACTION_TEXTS[p.action], p.file) for p in plans)
    return 0


def _compare(out: Path, plans: list[rules.Plan], ledger: Ledger) -> None:
    items = read_library()
    plans = rules.recheck_copies(plans, items, ledger)
    downloads = [p.file for p in plans if p.action in ("fetch", "drive") and not ledger.done(p.file.key)
                 and not fetch.drive_only(p.file.key, ledger)]
    waiting = importing.for_drive(out, plans, ledger)
    importing.recover_interrupted(out, downloads, items, ledger, waiting=waiting)
    known = {item.fingerprint: item.uuid for item in items if item.fingerprint}
    untried = [f for f in downloads if not ledger.done(f.key) and not fetch.import_may_have_run(f.key, ledger)]
    settled = fetch.settle_known(out, untried, known, ledger, waiting=waiting)
    print(f"{settled} files are in Photos already, byte for byte.", flush=True)
    pairs = decisions.compare(out, plans, items, pictures.library_pictures, ledger)
    decided = decisions.valid_decisions(out, plans, {item.uuid: item for item in items}, ledger)
    marked = sum(pair.key in decided for pair in pairs)
    print(f"{len(pairs)} files look like a photo or video you have: {marked} are decided, {len(pairs) - marked} wait "
          f"for you. Run ./mdisk review to see them.")


def cmd_fetch(args) -> int:
    ledger = Ledger(args.out / "state.csv")
    plans = rules.load_plan(args.out)
    if rules.copies_need_library(plans, ledger):
        plans = rules.recheck_copies(plans, read_library(), ledger)
    fetch.reopen_missing_drive((p.file for p in plans), paths.ICLOUD_DRIVE, ledger)
    wanted = [p.file for p in plans if not ledger.done(p.file.key)
              and (p.action in ("fetch", "drive") or fetch.drive_only(p.file.key, ledger))]
    if args.limit is not None:
        missing, cached_errors = [], []
        for f in wanted:
            if not fetch.is_downloaded(args.out, f):
                missing.append(f)
            elif fetch.download_failed(f.key, ledger):
                (cached_errors if fetch.is_good_download(args.out, f) else missing).append(f)
        wanted = cached_errors + missing[:args.limit]
    try:
        fetch.download(args.out, wanted, ledger)
    finally:  # also what arrived before it stopped
        print("Comparing with the Photos library...", flush=True)
        _compare(args.out, plans, ledger)
    failed = [f for f in wanted if fetch.download_failed(f.key, ledger)]
    if failed:
        noun = "file" if len(failed) == 1 else "files"
        print(f"{len(failed)} {noun} failed. Run ./mdisk status for details and ./mdisk fetch to retry.")
    return 1 if failed else 0


class Photos:
    """The Photos library as ydisk reaches it, with errors the owner can read."""
    load_library = staticmethod(read_library)
    pictures = staticmethod(pictures.library_pictures)
    existing_uuids = staticmethod(photos.existing_uuids)
    referenced_uuids = staticmethod(photos.referenced_uuids)

    def __getattr__(self, name):
        return getattr(library, name)


def cmd_review(args) -> int:
    return review.run_review(args.out, Photos(), args.sample)


def cmd_import(args) -> int:
    return importing.run_import(args.out, args.apply, args.limit, Photos(), Ledger(args.out / "state.csv"))


def cmd_status(args) -> int:
    ledger, plans = Ledger(args.out / "state.csv"), rules.load_plan(args.out)
    found = outcomes(args.out, plans, read_library(), ledger)
    print_totals(sorted(((result, f) for result, f, _ in found), key=lambda pair: pair[0]))
    if left := save_left(args.out, found):
        print(f"{left:,} files are not finished. {args.out / LEFT_CSV} lists them.")
    else:
        print("Everything is accounted for.")
    return 0


def cmd_check(args) -> int:
    results = []
    for good, text in check(args.out):
        print(f"{'OK    ' if good else 'NOT OK'}  {text}", flush=True)
        results.append(good)
    return 0 if all(results) else 1


def positive(text: str) -> int:
    number = int(text)
    if number < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return number


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(prog="mdisk", description=__doc__)
    top.add_argument("--out", type=Path, default=OUT, help=argparse.SUPPRESS)
    commands = top.add_subparsers(dest="command", required=True)
    commands.add_parser("check", help="see whether this Mac and Mail.ru are ready").set_defaults(run=cmd_check)
    commands.add_parser("list", help="save the list of files on Mail.ru").set_defaults(run=cmd_list)
    commands.add_parser("match", help="compare the list with the Photos library").set_defaults(run=cmd_match)
    fetching = commands.add_parser("fetch", help="download what may be missing, and compare it with Photos")
    fetching.add_argument("--limit", type=positive, help="download at most this many files")
    fetching.set_defaults(run=cmd_fetch)
    reviewing = commands.add_parser("review", help="decide about the files that look like something in Photos")
    reviewing.add_argument("--sample", type=positive, help="only this many of the automatic decisions, to check them")
    reviewing.set_defaults(run=cmd_review)
    bringing = commands.add_parser("import", help="show what would be added to iCloud; with --apply, add it")
    bringing.add_argument("--apply", action="store_true", help="really import")
    bringing.add_argument("--limit", type=positive, help="at most this many files")
    bringing.set_defaults(run=cmd_import)
    commands.add_parser("status", help="what is done, what is left, and why").set_defaults(run=cmd_status)
    return top


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        if args.command in ONE_AT_A_TIME or getattr(args, "apply", False):
            with one_at_a_time(args.out):
                upgrade.file_keys(args.out)
                return args.run(args)
        if args.command != "check" and upgrade.pending(args.out):
            with one_at_a_time(args.out):
                upgrade.file_keys(args.out)
        return args.run(args)
    except MdiskError as e:
        print(e, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Stopped. Run the same command again to continue.", file=sys.stderr)
        return 130
