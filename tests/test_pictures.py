import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from PIL import Image, ImageDraw

from conftest import draw, save_picture, write
from mdisk.pictures import difference, pixels, same_picture, small_picture


def alike(tmp_path, a: Image.Image, b: Image.Image, **options) -> bool:
    first = save_picture(tmp_path / "a.jpg", a, quality=95)
    second = save_picture(tmp_path / "b.jpg", b, **options)
    return same_picture(difference(first, second))


def test_recompressed_and_smaller_copy_is_the_same(tmp_path):
    assert alike(tmp_path, draw(), draw().resize((400, 300)), quality=60)


def test_another_picture_is_not_the_same(tmp_path):
    assert not alike(tmp_path, draw(), draw(seed=2))


def test_a_crop_is_not_the_same(tmp_path):
    assert not alike(tmp_path, draw(), draw().crop((120, 0, 800, 600)))


def test_a_crop_that_keeps_the_shape_is_not_the_same(tmp_path):
    assert not alike(tmp_path, draw(), draw().crop((60, 45, 740, 555)))


def test_a_small_mark_is_not_the_same(tmp_path):
    marked = draw()
    ImageDraw.Draw(marked).rectangle((330, 260, 430, 335), fill="black")  # 1/64 of the area, across four blocks
    assert not alike(tmp_path, draw(), marked)


def test_a_black_and_white_version_is_not_the_same(tmp_path):
    assert not alike(tmp_path, draw(), draw().convert("L").convert("RGB"))


def test_a_darker_version_is_not_the_same(tmp_path):
    flat = draw().point(lambda v: 100 + v // 8)
    assert not alike(tmp_path, flat, flat.point(lambda v: v - 15))


def test_one_plain_colour_is_not_another(tmp_path):
    assert not alike(tmp_path, Image.new("RGB", (80, 60), "black"), Image.new("RGB", (80, 60), "white"))


def test_rotation_by_tag_equals_rotation_by_pixels(tmp_path):
    exif = Image.Exif()
    exif[0x0112] = 6  # shown turned a quarter clockwise
    tagged = save_picture(tmp_path / "tagged.jpg", draw(), exif=exif)
    turned = save_picture(tmp_path / "turned.jpg", draw().transpose(Image.Transpose.ROTATE_270))
    assert same_picture(difference(tagged, turned))


def test_rotation_by_tag_survives_making_a_small_picture(tmp_path):
    exif = Image.Exif()
    exif[0x0112] = 6
    tagged = save_picture(tmp_path / "tagged.jpg", draw(), exif=exif)
    turned = save_picture(tmp_path / "turned.jpg", draw().transpose(Image.Transpose.ROTATE_270))
    assert small_picture(tagged, tmp_path / "small/x.jpg")
    assert same_picture(difference(tmp_path / "small/x.jpg", turned))


def test_unreadable_picture_is_never_the_same(tmp_path):
    good = save_picture(tmp_path / "good.jpg", draw())
    broken = write(tmp_path / "broken.jpg", b"no picture at all")
    assert difference(good, broken) is None and not same_picture(None)


def test_no_small_picture_of_a_broken_file(tmp_path):
    broken = write(tmp_path / "broken.jpg", b"no picture at all")
    assert not small_picture(broken, tmp_path / "small.jpg") and not (tmp_path / "small.jpg").exists()


def test_a_video_is_shown_by_its_preview(tmp_path):
    def quick_look(args, **kwargs):
        assert args[0] == "qlmanage"
        folder, video = args[args.index("-o") + 1], args[-1]
        draw().save(f"{folder}/{video.rsplit('/', 1)[-1]}.png")
        return subprocess.CompletedProcess(args, 0, b"", b"")

    assert small_picture(write(tmp_path / "clip.MOV", b"video"), tmp_path / "small.jpg", run=quick_look)
    assert same_picture(difference(tmp_path / "small.jpg", save_picture(tmp_path / "a.jpg", draw())))


def test_a_preview_that_hangs_gives_no_picture(tmp_path):
    def hang(args, **kwargs):
        raise subprocess.TimeoutExpired(args, 60)

    assert not small_picture(write(tmp_path / "clip.MOV", b"video"), tmp_path / "small.jpg", run=hang)


def test_pixels(tmp_path):
    assert pixels(save_picture(tmp_path / "a.jpg", draw((80, 60)))) == 4800
    assert pixels(write(tmp_path / "broken.jpg", b"no picture at all")) is None


def test_only_one_thread_at_a_time_asks_macos_about_a_picture(tmp_path, monkeypatch):
    """Quartz loads its functions on first use, and fails if two threads ask for the same one just then."""
    class Quartz:
        busy = threading.Lock()

        def __getattr__(self, name):
            assert self.busy.acquire(blocking=False), "two threads at once"
            time.sleep(0.01)
            self.busy.release()
            return lambda *args: None

    monkeypatch.setitem(sys.modules, "Quartz", Quartz())
    with ThreadPoolExecutor(4) as pool:
        assert list(pool.map(pixels, [tmp_path / "a.jpg"] * 8)) == [None] * 8
