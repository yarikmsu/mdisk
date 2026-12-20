"""Small pictures of files, and whether two of them show the same thing."""

import subprocess
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageOps

from mdisk.photos import by_uuid
from ydisk.inventory import kind_of
from ydisk.library import to_review_item

SMALL = 1024  # pixels on the long side
GRID = 64  # pictures are compared at this size
BLOCK = 8
TIMEOUT = 60  # seconds; Quick Look can hang on a broken video
# Strict on purpose: what is called different only waits for the owner, what is called the same is skipped
MAX_MEAN = 3
MAX_WORST = 12
MAX_SHAPE = 0.02
_quartz = threading.Lock()  # it loads its functions on first use, which two threads must not do at once
PICTURE_ERRORS = (OSError, ValueError, SyntaxError)  # Pillow's, for a broken or unknown picture


@dataclass(frozen=True)
class LibPicture:
    """What the review shows of a library item."""
    uuid: str
    name: str
    shown: str  # the date Photos shows
    size: int
    pixels: int | None  # of the original
    thumbnail: Path | None


@dataclass(frozen=True)
class Difference:
    mean: float  # average difference in red, green and blue, 0 to 255
    worst: float  # the same in the block that differs most, so that a small mark isn't averaged away
    shape: float  # how much width to height differs, as a share


def library_pictures(uuids: list[str]) -> dict[str, LibPicture]:
    found = {}
    for photo in by_uuid(uuids):
        item = to_review_item(photo)
        found[photo.uuid] = LibPicture(photo.uuid, item.name, item.shown, item.size,
                                       photo.original_width * photo.original_height or None, item.thumbnail)
    return found


def _photo_to_jpeg(src: Path, dest: Path, run) -> bool:
    done = run(["sips", "-s", "format", "jpeg", "-Z", str(SMALL), str(src), "--out", str(dest)],
               capture_output=True, timeout=TIMEOUT)
    return done.returncode == 0 and dest.is_file()


def _video_to_jpeg(src: Path, dest: Path, run) -> bool:
    with tempfile.TemporaryDirectory() as folder:
        run(["qlmanage", "-t", "-s", str(SMALL), "-o", folder, str(src)], capture_output=True, timeout=TIMEOUT)
        made = list(Path(folder).glob("*.png"))
        if made:
            with Image.open(made[0]) as image:
                image.convert("RGB").save(dest, "JPEG")
    return bool(made)


def small_picture(src: Path, dest: Path, run=subprocess.run) -> bool:
    """Makes a JPEG of a photo or a video's preview. False if this Mac can't."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".tmp.jpg")
    make = _video_to_jpeg if kind_of(src.name) == "video" else _photo_to_jpeg
    try:
        if not make(src, tmp, run):
            return False
        tmp.replace(dest)
        return True
    except (*PICTURE_ERRORS, subprocess.TimeoutExpired):
        return False
    finally:
        tmp.unlink(missing_ok=True)


def pixels(path: Path) -> int | None:
    with _quartz:
        return _pixels(path)


def _pixels(path: Path) -> int | None:
    import Quartz
    from Foundation import NSURL

    source = Quartz.CGImageSourceCreateWithURL(NSURL.fileURLWithPath_(str(path)), None)
    if source is None or not Quartz.CGImageSourceGetCount(source):
        return None
    props = Quartz.CGImageSourceCopyPropertiesAtIndex(source, 0, None) or {}
    width, height = (props.get(key) for key in (Quartz.kCGImagePropertyPixelWidth, Quartz.kCGImagePropertyPixelHeight))
    return int(width * height) if width and height else None


def single_frame(path: Path) -> bool:
    """A still preview can only justify a skip when it represents the whole file."""
    with _quartz:
        import Quartz
        from Foundation import NSURL

        source = Quartz.CGImageSourceCreateWithURL(NSURL.fileURLWithPath_(str(path)), None)
        return source is not None and Quartz.CGImageSourceGetCount(source) == 1


def _tiny(path: Path) -> tuple[bytes, float]:
    """The picture upright, as a small grid of red, green and blue values, and its shape."""
    with Image.open(path) as image:
        image.draft("RGB", (GRID * 4, GRID * 4))  # decodes a JPEG at a fraction of its size
        upright = ImageOps.exif_transpose(image)
        shape = upright.width / upright.height
        return upright.convert("RGB").resize((GRID, GRID), Image.Resampling.BOX).tobytes(), shape


def difference(a: Path, b: Path) -> Difference | None:
    try:
        (first, first_shape), (second, second_shape) = _tiny(a), _tiny(b)
    except PICTURE_ERRORS:
        return None
    apart = [abs(x - y) for x, y in zip(first, second)]
    row, width = GRID * 3, BLOCK * 3  # three colours per point
    blocks = [sum(sum(apart[y * row + left:y * row + left + width]) for y in range(top, top + BLOCK)) / (BLOCK * width)
              for top in range(0, GRID, BLOCK) for left in range(0, row, width)]
    return Difference(sum(apart) / len(apart), max(blocks),
                      abs(first_shape - second_shape) / max(first_shape, second_shape))


def same_picture(d: Difference | None) -> bool:
    return d is not None and d.mean <= MAX_MEAN and d.worst <= MAX_WORST and d.shape <= MAX_SHAPE
