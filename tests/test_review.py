import json
import shutil
import subprocess
import threading
import urllib.error
import urllib.request
from dataclasses import replace
from pathlib import Path

import pytest

from conftest import draw, item, make_file, never_called, save_picture
from mdisk import review
from mdisk.cloud import save_list
from mdisk.decisions import Decision, Pair, _save_pairs, decide, load_decisions
from mdisk.fetch import local_copy
from mdisk.pictures import LibPicture
from mdisk.review import ReviewServer, run_review
from mdisk.rules import PREVIOUS_IMPORT, Plan, save_plan
from ydisk.state import Ledger

A = make_file(path="Camera Uploads/a.JPG", md5="a" * 40)
B = make_file(path="Camera Uploads/b<img src=x onerror=alert(1)>.JPG", md5="b" * 40)
C = make_file(path="Camera Uploads/c.JPG", md5="c" * 40)
ITEMS = {"UA", "UB", "UC"}


class FakePhotos:
    """The library has the items of A and B; C's was deleted."""

    def __init__(self, tmp_path):
        self.shown = []
        self.items = {uuid: LibPicture(uuid, "IMG_0001.JPG", "2019-05-28 14:33:21", 2000, 4800,
                                       save_picture(tmp_path / f"library/{uuid}.jpg", draw((80, 60))))
                      for uuid in ("UA", "UB")}

    def pictures(self, uuids):
        return {uuid: self.items[uuid] for uuid in uuids if uuid in self.items}

    def load_library(self):
        return [item(uuid=uuid, size=picture.size) for uuid, picture in self.items.items()]

    def show_in_photos(self, uuid):
        self.shown.append(uuid)


@pytest.fixture
def photos(tmp_path):
    return FakePhotos(tmp_path)


@pytest.fixture
def out(tmp_path):
    folder = tmp_path / "out"
    save_list(folder, [C, B, A])
    save_plan(folder, [Plan(f, "fetch", "") for f in (C, B, A)])
    for f in (A, B, C):
        save_picture(local_copy(folder, f), draw((80, 60)))
        save_picture(folder / f"pictures/{f.md5}.jpg", draw((80, 60)))
    _save_pairs(folder, [Pair(C.key, "UC", None, None, None, True), Pair(B.key, "UB", 4.0, 20.0, 0.0, False),
                         Pair(A.key, "UA", 1.0, 2.0, 0.0, False)])
    return folder


@pytest.fixture
def server(out, photos):
    httpd = ReviewServer(out, photos)
    threading.Thread(target=httpd.serve_forever, args=(0.01,), daemon=True).start()
    yield httpd
    httpd.shutdown()
    httpd.server_close()


def get(url):
    with urllib.request.urlopen(url) as answer:
        return answer.read()


def post(server, route, body):
    """The status, and the answer."""
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    try:
        with urllib.request.urlopen(server.page_url + route, data=data) as answer:
            return answer.status, json.loads(answer.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def rows_of(server):
    return json.loads(get(server.page_url + "rows"))


@pytest.mark.parametrize("path", ["/", "/rows", "/wrong/", "/wrong/rows", "/wrong/cloud/0"])
def test_without_the_secret_nothing_is_shown(server, path):
    with pytest.raises(urllib.error.HTTPError) as e:
        get(f"http://127.0.0.1:{server.server_address[1]}{path}")
    assert e.value.code == 404


def test_only_this_mac_can_connect(server):
    assert server.server_address[0] == "127.0.0.1"


def test_pairs_come_most_alike_first(server):
    assert [row["key"] for row in rows_of(server)] == [A.key, B.key, C.key]


def test_a_row_tells_both_sides(server):
    row = rows_of(server)[0]
    assert (row["name"], row["size"], row["pixels"], row["shown"]) == ("a.JPG", 1000, 4800, "2019-05-28 11:33:21 UTC")
    assert row["library"] == {"name": "IMG_0001.JPG", "shown": "2019-05-28 14:33:21", "size": 2000, "pixels": 4800}
    assert rows_of(server)[2]["library"] is None


def test_pictures_are_served(server, photos):
    assert get(server.page_url + "library/0") == photos.items["UA"].thumbnail.read_bytes()
    assert get(server.page_url + "cloud/0")[:2] == b"\xff\xd8"


@pytest.mark.parametrize("route", ["library/2", "cloud/9", "cloud/x", "cloud/-1", "../files.csv"])
def test_no_other_file_is_served(server, route):
    with pytest.raises(urllib.error.HTTPError) as e:
        get(server.page_url + route)
    assert e.value.code == 404


def test_a_choice_is_saved_as_the_owners(server, out):
    assert post(server, "decide", {"keys": [A.key, B.key], "choice": "skip"})[0] == 200
    assert load_decisions(out, ITEMS) == {A.key: Decision("skip", "owner", "UA"), B.key: Decision("skip", "owner", "UB")}
    assert rows_of(server)[0]["choice"] == "skip"


def test_review_shows_the_item_an_existing_skip_was_based_on(out, photos):
    decide(out, A.key, "skip", "owner", "UB")
    photos.items["UB"] = replace(photos.items["UB"], name="The photo the owner chose")
    with ReviewServer(out, photos) as httpd:
        row, = [r for r in httpd.rows_json() if r["key"] == A.key]
        assert row["choice"] == "skip" and row["mean"] is None
        assert row["library"]["name"] == "The photo the owner chose"
        assert httpd.picture("library", str(row["n"])) == photos.items["UB"].thumbnail
        assert httpd.open(row["n"], "library") and photos.shown == ["UB"]
        assert httpd.decide([A.key], "") and A.key not in httpd.decisions()


def test_review_shows_new_pairs_after_an_unfiled_photo_disappears(out, photos):
    original = replace(A, path="Old/a.JPG")
    Ledger(out / "state.csv").record(original.key, "unfiled", "DELETED")
    save_plan(out, [Plan(A, "copy", PREVIOUS_IMPORT), Plan(B, "fetch", ""), Plan(C, "fetch", "")])
    with ReviewServer(out, photos) as httpd:
        assert A.key in httpd.by_key


def test_undo_takes_an_automatic_mark_back(server, out):
    decide(out, A.key, "skip", "auto", "UA")
    assert post(server, "decide", {"keys": [A.key], "choice": ""})[0] == 200
    assert load_decisions(out, ITEMS) == {}


@pytest.mark.parametrize("body", [
    {"keys": ["unknown"], "choice": "skip"}, {"keys": [A.key, "unknown"], "choice": "skip"},
    {"keys": [A.key], "choice": "delete"}, {"keys": [A.key]}, {"keys": [], "choice": "skip"},
    {"keys": A.key, "choice": "skip"}, {"keys": [[A.key]], "choice": "skip"}, {"keys": [A.key], "choice": []},
    [], b"not json", b" " * 2_000_000])
def test_a_bad_request_saves_nothing(server, out, body):
    assert post(server, "decide", body)[0] == 400
    assert load_decisions(out, ITEMS) == {}


def test_already_there_is_refused_once_the_library_item_is_gone(server, out):
    assert post(server, "decide", {"keys": [C.key], "choice": "skip"})[0] == 400
    assert post(server, "decide", {"keys": [C.key], "choice": "import"})[0] == 200
    assert load_decisions(out, ITEMS)[C.key].choice == "import"


def test_a_name_with_html_reaches_the_page_as_text(server):
    assert rows_of(server)[1]["name"] == "b<img src=x onerror=alert(1)>.JPG"
    page = get(server.page_url).decode()
    assert not any(word in page for word in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"))


def test_open_shows_the_item_or_the_download(server, photos, out, monkeypatch):
    opened = []
    monkeypatch.setattr(review, "open_file", opened.append)
    assert post(server, "open", {"n": 0, "side": "library"})[0] == 200
    assert post(server, "open", {"n": 0, "side": "cloud"})[0] == 200
    assert (photos.shown, opened) == (["UA"], [local_copy(out, A)])


@pytest.mark.parametrize("body", [{"n": 9, "side": "cloud"}, {"n": 2, "side": "library"}, {"n": 0, "side": "x"}, {}])
def test_open_refuses_what_is_not_there(server, photos, body, monkeypatch):
    monkeypatch.setattr(review, "open_file", never_called)
    assert post(server, "open", body)[0] == 400 and photos.shown == []


def test_what_photos_has_by_now_is_not_shown(out, photos):
    Ledger(out / "state.csv").record(A.key, "imported", "NEW")
    with ReviewServer(out, photos) as httpd:
        assert [row.file.key for row in httpd.rows] == [B.key, C.key]


def test_a_sample_is_spread_over_the_automatic_marks(tmp_path, photos):
    files = [make_file(path=f"Camera Uploads/{n}.JPG", md5=f"{n:040x}") for n in range(100)]
    save_list(tmp_path, files)
    save_plan(tmp_path, [Plan(f, "fetch", "") for f in files])
    _save_pairs(tmp_path, [Pair(f.key, "UA", n / 50, 1.0, 0.0, False) for n, f in enumerate(files)])
    still = draw((80, 60))
    for n, f in enumerate(files):
        save_picture(local_copy(tmp_path, f), still)
        decide(tmp_path, f.key, "skip", "owner" if n == 50 else "auto", "UA")
    with ReviewServer(tmp_path, photos, sample=40) as httpd:
        chosen = [row.file.key for row in httpd.rows]
    assert len(set(chosen)) == 40 and files[50].key not in chosen
    assert chosen[0] == files[0].key and chosen[-1] == files[99].key
    with ReviewServer(tmp_path, photos, sample=200) as httpd:
        assert len(httpd.rows) == 99


def test_nothing_to_review_opens_no_page(tmp_path, photos, capsys):
    save_list(tmp_path, [A])
    assert run_review(tmp_path, photos, serve=never_called, open_page=never_called) == 0
    assert "Nothing to review" in capsys.readouterr().out


def test_the_review_opens_its_page_and_ends_with_ctrl_c(out, photos):
    opened = []

    def serve(httpd):
        raise KeyboardInterrupt

    assert run_review(out, photos, serve=serve, open_page=opened.append) == 0
    assert opened[0].startswith("http://127.0.0.1:")


def test_a_sample_of_one_is_the_closest_pair(out, photos):
    for f, uuid in ((A, "UA"), (B, "UB")):
        decide(out, f.key, "skip", "auto", uuid)
    with ReviewServer(out, photos, sample=1) as httpd:
        assert [row.file.key for row in httpd.rows] == [A.key]


@pytest.mark.parametrize("same_size_hint", [False, True])
def test_a_stale_automatic_skip_is_undecided_in_review(out, photos, same_size_hint):
    uuid = "HINT" if same_size_hint else "UA"
    photos.items[uuid] = replace(photos.items["UA"], uuid=uuid, size=A.size)
    save_plan(out, [Plan(A, "fetch", "", uuid if same_size_hint else ""), Plan(B, "fetch", ""), Plan(C, "fetch", "")])
    decide(out, A.key, "skip", "auto", "UA")
    decide(out, B.key, "skip", "auto", "UB")
    with ReviewServer(out, photos) as httpd:
        rows = httpd.rows_json()
        assert [row["choice"] for row in rows] == ["", "skip", ""]
    with ReviewServer(out, photos, sample=3) as httpd:
        assert [row.file.key for row in httpd.rows] == [B.key]


def test_a_row_tells_if_the_cloud_version_may_be_the_better_one(server):
    assert [row["bigger"] for row in rows_of(server)] == [False, False, True]


@pytest.mark.skipif(not shutil.which("node"), reason="the page's script is tested with Node.js")
@pytest.mark.parametrize("scenario, sent", [
    ("bulk", [["decide", ["k0"], "skip"]]),  # no video, and none that may have more pixels
    ("picture", [["decide", ["k3"], "skip"]]),  # D is about the pair whose picture was enlarged
    ("button", [["open", 4, "library"], ["decide", ["k4"], "skip"]]),
    ("marked", [["decide", ["k2"], "import"], ["decide", ["k2"], ""]]),
    ("ordered", [["decide", ["k2"], "import"], ["decide", ["k2"], ""]]),
    ("saveFailure", "import"),
    ("saving", ["Saving choices…", False, "", True]),
    ("resize", [["decide", ["k4"], "skip"]])])
def test_keys_decide_about_the_pair_the_owner_looks_at(scenario, sent):
    done = subprocess.run(["node", str(Path(__file__).with_name("page.js")), str(review.PAGE), scenario],
                          capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == sent
