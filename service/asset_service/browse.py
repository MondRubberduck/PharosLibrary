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
api_textures, api_audio, api_collection, api_anim, api_library. files
decides what may be read from disk, pages holds the HTML, startup runs
before the first request.
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import re
import sqlite3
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


class Handler(BaseHTTPRequestHandler):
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

    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        if not host:
            return False
        hp = host.rsplit(":", 1)
        name = hp[0].strip("[]")
        port = hp[1] if len(hp) == 2 else ""
        allowed = self._allowed_hosts()
        try:
            my_port = str(self.server.server_address[1])
        except Exception:
            my_port = ""
        return name in allowed and port in ("", my_port)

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
        if name not in self._allowed_hosts():
            return False
        try:
            my_port = str(self.server.server_address[1])
        except Exception:
            my_port = ""
        return port in ("", my_port)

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

    def log_message(self, fmt, *args):  # quiet
        pass

    # a client that declares more body than it sends must not park a
    # worker thread forever; and a dropped connection must not dump a
    # traceback per aborted request into the console
    timeout = 60

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (ConnectionResetError, BrokenPipeError, TimeoutError):
            self.close_connection = True

    def _json_item(self, payload):
        """One-record answers: a missing record is a 404 and a bad id a
        400 -- they used to arrive as HTTP 200 with an error body, which
        a caller checking only the status read as success."""
        err = payload.get("error") if isinstance(payload, dict) else None
        self._json(payload, {"not found": 404, "bad id": 400}.get(err, 200))

    def _json(self, payload, code=200):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")   # live registry data
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if not getattr(self, "_head_only", False):
            self.wfile.write(body)

    def _html(self, body: bytes):
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")   # server restarts shouldn't strand tabs
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if not getattr(self, "_head_only", False):
            self.wfile.write(body)

    def _bytes(self, data: bytes, ctype: str):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if not getattr(self, "_head_only", False):
            self._write(data)

    def _write(self, data: bytes):
        if not getattr(self, "_head_only", False):
            self.wfile.write(data)

    def do_HEAD(self):
        if not self._host_ok():
            return self._json({"error": "bad host"}, 403)
        # link checkers and curl -I must not see 501 on previews/media
        self._head_only = True
        try:
            self.do_GET()
        except (BrokenPipeError, ConnectionResetError):
            pass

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

    def do_GET(self):
        if not self._host_ok():
            return self._json({"error": "bad host"}, 403)
        url = urlparse(self.path)
        params = parse_qs(url.query)
        if self._setup_gate(url.path):
            return
        try:
            if url.path == "/setup":
                self._html(pages.SETUP_PAGE.encode("utf-8"))
            elif url.path == "/api/setup/state":
                self._json(setup_flow.api_state("setup" if _SETUP_MODE else "serving"))
            elif url.path == "/api/setup/progress":
                self._json(setup_flow.progress())
            elif url.path == "/api/setup/map":
                self._json(api_library.pack_tags())
            elif url.path in ("/api/fs/drives", "/api/fs/list"):
                # the machine's folders: loopback binds only, and never for
                # a page from another site (an <img> can carry a UNC path)
                if not self._fs_ok():
                    return self._json({"error": "folder browsing is for the "
                                                "machine the server runs on"}, 403)
                if not self._origin_ok():
                    return self._json({"error": "cross-origin request rejected"}, 403)
                if url.path == "/api/fs/drives":
                    self._json(setup_flow.api_fs_drives())
                else:
                    answer, code = setup_flow.api_fs_list((params.get("path") or [""])[0])
                    self._json(answer, code)
            elif url.path == "/":
                _clips = api_anim.clip_rows()
                aclips = len(_clips)
                afold = len({c["pack"] for c in _clips})
                conn = db.connect(config.DB_PATH)
                try:
                    apacks = conn.execute("SELECT COUNT(*) FROM collection").fetchone()[0]
                except sqlite3.OperationalError:
                    apacks = 0
                try:
                    mcount = conn.execute("SELECT COUNT(*) FROM meshes").fetchone()[0]
                    mfolders = conn.execute(
                        "SELECT COUNT(*) FROM folders WHERE meshes > 0 AND include = 1").fetchone()[0]
                except sqlite3.OperationalError:
                    mcount = mfolders = 0
                # the fullest sheet (the largest file), not the first by
                # name: that one was two grey figures on grey, and the
                # home page's first tile looked empty
                first_sheet = pages.fullest_sheet()
                tcount = conn.execute("SELECT COUNT(*) FROM textures").fetchone()[0]
                acount = conn.execute("SELECT COUNT(*) FROM audio").fetchone()[0]
                ahours = conn.execute(
                    "SELECT ROUND(SUM(dur)/3600.0, 1) FROM audio").fetchone()[0] or 0
                # hero images: config-curated picks first (pharos_config.json
                # "dashboard"), generic fallbacks (first available image)
                anim_pick = None
                hero = config.DASHBOARD.get("animation_hero") or ""
                if hero:
                    p = Path(hero)
                    anim_pick = p if p.is_file() else None
                asset_img = None
                for cand in config.DASHBOARD.get("asset_hero_names") or []:
                    row = conn.execute(
                        "SELECT first_image FROM collection WHERE name=?",
                        (cand,)).fetchone()
                    if row and row["first_image"]:
                        asset_img = row["first_image"]
                        break
                if not asset_img:
                    row = conn.execute(
                        "SELECT first_image FROM collection "
                        "WHERE first_image IS NOT NULL AND first_image != '' "
                        "ORDER BY id LIMIT 1").fetchone()
                    asset_img = row["first_image"] if row else None
                tex_img = None
                for pat in config.DASHBOARD.get("texture_hero_patterns") or []:
                    row = conn.execute(
                        "SELECT thumb FROM textures WHERE thumb LIKE ? "
                        "ORDER BY id LIMIT 1", (f"%{pat}%",)).fetchone()
                    if row and row["thumb"]:
                        tex_img = row["thumb"]
                        break
                if not tex_img:
                    row = conn.execute(
                        "SELECT thumb FROM textures WHERE thumb "
                        "IS NOT NULL AND thumb != '' ORDER BY id LIMIT 1"
                    ).fetchone()
                    tex_img = row["thumb"] if row else None
                conn.close()
                from urllib.parse import quote as _pq
                html = (pages.DASH_PAGE
                        .replace("{{ASSETS_TILE}}", pages.ASSETS_TILE if apacks else "")
                        .replace("{{MODELS_THUMB}}",
                                 "/sheet/" + first_sheet if first_sheet
                                 else "/static/heroes/assets.svg")
                        .replace("{{MESH_COUNT}}", f"{mcount:,}")
                        .replace("{{MODEL_FOLDERS}}", str(mfolders))
                        .replace("{{ANIM_THUMB}}",
                                 "/cimg?path=" + _pq(anim_pick.as_posix())
                                 if anim_pick is not None
                                 else "/static/heroes/animation.svg")
                        .replace("{{ASSET_THUMB}}",
                                 "/cimg?path=" + _pq(asset_img)
                                 if asset_img
                                 else "/static/heroes/assets.svg")
                        .replace("{{TEX_THUMB}}",
                                 "/timg?path=" + _pq(tex_img)
                                 if tex_img
                                 else "/static/heroes/textures.svg")
                        .replace("{{ANIM_CLIPS}}", str(aclips))
                        .replace("{{ANIM_FOLDERS}}", str(afold))
                        .replace("{{ASSET_PACKS}}", str(apacks))
                        .replace("{{TEX_COUNT}}", str(tcount))
                        .replace("{{AUDIO_THUMB}}", pages.audio_hero_uri())
                        .replace("{{AUDIO_COUNT}}", str(acount))
                        .replace("{{AUDIO_HOURS}}", str(ahours)))
                self._html(html.encode("utf-8"))
            elif url.path == "/assets":
                self._html(pages.ASSETS_PAGE.encode("utf-8"))
            elif url.path == "/textures":
                self._html(pages.TEXTURES_PAGE.encode("utf-8"))
            elif url.path == "/audio":
                self._html(pages.AUDIO_PAGE.encode("utf-8"))
            elif url.path == "/tags":
                self._html(pages.TAGS_PAGE.encode("utf-8"))
            elif url.path == "/models":
                self._html(pages.MODELS_PAGE.encode("utf-8"))
            elif url.path.startswith("/sheet/") or url.path.startswith("/render/"):
                name = url.path.rsplit("/", 1)[1]
                if not re.fullmatch(r"[A-Za-z0-9._-]{1,120}\.png", name) or ".." in name:
                    return self._json({"error": "bad name"}, 400)
                base = sheets.sheets_dir() if url.path.startswith("/sheet/") else sheets.tiles_dir()
                pfile = base / name
                if not pfile.is_file():
                    return self._json({"error": "not rendered yet",
                                       "render": "python pharos.py previews --sheets"
                                       if url.path.startswith("/sheet/")
                                       else "python pharos.py previews --keys <key>"}, 404)
                stat = pfile.stat()
                etag = f'"{stat.st_size:x}-{int(stat.st_mtime):x}"'
                if self.headers.get("If-None-Match") == etag:
                    self.send_response(304)
                    self.send_header("ETag", etag)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                data = pfile.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Cache-Control", "no-cache")     # re-renders replace bytes
                self.send_header("ETag", etag)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                if not getattr(self, "_head_only", False):
                    self.wfile.write(data)
            elif url.path == "/api/pack_tags":
                self._json(api_library.pack_tags())
            elif url.path == "/animation":
                self._html(pages.with_rig(pages.ANIM_PAGE).encode("utf-8"))
            elif url.path == "/batchrender":
                self._html(pages.with_rig(pages.BATCH_PAGE).encode("utf-8"))
            elif url.path == "/api/stats":
                self._json(api_library.stats())
            elif url.path == "/api/collection/tree":
                self._json(api_collection.tree())
            elif url.path == "/api/collection/items":
                self._json(api_collection.search(params))
            elif url.path == "/api/collection/item":
                self._json_item(api_collection.item(params))
            elif url.path == "/api/textures/tree":
                self._json(api_textures.tree())
            elif url.path == "/api/textures/items":
                self._json(api_textures.search(params))
            elif url.path == "/api/textures/item":
                self._json_item(api_textures.item(params))
            elif url.path == "/api/meshes":
                self._json(api_meshes.search(params))
            elif url.path == "/api/meshes/item":
                self._json_item(api_meshes.item(params))
            elif url.path == "/api/meshes/packs":
                self._json(api_meshes.packs())
            elif url.path == "/api/meshes/themes":
                self._json(api_meshes.themes())
            elif url.path == "/api/audio/tree":
                self._json(api_audio.tree())
            elif url.path == "/api/audio/items":
                self._json(api_audio.search(params))
            elif url.path == "/api/audio/item":
                self._json_item(api_audio.item(params))
            elif url.path.startswith("/audiofile"):
                # audio bytes, jailed to Audio_Assets; Range supported so the
                # in-page player can seek without downloading 25 MB wavs.
                # The page sends ROOT-RELATIVE paths (from the crawl jsonl).
                target = (params.get("path") or [""])[0]
                t = Path(target)
                if not t.is_absolute():
                    t = config.AUDIO_ROOT / t
                try:
                    # a share none of the roots is on is never opened
                    t = None if served_files.foreign_share(t, (config.AUDIO_ROOT,)) else t.resolve()
                except OSError:
                    t = None
                if (t is None or not served_files.jailed(t, config.AUDIO_ROOT)
                        or t.suffix.lower() not in served_files.AUDIO_PLAYABLE
                        and t.suffix.lower() not in {".aif", ".aiff"}
                        or not t.is_file()):
                    return self._json({"error": "not found"}, 404)
                ctype = served_files.AUDIO_CTYPE.get(t.suffix.lower(), "application/octet-stream")
                size = t.stat().st_size
                rng = self.headers.get("Range")
                start, end = 0, size - 1
                code = 200
                if rng and rng.startswith("bytes="):
                    try:
                        sp = rng[6:].split("-")
                        if sp[0]:                     # "bytes=A-B" / "bytes=A-"
                            start = int(sp[0])
                            end = int(sp[1]) if len(sp) > 1 and sp[1] \
                                else size - 1
                        else:                         # "bytes=-N": LAST N bytes
                            n = int(sp[1]) if len(sp) > 1 and sp[1] else 0
                            start = max(0, size - n)
                            end = size - 1
                        start = max(0, min(start, size - 1))
                        end = max(start, min(end, size - 1))
                        code = 206
                    except ValueError:
                        start, end, code = 0, size - 1, 200
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Cache-Control", "no-store")
                if code == 206:
                    self.send_header(
                        "Content-Range", f"bytes {start}-{end}/{size}")
                self.send_header("Content-Length", str(end - start + 1))
                self.end_headers()
                if self.command == "HEAD":
                    return
                with t.open("rb") as fh:
                    fh.seek(start)
                    remaining = end - start + 1
                    while remaining > 0:
                        chunk = fh.read(min(65536, remaining))
                        if not chunk:
                            break
                        self._write(chunk)
                        remaining -= len(chunk)
            elif url.path == "/api/open_explorer":
                # launch Windows Explorer for a folder (open) or file
                # (select) -- localhost UI convenience, jailed to asset roots.
                # Relative paths resolve against each asset root in turn.
                # State-changing GET: a cross-site page could embed it as
                # an <img> (no Origin header on those), so the Fetch
                # Metadata half of _origin_ok is the guard that matters.
                if not self._origin_ok():
                    return self._json({"error": "cross-site request rejected"}, 403)
                if self.command == "HEAD":
                    # HEAD is a probe (link checkers, curl -I) -- it must
                    # never trigger the side effect
                    return self._json(
                        {"error": "HEAD is not supported on this endpoint"}, 405)
                target = (params.get("path") or [""])[0]
                roots = [config.AUDIO_ROOT, config.TEX_ROOT, config.COLLECTION_ROOT] + \
                    [r.resolve() for r in (config.LIBRARY_ROOT,)]
                t = Path(target)
                if not t.is_absolute():
                    for r in roots:
                        cand = (r / t).resolve()
                        if served_files.jailed(cand, r) and cand.exists():
                            t = cand
                            break
                try:
                    t = t.resolve()
                except OSError:
                    t = None
                if t is None or not any(served_files.jailed(t, r) for r in roots):
                    return self._json({"error": "path outside asset roots"}, 403)
                if not t.exists():
                    return self._json({"error": "path does not exist"}, 404)
                if (params.get("dry") or [""])[0] != "1":
                    # platform dispatch: os.startfile/explorer are
                    # Windows-only and used to raise -> HTTP 500 on
                    # macOS/Linux, killing every "show in Explorer" button
                    if sys.platform == "win32":
                        if t.is_dir():
                            os.startfile(str(t))
                        else:
                            subprocess.Popen(
                                ["explorer", "/select," + str(t)])
                    elif sys.platform == "darwin":
                        args = ["open"] + (["-R"] if not t.is_dir() else []) \
                            + [str(t)]
                        subprocess.Popen(args)
                    else:
                        subprocess.Popen(["xdg-open", str(t)])
                return self._json({"ok": True, "abs": t.as_posix()})
            elif url.path.startswith("/timg"):
                # texture previews and maps: an image anywhere in the
                # library. It was the textures folder alone, and the sets
                # the scanner finds inside model packs (a quarter of one
                # library, and the first page of the Textures page) showed
                # as broken images. Same jail as /file: under the library,
                # never a network share.
                t = served_files.texture_image((params.get("path") or [""])[0])
                if t is None:
                    return self._json({"error": "not found"}, 404)
                data = t.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type",
                                 mimetypes.guess_type(str(t))[0] or "image/jpeg")
                self.send_header("Cache-Control", "max-age=86400")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self._write(data)
            elif url.path.startswith("/cimg"):
                # product images of the collection, jailed to Collected Files
                target = (params.get("path") or [""])[0]
                p = Path(target)
                try:
                    # a share none of the roots is on is never opened
                    p = None if served_files.foreign_share(p, (config.COLLECTION_ROOT,)) else p.resolve()
                except OSError:
                    p = None
                if (p is None or not served_files.jailed(p, config.COLLECTION_ROOT)
                        or p.suffix.lower() not in {".jpg", ".jpeg", ".png", ".webp", ".gif"}
                        or not p.is_file()):
                    return self._json({"error": "not found"}, 404)
                data = p.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type",
                                 mimetypes.guess_type(str(p))[0] or "image/jpeg")
                self.send_header("Cache-Control", "max-age=86400")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self._write(data)
            elif url.path == "/api/clips":
                self._json(api_anim.pack_files(params))
            elif url.path in ("/api/folders", "/api/folders/item"):
                self._json_item(api_library.folders(params))
            elif url.path == "/api/anim/tree":
                self._json(api_anim.tree())
            elif url.path == "/api/anim/clips":
                self._json(api_anim.search(params))
            elif url.path.startswith("/preview/"):
                name = url.path[len("/preview/"):]
                if not re.fullmatch(r"[0-9a-f]{20}\.webm", name):
                    return self._json({"error": "bad key"}, 400)
                pfile = config.PREVIEW_DIR / name
                if not pfile.is_file():
                    return self._json({"error": "not rendered yet"}, 404)
                stat = pfile.stat()
                etag = f'"{stat.st_size:x}-{int(stat.st_mtime):x}"'
                inm = self.headers.get("If-None-Match")
                if inm and inm == etag:
                    self.send_response(304)
                    self.send_header("ETag", etag)
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                # NOT immutable: a re-render replaces bytes at the same key,
                # so clients must revalidate (304s keep it cheap)
                self.send_response(200)
                self.send_header("Content-Type", "video/webm")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("ETag", etag)
                self.send_header("Content-Length", str(stat.st_size))
                self.end_headers()
                with pfile.open("rb") as fh:
                    while True:
                        chunk = fh.read(65536)
                        if not chunk:
                            break
                        self._write(chunk)
            elif url.path == "/viewer":
                self._html(pages.with_rig(pages.VIEWER_PAGE).encode("utf-8"))
            elif url.path.startswith("/static/"):
                rel = url.path[len("/static/"):]
                static_file = (pages.STATIC_DIR / rel).resolve()
                if (not served_files.jailed(static_file, pages.STATIC_DIR.resolve())
                        or not static_file.is_file()):
                    return self._json({"error": "not found"}, 404)
                self._bytes(static_file.read_bytes(),
                            mimetypes.guess_type(str(static_file))[0]
                            or "application/octet-stream")
            elif url.path == "/file":
                # a model or clip for the 3D viewer (FBX, BVH, OBJ, GLB, glTF
                # under the canonical roots only)
                target = served_files.safe_asset_file((params.get("path") or [""])[0],
                                          served_files.VIEWER_EXTS)
                if not target:
                    return self._json({"error": "not found"}, 404)
                self._bytes(target.read_bytes(), "application/octet-stream")
            elif url.path.startswith("/res/"):
                # what the viewer asks for next to a model: textures (FBX,
                # OBJ, glTF), the .mtl of an OBJ, the .bin buffers of a
                # .gltf. The rest of the URL is the library path, in real
                # segments (a browser resolves the file's '../' against them,
                # so a sibling folder works); the jail keeps it under the
                # canonical roots. A texture that is not where the file says
                # is looked up by its name under the model's map folder.
                rel = unquote(url.path[len("/res/"):]).lstrip("/")
                target = served_files.safe_asset_file(rel, served_files.RESOURCE_EXTS) or served_files.resource_by_name(rel)
                if not target:
                    return self._json({"error": "not found"}, 404)
                self._bytes(target.read_bytes(),
                            mimetypes.guess_type(str(target))[0]
                            or "application/octet-stream")
            else:
                self._json({"error": "not found"}, 404)
        except Exception as exc:  # noqa: BLE001
            self._json({"error": f"{type(exc).__name__}: {exc}"}, 500)

    def do_POST(self):
        if not self._host_ok():
            return self._json({"error": "bad host"}, 403)
        if not self._origin_ok():
            return self._json({"error": "cross-origin request rejected"}, 403)
        params = parse_qs(urlparse(self.path).query)
        try:
            path = urlparse(self.path).path
            if self._setup_gate(path):
                return
            if path in ("/api/setup/survey", "/api/setup/confirm", "/api/setup/map"):
                body, err = self._json_body()
                if err:
                    return self._json({"error": err}, 415)
                if path == "/api/setup/map":
                    answer, code = api_library.pack_tags_set(body)
                    return self._json(answer, code)
                job = "survey" if path.endswith("survey") else "ingest"
                if not self._fs_ok():
                    # choosing and indexing a library is for the machine the
                    # server runs on, like browsing its folders
                    return self._json({"error": "setup is for the machine the "
                                                "server runs on"}, 403)
                answer, code = setup_flow.begin(job, body or {},
                                                on_configured=_after_survey,
                                                on_indexed=_after_ingest)
                return self._json(answer, code)
            if path == "/api/preview/store":
                # browser-rendered preview loop upload: body is a small webm
                qs = parse_qs(urlparse(self.path).query)
                rel = (qs.get("clip") or [""])[0]
                target = served_files.safe_asset_file(rel, served_files.PREVIEW_EXTS)
                length = int(self.headers.get("Content-Length") or 0)
                if not target or length < 1024 or length > 12_000_000:
                    return self._json({"error": "bad request"}, 400)
                data = self.rfile.read(length)
                if not data.startswith(b"\x1a\x45\xdf\xa3"):   # EBML magic
                    return self._json({"error": "not a webm file"}, 400)
                config.PREVIEW_DIR.mkdir(parents=True, exist_ok=True)
                key = api_anim.preview_key(rel)
                (config.PREVIEW_DIR / (key + ".webm")).write_bytes(data)
                try:
                    rate = float((qs.get("rate") or ["0"])[0])
                except ValueError:
                    rate = 0.0
                if rate > 0:
                    (config.PREVIEW_DIR / (key + ".json")).write_text(
                        json.dumps({"rate": rate}), encoding="utf-8")
                return self._json({"ok": True, "key": key})
            if path == "/api/collection/thumb":
                body, err = self._json_body()
                if err:
                    return self._json({"error": err}, 415)
                try:
                    iid = int(body.get("id") or 0)
                except (TypeError, ValueError):
                    return self._json({"error": "bad id"}, 400)
                image = (body.get("image") or "").strip()
                conn = db.connect(config.DB_PATH)
                row = conn.execute("SELECT folder FROM collection WHERE id=?",
                                   (iid,)).fetchone()
                if row is None:
                    conn.close()
                    return self._json({"error": "not found"}, 404)
                if image:
                    try:
                        target = Path(image).resolve()
                    except OSError:
                        return self._json({"error": "bad path"}, 400)
                    folder = Path(row["folder"]).resolve()
                    if (not served_files.jailed(target, folder)
                            or target.suffix.lower() not in served_files.IMAGE_EXTS
                            or not target.is_file()):
                        return self._json(
                            {"error": "image not in this asset's folder"}, 400)
                # the RESOLVED path: a relative string was stored as sent
                stored = str(target) if image else None
                conn.execute("UPDATE collection SET thumb_override=? WHERE id=?",
                             (stored, iid))
                conn.commit()
                conn.close()
                return self._json({"ok": True, "thumb": stored})
            if path == "/api/collection/tag":
                body, err = self._json_body()
                if err:
                    return self._json({"error": err}, 415)
                return self._json(api_collection.tag(params, body))
            if path == "/api/pack_tags":
                body, err = self._json_body()
                if err:
                    return self._json({"error": err}, 415)
                answer, code = api_library.pack_tags_set(body)
                return self._json(answer, code)
            return self._json({"error": "not found"}, 404)
        except Exception as exc:  # noqa: BLE001
            self._json({"error": f"{type(exc).__name__}: {exc}"}, 500)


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
