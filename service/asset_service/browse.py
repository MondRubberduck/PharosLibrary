"""The Pharos server: the HTTP routes over the registry.

  /                the home page: every section with its counts
  /setup           pick the library, correct the survey, index
  /tags            the library map: kinds, decisions, the owner's labels
  /models /assets /textures /audio /animation   browse one section
  /viewer?file=..  live three.js playback (FBX, BVH, OBJ, GLB, glTF)
  /api/...         the JSON API (the generated AGENT_API.md lists it)

    python pharos.py serve                 # http://127.0.0.1:8765
    python pharos.py serve --port 9000 --rebuild

Stdlib only; binds 127.0.0.1 by default (nothing leaves the workstation).
Reads the registry and the library; writes the registry, the previews
and the library map, nothing else.

The answers are built elsewhere, one module per section: api_meshes,
api_textures, api_audio, api_collection, api_anim, api_library.
served_files decides what may be read from disk, pages holds the HTML,
startup runs before the first request.
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import re
import subprocess
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, unquote, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from asset_service import (api_anim, api_audio, api_collection, api_library, api_meshes,  # noqa: E402
                           api_textures, config, db, library_map, pages, served_files, setup_flow,
                           sheets, startup)

# SETUP MODE: the server runs without a library (no config yet, or the
# owner is re-pointing it); only the setup page and its API answer, the
# rest says so with a 503 until the first ingest ran
_SETUP_MODE = False
_SETUP_OPEN = ("/setup", "/api/setup/", "/api/fs/", "/static/", "/favicon.ico")

# GET, JSON: path -> the answer for the request's query parameters. Looked
# up at call time, so a section module can be patched (the tests do).
_JSON = {
    "/api/setup/state": lambda p: setup_flow.api_state("setup" if _SETUP_MODE else "serving"),
    "/api/setup/progress": lambda p: setup_flow.progress(),
    "/api/setup/map": lambda p: api_library.pack_tags(),
    "/api/pack_tags": lambda p: api_library.pack_tags(),
    "/api/stats": lambda p: api_library.stats(),
    "/api/collection/tree": lambda p: api_collection.tree(),
    "/api/collection/items": lambda p: api_collection.search(p),
    "/api/textures/tree": lambda p: api_textures.tree(),
    "/api/textures/items": lambda p: api_textures.search(p),
    "/api/meshes": lambda p: api_meshes.search(p),
    "/api/meshes/packs": lambda p: api_meshes.packs(),
    "/api/meshes/themes": lambda p: api_meshes.themes(),
    "/api/audio/tree": lambda p: api_audio.tree(),
    "/api/audio/items": lambda p: api_audio.search(p),
    "/api/clips": lambda p: api_anim.pack_files(p),
    "/api/anim/tree": lambda p: api_anim.tree(),
    "/api/anim/clips": lambda p: api_anim.search(p),
}
# GET, one record: a missing one is a 404, a bad id a 400
_RECORD = {
    "/api/collection/item": lambda p: api_collection.item(p),
    "/api/textures/item": lambda p: api_textures.item(p),
    "/api/meshes/item": lambda p: api_meshes.item(p),
    "/api/audio/item": lambda p: api_audio.item(p),
    "/api/folders": lambda p: api_library.folders(p),
    "/api/folders/item": lambda p: api_library.folders(p),
}
# GET, files and actions: the Handler method that answers. The prefix
# routes take whatever follows (/timg, /cimg and /audiofile always did).
_GET_EXACT = {"/api/fs/drives": "_get_folders_of_this_machine", "/api/fs/list": "_get_folders_of_this_machine",
              "/api/open_explorer": "_get_open_explorer", "/file": "_get_model_file"}
_GET_PREFIX = (("/sheet/", "_get_picture"), ("/render/", "_get_picture"), ("/audiofile", "_get_sound"),
               ("/timg", "_get_texture_image"), ("/cimg", "_get_purchase_image"),
               ("/preview/", "_get_clip_preview"), ("/static/", "_get_static"), ("/res/", "_get_model_resource"))
_POST = {"/api/setup/survey": "_post_setup_job", "/api/setup/confirm": "_post_setup_job",
         "/api/setup/map": "_post_map_row", "/api/pack_tags": "_post_map_row",
         "/api/preview/store": "_post_clip_preview", "/api/collection/thumb": "_post_purchase_thumb",
         "/api/collection/tag": "_post_purchase_tag"}


class Handler(BaseHTTPRequestHandler):
    # a client that declares more body than it sends must not park a
    # worker thread forever
    timeout = 60

    # ------------------------------------------------------------ guards
    # DNS-rebinding guard: without a Host allow-list, any web page the
    # user visits while the server runs can rebind a hostname to
    # 127.0.0.1 and become same-origin -> full read+write of the
    # library. Only loopback names (plus an explicitly configured bind
    # host) are accepted.
    def _allowed_hosts(self) -> set:
        allowed = {"127.0.0.1", "localhost", "::1"}
        try:
            allowed.add(str(self.server.server_address[0]).lower())
        except Exception:
            pass
        return allowed

    def _my_port(self) -> str:
        try:
            return str(self.server.server_address[1])
        except Exception:
            return ""

    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        if not host:
            return False
        hp = host.rsplit(":", 1)
        name = hp[0].strip("[]")
        port = hp[1] if len(hp) == 2 else ""
        return name in self._allowed_hosts() and port in ("", self._my_port())

    def _origin_ok(self) -> bool:
        """CSRF hardening. The Host guard stops DNS-rebinding READS, but a
        web page the user is visiting can still SEND cross-site requests
        to the loopback server. Two browser signals close that:
        - Sec-Fetch-Site (all modern browsers, every request): the UI is
          same-origin by construction, so anything labelled cross-site
          was not initiated by our pages.
        - Origin (attached to every fetch/XHR POST): a foreign origin is
          rejected outright.
        Non-browser clients (curl, agents) send neither header and are
        unaffected."""
        site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if site and site not in ("same-origin", "same-site", "none"):
            return False
        origin = (self.headers.get("Origin") or "").strip()
        if not origin:
            return True
        try:
            o = urlparse(origin)
            name = (o.hostname or "").strip().strip("[]").lower()
            port = str(o.port) if o.port else ""
        except ValueError:
            return False
        return name in self._allowed_hosts() and port in ("", self._my_port())

    def _fs_ok(self) -> bool:
        try:
            return setup_flow.fs_allowed(str(self.server.server_address[0]))
        except Exception:                                 # noqa: BLE001
            return False

    def _setup_gate(self, path: str) -> bool:
        """In setup mode only the setup page and its API answer; `/` goes
        there, everything else gets a 503 that says so."""
        if not _SETUP_MODE or path.startswith(_SETUP_OPEN):
            return False
        if path == "/":
            self.send_response(302)
            self.send_header("Location", "/setup")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return True
        self._json({"error": "Pharos is not set up yet: no library indexed",
                    "setup": "/setup"}, 503)
        return True

    # ----------------------------------------------------------- answers
    def log_message(self, fmt, *args):  # quiet
        pass

    def handle_one_request(self):
        # a dropped connection must not dump a traceback per aborted
        # request into the console
        try:
            super().handle_one_request()
        except (ConnectionResetError, BrokenPipeError, TimeoutError):
            self.close_connection = True

    def _write(self, data: bytes):
        if not getattr(self, "_head_only", False):
            self.wfile.write(data)

    def _send(self, body: bytes, ctype: str, code: int = 200, cache: Optional[str] = None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        if cache:
            self.send_header("Cache-Control", cache)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self._write(body)

    def _json(self, payload, code=200):
        # no-store: live registry data
        self._send(json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8", code, "no-store")

    def _json_item(self, payload):
        """One-record answers: a missing record is a 404 and a bad id a
        400 -- they used to arrive as HTTP 200 with an error body, which
        a caller checking only the status read as success."""
        err = payload.get("error") if isinstance(payload, dict) else None
        self._json(payload, {"not found": 404, "bad id": 400}.get(err, 200))

    def _html(self, body: bytes):
        # no-store: a server restart must not strand open tabs
        self._send(body, "text/html; charset=utf-8", cache="no-store")

    def _bytes(self, data: bytes, ctype: str):
        self._send(data, ctype)

    def _file(self, path: Path, cache: Optional[str] = None, default: str = "application/octet-stream"):
        self._send(path.read_bytes(), mimetypes.guess_type(str(path))[0] or default, cache=cache)

    def _revalidated(self, path: Path, ctype: str):
        """A rendered file. A re-render replaces the bytes under the same
        name, so it is never immutable: the client revalidates, and a 304
        keeps that cheap. The bytes are read before the first header goes
        out, so a file replaced or removed mid-request still gets an
        answer whose length matches its body (they are small: a picture,
        a few seconds of video)."""
        stat = path.stat()
        etag = f'"{stat.st_size:x}-{int(stat.st_mtime):x}"'
        fresh = self.headers.get("If-None-Match") == etag
        body = b"" if fresh else path.read_bytes()
        self.send_response(304 if fresh else 200)
        if not fresh:
            self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-cache")
        self.send_header("ETag", etag)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self._write(body)

    def _json_body(self):
        """(body, err) for the JSON-mutating endpoints. Enforces an
        application/json content type: state-changing endpoints must not
        accept the opaque form posts a cross-site <form> can produce."""
        ctype = (self.headers.get("Content-Type") or
                 "").split(";")[0].strip().lower()
        if ctype != "application/json":
            return None, "content-type must be application/json"
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return None, "bad content-length"
        try:
            return json.loads(self.rfile.read(length) or b"{}"), None
        except ValueError:
            return None, "body is not valid JSON"

    # --------------------------------------------------------------- GET
    def do_HEAD(self):
        if not self._host_ok():
            return self._json({"error": "bad host"}, 403)
        # link checkers and curl -I must not see 501 on previews/media
        self._head_only = True
        try:
            self.do_GET()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        if not self._host_ok():
            return self._json({"error": "bad host"}, 403)
        url = urlparse(self.path)
        params = parse_qs(url.query)
        path = url.path
        if self._setup_gate(path):
            return
        try:
            if path in _JSON:
                return self._json(_JSON[path](params))
            if path in _RECORD:
                return self._json_item(_RECORD[path](params))
            page = pages.html(path)
            if page is not None:
                return self._html(page.encode("utf-8"))
            method = _GET_EXACT.get(path) or next(
                (name for prefix, name in _GET_PREFIX if path.startswith(prefix)), None)
            if method is None:
                return self._json({"error": "not found"}, 404)
            getattr(self, method)(path, params)
        except Exception as exc:  # noqa: BLE001
            self._json({"error": f"{type(exc).__name__}: {exc}"}, 500)

    def _get_folders_of_this_machine(self, path, params):
        # the machine's folders: loopback binds only, and never for a page
        # from another site (an <img> can carry a UNC path)
        if not self._fs_ok():
            return self._json({"error": "folder browsing is for the "
                                        "machine the server runs on"}, 403)
        if not self._origin_ok():
            return self._json({"error": "cross-origin request rejected"}, 403)
        if path == "/api/fs/drives":
            return self._json(setup_flow.api_fs_drives())
        answer, code = setup_flow.api_fs_list((params.get("path") or [""])[0])
        self._json(answer, code)

    def _get_picture(self, path, params):
        """/sheet/<folder>-<hash>.png (a folder's contact sheet) and
        /render/<hash>.png (one model's tile)."""
        sheet = path.startswith("/sheet/")
        name = path.rsplit("/", 1)[1]
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,120}\.png", name) or ".." in name:
            return self._json({"error": "bad name"}, 400)
        picture = (sheets.sheets_dir() if sheet else sheets.tiles_dir()) / name
        if not picture.is_file():
            return self._json({"error": "not rendered yet",
                               "render": "python pharos.py previews --sheets" if sheet
                               else "python pharos.py previews --keys <key>"}, 404)
        self._revalidated(picture, "image/png")

    def _get_clip_preview(self, path, params):
        name = path[len("/preview/"):]
        if not re.fullmatch(r"[0-9a-f]{20}\.webm", name):
            return self._json({"error": "bad key"}, 400)
        clip = config.PREVIEW_DIR / name
        if not clip.is_file():
            return self._json({"error": "not rendered yet"}, 404)
        self._revalidated(clip, "video/webm")

    def _get_sound(self, path, params):
        """Audio bytes; Range supported, so the page's player can seek
        without downloading a 25 MB wav."""
        sound = served_files.audio_file((params.get("path") or [""])[0])
        if sound is None:
            return self._json({"error": "not found"}, 404)
        size = sound.stat().st_size
        start, end, code = 0, size - 1, 200
        rng = self.headers.get("Range")
        if rng and rng.startswith("bytes="):
            try:
                first, last = (rng[6:].split("-") + [""])[:2]
                if first:                         # "bytes=A-B" / "bytes=A-"
                    start, end = int(first), (int(last) if last else size - 1)
                else:                             # "bytes=-N": the LAST N bytes
                    start, end = max(0, size - (int(last) if last else 0)), size - 1
                start = max(0, min(start, size - 1))
                end = max(start, min(end, size - 1))
                code = 206
            except ValueError:
                start, end, code = 0, size - 1, 200
        self.send_response(code)
        self.send_header("Content-Type", served_files.AUDIO_CTYPE[sound.suffix.lower()])
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", "no-store")
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Content-Length", str(end - start + 1))
        self.end_headers()
        if self.command == "HEAD":
            return
        with sound.open("rb") as fh:
            fh.seek(start)
            remaining = end - start + 1
            while remaining > 0:
                chunk = fh.read(min(65536, remaining))
                if not chunk:
                    break
                self._write(chunk)
                remaining -= len(chunk)

    def _get_texture_image(self, path, params):
        image = served_files.texture_image((params.get("path") or [""])[0])
        if image is None:
            return self._json({"error": "not found"}, 404)
        self._file(image, cache="max-age=86400", default="image/jpeg")

    def _get_purchase_image(self, path, params):
        image = served_files.collection_image((params.get("path") or [""])[0])
        if image is None:
            return self._json({"error": "not found"}, 404)
        self._file(image, cache="max-age=86400", default="image/jpeg")

    def _get_static(self, path, params):
        static = (pages.STATIC_DIR / path[len("/static/"):]).resolve()
        if not served_files.jailed(static, pages.STATIC_DIR) or not static.is_file():
            return self._json({"error": "not found"}, 404)
        self._file(static)

    def _get_model_file(self, path, params):
        """A model or a clip for the 3D viewer."""
        model = served_files.safe_asset_file((params.get("path") or [""])[0],
                                             served_files.VIEWER_EXTS)
        if not model:
            return self._json({"error": "not found"}, 404)
        self._bytes(model.read_bytes(), "application/octet-stream")

    def _get_model_resource(self, path, params):
        """What the viewer asks for next to a model: textures (FBX, OBJ,
        glTF), the .mtl of an OBJ, the .bin buffers of a .gltf. The rest
        of the URL is the library path, in real segments (a browser
        resolves the file's '../' against them, so a sibling folder
        works). A texture that is not where the file says is looked up by
        its name under the model's map folder."""
        rel = unquote(path[len("/res/"):]).lstrip("/")
        resource = (served_files.safe_asset_file(rel, served_files.RESOURCE_EXTS)
                    or served_files.resource_by_name(rel))
        if not resource:
            return self._json({"error": "not found"}, 404)
        self._file(resource)

    def _get_open_explorer(self, path, params):
        """Show a folder (or select a file) of the library in the file
        manager of the machine the server runs on. A state-changing GET:
        a cross-site page could embed it as an <img> (no Origin header on
        those), so the Fetch Metadata half of _origin_ok is the guard that
        matters; and a HEAD (link checkers, curl -I) never triggers it."""
        if not self._origin_ok():
            return self._json({"error": "cross-site request rejected"}, 403)
        if self.command == "HEAD":
            return self._json({"error": "HEAD is not supported on this endpoint"}, 405)
        roots = [config.AUDIO_ROOT, config.TEX_ROOT, config.COLLECTION_ROOT,
                 config.LIBRARY_ROOT.resolve()]
        target = Path((params.get("path") or [""])[0])
        if not target.is_absolute():
            # a relative path resolves against each root in turn
            for root in roots:
                candidate = (root / target).resolve()
                if served_files.jailed(candidate, root) and candidate.exists():
                    target = candidate
                    break
        try:
            target = target.resolve()
        except OSError:
            target = None
        if target is None or not any(served_files.jailed(target, root) for root in roots):
            return self._json({"error": "path outside asset roots"}, 403)
        if not target.exists():
            return self._json({"error": "path does not exist"}, 404)
        if (params.get("dry") or [""])[0] != "1":
            if sys.platform == "win32":
                if target.is_dir():
                    os.startfile(str(target))
                else:
                    subprocess.Popen(["explorer", "/select," + str(target)])
            elif sys.platform == "darwin":
                subprocess.Popen(["open"] + ([] if target.is_dir() else ["-R"]) + [str(target)])
            else:
                subprocess.Popen(["xdg-open", str(target)])
        self._json({"ok": True, "abs": target.as_posix()})

    # -------------------------------------------------------------- POST
    def do_POST(self):
        if not self._host_ok():
            return self._json({"error": "bad host"}, 403)
        if not self._origin_ok():
            return self._json({"error": "cross-origin request rejected"}, 403)
        url = urlparse(self.path)
        try:
            if self._setup_gate(url.path):
                return
            method = _POST.get(url.path)
            if method is None:
                return self._json({"error": "not found"}, 404)
            getattr(self, method)(url.path, parse_qs(url.query))
        except Exception as exc:  # noqa: BLE001
            self._json({"error": f"{type(exc).__name__}: {exc}"}, 500)

    def _post_json(self, answer):
        """Run `answer(body)` on the request's JSON body: an answer, or
        (answer, HTTP status)."""
        body, err = self._json_body()
        if err:
            return self._json({"error": err}, 415)
        result = answer(body)
        self._json(*result) if isinstance(result, tuple) else self._json(result)

    def _post_map_row(self, path, params):
        self._post_json(api_library.pack_tags_set)

    def _post_purchase_thumb(self, path, params):
        self._post_json(api_collection.set_thumb)

    def _post_purchase_tag(self, path, params):
        self._post_json(api_collection.tag)

    def _post_setup_job(self, path, params):
        body, err = self._json_body()
        if err:
            return self._json({"error": err}, 415)
        if not self._fs_ok():
            # choosing and indexing a library is for the machine the
            # server runs on, like browsing its folders
            return self._json({"error": "setup is for the machine the "
                                        "server runs on"}, 403)
        answer, code = setup_flow.begin("survey" if path.endswith("survey") else "ingest", body or {},
                                        on_configured=_after_survey, on_indexed=_after_ingest)
        self._json(answer, code)

    def _post_clip_preview(self, path, params):
        """The preview loop a page rendered in the browser: a small webm."""
        rel = (params.get("clip") or [""])[0]
        target = served_files.safe_asset_file(rel, served_files.PREVIEW_EXTS)
        length = int(self.headers.get("Content-Length") or 0)
        if not target or length < 1024 or length > 12_000_000:
            return self._json({"error": "bad request"}, 400)
        data = self.rfile.read(length)
        if not data.startswith(b"\x1a\x45\xdf\xa3"):   # EBML magic
            return self._json({"error": "not a webm file"}, 400)
        try:
            rate = float((params.get("rate") or ["0"])[0])
        except ValueError:
            rate = 0.0
        self._json({"ok": True, "key": api_anim.store_preview(rel, data, rate)})


def _loopback_warning(host: str) -> Optional[str]:
    """The loud non-loopback-bind warning SECURITY.md promises. None on a
    loopback bind; a plain-language warning paragraph otherwise."""
    if host in ("127.0.0.1", "localhost", "::1"):
        return None
    return (
        f"WARNING: binding to {host} instead of a loopback address.\n"
        "  The Host allow-list accepts ONLY loopback names plus this\n"
        "  exact address: normal LAN browsers (whose Host is the machine's\n"
        "  LAN IP/hostname) will be REJECTED with 403. If you meant to\n"
        "  share Pharos over the network, add that name to the bind host\n"
        "  AND expect anyone who can reach it to read your library\n"
        "  metadata, filenames and thumbnails. When in doubt: 127.0.0.1.")


def _after_survey() -> dict:
    """The setup page surveyed a folder: `init` wrote the config and the
    first map; the roots follow it (config.reload ran) and the map is
    listed for the page."""
    global _SETUP_MODE
    api_library.forget_survey()
    # the registry must serve the roots: a new library (no registry yet, or
    # one that belongs to another library) puts the server back into setup
    # mode until its indexing ran; a re-survey of the same library stays live
    if not Path(config.DB_PATH).is_file() or db.registry_foreign(config.DB_PATH, config.LIBRARY_ROOT):
        _SETUP_MODE = True
    rows = library_map.load()
    return {"rows": len(rows), "pending": [r["folder"] for r in library_map.pending(rows)],
            "mode": "setup" if _SETUP_MODE else "serving"}


def _after_ingest() -> dict:
    """The setup page ran `ingest`: the server leaves setup mode, imports
    what ingest wrote, and reports the verdict and the chains the owner's
    decisions ask for."""
    global _SETUP_MODE
    owner = db.registry_foreign(config.DB_PATH, config.LIBRARY_ROOT)
    if owner:
        raise RuntimeError(db.foreign_registry_message(config.DB_PATH, owner, config.LIBRARY_ROOT))
    counts = startup.run(config.DB_PATH)
    _SETUP_MODE = False
    out = setup_flow.doctor_verdict()
    out["counts"] = counts
    out["next"] = setup_flow.next_steps(library_map.load())
    return out


def main(argv=None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    global _SETUP_MODE
    parser = argparse.ArgumentParser(description="Registry browser (localhost)")
    parser.add_argument("--db", default=config.DB_PATH)
    parser.add_argument("--port", type=int, default=config.NETWORK["port"])
    parser.add_argument("--no-open", action="store_true")
    parser.add_argument("--setup", action="store_true",
                        help="open the setup page (pick the library, correct the map, index)")
    parser.add_argument("--rebuild", action="store_true",
                        help="scan every model, audio and clip folder and run every "
                             "importer at start, even when nothing changed")
    args = parser.parse_args(argv)
    host = config.NETWORK["host"]
    if not config.is_configured():
        # SETUP MODE: serve the setup page and nothing else until the
        # owner picked a library and the first ingest ran
        _SETUP_MODE = True
        print("SETUP MODE -- no library configured yet.\n"
              f"  open http://{host}:{args.port}/setup to pick your asset folder,\n"
              "  or run:  python pharos.py init <path-to-your-assets-folder>", flush=True)
    else:
        config.DB_PATH = args.db
        # a registry left behind by ANOTHER library: refuse before the
        # importers write into it (they kept its rows, mixed with this one's)
        _owner = db.registry_foreign(config.DB_PATH, config.LIBRARY_ROOT)
        if _owner:
            print(db.foreign_registry_message(config.DB_PATH, _owner,
                                              config.LIBRARY_ROOT), flush=True)
            return 2
        startup.run(config.DB_PATH, force=args.rebuild)
        warn = _loopback_warning(host)
        if warn:
            print("!" * 70 + "\n" + warn + "\n" + "!" * 70, flush=True)
        # the same rule as ingest's ASK block (sections, scan folders, skip
        # dirs, manifest/kit roots AND the registry's rows): listing indexed
        # scan folders here told agents to re-scan them -> duplicates
        from asset_service.init import _not_indexed_dirs
        strays = _not_indexed_dirs(config.LIBRARY_ROOT, config.load(), config.DB_PATH)
        if strays:
            print(f"NOT INDEXED (no section claims these): "
                  f"{', '.join(strays)}", flush=True)
            print('  -> python pharos.py map set "<folder>" kind=<kind>  '
                  "(or include=no), then pharos.py ingest", flush=True)
        print(f"registry browser: http://{host}:{args.port}  (db={config.DB_PATH})", flush=True)
    server = ThreadingHTTPServer((host, args.port), Handler)
    if not args.no_open or args.setup:
        page = "/setup" if (_SETUP_MODE or args.setup) else ""
        threading.Timer(0.4, lambda: webbrowser.open(
            f"http://{host}:{args.port}{page}")).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
