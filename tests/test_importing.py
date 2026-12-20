import csv
import json
from datetime import timedelta, timezone
from pathlib import Path

import pytest

from conftest import T, cloud_file, gives, item, make_file, write
from mdisk import cli, decisions, fetch, importing, photos, pictures, status
from mdisk.cloud import MdiskError, mailru_hash, save_list
from mdisk.decisions import decide
from mdisk.fetch import NoRoom, local_copy
from mdisk.importing import copy_to_drive, run_import, wrong_times
from mdisk.rules import Plan, load_plan, save_plan
from mdisk.status import FINISHED, outcome
from ydisk import library, paths
from ydisk.library import ImportResult
from ydisk.state import IMPORTING, Ledger

GB = 10**9
ALBUM = "From Mail.ru Cloud"


class FakeLib:
    """Photos, with a file's content as its fingerprint, but none for videos, which Photos doesn't always
    give one. An import gives the uuid `UUID-<file name>`."""

    def __init__(self):
        self.items, self.imported, self.albums, self.file_times = [], [], {}, {}
        self.unconfirmed, self.linked, self.undated, self.unplayable = set(), set(), set(), set()
        self.backlog, self.read_only, self.stop = 0, False, ""  # "before" or "after" Photos takes the files

    def load_library(self):
        return list(self.items)

    def library_path(self):
        return Path("/")

    def fingerprint_file(self, path):
        return path.read_bytes().decode()

    def has_capture_date(self, path):
        return path.name not in self.undated

    def playable(self, path):
        return path.name not in self.unplayable

    def upload_backlog(self):
        return self.backlog

    def open_photos(self):
        assert not self.read_only, "Photos must not be opened"

    def import_files(self, paths, report, *, skip_dups):
        assert not self.read_only and not skip_dups
        if self.stop == "before":
            raise KeyboardInterrupt
        results = {}
        for path in paths:
            uuid = f"UUID-{path.name}"
            self.imported.append(path.name)
            self.file_times[path.name] = path.stat().st_mtime
            if path.name not in self.unconfirmed | self.linked:
                video = path.suffix == ".MOV"
                self.items.append(item(uuid=uuid, fingerprint=None if video else self.fingerprint_file(path),
                                       name=path.name, size=path.stat().st_size, kind="video" if video else "photo",
                                       capture=T + timedelta(seconds=40 if video else 0)))
            results[path] = ImportResult("imported", uuid)
        report.write_text(json.dumps([{"filepath": str(path.resolve()), "uuid": result.uuid, "imported": True}
                                      for path, result in results.items()]), encoding="utf-8")
        if self.stop == "after":
            raise KeyboardInterrupt
        return results

    def existing_uuids(self, uuids):
        return {i.uuid for i in self.items} & set(uuids)

    def referenced_uuids(self, uuids):
        return {f"UUID-{name}" for name in self.linked} & set(uuids)

    def add_to_albums(self, uuids, album=None):
        library.add_to_albums(uuids, album, add=lambda name, added: self.albums.setdefault(name, []).extend(added))


@pytest.fixture
def lib(monkeypatch):
    fake = FakeLib()
    monkeypatch.setattr(fetch, "fingerprint_file", fake.fingerprint_file)
    monkeypatch.setattr(library, "_album_changes", 0)
    return fake


@pytest.fixture
def ledger(tmp_path):
    return Ledger(tmp_path / "state.csv")


def ready(out, *names, action="fetch", lib_uuid="", **overrides):
    """Downloaded Cloud files, each with its own content, in the saved list and plan."""
    files = []
    for name in names:
        content = f"the content of {name}, long enough".encode()
        f = cloud_file(content, **{"path": name, **overrides})
        write(local_copy(out, f), content)
        files.append(f)
    save_list(out, files)
    save_plan(out, [Plan(f, action, "", lib_uuid) for f in files])
    return files


def plenty(path):
    return 1000 * GB, 1000 * GB


def run(out, lib, ledger, apply=True, limit=None, free=plenty):
    return run_import(out, apply, limit, lib, ledger, free=free)


def test_a_new_photo_is_imported_into_the_album(tmp_path, lib, ledger):
    f, = ready(tmp_path, "Camera Uploads/a.JPG")
    assert run(tmp_path, lib, ledger) == 0
    assert lib.imported == ["a.JPG"] and lib.albums == {ALBUM: ["UUID-a.JPG"]}
    assert ledger.status(f.key) == "imported" and not local_copy(tmp_path, f).exists()


def test_without_apply_nothing_is_called(tmp_path, lib, ledger, capsys):
    f, = ready(tmp_path, "Camera Uploads/a.JPG")
    lib.read_only = True
    assert run(tmp_path, lib, ledger, apply=False) == 0
    assert ledger.status(f.key) is None and local_copy(tmp_path, f).exists()
    assert "Nothing was changed" in capsys.readouterr().out


def test_undecided_files_are_not_imported(tmp_path, lib, ledger):
    undecided, skipped, wanted = ready(tmp_path, *(f"Camera Uploads/{n}.JPG" for n in "abc"))
    lib.items = [item(uuid="SIMILAR", fingerprint="other")]
    decide(tmp_path, skipped.key, "skip", "owner", "SIMILAR")
    decide(tmp_path, wanted.key, "import", "owner", "SIMILAR")
    run(tmp_path, lib, ledger)
    assert lib.imported == ["c.JPG"]


def test_a_similar_item_holds_a_file_back_even_if_it_was_never_compared(tmp_path, lib, ledger):
    ready(tmp_path, "Camera Uploads/a.JPG")
    lib.items = [item(uuid="SIMILAR", fingerprint="other")]
    run(tmp_path, lib, ledger)
    assert lib.imported == []


def test_a_stopped_import_is_not_repeated(tmp_path, lib, ledger):
    f, = ready(tmp_path, "Camera Uploads/a.JPG")
    fingerprint = lib.fingerprint_file(local_copy(tmp_path, f))
    ledger.record(f.key, IMPORTING, fingerprint)
    lib.items = [item(uuid="UUID", fingerprint=fingerprint)]
    run(tmp_path, lib, ledger)
    assert lib.imported == [] and lib.albums == {ALBUM: ["UUID"]}
    assert ledger.status(f.key) == "imported"


def test_an_old_plan_requires_fingerprint_evidence_to_file_a_stopped_import(tmp_path, lib, ledger):
    f, = ready(tmp_path, "Trip/a.JPG", action="have", lib_uuid="UUID")
    fingerprint = lib.fingerprint_file(local_copy(tmp_path, f))
    ledger.record(f.key, IMPORTING, fingerprint)
    lib.items = [item(uuid="UUID", fingerprint=fingerprint)]
    run(tmp_path, lib, ledger)
    assert lib.imported == [] and lib.albums == {ALBUM: ["UUID"], "Trip": ["UUID"]}
    assert ledger.status(f.key) == "imported"


def stop_and_run_again(out, lib, ledger, when):
    lib.stop = when
    with pytest.raises(KeyboardInterrupt):
        run(out, lib, ledger)
    lib.stop = ""
    run(out, lib, Ledger(out / "state.csv"))


def test_a_new_video_is_not_imported_twice_after_a_stop(tmp_path, lib, ledger):
    f, = ready(tmp_path, "Camera Uploads/a.MOV", kind="video")
    stop_and_run_again(tmp_path, lib, ledger, "after")
    assert lib.imported == ["a.MOV"] and lib.albums == {ALBUM: ["UUID-a.MOV"]}
    assert Ledger(tmp_path / "state.csv").status(f.key) == "imported"


@pytest.mark.parametrize("when", ["before", "after"])
def test_a_stopped_import_is_not_taken_for_the_older_video_it_was_compared_with(tmp_path, lib, ledger, when):
    """The owner chose to import it beside an older one of the same name and size."""
    f, = ready(tmp_path, "Camera Uploads/a.MOV", kind="video")
    lib.items = [item(uuid="OLDER", name="a.MOV", size=f.size, kind="video", fingerprint=None)]
    decide(tmp_path, f.key, "import", "owner", "OLDER")
    stop_and_run_again(tmp_path, lib, ledger, when)
    assert lib.imported == ["a.MOV"] and lib.albums == {ALBUM: ["UUID-a.MOV"]}


def test_a_damaged_download_keeps_the_trace_of_a_stopped_import(tmp_path, lib, ledger):
    f, = ready(tmp_path, "Camera Uploads/a.MOV", kind="video")
    ledger.record(f.key, "failed", "osxphotos import failed: stopped")
    content = local_copy(tmp_path, f).read_bytes()
    local_copy(tmp_path, f).write_bytes(b"x" * f.size)
    run(tmp_path, lib, ledger)
    write(local_copy(tmp_path, f), content)
    lib.items = [item(uuid="OURS", name="a.MOV", size=f.size, kind="video", fingerprint=content.decode())]
    run(tmp_path, lib, ledger)
    assert lib.imported == [] and ledger.status(f.key) == "imported"


@pytest.mark.parametrize("fetch_first", [False, True])
def test_retry_keeps_the_download_until_an_unconfirmed_video_is_reviewed(tmp_path, lib, ledger, monkeypatch, fetch_first):
    f, = ready(tmp_path, "Trip/clip.MOV", kind="video")
    older = item(uuid="OLD", name=f.name, size=f.size, kind="video", fingerprint=None)
    lib.items = [older]
    decide(tmp_path, f.key, "import", "owner", "OLD")
    lib.stop = "before"
    with pytest.raises(KeyboardInterrupt):
        run(tmp_path, lib, ledger)
    lib.stop = ""
    lib.items.append(item(uuid="UNRELATED", name=f.name, size=f.size, kind="video", fingerprint=None,
                          capture=T + timedelta(days=30)))
    if fetch_first:
        monkeypatch.setattr(photos, "load_library", lib.load_library)
        monkeypatch.setattr(pictures, "library_pictures", lambda uuids: {})
        monkeypatch.setattr(decisions, "cloud_picture", lambda out, f: None)
        assert cli.main(["--out", str(tmp_path), "fetch"]) == 0
        assert decisions.load_pairs(tmp_path)[f.key].lib_uuid == "UNRELATED"
        assert f.key not in decisions.load_decisions(tmp_path, {"UNRELATED"})
    resumed = Ledger(tmp_path / "state.csv")
    assert run(tmp_path, lib, resumed) == 1
    decide(tmp_path, f.key, "import", "owner", older.uuid)  # a review page left open from before recovery
    assert run(tmp_path, lib, resumed) == 1
    assert resumed.status(f.key) == fetch.RECOVERY_PENDING
    assert not lib.imported and not lib.albums and local_copy(tmp_path, f).exists()

    decide(tmp_path, f.key, "import", "owner", "UNRELATED")
    assert run(tmp_path, lib, resumed) == 0
    assert lib.albums["Trip"] == ["UUID-clip.MOV"]
    assert resumed.status(f.key) == "imported"


@pytest.mark.parametrize("pending", [False, True])
def test_failed_recovery_download_is_reported_and_can_be_retried(tmp_path, lib, ledger, monkeypatch, capsys, pending):
    f, = ready(tmp_path, "Trip/clip.MOV", kind="video")
    download_path = local_copy(tmp_path, f)
    content = download_path.read_bytes()
    download_path.unlink()
    lib.items = [item(uuid="POSSIBLE", name=f.name, size=f.size, kind="video", fingerprint=None)]
    ledger.record(f.key, fetch.RECOVERY_PENDING if pending else IMPORTING)
    monkeypatch.setattr(photos, "load_library", lib.load_library)
    monkeypatch.setattr(pictures, "library_pictures", lambda uuids: {})
    monkeypatch.setattr(decisions, "cloud_picture", lambda out, f: None)
    download = fetch.download
    contents = {}
    monkeypatch.setattr(fetch, "download", lambda out, files, state: download(out, files, state, gives(contents), plenty))

    assert cli.main(["--out", str(tmp_path), "fetch"]) == 1
    assert "1 file failed" in capsys.readouterr().out
    failed = Ledger(tmp_path / "state.csv")
    assert failed.status(f.key) == fetch.RECOVERY_PENDING
    assert "rclone copy failed" in failed.detail(f.key)
    contents[f] = content
    assert cli.main(["--out", str(tmp_path), "fetch"]) == 0
    retried = Ledger(tmp_path / "state.csv")
    assert retried.status(f.key) == fetch.RECOVERY_PENDING and retried.detail(f.key) == fetch.RECOVERY_DETAIL
    assert decisions.load_pairs(tmp_path)[f.key].lib_uuid == "POSSIBLE"


def test_copy_plan_does_not_keep_an_interrupted_import_waiting(tmp_path, lib, ledger, capsys):
    f, = ready(tmp_path, "Trip/clip.MOV", kind="video")
    twin = cloud_file(local_copy(tmp_path, f).read_bytes(), path="Camera Uploads/clip.MOV", kind="video")
    save_list(tmp_path, [f, twin])
    save_plan(tmp_path, [Plan(f, "copy", "same content"), Plan(twin, "fetch", "")])
    ledger.record(f.key, fetch.RECOVERY_PENDING, fetch.RECOVERY_DETAIL)
    ledger.record(twin.key, "imported", "UUID")

    assert run(tmp_path, lib, ledger) == 0
    assert "interrupted imports need review" not in capsys.readouterr().out


def test_import_limit_does_not_report_an_approved_recovery_as_undecided(tmp_path, lib, ledger, capsys):
    first, = ready(tmp_path, "Camera Uploads/first.JPG", capture=T + timedelta(days=2))
    content = b"the content of the recovered video"
    recovering = cloud_file(content, path="Camera Uploads/clip.MOV", kind="video")
    write(local_copy(tmp_path, recovering), content)
    save_list(tmp_path, [first, recovering])
    save_plan(tmp_path, [Plan(f, "fetch", "") for f in (first, recovering)])
    lib.items = [item(uuid="POSSIBLE", name=recovering.name, size=recovering.size, kind="video", fingerprint=None)]
    ledger.record(recovering.key, fetch.RECOVERY_PENDING, fetch.RECOVERY_DETAIL)
    decide(tmp_path, recovering.key, "import", "owner", "POSSIBLE")

    assert run(tmp_path, lib, ledger, limit=1) == 0
    assert lib.imported == [first.name]
    assert ledger.status(recovering.key) == fetch.RECOVERY_PENDING
    assert "interrupted imports need review" not in capsys.readouterr().out
    assert run(tmp_path, lib, ledger, limit=1) == 0
    assert lib.imported == [first.name, recovering.name]


@pytest.mark.parametrize("matched_existing", [False, True])
def test_status_reopens_a_missing_drive_copy_through_fetch(tmp_path, lib, ledger, monkeypatch, capsys, matched_existing):
    content = b"A plain text file that belongs in iCloud Drive"
    f = cloud_file(content, path="note.txt", kind="other", capture=None)
    root = paths.ICLOUD_DRIVE
    if matched_existing:
        write(root / "other.txt", content)
    write(local_copy(tmp_path, f), content)
    save_list(tmp_path, [f])
    save_plan(tmp_path, [Plan(f, "drive", "")])
    copy_to_drive(tmp_path, [f], root, ledger)
    original = Path(ledger.detail(f.key))
    assert ledger.status(f.key) == ("exists" if matched_existing else "copied")
    monkeypatch.setattr(photos, "load_library", list)
    monkeypatch.setattr(cli, "Photos", lambda: lib)
    monkeypatch.setattr(status, "upload_problem", lambda path: None)
    download = fetch.download
    monkeypatch.setattr(fetch, "download", lambda out, files, state: download(out, files, state, gives({f: content}), plenty))

    def command(*args):
        return cli.main(["--out", str(tmp_path), *args])

    assert command("status") == 0
    assert "Everything is accounted for" in capsys.readouterr().out
    original.unlink()
    assert command("status") == 0
    assert "iCloud Drive copy missing or changed" in capsys.readouterr().out
    assert "note.txt" in (tmp_path / "left.csv").read_text()
    assert command("fetch") == 0
    assert command("import", "--apply") == 0
    assert original.read_bytes() == content


def test_retries_restore_a_video_to_drive_even_if_photos_now_has_it(tmp_path, lib, ledger, monkeypatch):
    f, = ready(tmp_path, "Camera Uploads/a.AVI", kind="video")
    content = local_copy(tmp_path, f).read_bytes()
    lib.unplayable.add(f.name)
    assert run(tmp_path, lib, ledger) == 0
    dest = Path(ledger.detail(f.key))
    dest.write_bytes(b"a different file at the same path")
    lib.unplayable.clear()
    lib.items = [item(uuid="NEW", name=f.name, size=f.size, kind="video", fingerprint=content.decode())]
    monkeypatch.setattr(photos, "load_library", lib.load_library)
    monkeypatch.setattr(cli, "Photos", lambda: lib)
    download = fetch.download
    contents = {}
    monkeypatch.setattr(fetch, "download", lambda out, files, state: download(out, files, state, gives(contents), plenty))

    def command(*args):
        return cli.main(["--out", str(tmp_path), *args])

    assert command("fetch") == 1
    contents[f] = content
    assert command("fetch") == 0
    assert command("import", "--apply") == 1
    assert dest.read_bytes() == b"a different file at the same path"
    assert local_copy(tmp_path, f).read_bytes() == content
    dest.unlink()
    assert command("import", "--apply") == 0
    assert lib.imported == [] and dest.read_bytes() == content
    assert not decisions.load_pairs(tmp_path)


def test_an_unfiled_photo_deleted_since_does_not_stop_the_run(tmp_path, lib, ledger):
    f, = ready(tmp_path, "Camera Uploads/a.JPG")
    ledger.record(f.key, "unfiled", "DELETED")
    run(tmp_path, lib, ledger)
    assert ledger.status(f.key) == "imported" and lib.albums == {ALBUM: ["UUID-a.JPG"]}


def test_a_known_file_is_not_imported(tmp_path, lib, ledger):
    f, = ready(tmp_path, "Camera Uploads/a.JPG")
    lib.items = [item(uuid="OLD", fingerprint=lib.fingerprint_file(local_copy(tmp_path, f)))]
    run(tmp_path, lib, ledger)
    assert lib.imported == [] and lib.albums == {} and ledger.status(f.key) == "identical"


def test_a_damaged_download_is_never_imported(tmp_path, lib, ledger):
    f, = ready(tmp_path, "Camera Uploads/a.JPG")
    local_copy(tmp_path, f).write_bytes(b"x" * f.size)
    assert run(tmp_path, lib, ledger) == 1
    assert lib.imported == [] and ledger.status(f.key) == "failed" and not local_copy(tmp_path, f).exists()


def test_a_photo_with_no_date_is_set_aside(tmp_path, lib, ledger):
    f, = ready(tmp_path, "Trip/a.JPG", capture=None)
    lib.undated = {"a.JPG"}
    run(tmp_path, lib, ledger)
    assert lib.imported == [] and ledger.status(f.key) == "dateless" and local_copy(tmp_path, f).exists()


def test_a_video_this_mac_cannot_play_goes_to_icloud_drive(tmp_path, lib, ledger):
    f, = ready(tmp_path, "Camera Uploads/a.AVI", kind="video")
    lib.unplayable = {"a.AVI"}
    assert run(tmp_path, lib, ledger) == 0
    assert lib.imported == [] and ledger.status(f.key) == "copied"
    assert (paths.ICLOUD_DRIVE / "Mail.ru Cloud/Camera Uploads/a.AVI").exists()


@pytest.mark.parametrize("existing_conflict", [False, True])
def test_an_unplayable_video_keeps_its_drive_destination_after_a_conflict(tmp_path, lib, ledger, monkeypatch,
                                                                         existing_conflict):
    f, = ready(tmp_path, "Camera Uploads/clip.AVI", kind="video")
    dest = paths.ICLOUD_DRIVE / "Mail.ru Cloud" / f.path
    content = local_copy(tmp_path, f).read_bytes()
    write(dest, b"another file")
    if existing_conflict:
        ledger.record(f.key, "conflict", f"another file is there: {dest}")
    else:
        lib.unplayable.add(f.name)
        assert run(tmp_path, lib, ledger) == 1
        assert ledger.status(f.key) == fetch.DRIVE_FALLBACK
    dest.unlink()
    lib.items = [item(uuid="MATCH", name=f.name, kind="video", size=f.size, fingerprint=content.decode())]
    monkeypatch.setattr(photos, "load_library", lib.load_library)
    assert cli.main(["--out", str(tmp_path), "fetch"]) == 0
    assert run(tmp_path, lib, Ledger(ledger.path)) == 0
    assert dest.read_bytes() == content and not lib.imported


@pytest.mark.parametrize("deleted_when", ["before match", "after match", "never"])
def test_an_unfiled_photo_keeps_its_album_job_when_the_cloud_file_moves(tmp_path, lib, ledger, monkeypatch,
                                                                       deleted_when):
    content = b"a video that was imported before it moved"
    original = cloud_file(content, path="Trip/clip.MOV", kind="video")
    moved = cloud_file(content, path="New/clip.MOV", kind="video")
    ledger.record(original.key, "unfiled", "ORIGINAL")
    photo = item(uuid="ORIGINAL", name=moved.name, kind="video", size=moved.size, fingerprint=None)
    lib.items = [] if deleted_when == "before match" else [photo]
    save_list(tmp_path, [moved])
    monkeypatch.setattr(photos, "load_library", lib.load_library)
    assert cli.main(["--out", str(tmp_path), "match"]) == 0
    assert load_plan(tmp_path)[0].action == ("fetch" if deleted_when == "before match" else "copy")
    if deleted_when == "never":
        assert run(tmp_path, lib, Ledger(ledger.path)) == 0
        assert Ledger(ledger.path).status(original.key) == "imported"
        assert lib.albums == {ALBUM: ["ORIGINAL"], "Trip": ["ORIGINAL"]} and not lib.imported
    else:
        lib.items = []
        assert cli.main(["--out", str(tmp_path), "status"]) == 0
        assert "to download" in (tmp_path / "left.csv").read_text()
        download = fetch.download
        monkeypatch.setattr(fetch, "download", lambda out, wanted, state: download(
            out, wanted, state, rclone=gives({moved: content}), free=plenty))
        assert cli.main(["--out", str(tmp_path), "fetch"]) == 0
        assert run(tmp_path, lib, Ledger(ledger.path)) == 0
        assert Ledger(ledger.path).status(moved.key) == "imported" and lib.imported == [moved.name]


def test_a_reported_photos_rejection_retries_directly_to_drive(tmp_path, lib, ledger, monkeypatch):
    f, = ready(tmp_path, "Camera Uploads/a.DNG")
    dest = paths.ICLOUD_DRIVE / "Mail.ru Cloud" / f.path
    write(dest, b"different existing file")
    content = local_copy(tmp_path, f).read_bytes()
    attempted = []

    def reject(sources, report, *, skip_dups):
        attempted.extend(sources)
        report.write_text(json.dumps([{"filepath": str(p), "error": True, "imported": False} for p in sources]))
        return {p: ImportResult("error", "") for p in sources}

    monkeypatch.setattr(lib, "import_files", reject)
    assert run(tmp_path, lib, ledger) == 1
    assert ledger.status(f.key) == fetch.DRIVE_FALLBACK and dest.read_bytes() != content
    dest.unlink()
    assert run(tmp_path, lib, ledger) == 0
    assert len(attempted) == 1 and dest.read_bytes() == content


def test_a_batch_error_stays_retryable_in_photos(tmp_path, lib, ledger, monkeypatch):
    f, = ready(tmp_path, "Camera Uploads/a.DNG")

    def interrupted(*args, **kwargs):
        raise RuntimeError("Photos did not respond")

    monkeypatch.setattr(lib, "import_files", interrupted)
    assert run(tmp_path, lib, ledger) == 1
    assert fetch.import_may_have_run(f.key, ledger) and local_copy(tmp_path, f).exists()
    assert not (paths.ICLOUD_DRIVE / "Mail.ru Cloud").exists()


def test_a_video_set_aside_is_imported_once_this_mac_can_play_it(tmp_path, lib, ledger):
    f, = ready(tmp_path, "Camera Uploads/a.MOV", kind="video")
    ledger.record(f.key, "unplayable", "macOS can't play this video, so Photos won't take it")
    run(tmp_path, lib, ledger)
    assert lib.imported == ["a.MOV"] and ledger.status(f.key) == "imported"


def test_the_file_gets_its_capture_time(tmp_path, lib, ledger):
    """Photos dates a screenshot, with no date inside, by the file's own time."""
    ready(tmp_path, "Camera Uploads/a.PNG")
    run(tmp_path, lib, ledger)
    assert lib.file_times == {"a.PNG": T.replace(tzinfo=timezone.utc).timestamp()}


def test_a_file_outside_the_camera_folder_gets_its_album(tmp_path, lib, ledger):
    ready(tmp_path, "Trip/a.JPG", capture=None)
    run(tmp_path, lib, ledger)
    assert lib.albums == {ALBUM: ["UUID-a.JPG"], "Trip": ["UUID-a.JPG"]}


def test_the_download_stays_if_photos_did_not_confirm(tmp_path, lib, ledger):
    f, = ready(tmp_path, "Camera Uploads/a.JPG")
    lib.unconfirmed = {"a.JPG"}
    assert run(tmp_path, lib, ledger) == 1
    assert ledger.status(f.key) == "failed" and local_copy(tmp_path, f).exists()


def test_stops_if_photos_only_links_to_files(tmp_path, lib, ledger, monkeypatch):
    monkeypatch.setattr(importing, "IMPORT_CHUNK", 1)
    first, _ = ready(tmp_path, "Camera Uploads/a.JPG", "Camera Uploads/b.JPG")
    lib.linked = {"a.JPG", "b.JPG"}
    with pytest.raises(MdiskError, match="(?s)Copy items to the Photos library.*delete"):
        run(tmp_path, lib, ledger)
    assert lib.imported == ["a.JPG"] and local_copy(tmp_path, first).exists()


def test_photos_that_does_not_answer_is_told_in_one_line(tmp_path, lib, ledger, monkeypatch):
    def stuck():
        raise RuntimeError("Photos did not respond.")

    ready(tmp_path, "Camera Uploads/a.JPG")
    monkeypatch.setattr(lib, "open_photos", stuck)
    with pytest.raises(MdiskError, match="did not respond"):
        run(tmp_path, lib, ledger)


def test_stops_while_photos_still_uploads_a_lot(tmp_path, lib, ledger):
    ready(tmp_path, "Camera Uploads/a.JPG")
    lib.backlog = 1001
    with pytest.raises(MdiskError, match="1,001"):
        run(tmp_path, lib, ledger)
    assert lib.imported == []


def test_stops_before_the_reserve_is_touched(tmp_path, lib, ledger):
    ready(tmp_path, "Camera Uploads/a.JPG")
    with pytest.raises(NoRoom):
        run(tmp_path, lib, ledger, free=lambda path: (1000 * GB, 15 * GB))
    assert lib.imported == []


def free_disk(out, spare):
    """What is left of a disk where `spare` bytes over the reserve are free before anything is deleted."""
    def held():
        return sum(p.stat().st_size for p in (out / "files").rglob("*") if p.is_file())

    before = held()
    return lambda path: (1000 * GB, 15 * GB + spare + before - held())


def test_little_room_means_smaller_steps(tmp_path, lib, ledger):
    files = ready(tmp_path, *(f"Camera Uploads/{n}.JPG" for n in "abcde"))
    run(tmp_path, lib, ledger, free=free_disk(tmp_path, 2 * files[0].size))
    assert lib.imported == ["a.JPG", "b.JPG", "c.JPG", "d.JPG", "e.JPG"]


def test_a_file_with_no_room_does_not_hold_up_the_others(tmp_path, lib, ledger):
    big, small = ready(tmp_path, "Trip/a long name makes a bigger file.JPG", "Camera Uploads/b.JPG")
    with pytest.raises(NoRoom):
        run(tmp_path, lib, ledger, free=lambda path: (1000 * GB, 15 * GB + small.size))
    assert lib.imported == ["b.JPG"] and ledger.status(big.key) is None


def test_limit_counts_files(tmp_path, lib, ledger):
    ready(tmp_path, *(f"Camera Uploads/{n}.JPG" for n in "abcde"))
    run(tmp_path, lib, ledger, limit=2)
    assert lib.imported == ["a.JPG", "b.JPG"]
    run(tmp_path, lib, ledger, limit=2)
    assert lib.imported == ["a.JPG", "b.JPG", "c.JPG", "d.JPG"]


def test_a_small_first_try_has_files_of_every_kind(tmp_path, lib, ledger):
    ready(tmp_path, *(f"Trip/{n}.JPG" for n in "abc"), *(f"Camera Uploads/{n}.JPG" for n in "def"),
          "Camera Uploads/g.HEIC", "Camera Uploads/h.heic", "Camera Uploads/i.MOV")
    run(tmp_path, lib, ledger, limit=5)
    assert sorted(lib.imported) == ["a.JPG", "b.JPG", "d.JPG", "g.HEIC", "i.MOV"]


def test_a_time_photos_shows_differently_is_listed(tmp_path, ledger):
    files = [make_file(path=f"Camera Uploads/{n}.JPG", md5=n * 40) for n in "abcd"]
    for f, uuid in zip(files, "ABCD"):
        ledger.record(f.key, "imported" if uuid != "D" else "identical", uuid)
    items = [item(uuid="A", capture=T + timedelta(hours=3)), item(uuid="B", capture=T + timedelta(seconds=1)),
             item(uuid="C"), item(uuid="D", capture=T + timedelta(hours=3))]
    wrong, = wrong_times(files, items, ledger)
    assert (wrong.file, wrong.uuid, wrong.hours) == (files[0], "A", 3)


def test_wrong_times_are_saved(tmp_path, lib, ledger):
    ready(tmp_path, "Camera Uploads/a.JPG", capture=T + timedelta(hours=-5))
    run(tmp_path, lib, ledger)
    with (tmp_path / "wrong-times.csv").open() as f:
        row, = csv.DictReader(f)
    assert (row["path"], row["hours"]) == ("Camera Uploads/a.JPG", "5.0")


# iCloud Drive

def test_a_file_photos_cannot_take_goes_to_icloud_drive(tmp_path, lib, ledger):
    f, = ready(tmp_path, "map.kmz", action="drive", kind="other")
    run(tmp_path, lib, ledger)
    copied = paths.ICLOUD_DRIVE / "Mail.ru Cloud/map.kmz"
    assert copied.read_bytes() == b"the content of map.kmz, long enough"
    assert ledger.status(f.key) == "copied" and not local_copy(tmp_path, f).exists() and lib.imported == []


def test_an_existing_drive_file_is_not_overwritten(tmp_path, ledger):
    f, = ready(tmp_path, "map.kmz", action="drive", kind="other")
    root = tmp_path / "Drive"
    mine = write(root / "Mail.ru Cloud/map.kmz", b"mine")
    copy_to_drive(tmp_path, [f], root, ledger)
    assert mine.read_bytes() == b"mine" and ledger.status(f.key) == "conflict"
    assert local_copy(tmp_path, f).exists()


def test_a_file_where_the_folder_goes_is_a_conflict(tmp_path, ledger):
    f, = ready(tmp_path, "Docs/map.kmz", action="drive", kind="other")
    root = tmp_path / "Drive"
    mine = write(root / "Mail.ru Cloud/Docs", b"mine")
    copy_to_drive(tmp_path, [f], root, ledger)
    assert mine.read_bytes() == b"mine" and ledger.status(f.key) == "conflict"


def test_same_content_elsewhere_in_drive_is_not_copied(tmp_path, ledger):
    f, = ready(tmp_path, "map.kmz", action="drive", kind="other")
    root = tmp_path / "Drive"
    write(root / "Maps/renamed.kmz", local_copy(tmp_path, f).read_bytes())
    write(root / "Maps/same size.kmz", b"x" * f.size)
    copy_to_drive(tmp_path, [f], root, ledger)
    assert ledger.status(f.key) == "exists" and not (root / "Mail.ru Cloud").exists()


def test_drive_matches_short_files_by_size_as_well_as_checksum(tmp_path, ledger):
    root = paths.ICLOUD_DRIVE
    empty = write(root / "existing.bin", b"")
    short = make_file(path="one-byte.bin", kind="other", size=1, md5=mailru_hash(empty))
    same = make_file(path="empty.bin", kind="other", size=0, md5=short.md5)
    write(local_copy(tmp_path, short), bytes(1))
    write(local_copy(tmp_path, same), b"")
    copy_to_drive(tmp_path, [short, same], root, ledger)
    assert ledger.status(short.key) == "copied" and Path(ledger.detail(short.key)).read_bytes() == bytes(1)
    assert ledger.status(same.key) == "exists" and Path(ledger.detail(same.key)) == empty


def test_without_icloud_drive_nothing_is_copied(tmp_path, ledger):
    f, = ready(tmp_path, "map.kmz", action="drive", kind="other")
    with pytest.raises(MdiskError, match="iCloud Drive"):
        copy_to_drive(tmp_path, [f], tmp_path / "missing", ledger)
    assert not (tmp_path / "missing").exists()


def test_a_drive_file_in_two_folders_is_copied_once(tmp_path, ledger):
    content = b"the content of a note, long enough"
    files = [cloud_file(content, path=f"{folder}/readme.txt", kind="other") for folder in "AB"]
    write(local_copy(tmp_path, files[0]), content)
    root = tmp_path / "Drive"
    root.mkdir()
    copy_to_drive(tmp_path, files, root, ledger)
    assert [ledger.status(f.key) for f in files] == ["copied", "exists"]


@pytest.mark.parametrize("limit", [None, 1])
def test_separate_drive_restores_can_share_one_download(tmp_path, lib, ledger, limit):
    content = b"one revision of the same Readme file"
    files = [cloud_file(content, path=f"{folder}/Readme.txt", kind="other") for folder in "AB"]
    destinations = [paths.ICLOUD_DRIVE / f.path for f in files]
    for f, dest in zip(files, destinations):
        ledger.record(f.key, "copied", str(dest))
    fetch.reopen_missing_drive(files, paths.ICLOUD_DRIVE, ledger)
    save_list(tmp_path, files)
    save_plan(tmp_path, [Plan(f, "drive", "") for f in files])
    fetch.download(tmp_path, files, ledger, rclone=gives(dict.fromkeys(files, content)), free=plenty)
    assert run(tmp_path, lib, ledger, limit=limit) == 0
    if limit is not None:
        staged = local_copy(tmp_path, files[1])
        assert staged.exists() and not staged.samefile(destinations[0])
        assert run(tmp_path, lib, ledger, limit=limit) == 0
    assert [dest.read_bytes() for dest in destinations] == [content, content]
    assert not local_copy(tmp_path, files[0]).exists()
    destinations[0].write_bytes(b"changed in place")
    assert destinations[1].read_bytes() == content


@pytest.mark.parametrize("photos_state", ["new", "fingerprint during fetch", "fingerprint during apply", "report"])
@pytest.mark.parametrize("limit", [None, 1])
def test_photos_and_drive_restore_can_use_one_download(tmp_path, lib, ledger, monkeypatch, photos_state, limit):
    content = b"the content of the photo, long enough"
    photo = cloud_file(content, path="Camera Uploads/same.JPG")
    old = cloud_file(content, path="Old/same.JPG", capture=None)
    dest = paths.ICLOUD_DRIVE / "Mail.ru Cloud" / old.local_path
    staged = write(local_copy(tmp_path, photo), content)
    save_list(tmp_path, [photo, old])
    save_plan(tmp_path, [Plan(photo, "fetch", ""), Plan(old, "copy", "same content as another Cloud file")])
    fetch.note_drive_restore(old.key, dest, ledger)
    if photos_state.startswith("fingerprint"):
        lib.items = [item(uuid="KNOWN", fingerprint=content.decode())]
    if photos_state == "fingerprint during fetch":
        monkeypatch.setattr(photos, "load_library", lib.load_library)
        cli._compare(tmp_path, load_plan(tmp_path), ledger)
        assert staged.exists()
    if photos_state == "report":
        lib.items = [item(uuid="FROM-REPORT", fingerprint=None)]
        ledger.record(photo.key, IMPORTING)
        write(tmp_path / "photos/reports/batch-interrupted.json",
              json.dumps([{"filepath": str(staged.resolve()), "uuid": "FROM-REPORT", "imported": True}]).encode())

    assert run(tmp_path, lib, ledger, limit=limit) == 0
    if photos_state == "new" and limit is not None:
        assert staged.exists() and not dest.exists()
        assert run(tmp_path, lib, ledger, limit=limit) == 0
    assert ledger.in_photos(photo.key) and dest.read_bytes() == content
    assert not staged.exists()


def test_a_drive_restore_keeps_the_download_for_an_undecided_photo(tmp_path, lib, ledger):
    content = b"the content of the photo, long enough"
    photo = cloud_file(content, path="Camera Uploads/same.JPG")
    old = cloud_file(content, path="Old/same.JPG", capture=None)
    dest = paths.ICLOUD_DRIVE / "Mail.ru Cloud" / old.local_path
    staged = write(local_copy(tmp_path, photo), content)
    save_list(tmp_path, [photo, old])
    save_plan(tmp_path, [Plan(photo, "fetch", ""), Plan(old, "copy", "same content as another Cloud file")])
    fetch.note_drive_restore(old.key, dest, ledger)
    lib.items = [item(uuid="SIMILAR", fingerprint=None)]

    assert run(tmp_path, lib, ledger) == 0
    assert lib.imported == [] and dest.read_bytes() == staged.read_bytes() == content
    decide(tmp_path, photo.key, "import", "owner", "SIMILAR")
    assert run(tmp_path, lib, ledger) == 0
    assert lib.imported == [photo.name] and not staged.exists()


def test_drive_copy_leaves_the_download_if_there_is_no_room_for_an_independent_copy(tmp_path, ledger):
    f, = ready(tmp_path, "map.kmz", action="drive", kind="other")
    root = paths.ICLOUD_DRIVE
    with pytest.raises(NoRoom, match="copy map.kmz to iCloud Drive"):
        copy_to_drive(tmp_path, [f], root, ledger, free=lambda path: (1000 * GB, 15 * GB))
    assert list(root.iterdir()) == [] and local_copy(tmp_path, f).is_file()


@pytest.mark.parametrize("path", ["Work.nosync/plan.zip", "Trip/Thumbs.db"])
def test_a_file_icloud_would_not_upload_is_not_called_done(tmp_path, ledger, path):
    f, = ready(tmp_path, path, action="drive", kind="other")
    root = tmp_path / "Drive"
    root.mkdir()
    copy_to_drive(tmp_path, [f], root, ledger)
    assert ledger.status(f.key) == "excluded" and list(root.iterdir()) == []
    assert outcome(Plan(f, "drive", ""), ledger, "import") not in FINISHED


@pytest.mark.parametrize("folder", ["Links", "Work.nosync"])
def test_a_copy_that_is_not_in_icloud_does_not_count(tmp_path, ledger, folder):
    f, = ready(tmp_path, "map.kmz", action="drive", kind="other")
    root = tmp_path / "Drive"
    content = local_copy(tmp_path, f).read_bytes()
    if folder == "Links":
        (root / folder).mkdir(parents=True)
        (root / folder / "map.kmz").symlink_to(write(tmp_path / "Documents/map.kmz", content))
    else:
        write(root / folder / "map.kmz", content)
    copy_to_drive(tmp_path, [f], root, ledger)
    assert ledger.status(f.key) == "copied"
