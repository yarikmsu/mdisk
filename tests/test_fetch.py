import pytest

from conftest import cloud_file, gives, never_called, write
from mdisk import fetch
from mdisk.cloud import CloudError
from mdisk.fetch import NoRoom, download, local_copy, reopen_deleted, settle_known
from ydisk.state import IMPORTING, Ledger

GOOD = b"the content of a photo, long enough"
OTHER = b"the content of another photo, longer"
GB = 10**9


@pytest.fixture
def ledger(tmp_path):
    return Ledger(tmp_path / "state.csv")


def plenty(path):
    return 1000 * GB, 1000 * GB


def test_a_damaged_download_is_replaced(tmp_path, ledger):
    f = cloud_file(GOOD)
    write(local_copy(tmp_path, f), b"half")
    download(tmp_path, [f], ledger, rclone=gives({f: GOOD}), free=plenty)
    assert local_copy(tmp_path, f).read_bytes() == GOOD


def test_a_file_that_arrives_damaged_is_failed_and_removed(tmp_path, ledger):
    f = cloud_file(GOOD)
    download(tmp_path, [f], ledger, rclone=gives({f: b"bad"}), free=plenty)
    assert ledger.status(f.key) == "failed" and "checksum" in ledger.detail(f.key)
    assert not [p for p in (tmp_path / "files").rglob("*") if p.is_file()]
    assert not [p for p in (tmp_path / "incoming").rglob("*") if p.is_file()]


def test_a_good_download_is_not_fetched_again(tmp_path, ledger):
    f = cloud_file(GOOD)
    write(local_copy(tmp_path, f), GOOD)
    download(tmp_path, [f], ledger, rclone=never_called, free=plenty)
    assert local_copy(tmp_path, f).read_bytes() == GOOD


def test_one_missing_file_does_not_fail_the_others(tmp_path, ledger):
    here, gone = cloud_file(GOOD, path="Trip/a.jpg"), cloud_file(OTHER, path="Trip/b.jpg")
    download(tmp_path, [here, gone], ledger, rclone=gives({here: GOOD}), free=plenty)
    assert local_copy(tmp_path, here).read_bytes() == GOOD
    assert (ledger.status(here.key), ledger.status(gone.key)) == (None, "failed")


def test_a_failed_download_that_works_later_is_no_longer_failed(tmp_path, ledger):
    f = cloud_file(GOOD)
    download(tmp_path, [f], ledger, rclone=gives({}), free=plenty)
    assert ledger.status(f.key) == "failed"
    download(tmp_path, [f], ledger, rclone=gives({f: GOOD}), free=plenty)
    assert ledger.status(f.key) == "downloaded"


@pytest.mark.parametrize("before, after", [
    (None, "downloaded"), (IMPORTING, IMPORTING), (fetch.RECOVERY_PENDING, fetch.RECOVERY_PENDING),
    (fetch.DRIVE_FALLBACK, fetch.DRIVE_FALLBACK), (fetch.DRIVE_RESTORE, fetch.DRIVE_RESTORE),
])
def test_a_verified_cached_file_clears_the_download_error(tmp_path, ledger, before, after):
    f = cloud_file(GOOD)
    destination = tmp_path / "Drive" / f.name
    if before == fetch.DRIVE_RESTORE:
        fetch.note_drive_restore(f.key, destination, ledger)
    elif before:
        ledger.record(f.key, before)
    fetch.note(f, "network unavailable", ledger)
    assert fetch.download_failed(f.key, ledger)
    write(local_copy(tmp_path, f), GOOD)
    download(tmp_path, [f], ledger, rclone=never_called, free=plenty)
    assert ledger.status(f.key) == after and not fetch.download_failed(f.key, ledger)
    if after == fetch.DRIVE_RESTORE:
        assert fetch.drive_restore(f.key, ledger) == (destination, "")


def test_stops_when_nothing_arrives_at_all(tmp_path, ledger, monkeypatch):
    monkeypatch.setattr(fetch, "GROUP_FILES", 2)
    files = [cloud_file(GOOD, path=f"Trip/{n}.jpg", md5=f"{n}" * 40) for n in range(4)]
    with pytest.raises(CloudError):
        download(tmp_path, files, ledger, rclone=gives({}), free=plenty)
    assert ledger.status(files[2].key) is None


def test_stops_before_the_reserve_is_touched(tmp_path, ledger):
    f = cloud_file(GOOD, size=2 * GB)
    with pytest.raises(NoRoom):
        download(tmp_path, [f], ledger, rclone=never_called, free=lambda path: (1000 * GB, 16 * GB))


def test_same_name_in_two_folders_and_decomposed_letters(tmp_path, ledger):
    contents = {cloud_file(c, path=path): c for path, c in (
        ("Trip/чай (1).jpg", GOOD), ("Other/чай (1).jpg", OTHER),
        ("Trip/ча\u0438\u0306 (1).jpg", GOOD + b"3"), ("Trip/ЧАЙ (1).JPG", GOOD + b"4"))}
    download(tmp_path, list(contents), ledger, rclone=gives(contents), free=plenty)
    assert {f: local_copy(tmp_path, f).read_bytes() for f in contents} == contents


def test_a_known_fingerprint_settles_the_file(tmp_path, ledger, monkeypatch):
    known, new = cloud_file(GOOD, path="Trip/a.jpg"), cloud_file(OTHER, path="Trip/b.jpg")
    for f, content in ((known, GOOD), (new, OTHER)):
        write(local_copy(tmp_path, f), content)
    monkeypatch.setattr(fetch, "fingerprint_file", lambda path: path.read_bytes().decode())
    assert settle_known(tmp_path, [known, new], {GOOD.decode(): "UUID"}, ledger) == 1
    assert (ledger.status(known.key), ledger.detail(known.key)) == ("identical", "UUID")
    assert not local_copy(tmp_path, known).exists()
    assert ledger.status(new.key) is None and local_copy(tmp_path, new).exists()


def test_a_known_file_that_a_stopped_import_brought_still_waits_for_its_album(tmp_path, ledger, monkeypatch):
    f = cloud_file(GOOD)
    write(local_copy(tmp_path, f), GOOD)
    ledger.record(f.key, IMPORTING, "FP")
    monkeypatch.setattr(fetch, "fingerprint_file", lambda path: "FP")
    settle_known(tmp_path, [f], {"FP": "UUID"}, ledger)
    assert (ledger.status(f.key), ledger.detail(f.key)) == ("unfiled", "UUID")


def test_a_failed_download_keeps_the_trace_of_a_stopped_import(tmp_path, ledger, monkeypatch):
    f = cloud_file(GOOD)
    ledger.record(f.key, IMPORTING, "FP")
    download(tmp_path, [f], ledger, rclone=gives({}), free=plenty)
    assert ledger.status(f.key) == "failed"
    download(tmp_path, [f], ledger, rclone=gives({f: GOOD}), free=plenty)
    monkeypatch.setattr(fetch, "fingerprint_file", lambda path: "FP")
    settle_known(tmp_path, [f], {"FP": "UUID"}, ledger)
    assert ledger.status(f.key) == "unfiled"


def test_a_settled_file_opens_again_once_the_library_item_is_gone(ledger):
    for key, status, uuid in (("a", "identical", "HERE"), ("b", "identical", "GONE"), ("c", "imported", "GONE")):
        ledger.record(key, status, uuid)
    assert reopen_deleted(ledger, {"HERE"}) == 1
    assert [ledger.done(key) for key in "abc"] == [True, False, True]  # an import the owner deleted stays deleted
