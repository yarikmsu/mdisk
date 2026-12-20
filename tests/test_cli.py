import csv

import pytest

from conftest import T, cloud_file, gives, item, make_file, never_called, write
from mdisk import cloud, decisions, fetch, photos, status
from mdisk.cli import main
from mdisk.cloud import CloudError, save_list
from mdisk.fetch import local_copy
from mdisk.locks import one_at_a_time
from mdisk.rules import Plan, load_plan, save_plan
from mdisk.status import outcome
from mdisk.tables import write_table
from ydisk import library, paths
from ydisk.state import Ledger

CONTENT = b"the content of a photo, long enough"


@pytest.mark.parametrize("action, status, choice, expected", [
    ("copy", None, None, "copy in the Cloud"),
    ("fetch", None, None, "to download"),
    ("drive", None, None, "to download"),
    ("fetch", "gone", None, "to download"),
    ("fetch", "downloaded", "", "to decide"),
    ("fetch", None, "import", "to import"),
    ("fetch", None, "skip", "already there"),
    ("fetch", "failed", None, "failed"),
    ("fetch", "failed", "import", "failed"),
    ("fetch", "importing", "", "to import"),
    ("fetch", "unfiled", None, "to import"),
    ("fetch", "imported", None, "imported"),
    ("fetch", "identical", None, "already there"),
    ("fetch", "dateless", "import", "no date"),
    ("fetch", "dateless", "skip", "already there"),
    ("fetch", "unplayable", "import", "not playable"),
    ("drive", "copied", None, "in iCloud Drive"),
    ("drive", "exists", None, "in iCloud Drive"),
    ("drive", "conflict", None, "conflict")])
def test_outcome(tmp_path, action, status, choice, expected):
    f, ledger = make_file(), Ledger(tmp_path / "state.csv")
    if status:
        ledger.record(f.key, status)
    assert outcome(Plan(f, action, ""), ledger, choice) == expected


@pytest.fixture
def out(tmp_path, monkeypatch):
    """A folder with one file of each kind in it, and a library with one item."""
    folder = tmp_path / "out"
    names = ("have", "twin", "new", "similar", "failed", "later")
    files = {n: cloud_file(CONTENT + n.encode(), path=f"Camera Uploads/{n}.JPG", capture=T.replace(day=day))
             for day, n in enumerate(names, 1)}
    save_list(folder, files.values())
    actions = {"twin": "copy"}
    save_plan(folder, [Plan(f, actions.get(n, "fetch"), "", "HAVE" if n == "have" else "") for n, f in files.items()])
    for n in ("new", "similar"):
        write(local_copy(folder, files[n]), CONTENT + n.encode())
    ledger = Ledger(folder / "state.csv")
    ledger.record(files["have"].key, "identical", "HAVE")
    ledger.record(files["failed"].key, "failed", "download: no network")
    monkeypatch.setattr(photos, "load_library", lambda: [item(uuid="SIMILAR", capture=files["similar"].capture),
                                                         item(uuid="HAVE", capture=T.replace(year=2001))])
    return folder


def run(out, *args):
    return main(["--out", str(out), *args])


def left(out):
    with (out / "left.csv").open(encoding="utf-8") as f:
        return {row["path"].rsplit("/", 1)[-1]: row for row in csv.DictReader(f)}


def test_status_counts_every_file_once(out, capsys):
    assert run(out, "status") == 0
    text = capsys.readouterr().out
    assert "6 files" in text and "Everything is accounted for" not in text
    assert {name: row["outcome"] for name, row in left(out).items()} == {
        "new.JPG": "to import", "similar.JPG": "to decide", "failed.JPG": "failed", "later.JPG": "to download"}
    assert left(out)["failed.JPG"]["why"] == "download: no network"


def finish(out, *names):
    ledger = Ledger(out / "state.csv")
    for f in cloud.load_list(out):
        if f.name.removesuffix(".JPG") in names:
            ledger.record(f.key, "imported", "UUID")


def test_one_failed_file_prevents_the_final_sentence(out, capsys):
    finish(out, "new", "similar", "later")
    run(out, "status")
    assert "Everything is accounted for" not in capsys.readouterr().out and list(left(out)) == ["failed.JPG"]


def test_the_final_sentence_comes_when_nothing_is_left(out, capsys):
    finish(out, "new", "similar", "later", "failed")
    run(out, "status")
    assert "Everything is accounted for" in capsys.readouterr().out and left(out) == {}


def test_a_file_whose_photo_was_deleted_is_not_accounted_for(out, monkeypatch, capsys):
    finish(out, "new", "similar", "later", "failed")
    monkeypatch.setattr(photos, "load_library", list)
    run(out, "status")
    assert "Everything is accounted for" not in capsys.readouterr().out
    assert "./mdisk match" in left(out)["have.JPG"]["why"]


@pytest.mark.parametrize("args", [["list"], ["match"], ["fetch"], ["import", "--apply"]])
def test_two_commands_that_change_things_do_not_run_together(out, capsys, args):
    with one_at_a_time(out):
        assert run(out, *args) == 1
    assert "Another ./mdisk command" in capsys.readouterr().err


def test_looking_is_possible_while_another_command_works(out):
    with one_at_a_time(out):
        assert run(out, "status") == 0 and run(out, "import") == 0


@pytest.mark.parametrize("command", ["match", "fetch", "import", "status", "review"])
def test_a_command_run_too_early_names_the_step_to_run(tmp_path, monkeypatch, capsys, command):
    monkeypatch.setattr(photos, "load_library", list)
    assert run(tmp_path, command) == 1
    assert "Run ./mdisk list first" in capsys.readouterr().err


@pytest.mark.parametrize("args", [["fetch", "--limit", "-1"], ["import", "--limit", "-1"], ["review", "--sample", "0"]])
def test_a_senseless_number_is_refused(tmp_path, args):
    with pytest.raises(SystemExit):
        run(tmp_path, *args)


@pytest.fixture
def healthy(monkeypatch):
    monkeypatch.setattr(cloud, "run_rclone", lambda args: "[]")
    photo = type("Photo", (), dict(iscloudasset=True, incloud=True, shared=False))()
    monkeypatch.setattr(library, "_all_photos", lambda: [photo])


def test_check_when_all_is_well(tmp_path, healthy, capsys):
    assert run(tmp_path, "check") == 0
    assert "NOT OK" not in capsys.readouterr().out


def test_check_reports_an_unreadable_library_in_one_line(tmp_path, healthy, monkeypatch, capsys):
    def broken():
        raise ValueError("no such table")

    monkeypatch.setattr(library, "_all_photos", broken)
    assert run(tmp_path, "check") == 1
    captured = capsys.readouterr()
    line, = [text for text in captured.out.splitlines() if "NOT OK" in text]
    assert "no such table" in line and "Traceback" not in captured.out + captured.err


def test_check_reports_that_mailru_does_not_answer_and_goes_on(tmp_path, healthy, monkeypatch, capsys):
    def refuse(args):
        raise CloudError("rclone lsjson failed: wrong password")

    monkeypatch.setattr(cloud, "run_rclone", refuse)
    assert run(tmp_path, "check") == 1
    text = capsys.readouterr().out
    assert "wrong password" in text and text.count("OK") == 4


def test_check_reports_icloud_photos_off(tmp_path, healthy, monkeypatch, capsys):
    photo = type("Photo", (), dict(iscloudasset=False, incloud=False, shared=False))()
    monkeypatch.setattr(library, "_all_photos", lambda: [photo])
    assert run(tmp_path, "check") == 1
    assert "iCloud Photos" in capsys.readouterr().out


def test_match_knows_what_was_imported(tmp_path, monkeypatch):
    monkeypatch.setattr(photos, "load_library", list)
    imported, moved = (make_file(path=f"{folder}/clip.MOV", kind="video", capture=None) for folder in ("Trip", "Best"))
    Ledger(tmp_path / "state.csv").record(imported.key, "imported", "UUID")
    save_list(tmp_path, [moved])
    assert run(tmp_path, "match") == 0
    assert [p.action for p in load_plan(tmp_path)] == ["copy"]


def test_a_small_file_edit_gets_a_new_plan_and_is_fetched(tmp_path, monkeypatch):
    name = "settings.txt"
    old, updated = (write(tmp_path / str(n), f"version={n}".encode()) for n in (1, 2))
    before, after = (make_file(path=name, size=9, md5=cloud.mailru_hash(p), kind="other") for p in (old, updated))
    assert before.md5[:12] == after.md5[:12] and before.key != after.key
    ledger = Ledger(tmp_path / "state.csv")
    ledger.record(before.key, "copied", str(write(paths.ICLOUD_DRIVE / name, old.read_bytes())))
    save_list(tmp_path, [before])
    save_plan(tmp_path, [Plan(before, "drive", "")])
    monkeypatch.setattr(cloud, "list_cloud", lambda: [after])
    monkeypatch.setattr(photos, "load_library", list)
    assert run(tmp_path, "list") == 0 and run(tmp_path, "match") == 0
    assert run(tmp_path, "status") == 0 and left(tmp_path)[name]["outcome"] == "to download"
    download = fetch.download
    monkeypatch.setattr(fetch, "download", lambda out, wanted, state: download(
        out, wanted, state, rclone=gives({after: updated.read_bytes()}), free=lambda path: (10**12, 10**12)))
    assert run(tmp_path, "fetch") == 0 and local_copy(tmp_path, after).read_bytes() == b"version=2"


def test_fetch_limit_reconciles_a_cached_download_with_a_stale_error(tmp_path, monkeypatch):
    f = cloud_file(CONTENT, path="notes.txt", kind="other")
    save_list(tmp_path, [f])
    save_plan(tmp_path, [Plan(f, "drive", "")])
    ledger = Ledger(tmp_path / "state.csv")
    fetch.note(f, "network unavailable", ledger)
    write(local_copy(tmp_path, f), CONTENT)
    monkeypatch.setattr(photos, "load_library", list)
    download = fetch.download
    monkeypatch.setattr(fetch, "download", lambda out, files, state: download(out, files, state, rclone=never_called))
    assert run(tmp_path, "fetch", "--limit", "1") == 0
    assert Ledger(tmp_path / "state.csv").status(f.key) == "downloaded"


@pytest.mark.parametrize("problem", ["not uploaded yet", "iCloud upload failed: quota exceeded"])
def test_status_waits_for_drive_sync_without_reopening_local_copy(tmp_path, monkeypatch, capsys, problem):
    f = cloud_file(CONTENT, path="notes.txt", kind="other")
    dest = write(paths.ICLOUD_DRIVE / f.path, CONTENT)
    save_list(tmp_path, [f])
    save_plan(tmp_path, [Plan(f, "drive", "")])
    ledger = Ledger(tmp_path / "state.csv")
    ledger.record(f.key, "copied", str(dest))
    monkeypatch.setattr(photos, "load_library", list)
    monkeypatch.setattr(status, "upload_problem", lambda path: problem)
    assert run(tmp_path, "status") == 0
    assert "Everything is accounted for" not in capsys.readouterr().out
    assert problem in left(tmp_path)[f.name]["why"]
    fetch.reopen_missing_drive([f], paths.ICLOUD_DRIVE, ledger)
    assert ledger.status(f.key) == "copied"
    monkeypatch.setattr(status, "upload_problem", lambda path: None)
    assert run(tmp_path, "status") == 0
    assert not left(tmp_path)


@pytest.mark.parametrize("synced", [False, None])
def test_status_waits_for_photos_sync(tmp_path, monkeypatch, capsys, synced):
    imported, exact, reviewed = [cloud_file(CONTENT + bytes([n]), path=f"{n}.JPG") for n in range(3)]
    alias = cloud_file(CONTENT + bytes([0]), path="Alias/renamed.JPG")
    files = [imported, exact, reviewed, alias]
    save_list(tmp_path, files)
    state = Ledger(tmp_path / "state.csv")
    state.record(imported.key, "imported", "IMPORTED")
    state.record(exact.key, "identical", "EXACT")
    write(local_copy(tmp_path, reviewed), CONTENT + bytes([2]))
    decisions.decide(tmp_path, reviewed.key, "skip", "owner", "REVIEWED")

    def library_items():
        return [item(uuid=uuid, incloud=synced) for uuid in ["IMPORTED", "EXACT", "REVIEWED"]]

    monkeypatch.setattr(photos, "load_library", library_items)
    assert run(tmp_path, "match") == 0 and run(tmp_path, "status") == 0
    assert set(left(tmp_path)) == {f.name for f in files}
    assert {row["outcome"] for row in left(tmp_path).values()} == {status.PHOTO_NOT_UPLOADED}
    assert all(("waiting to sync" if synced is False else "no sync status") in row["why"]
               for row in left(tmp_path).values())
    assert "Everything is accounted for" not in capsys.readouterr().out
    synced = True
    assert run(tmp_path, "status") == 0 and not left(tmp_path)


def test_upgrade_keeps_known_imports_and_choices_before_replacing_the_list(tmp_path, monkeypatch):
    old = cloud_file(CONTENT, path="Trip/a.JPG")
    moved = cloud_file(CONTENT, path="New/a.JPG")
    undecided = cloud_file(CONTENT + b"2", path="Trip/b.JPG")
    save_list(tmp_path, [old, undecided])
    old_key, review_key = (f"{f.local_path}#{f.md5[:12]}" for f in (old, undecided))
    ledger = Ledger(tmp_path / "state.csv")
    ledger.record(old_key, "imported", "ORIGINAL")
    decisions.decide(tmp_path, review_key, "import", "owner", "PAIR")
    decisions._save_pairs(tmp_path, [decisions.Pair(review_key, "PAIR", None, None, None, True)])
    write_table(tmp_path / "plan.csv", ["key", "action", "reason", "lib_uuid"],
                [(key, "fetch", "", "") for key in (old_key, review_key)])
    monkeypatch.setattr(cloud, "list_cloud", lambda: [moved, undecided])
    monkeypatch.setattr(photos, "load_library", list)
    assert run(tmp_path, "list") == 0 and run(tmp_path, "match") == 0
    assert Ledger(tmp_path / "state.csv").detail(old.key) == "ORIGINAL"
    assert [p.action for p in load_plan(tmp_path)] == ["copy", "fetch"]
    assert decisions.load_pairs(tmp_path)[undecided.key].lib_uuid == "PAIR"
    assert decisions.load_decisions(tmp_path, set())[undecided.key].choice == "import"


def test_upgrade_verifies_a_legacy_short_drive_copy(tmp_path, monkeypatch):
    old = write(paths.ICLOUD_DRIVE / "settings.txt", b"version=1")
    latest = write(tmp_path / "settings.txt", b"version=2")
    f = make_file(path=latest.name, size=9, md5=cloud.mailru_hash(latest), kind="other")
    save_list(tmp_path, [f])
    legacy_key = f"{f.local_path}#{f.md5[:12]}"
    Ledger(tmp_path / "state.csv").record(legacy_key, "copied", str(old))
    monkeypatch.setattr(photos, "load_library", list)
    assert run(tmp_path, "match") == 0 and run(tmp_path, "status") == 0
    assert left(tmp_path)[f.name]["outcome"] == "to download" and old.read_bytes() == b"version=1"
