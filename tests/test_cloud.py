import hashlib
import subprocess
from datetime import datetime

import pytest

from conftest import listed, make_file, never_called
from mdisk.cloud import CloudError, load_list, mailru_hash, run_rclone, save_list


def test_hash_of_a_tiny_file_is_its_padded_content(tmp_path):
    p = tmp_path / "a"
    p.write_bytes(b"abc")
    assert mailru_hash(p) == "616263" + "00" * 17


def test_hash_of_a_longer_file(tmp_path):
    p = tmp_path / "a"
    p.write_bytes(b"x" * 21)
    assert mailru_hash(p) == hashlib.sha1(b"mrCloud" + b"x" * 21 + b"21").hexdigest()


@pytest.mark.parametrize("args", [
    ["delete", "mailru:x"], ["sync", "mailru:", "/tmp/x"], ["move", "mailru:a", "/tmp/x"],
    ["copy", "/tmp/x", "mailru:"], ["copy", "mailru:", "mailru:b"], ["copy", "mailru:", "relative"],
    ["copy", "mailru:"], ["copy", "mailru:", "/tmp/x", "--delete-during"], ["copy", "mailru:", "/tmp/x", "mailru:b"],
    ["config", "show"], [], ["lsjson", "yandex:"], ["lsjson", "mailru:", "--dump", "headers"]])
def test_only_listing_and_downloading_are_allowed(args):
    with pytest.raises(CloudError):
        run_rclone(args, run=never_called)


def test_the_allowed_commands_run():
    seen = []

    def run(args, **kwargs):
        seen.append(args[1:])
        return subprocess.CompletedProcess(args, 0, "answer", "")

    listing = ["lsjson", "mailru:", "-R", "--files-only", "--hash", "--fast-list"]
    copy = ["copy", "mailru:", "/tmp/x", "--files-from-raw", "/tmp/l", "--no-traverse", "--transfers", "6", "--retries", "2"]
    assert run_rclone(listing, run=run) == "answer" and run_rclone(copy, run=run) == "answer"
    assert seen == [listing, copy]


def test_an_error_shows_no_access_token():
    def run(args, **kwargs):
        return subprocess.CompletedProcess(args, 1, "", 'x\nGet "https://h/api?token=SECRET&access_token=SECRET2": timeout\n')

    with pytest.raises(CloudError) as e:
        run_rclone(["lsjson", "mailru:"], run=run)
    assert "SECRET" not in str(e.value) and "timeout" in str(e.value)


def test_a_missing_rclone_is_explained():
    def run(args, **kwargs):
        raise FileNotFoundError

    with pytest.raises(CloudError, match="rclone is not installed"):
        run_rclone(["lsjson", "mailru:"], run=run)


def test_capture_time_is_trusted_only_in_the_camera_folder():
    camera, other, broken = listed(("Camera Uploads/a.JPG", "2019-05-28T14:33:21+03:00"),
                                   ("Trip/b.jpg", "2019-05-28T14:33:21+03:00"),
                                   ("Camera Uploads/c.JPG", "1969-12-31T16:00:00-08:00"))
    assert camera.capture == datetime(2019, 5, 28, 11, 33, 21)
    assert other.capture is None and broken.capture is None
    assert (camera.album, other.album) == (None, "Trip")


def test_a_file_in_no_folder_has_no_album():
    assert listed(("a.jpg", "2019-05-28T14:33:21+03:00"))[0].album is None


def test_a_listed_file_has_its_checksum_and_kind():
    f, = listed(("map.kmz", "2019-05-28T14:33:21+03:00"))
    assert (f.md5, f.size, f.kind) == ("ab" * 20, 5, "other")


def test_list_survives_saving_with_both_spellings_of_a_letter(tmp_path):
    files = [make_file(path="Trip/чай (1).jpg"), make_file(path="Other/чаи\u0306 (1).jpg", capture=None)]
    save_list(tmp_path, files)
    assert load_list(tmp_path) == files and len({f.key for f in files}) == 2


def test_changed_content_gives_another_key():
    assert make_file(md5="a" * 40).key != make_file(md5="b" * 40).key


def test_no_list_yet_names_the_step_to_run(tmp_path):
    with pytest.raises(CloudError, match="./mdisk list"):
        load_list(tmp_path)


def test_one_file_stored_under_two_spellings_is_listed_once():
    when = "2019-05-28T14:33:21+03:00"
    assert len(listed(("Trip/чай.jpg", when), ("Trip/ча\u0438\u0306.jpg", when), ("Other/чай.jpg", when))) == 2
