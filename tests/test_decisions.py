import threading
from datetime import timedelta

import pytest
from PIL import Image

from conftest import T, draw, item, make_file, save_picture
from mdisk import decisions
from mdisk.decisions import choices, compare, decide, load_decisions, load_pairs
from mdisk.fetch import local_copy
from mdisk.pictures import LibPicture
from mdisk.rules import Plan
from ydisk.state import Ledger


@pytest.fixture
def ledger(tmp_path):
    return Ledger(tmp_path / "state.csv")


@pytest.fixture
def photos(tmp_path):
    """The library's pictures: photos.add(uuid, image)."""
    class Photos(dict):
        def add(self, uuid, image, size=None):
            width, height = size or image.size
            thumbnail = save_picture(tmp_path / f"library/{uuid}.jpg", image)
            self[uuid] = LibPicture(uuid, "IMG_0001.JPG", "2019-05-28 14:33:21", 1000, width * height, thumbnail)

        def __call__(self, uuids):
            return {uuid: self[uuid] for uuid in uuids if uuid in self}

    return Photos()


def fetched(tmp_path, image: Image.Image, **overrides) -> Plan:
    """A downloaded Cloud file with this picture."""
    path = save_picture(tmp_path / "made.jpg", image, quality=80)
    f = make_file(**{"size": path.stat().st_size, **overrides})
    local_copy(tmp_path, f).parent.mkdir(parents=True, exist_ok=True)
    path.rename(local_copy(tmp_path, f))
    return Plan(f, "fetch", "")


def test_the_same_picture_is_marked_as_already_there(tmp_path, photos, ledger):
    p = fetched(tmp_path, draw((400, 300)))
    photos.add("A", draw())
    compare(tmp_path, [p], [item(uuid="A")], photos, ledger)
    d = load_decisions(tmp_path, {"A"})[p.file.key]
    assert (d.choice, d.by, d.lib_uuid) == ("skip", "auto", "A")


@pytest.mark.parametrize("ext", ["GIF", "PNG", "WEBP", "TIFF"])
def test_multiple_frames_require_review_even_with_an_old_automatic_mark(tmp_path, photos, ledger, ext):
    first = Image.new("RGB", (128, 128), "red")
    later = Image.new("RGB", (128, 128), "blue")
    source = tmp_path / f"animation.{ext}"
    first.save(source, save_all=True, append_images=[later], duration=200)
    f = make_file(path=f"Camera Uploads/{source.name}", size=source.stat().st_size)
    target = local_copy(tmp_path, f)
    target.parent.mkdir(parents=True)
    source.rename(target)
    photos.add("A", first)
    plans, items = [Plan(f, "fetch", "")], [item(uuid="A", size=f.size + 10)]
    decide(tmp_path, f.key, "skip", "auto", "A")
    assert choices(tmp_path, plans, items, ledger) == {f.key: ""}
    pair, = compare(tmp_path, plans, items, photos, ledger)
    assert pair.same and f.key not in load_decisions(tmp_path, {"A"})


def test_the_closest_of_a_burst_is_chosen(tmp_path, photos, ledger):
    p = fetched(tmp_path, draw(seed=2))
    for seed, uuid in enumerate("ABC", 1):
        photos.add(uuid, draw(seed=seed))
    compare(tmp_path, [p], [item(uuid=u) for u in "ABC"], photos, ledger)
    assert load_pairs(tmp_path)[p.file.key].lib_uuid == "B"


def test_a_different_picture_waits_for_the_owner(tmp_path, photos, ledger):
    p = fetched(tmp_path, draw(seed=2))
    photos.add("A", draw())
    compare(tmp_path, [p], [item(uuid="A")], photos, ledger)
    assert p.file.key in load_pairs(tmp_path) and load_decisions(tmp_path, {"A"}) == {}


def test_a_bigger_cloud_version_waits_for_the_owner(tmp_path, photos, ledger):
    p = fetched(tmp_path, draw())
    photos.add("A", draw((400, 300)))
    compare(tmp_path, [p], [item(uuid="A")], photos, ledger)
    assert load_pairs(tmp_path)[p.file.key].bigger and load_decisions(tmp_path, {"A"}) == {}


def test_a_video_waits_for_the_owner(tmp_path, photos, ledger):
    p = fetched(tmp_path, draw(), kind="video")
    photos.add("A", draw())
    compare(tmp_path, [p], [item(uuid="A", kind="video")], photos, ledger)
    assert p.file.key in load_pairs(tmp_path) and load_decisions(tmp_path, {"A"}) == {}


def test_a_photo_that_looks_like_a_video_waits_for_the_owner(tmp_path, photos, ledger):
    p = fetched(tmp_path, draw((400, 300)))
    photos.add("A", draw())
    compare(tmp_path, [p], [item(uuid="A", kind="video")], photos, ledger)
    assert load_decisions(tmp_path, {"A"}) == {}


def test_no_picture_in_the_library_waits_for_the_owner(tmp_path, photos, ledger):
    p = fetched(tmp_path, draw())
    compare(tmp_path, [p], [item(uuid="A")], photos, ledger)
    pair = load_pairs(tmp_path)[p.file.key]
    assert (pair.lib_uuid, pair.mean) == ("A", None) and load_decisions(tmp_path, {"A"}) == {}


def test_similar_same_size_photo_requires_review_even_with_an_old_auto_mark(tmp_path, photos, ledger):
    p = fetched(tmp_path, draw())
    photos.add("A", draw())
    items = [item(uuid="A", size=p.file.size)]
    decide(tmp_path, p.file.key, "skip", "auto", "A")
    assert choices(tmp_path, [p], items, ledger) == {p.file.key: ""}
    compare(tmp_path, [p], items, photos, ledger)
    assert load_pairs(tmp_path)[p.file.key].same
    assert load_decisions(tmp_path, {"A"}) == {}


def test_two_look_alikes_of_one_item_wait(tmp_path, photos, ledger):
    plans = [fetched(tmp_path, draw((400, 300)), path=f"Camera Uploads/{n}.JPG", md5=n * 40) for n in "bc"]
    photos.add("A", draw())
    compare(tmp_path, plans, [item(uuid="A")], photos, ledger)
    assert len(load_pairs(tmp_path)) == 2 and load_decisions(tmp_path, {"A"}) == {}


def test_nothing_similar_gives_no_pair(tmp_path, photos, ledger):
    p = fetched(tmp_path, draw())
    compare(tmp_path, [p], [item(uuid="A", capture=T + timedelta(days=9, minutes=7))], photos, ledger)
    assert load_pairs(tmp_path) == {}


def test_every_item_of_the_same_size_is_compared(tmp_path, photos, ledger):
    """Photos may have the same video at a time that is no whole hour away, and without a fingerprint."""
    p = fetched(tmp_path, draw(), kind="video")
    photos.add("A", draw())
    same_size = item(uuid="A", size=p.file.size, kind="video", capture=T + timedelta(hours=5, minutes=30))
    compare(tmp_path, [p], [same_size, item(uuid="B", size=p.file.size, capture=T + timedelta(days=9))], photos, ledger)
    assert load_pairs(tmp_path)[p.file.key].lib_uuid == "A"


def test_a_look_alike_still_waits_once_the_other_one_is_imported(tmp_path, photos, ledger):
    first, second = (fetched(tmp_path, draw((400, 300)), path=f"Camera Uploads/{n}.JPG", md5=n * 40) for n in "bc")
    photos.add("A", draw())
    decide(tmp_path, first.file.key, "import", "owner", "A")
    ledger.record(first.file.key, "imported", "NEW")
    compare(tmp_path, [first, second], [item(uuid="A")], photos, ledger)
    assert set(load_decisions(tmp_path, {"A"})) == {first.file.key}


def test_a_look_alike_of_an_item_settled_by_fingerprint_waits(tmp_path, photos, ledger):
    p = fetched(tmp_path, draw((400, 300)))
    ledger.record("Camera Uploads/first.JPG#b", "identical", "A")
    photos.add("A", draw())
    compare(tmp_path, [p], [item(uuid="A")], photos, ledger)
    assert load_decisions(tmp_path, {"A"}) == {}


def test_choices_saved_at_the_same_time_are_all_kept(tmp_path):
    threads = [threading.Thread(target=decide, args=(tmp_path, f"k{n}", "import", "owner", "A")) for n in range(40)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(load_decisions(tmp_path, set())) == 40


def test_outside_the_camera_folder_the_date_inside_the_file_counts(tmp_path, photos, ledger, monkeypatch):
    p = fetched(tmp_path, draw(), path="Trip/a.jpg", capture=None)
    photos.add("A", draw())
    monkeypatch.setattr(decisions, "taken_inside", lambda path, kind: T)
    compare(tmp_path, [p], [item(uuid="A", capture=T)], photos, ledger)
    assert load_pairs(tmp_path)[p.file.key].lib_uuid == "A"


def test_the_date_inside_a_video_counts_too(tmp_path, photos, ledger, monkeypatch):
    p = fetched(tmp_path, draw(), path="Trip/a.MOV", kind="video", capture=None)
    monkeypatch.setattr(decisions, "taken_inside", lambda path, kind: T if kind == "video" else None)
    assert choices(tmp_path, [p], [item(uuid="A", kind="video")], ledger) == {p.file.key: ""}


def test_what_this_tool_imported_is_not_compared_with(tmp_path, photos, ledger):
    p = fetched(tmp_path, draw(seed=2))
    photos.add("OURS", draw())
    ledger.record("Camera Uploads/other.JPG#1", "imported", "OURS")
    compare(tmp_path, [p], [item(uuid="OURS")], photos, ledger)
    assert load_pairs(tmp_path) == {}


def test_owner_choice_is_not_replaced_by_auto(tmp_path, photos, ledger):
    p = fetched(tmp_path, draw((400, 300)))
    photos.add("A", draw())
    for choice, left in (("import", ["import"]), ("", [])):  # "": the owner took back what auto had marked
        decide(tmp_path, p.file.key, choice, "owner", "A")
        compare(tmp_path, [p], [item(uuid="A")], photos, ledger)
        assert [d.choice for d in load_decisions(tmp_path, {"A"}).values()] == left


def test_an_automatic_mark_goes_when_it_no_longer_holds(tmp_path, photos, ledger):
    p = fetched(tmp_path, draw((400, 300)))
    decide(tmp_path, p.file.key, "skip", "auto", "A")
    photos.add("A", draw(seed=2))
    compare(tmp_path, [p], [item(uuid="A")], photos, ledger)
    assert load_decisions(tmp_path, {"A"}) == {}


def test_skip_is_void_once_the_library_item_is_gone(tmp_path):
    decide(tmp_path, "k", "skip", "owner", "UUID")
    assert load_decisions(tmp_path, {"UUID"})["k"].choice == "skip"
    assert "k" not in load_decisions(tmp_path, set())


def test_import_holds_whatever_happens_to_the_library_item(tmp_path):
    decide(tmp_path, "k", "import", "owner", "UUID")
    assert load_decisions(tmp_path, set())["k"].choice == "import"


def imported_before(ledger):
    """The library item OURS, brought by an earlier run from another Cloud file."""
    ledger.record("Camera Uploads/first.JPG#1", "imported", "OURS")
    return item(uuid="OURS")


def test_another_version_of_an_imported_photo_waits_for_the_owner(tmp_path, photos, ledger):
    p, ours = fetched(tmp_path, draw((400, 300))), imported_before(ledger)
    photos.add("OURS", draw())
    compare(tmp_path, [p], [ours], photos, ledger)
    assert load_pairs(tmp_path)[p.file.key].lib_uuid == "OURS" and load_decisions(tmp_path, {"OURS"}) == {}
    assert choices(tmp_path, [p], [ours], ledger) == {p.file.key: ""}
    assert choices(tmp_path, [p], [], ledger) == {p.file.key: "import"}  # once the owner deleted the first


def test_another_shot_of_an_imported_moment_is_new(tmp_path, photos, ledger):
    p, ours = fetched(tmp_path, draw(seed=2)), imported_before(ledger)
    photos.add("OURS", draw())
    compare(tmp_path, [p], [ours], photos, ledger)
    assert choices(tmp_path, [p], [ours], ledger) == {p.file.key: "import"}


def test_an_imported_photo_that_differs_does_not_hide_the_older_one(tmp_path, photos, ledger):
    p, ours = fetched(tmp_path, draw(seed=2)), imported_before(ledger)
    photos.add("OURS", draw())
    photos.add("OLDER", draw(seed=3))
    compare(tmp_path, [p], [ours, item(uuid="OLDER")], photos, ledger)
    assert load_pairs(tmp_path)[p.file.key].lib_uuid == "OLDER"


def test_the_owners_choice_comes_back_with_the_library_item(tmp_path, photos, ledger):
    """As when another Photos library was open for a while, or the photo was in Recently Deleted."""
    p = fetched(tmp_path, draw(seed=2))
    photos.add("A", draw())
    decide(tmp_path, p.file.key, "skip", "owner", "A")
    compare(tmp_path, [p], [], photos, ledger)
    assert load_decisions(tmp_path, set()) == {}
    assert load_decisions(tmp_path, {"A"})[p.file.key].choice == "skip"


def test_a_choice_about_a_deleted_item_gives_way_to_a_sure_mark(tmp_path, photos, ledger):
    p = fetched(tmp_path, draw((400, 300)))
    photos.add("B", draw())
    decide(tmp_path, p.file.key, "skip", "owner", "A")
    compare(tmp_path, [p], [item(uuid="B")], photos, ledger)
    assert load_decisions(tmp_path, {"B"})[p.file.key].by == "auto"
