import hashlib
import json
import random
from datetime import datetime
from pathlib import Path

import osxphotos
import pytest
from PIL import Image, ImageDraw

from mdisk.cloud import CloudError, CloudFile, list_cloud
from mdisk.photos import PhotoItem
from ydisk import library, paths

T = datetime(2019, 5, 28, 11, 33, 21)


@pytest.fixture(autouse=True)
def nothing_real(monkeypatch, tmp_path_factory):
    """No test reaches this Mac's own iCloud Drive or Photos library."""
    def refuse(*args, **kwargs):
        raise AssertionError("a test reached the real Photos library")

    monkeypatch.setattr(paths, "ICLOUD_DRIVE", tmp_path_factory.mktemp("CloudDocs"))
    for name in ("_all_photos", "open_photos", "import_files", "_add_to_album", "existing_uuids",
                 "referenced_uuids", "show_in_photos"):
        monkeypatch.setattr(library, name, refuse)
    monkeypatch.setattr(osxphotos, "PhotosDB", refuse)


def never_called(*args, **kwargs):
    raise AssertionError("this must not run")


def make_file(**overrides) -> CloudFile:
    fields = dict(area="mailru", path="Camera Uploads/2019-05-28 14.33.21.JPG", size=1000, md5="a" * 40,
                  kind="photo", capture=T)
    fields.update(overrides)
    return CloudFile(**fields)


def listed(*rows) -> list[CloudFile]:
    """What list_cloud makes of rclone's answer for these (path, modified time) pairs."""
    answer = [{"Path": path, "Name": path.rsplit("/", 1)[-1], "Size": 5, "MimeType": "image/jpeg", "ModTime": when,
               "IsDir": False, "Hashes": {"mailru": "AB" * 20}} for path, when in rows]
    return list_cloud(rclone=lambda args: json.dumps(answer))


def item(**overrides) -> PhotoItem:
    fields = dict(uuid="UUID", capture=T, size=1000, fingerprint="FP", kind="photo", name="IMG_0001.JPG", incloud=True)
    fields.update(overrides)
    return PhotoItem(**fields)


def cloud_file(content: bytes, **overrides) -> CloudFile:
    """A file on Mail.ru with this content; more than 20 bytes, so its checksum is a SHA1."""
    assert len(content) > 20
    checksum = hashlib.sha1(b"mrCloud" + content + str(len(content)).encode()).hexdigest()
    return make_file(**{"md5": checksum, "size": len(content), **overrides})


def gives(contents: dict[CloudFile, bytes]):
    """Stands in for rclone copy: writes the files asked for, and fails for those it doesn't have."""
    by_path = {f.path: content for f, content in contents.items()}

    def rclone(args):
        wanted = Path(args[args.index("--files-from-raw") + 1]).read_text().splitlines()
        for path in wanted:
            if path in by_path:
                write(Path(args[2]) / path, by_path[path])
        if missing := [path for path in wanted if path not in by_path]:
            raise CloudError(f"rclone copy failed: {len(missing)} files not found")
        return ""

    return rclone


def write(path: Path, content: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def draw(size=(800, 600), seed=1) -> Image.Image:
    """A made-up picture with soft light and some shapes; another seed gives another picture."""
    width, height = size
    image = Image.linear_gradient("L").resize(size).convert("RGB")
    pen = ImageDraw.Draw(image)
    rng = random.Random(seed)
    for _ in range(12):
        x, y = rng.random() * width, rng.random() * height
        w, h = width * (0.1 + rng.random() * 0.2), height * (0.1 + rng.random() * 0.2)
        pen.ellipse((x - w, y - h, x + w, y + h), fill=tuple(rng.randrange(40, 256) for _ in range(3)))
    return image


def save_picture(path: Path, image: Image.Image, **options) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path, **options)
    return path
