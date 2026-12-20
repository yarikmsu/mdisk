from datetime import datetime, timezone
from types import SimpleNamespace

import osxphotos

from mdisk import photos
from mdisk.cli import Photos
from ydisk import library


def photo(uuid, **overrides):
    fields = dict(uuid=uuid, shared=False, isreference=False, intrash=False, ismovie=False, location=(None, None),
                  date=datetime(2019, 5, 28, 11, 33, 21, tzinfo=timezone.utc), tzname="UTC", original_filesize=1000,
                  original_filename=f"{uuid}.HEIC", fingerprint=uuid, burst_photos=[], incloud=True)
    return SimpleNamespace(**fields | overrides)


def test_the_hidden_frames_of_a_burst_count_as_in_the_library(monkeypatch):
    hidden, deleted = photo("HIDDEN", incloud=False), photo("DELETED", intrash=True)
    key, picked = photo("KEY"), photo("PICKED")
    key.burst_photos, picked.burst_photos = [picked, hidden, deleted], [key, hidden, deleted]
    monkeypatch.setattr(library, "_all_photos", lambda: [key, picked, photo("OTHER")])
    assert {item.uuid: item.incloud for item in photos.load_library()} == {
        "KEY": True, "PICKED": True, "OTHER": True, "HIDDEN": False}


def test_a_hidden_frame_is_found_by_its_id_but_a_deleted_one_is_not(monkeypatch):
    library_has = [photo("HIDDEN"), photo("DELETED", intrash=True), photo("LINK", isreference=True),
                   photo("OLD LINK", isreference=True, intrash=True)]
    monkeypatch.setattr(photos, "by_uuid", lambda uuids: [p for p in library_has if p.uuid in uuids and not p.intrash])
    uuids = [p.uuid for p in library_has]
    assert Photos().existing_uuids(uuids) == {"HIDDEN"} and Photos().referenced_uuids(uuids) == {"LINK"}


def test_by_uuid_asks_for_hidden_frames_and_leaves_out_the_trash(monkeypatch):
    class Database:
        def photos_by_uuid(self, uuids):
            return [photo("HIDDEN"), photo("DELETED", intrash=True)]

    monkeypatch.setattr(osxphotos, "PhotosDB", Database)
    assert [p.uuid for p in photos.by_uuid(["HIDDEN", "DELETED"])] == ["HIDDEN"]
