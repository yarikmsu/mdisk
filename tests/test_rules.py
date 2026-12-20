from datetime import timedelta

import pytest

from conftest import T, item, make_file
from mdisk.cloud import MdiskError, save_list
from mdisk.rules import LibraryIndex, Plan, candidates, load_plan, plan, save_plan


def test_each_kind_of_file_gets_its_action():
    library = [item(capture=T, size=1000)]
    files = [make_file(path="Camera Uploads/same.JPG", size=1000, capture=T, md5="a" * 40),
             make_file(path="Camera Uploads/edited.JPG", size=900, capture=T, md5="b" * 40),
             make_file(path="Camera Uploads/new.JPG", size=800, capture=T + timedelta(days=9), md5="c" * 40),
             make_file(path="Camera Uploads/twin.JPG", size=800, capture=T + timedelta(days=9), md5="c" * 40),
             make_file(path="map.kmz", kind="other", md5="d" * 40)]
    assert [p.action for p in plan(files, library)] == ["fetch", "fetch", "fetch", "copy", "drive"]


def test_a_library_item_of_the_same_size_at_another_time_is_remembered():
    library = [item(uuid="SAME-SIZE", capture=T, size=1000)]
    p, = plan([make_file(size=1000, capture=T + timedelta(days=9, minutes=7))], library)
    assert (p.action, p.lib_uuid) == ("fetch", "SAME-SIZE")


def test_every_photo_of_a_burst_is_a_candidate():
    burst = [item(uuid=u, capture=T) for u in ("A", "B", "C")]
    far = item(uuid="D", capture=T + timedelta(minutes=5))
    shifted = item(uuid="E", capture=T + timedelta(hours=3))
    assert [i.uuid for i in candidates(T, LibraryIndex([shifted, *burst, far]))] == ["A", "B", "C", "E"]


def test_a_shift_that_is_no_whole_hour_is_no_candidate():
    assert candidates(T, LibraryIndex([item(capture=T + timedelta(minutes=30))])) == []


def test_no_date_means_no_candidates():
    assert candidates(None, LibraryIndex([item(capture=T)])) == []


def test_the_plan_survives_saving(tmp_path):
    files = [make_file(), make_file(path="Trip/чай.jpg", md5="b" * 40)]
    plans = plan(files, [item(capture=T, size=1000)])
    save_list(tmp_path, files)
    save_plan(tmp_path, plans)
    assert load_plan(tmp_path) == plans


def test_saved_metadata_match_is_no_longer_considered_finished(tmp_path):
    f = make_file()
    save_list(tmp_path, [f])
    save_plan(tmp_path, [Plan(f, "have", "same size and time", "OLD")])
    assert load_plan(tmp_path) == [Plan(f, "fetch", "same size and time", "OLD")]


def test_a_plan_older_than_the_list_is_refused(tmp_path):
    save_list(tmp_path, [make_file()])
    save_plan(tmp_path, plan([make_file()], []))
    save_list(tmp_path, [make_file(), make_file(path="Camera Uploads/later.JPG", md5="b" * 40)])
    with pytest.raises(MdiskError, match="./mdisk match"):
        load_plan(tmp_path)


def test_no_plan_yet_names_the_step_to_run(tmp_path):
    save_list(tmp_path, [make_file()])
    with pytest.raises(MdiskError, match="./mdisk match"):
        load_plan(tmp_path)


def test_a_name_and_a_size_alone_do_not_prove_it_is_there():
    """Uncompressed RAW frames all have one size, and a camera starts its numbers again."""
    raw = make_file(path="Trip/DSC_0001.NEF", capture=None)
    p, = plan([raw], [item(uuid="OLD", name="DSC_0001.NEF", capture=T.replace(year=2010))])
    assert (p.action, p.lib_uuid) == ("fetch", "OLD")


def test_of_two_copies_the_one_with_a_known_time_is_kept():
    files = [make_file(path="Trip/2019-05-28 14.33.21.PNG", capture=None), make_file(path="Camera Uploads/2019-05-28 14.33.21.PNG")]
    assert [p.action for p in plan(files, [])] == ["copy", "fetch"]


def test_of_two_copies_the_one_in_a_folder_with_a_name_is_kept():
    files = [make_file(path="a.JPG", capture=None), make_file(path="Trip/a.JPG", capture=None)]
    assert [p.action for p in plan(files, [])] == ["copy", "fetch"]


def test_a_new_copy_of_an_imported_file_is_not_brought_again():
    imported = make_file(path="Trip/clip.MOV", kind="video", capture=None)
    better = make_file(path="Camera Uploads/holiday.MOV", kind="video")
    assert [p.action for p in plan([better, imported], [], {imported.key})] == ["copy", "fetch"]


def test_an_imported_file_that_was_moved_is_not_brought_again():
    imported = make_file(path="Trip/clip.MOV", kind="video", capture=None)
    moved = make_file(path="Best/holiday.MOV", kind="video", capture=None)
    assert [p.action for p in plan([moved], [], {imported.key})] == ["copy"]


def test_same_size_raw_frames_need_verification_even_for_a_single_match():
    frames = [make_file(path=f"Camera Uploads/{n}.NEF", md5=n * 40) for n in "ab"]
    alone = make_file(path="Camera Uploads/c.NEF", md5="c" * 40, capture=T + timedelta(days=9))
    library = [item(uuid="SHARED"), item(uuid="OWN", capture=T + timedelta(days=9))]
    assert [(p.action, p.lib_uuid) for p in plan([*frames, alone], library)] == [
        ("fetch", "SHARED"), ("fetch", "SHARED"), ("fetch", "OWN")]


def test_copies_of_one_file_do_not_compete_for_a_library_item():
    files = [make_file(path="Camera Uploads/a.JPG"), make_file(path="Trip/a.JPG")]
    assert sorted(p.action for p in plan(files, [item()])) == ["copy", "fetch"]
