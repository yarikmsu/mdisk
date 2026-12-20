"""A page on this Mac that shows each Cloud file next to the library item it may be."""

import json
import mimetypes
import secrets
import subprocess
import sys
import webbrowser
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from mdisk.cloud import CloudFile, load_list
from mdisk.decisions import CHOICES, Decision, Pair, cloud_picture, decide_all, for_photos, load_pairs, valid_decisions
from mdisk.fetch import local_copy
from mdisk.pictures import LibPicture, pixels, single_frame
from mdisk.rules import load_plan, recheck_copies
from ydisk.state import Ledger

PAGE = Path(__file__).with_name("review.html")
LARGEST_BODY = 1_000_000  # bytes; every key of a long list fits


@dataclass(frozen=True)
class Row:
    file: CloudFile
    pair: Pair
    lib: LibPicture | None  # None if the library no longer has the item
    pixels: int | None
    picture: Path | None
    single_frame: bool


def _spread(pairs: list[Pair], count: int) -> list[Pair]:
    """`count` of them at even steps, with the first and the last."""
    if len(pairs) <= count or count == 1:
        return pairs[:count]
    return [pairs[round(n * (len(pairs) - 1) / (count - 1))] for n in range(count)]


def open_file(path: Path) -> None:
    subprocess.run(["open", str(path)], capture_output=True)


class ReviewServer(ThreadingHTTPServer):
    """The address has a secret in it, so no web site open in the browser can read these photos or decide
    anything."""

    daemon_threads = True

    def __init__(self, out: Path, lib, sample: int | None = None):
        self.out, self.lib = out, lib
        saved = load_pairs(out)
        self.plans = load_plan(out) if saved else []
        if not saved:
            load_list(out)  # report a missing Cloud listing before telling the owner to fetch
        items = lib.load_library() if self.plans else []
        self.items = {item.uuid: item for item in items}
        ledger = Ledger(out / "state.csv")
        self.plans = recheck_copies(self.plans, items, ledger)
        self.rows = self._load_rows(saved, sample, ledger)
        self.by_key = {row.file.key: row for row in self.rows}
        self.secret = secrets.token_urlsafe(16)
        super().__init__(("127.0.0.1", 0), _Handler)

    def _load_rows(self, saved: dict[str, Pair], sample: int | None, ledger: Ledger) -> list[Row]:
        files = {p.file.key: p.file for p in self.plans if for_photos(p, ledger)}
        decided = valid_decisions(self.out, self.plans, self.items, ledger)
        pairs = []
        for key, pair in saved.items():
            if key not in files:
                continue
            if (d := decided.get(key)) and d.choice == "skip" and d.lib_uuid != pair.lib_uuid:
                pair = Pair(key, d.lib_uuid, None, None, None, True)
            pairs.append(pair)
        pairs.sort(key=lambda p: (p.mean is None, p.mean or 0))
        if sample is not None:
            pairs = _spread([p for p in pairs if p.key in decided and decided[p.key].by == "auto"], sample)
        shown = self.lib.pictures(sorted({p.lib_uuid for p in pairs})) if pairs else {}
        rows = []
        for p in pairs:
            f = files[p.key]
            path = local_copy(self.out, f)
            rows.append(Row(f, p, shown.get(p.lib_uuid), pixels(path), cloud_picture(self.out, f),
                            f.kind == "photo" and single_frame(path)))
        return rows

    def decisions(self) -> dict[str, Decision]:
        return valid_decisions(self.out, self.plans, self.items, Ledger(self.out / "state.csv"))

    @property
    def page_url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}/{self.secret}/"

    def rows_json(self) -> list[dict]:
        decisions = self.decisions()
        return [self._row_json(n, row, decisions.get(row.file.key)) for n, row in enumerate(self.rows)]

    def _row_json(self, n: int, row: Row, decision: Decision | None) -> dict:
        f, lib = row.file, row.lib
        if decision and decision.choice == "skip" and decision.lib_uuid != row.pair.lib_uuid:
            decision = None  # another review page may have saved a decision about a different item
        return {
            "n": n, "key": f.key, "name": f.name, "folder": f.local_path.rpartition("/")[0], "kind": f.kind,
            "size": f.size, "pixels": row.pixels, "shown": f"{f.capture:%Y-%m-%d %H:%M:%S} UTC" if f.capture else "",
            "library": {"name": lib.name, "shown": lib.shown, "size": lib.size, "pixels": lib.pixels} if lib else None,
            "has_cloud": row.picture is not None, "has_library": bool(lib and lib.thumbnail),
            "mean": row.pair.mean, "same": row.pair.same, "bigger": row.pair.bigger, "choice": decision.choice if decision else "",
            "by": decision.by if decision else "",
            "single_frame": row.single_frame,
        }

    def decide(self, keys, choice) -> bool:
        if not isinstance(keys, list) or not keys or not isinstance(choice, str) or choice not in CHOICES:
            return False
        if not all(isinstance(key, str) and key in self.by_key for key in keys):
            return False
        rows = [self.by_key[key] for key in keys]
        if choice == "skip" and any(row.lib is None for row in rows):
            return False  # the file may be the only copy
        decide_all(self.out, {row.file.key: Decision(choice, "owner", row.pair.lib_uuid) for row in rows})
        return True

    def picture(self, side: str, number: str) -> Path | None:
        row = self.row(number)
        if row is None or side not in ("cloud", "library"):
            return None
        path = row.picture if side == "cloud" else row.lib and row.lib.thumbnail
        return path if path and path.exists() else None

    def row(self, number: str) -> Row | None:
        return self.rows[int(number)] if number.isdecimal() and int(number) < len(self.rows) else None

    def open(self, number, side) -> bool:
        row = self.row(str(number))
        if row and side == "cloud":
            open_file(local_copy(self.out, row.file))
        elif row and side == "library" and row.lib:
            self.lib.show_in_photos(row.lib.uuid)
        else:
            return False
        return True

    def handle_error(self, request, client_address) -> None:
        """A browser closes connections for pictures it no longer needs; that is no error."""
        if not isinstance(sys.exc_info()[1], ConnectionError):
            super().handle_error(request, client_address)


class _Handler(BaseHTTPRequestHandler):
    server: ReviewServer

    def log_message(self, *args) -> None:
        pass

    def _route(self) -> str | None:
        prefix = f"/{self.server.secret}/"
        return self.path.removeprefix(prefix) if self.path.startswith(prefix) else None

    def _send(self, body: bytes, kind: str, status: int = 200) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, value, status: int = 200) -> None:
        self._send(json.dumps(value).encode(), "application/json", status)

    def do_GET(self) -> None:
        route = self._route()
        if route == "":
            self._send(PAGE.read_bytes(), "text/html; charset=utf-8")
        elif route == "rows":
            self._send_json(self.server.rows_json())
        elif route and (path := self.server.picture(*route.partition("/")[::2])):
            self._send(path.read_bytes(), mimetypes.guess_type(path.name)[0] or "image/jpeg")
        else:
            self._send(b"Not found", "text/plain", 404)

    def _body(self) -> dict | None:
        length = int(self.headers.get("Content-Length") or 0)
        data = self.rfile.read(length)
        if length > LARGEST_BODY:
            return None
        try:
            body = json.loads(data)
        except ValueError:
            return None
        return body if isinstance(body, dict) else None

    def do_POST(self) -> None:
        route = self._route()
        if route not in ("decide", "open"):
            self._send_json({"error": "not found"}, 404)
            return
        if (body := self._body()) is None:
            self._send_json({"error": "bad request"}, 400)
            return
        try:
            if route == "decide":
                done = self.server.decide(body.get("keys"), body.get("choice"))
            else:
                done = self.server.open(body.get("n"), body.get("side"))
        except RuntimeError as e:  # Photos doesn't answer
            self._send_json({"error": str(e)}, 500)
            return
        self._send_json({"ok": True} if done else {"error": "bad request"}, 200 if done else 400)


def _serve(httpd: ReviewServer) -> None:
    httpd.serve_forever()


def run_review(out: Path, lib, sample: int | None = None, serve=_serve, open_page=webbrowser.open) -> int:
    """Show the saved comparisons and the decisions that still apply."""
    print("Preparing the page...", flush=True)
    with ReviewServer(out, lib, sample) as httpd:
        rows = httpd.rows
        if not rows:
            print("Nothing to review. Run ./mdisk fetch first, if you haven't yet.")
            return 0
        print(f"{len(rows)} pairs to look at: {httpd.page_url}\n"
              "Wait for the page to finish saving your choices before pressing Ctrl-C here.", flush=True)
        open_page(httpd.page_url)
        try:
            serve(httpd)
        except KeyboardInterrupt:
            pass
        decided = httpd.decisions()
        print(f"\n{sum(row.file.key in decided for row in rows)} of {len(rows)} are decided.")
    return 0
