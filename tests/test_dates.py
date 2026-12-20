from datetime import datetime

import pytest

from conftest import draw, save_picture
from mdisk.dates import taken_inside

ORIGINAL, DIGITIZED, ZONE, ZONE_DIGITIZED = 0x9003, 0x9004, 0x9011, 0x9012
SHOWN, WITH_ZONE = datetime(2019, 5, 28, 14, 33, 21), datetime(2019, 5, 28, 11, 33, 21)


def picture(tmp_path, tags):
    image = draw((80, 60))
    exif = image.getexif()
    exif.get_ifd(0x8769).update(tags)
    return save_picture(tmp_path / "a.jpg", image, exif=exif)


@pytest.mark.parametrize("tags, expected", [
    ({ORIGINAL: "2019:05:28 14:33:21"}, SHOWN),
    ({ORIGINAL: "2019:05:28 14:33:21", ZONE: "+03:00", DIGITIZED: "2020:01:01 00:00:00"}, WITH_ZONE),
    ({DIGITIZED: "2019:05:28 14:33:21"}, SHOWN),
    ({DIGITIZED: "2019:05:28 14:33:21", ZONE_DIGITIZED: "+03:00"}, WITH_ZONE),
    ({DIGITIZED: "unknown"}, None),
    ({}, None)])
def test_the_date_inside_a_photo(tmp_path, tags, expected):
    assert taken_inside(picture(tmp_path, tags), "photo") == expected


@pytest.mark.parametrize("kind", ["photo", "video"])
def test_a_file_that_cannot_be_read_has_no_date(tmp_path, kind):
    broken = tmp_path / "a.MOV"
    broken.write_bytes(b"not a picture")
    assert taken_inside(broken, kind) is None
