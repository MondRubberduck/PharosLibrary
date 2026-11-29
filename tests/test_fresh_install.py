"""Fresh-install smoke test: the complete stranger flow without sockets.

Simulates what a new user's machine does, in-process:
    fixture library -> pharos init (detection) -> importers (degradation)
    -> API functions (empty sections serve zero, not errors)
    -> scanner indexes a mesh folder with REAL FBX dimensions
    -> importers again (scanner rows must survive the rebuild)
    -> pharos docs generation

Run standalone (python tests/test_fresh_install.py) or via pytest.
Writes only into a temp dir + the repo's own pharos_config.json slot
(the real config is backed up and restored).
"""

from __future__ import annotations

import json
import os
import shutil
import struct
import sys
import tempfile
import wave
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "service"))


def _same_path(a: str, b: str) -> bool:
    """Windows TEMP dirs can carry 8.3 short names (RUNNER~1) that init's
    Path.resolve() expands -- compare resolved, case-insensitively there."""
    pa, pb = Path(a).resolve(), Path(b).resolve()
    if os.name == "nt":
        return str(pa).lower() == str(pb).lower()
    return str(pa) == str(pb)

# minimal but valid binary FBX (one triangle, cm units) for the scanner
FBX_TRIANGLES = 1


def _min_fbx(version: int = 7400) -> bytes:
    """Hand-built binary FBX: one Geometry with Vertices and
    PolygonVertexIndex as CHILD nodes (the real layout the parser walks).
    Triangle spans 100x100 cm -> 1x1 m after unit scaling. Record headers
    are 32-bit below version 7500 and 64-bit from 7500 on."""
    hfmt, hsize = ("<QQQ", 25) if version >= 7500 else ("<III", 13)
    def d_arr(vals):
        body = struct.pack(f"<{len(vals)}d", *vals)
        return b"d" + struct.pack("<III", len(vals), 0, len(body)) + body

    def i_arr(vals):
        body = struct.pack(f"<{len(vals)}i", *vals)
        return b"i" + struct.pack("<III", len(vals), 0, len(body)) + body

    def build(name, prop_list, children, start):
        props = b"".join(prop_list)
        pos = start + hsize + len(name) + len(props)
        blob = b""
        for (cn, cp, cc) in children:
            b2, pos = build(cn, cp, cc, pos)
            blob += b2
        end = start + hsize + len(name) + len(props) + len(blob)
        return (struct.pack(hfmt, end, len(prop_list), len(props))
                + bytes([len(name)]) + name + props + blob), end

    geom_props = [b"I" + struct.pack("<i", 1234), b"S\x00\x00\x00\x00"]
    verts = (b"Vertices", [d_arr([-50.0, 0.0, 0.0, 50.0, 0.0, 0.0,
                                  0.0, 100.0, 0.0])], [])
    polys = (b"PolygonVertexIndex", [i_arr([0, 1, -2])], [])
    body, _ = build(b"Geometry", geom_props, [verts, polys], 27)
    out = bytearray(b"Kaydara FBX Binary  \x00\x1a\x00")
    out += struct.pack("<I", version)
    out += body
    out += b"\x00" * hsize
    return bytes(out)


def _write_converted_pack(pack: Path, mesh: str) -> Path:
    """A chain-1 style converted pack: Exports/manifest.json (v2, one mesh
    whose one slot wires an albedo map) + Exports/FBX/<mesh>.fbx + the
    texture. Returns the FBX path."""
    ex = pack / "Exports"
    (ex / "FBX").mkdir(parents=True)
    (ex / "Textures").mkdir()
    fbx = ex / "FBX" / f"{mesh}.fbx"
    fbx.write_bytes(_min_fbx())
    (ex / "Textures" / f"T_{mesh}_BC.png").write_bytes(b"\x89PNG fake")
    (ex / "manifest.json").write_text(json.dumps({
        "schema": "pharos.pack.export/v2", "pack": pack.name,
        "counts": {"fbx_written": 1, "texture_files_written": 1},
        "meshes": [{"name": mesh, "asset_path": f"/Game/Props/{mesh}",
                    "kind": "StaticMesh", "fbx": f"FBX/{mesh}.fbx",
                    "triangles": 1, "vertices": 3,
                    "bbox_m": [1.0, 1.0, 0.0],
                    "materials": [{"slot": 0, "name": f"MI_{mesh}",
                                   "base": "M_FX_Master",
                                   "textures": [{
                                       "param": "BaseColor",
                                       "file": f"Textures/T_{mesh}_BC.png",
                                       "source": "instance_override"}]}]}]}),
        encoding="utf-8")
    return fbx


def build_fixture(root: Path) -> None:
    (root / "Animation" / "WalkPacks").mkdir(parents=True)
    # the stub carries AnimationStack/Curve node names: since .fbx also
    # counts as a MESH extension, init breaks the anim-vs-mesh tie with
    # binary evidence -- a marker-less clip stub would misclassify the
    # whole Animation folder as a model folder
    (root / "Animation" / "WalkPacks" / "walk01.fbx").write_bytes(
        b"stubfbx\x00\x00AnimationStack\x00AnimationCurve\x00")
    (root / "Textures_Materials" / "Brick").mkdir(parents=True)
    (root / "Textures_Materials" / "Brick" / "brick_albedo.png").write_bytes(
        b"\x89PNG fake")
    (root / "Audio_Assets" / "Alarms").mkdir(parents=True)
    with wave.open(str(root / "Audio_Assets" / "Alarms" / "beep.wav"), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(8000)
        w.writeframes(b"\x00\x00" * 8000)          # 1.0 s
    # WAV with a metadata (LIST) chunk before data -- the naive 44-byte
    # header read reported 8628s for a 2s file on the laptop run
    info = b"INFOIART" + struct.pack("<I", 5) + b"test\x00"
    if len(info) & 1:
        info += b"\x00"
    fmt = struct.pack("<HHIIHH", 1, 1, 8000, 16000, 2, 16)
    frames = b"\x11\x22" * 16000                   # 2.0 s
    body = b"WAVE" + b"fmt " + struct.pack("<I", len(fmt)) + fmt
    body += b"LIST" + struct.pack("<I", len(info)) + info
    body += b"data" + struct.pack("<I", len(frames)) + frames
    (root / "Audio_Assets" / "Alarms" / "meta.wav").write_bytes(
        b"RIFF" + struct.pack("<I", len(body)) + body)
    # classic CGTrader-style product: 1 model + 6 texture maps
    dl = root / "Downloads" / "Widget"
    dl.mkdir(parents=True)
    (dl / "widget.obj").write_text("v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n",
                                   encoding="utf-8")
    for i in range(6):
        (dl / f"map{i}.png").write_bytes(b"\x89PNG")
    models = root / "MyModels"
    models.mkdir(parents=True)
    (models / "plate.fbx").write_bytes(_min_fbx())
    obj = "v 0 0 0\nv 2 0 0\nv 0 1 0\nf 1 2 3\n"
    (models / "crate.obj").write_text(obj, encoding="utf-8")
    (models / "lid.obj").write_text(obj, encoding="utf-8")
    # NESTED pack layout (go-live finding A1: "UE Packs/<pack>/Exports/").
    # R2: a REAL converted pack (mesh + FBX + texture), so "UE Packs" is a
    # detected MODEL folder exactly as on the laptop, where the scanner then
    # indexed the converted FBX a second time, without its recipe
    _write_converted_pack(root / "UE Packs" / "TestPack", "SM_FX_PackCrate")
    # S2: an UNEXPORTED KitBash3D kit, in the kit exporter's own layout
    # (<kits root>/<Kit>/*.blender.native/*.blend)
    kit = root / "Kits" / "FixtureKit" / "kb3d_FixtureKit.blender.native"
    kit.mkdir(parents=True)
    (kit / "kb3d_FixtureKit.blend").write_bytes(b"BLENDER-stub")
    (root / "Collected Files").mkdir(parents=True)
    # Local Folder points at a real dir: for the reference library that
    # folder is the STORE-IMAGE gallery, so it is no proof of a download
    (root / "Collected Files" / "OldMill").mkdir()
    (root / "Collected Files" / "OldMill" / "mill.png").write_bytes(
        b"\x89PNG fake")
    (root / "Collected Files" / "purchases.csv").write_text(
        "Name,Product URL,Price (USD),Local Folder\n"
        "Old Mill,https://example.com/m,9.99,"
        + str(root / "Collected Files" / "OldMill") + "\n",
        encoding="utf-8")
    # a loose asset file at the ROOT: invisible to every section, must be
    # reported loudly, never silently dropped (flat-library finding)
    (root / "loose_at_root.fbx").write_bytes(b"stubfbx")
    # 1.7: an HDR panorama BESIDE a subfolder (the leaf walk never indexed
    # a directory's own files), an EXR-only set with no preview image, and
    # macOS metadata that must never be listed as set files
    hdri = root / "Textures_Materials" / "HDRi"
    (hdri / "Pack" / "Thumbnails").mkdir(parents=True)
    (hdri / "sky_2k.hdr").write_bytes(b"#?RADIANCE\n")
    (hdri / "Pack" / "Thumbnails" / "sky.jpg").write_bytes(b"\xff\xd8 fake")
    (root / "Textures_Materials" / "Basalt").mkdir(parents=True)
    (root / "Textures_Materials" / "Basalt" / "basalt_4k.exr").write_bytes(
        b"v/1\x01 fake")
    (root / "Textures_Materials" / "Brick" / ".DS_Store").write_bytes(b"\x00")
    (root / "Textures_Materials" / "Brick" / "._brick_albedo.png").write_bytes(
        b"\x00")


def main() -> int:
    # outer invocation spawns an isolated child: pytest may already have
    # imported asset_service with the REAL config bound at module level,
    # and this test must run against a fixture config from scratch
    if "--inner" not in sys.argv:
        import subprocess
        r = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "--inner"],
            capture_output=True, text=True, cwd=str(REPO), timeout=1500)
        print(r.stdout[-3000:])
        if r.returncode != 0:
            # every failed check with its detail, wherever it was in the run
            for line in r.stdout.splitlines():
                if "[FAIL]" in line:
                    print(line)
            print(r.stderr[-1500:])
        return r.returncode

    # inner: NOTHING from asset_service is imported until the fixture
    # config is in place (module-level binds read it at import time)
    import subprocess
    cfg_path = REPO / "service" / "asset_service" / "pharos_config.json"
    backup = None
    if cfg_path.is_file():
        backup = cfg_path.read_bytes()

    tmp = Path(tempfile.mkdtemp(prefix="pharos_ci_"))
    lib = tmp / "lib"
    reg = tmp / "reg"
    reg.mkdir()
    build_fixture(lib)
    failures: list[str] = []
    checks_run = 0

    def check(label, cond, detail=""):
        nonlocal checks_run
        checks_run += 1
        print(f"  [{'PASS' if cond else 'FAIL'}] {label} {detail}")
        if not cond:
            failures.append(label)

    try:
        # 0. THE SETUP FLOW OVER HTTP: a new user with a loose-FBX folder and
        #    a Unity project (no purchases, no textures, no audio) reaches
        #    READY from a server started WITHOUT a config (setup mode),
        #    through the API the /setup page uses: pick root -> survey ->
        #    correct one row -> decide -> index -> doctor
        import time as _t0
        import urllib.error as _ue0
        import urllib.request as _u0
        if cfg_path.is_file():
            cfg_path.unlink()
        lib0 = tmp / "newuser"
        (lib0 / "Models" / "Props").mkdir(parents=True)
        for n in ("crate", "barrel", "lamp"):
            (lib0 / "Models" / "Props" / f"{n}.fbx").write_bytes(_min_fbx())
        (lib0 / "MyGame" / "Assets" / "Props").mkdir(parents=True)
        (lib0 / "MyGame" / "Assets" / "Props" / "chair.fbx").write_bytes(_min_fbx())
        (lib0 / "MyGame" / "ProjectSettings").mkdir()
        (lib0 / "MyGame" / "ProjectSettings" / "ProjectVersion.txt").write_text(
            "m_EditorVersion: 2022.3\n", encoding="utf-8")
        (lib0 / "MyGame" / "Library").mkdir()
        (lib0 / "MyGame" / "Library" / "cache.bin").write_bytes(b"\0" * 10)
        (lib0 / "notes.txt").write_text("x", encoding="utf-8")   # a file: not a folder
        reg0 = tmp / "reg0"
        log0 = open(tmp / "setup_server.log", "w", encoding="utf-8")
        srv0 = subprocess.Popen(
            [sys.executable, str(REPO / "pharos.py"), "serve", "--no-open", "--port", "8846"],
            cwd=str(REPO), stdout=log0, stderr=subprocess.STDOUT)
        base0 = "http://127.0.0.1:8846"

        def _body(resp):
            raw = resp.read() or b""
            if "json" in (resp.headers.get("Content-Type") or ""):
                try:
                    return json.loads(raw or b"{}")
                except ValueError:
                    return {}
            return raw

        def _get(path, timeout=5):
            try:
                with _u0.urlopen(base0 + path, timeout=timeout) as r:
                    return r.status, _body(r)
            except _ue0.HTTPError as e:
                return e.code, _body(e)

        def _post(path, obj):
            req = _u0.Request(base0 + path, data=json.dumps(obj).encode("utf-8"),
                              headers={"Content-Type": "application/json"}, method="POST")
            try:
                with _u0.urlopen(req, timeout=10) as r:
                    return r.status, _body(r)
            except _ue0.HTTPError as e:
                return e.code, _body(e)

        def _wait_job(limit):
            for _ in range(limit * 2):
                _t0.sleep(0.5)
                st, p = _get("/api/setup/progress")
                if st == 200 and isinstance(p, dict) and p.get("state") in ("done", "failed"):
                    return p
            return {"state": "timeout", "lines": [], "error": "timeout"}

        def _tail(p):
            return (p.get("error") or "") + " | " + " / ".join(p.get("lines", [])[-5:])

        class _S0Abort(Exception):
            pass
        try:
            code = None
            for _ in range(40):
                _t0.sleep(0.5)
                try:
                    code, _ = _get("/api/setup/state")
                except OSError:            # not listening yet (refused, reset)
                    code = None
                    continue
                if code == 200:
                    break
            check("S0: server boots WITHOUT a config (setup mode)", code == 200, str(code))
            st, state = _get("/api/setup/state")
            check("S0: state says not configured",
                  st == 200 and state.get("configured") is False and state.get("mode") == "setup",
                  str(state)[:200])
            st, body = _get("/api/stats")
            check("S0: data API answers 503 in setup mode (no registry touched)",
                  st == 503 and isinstance(body, dict) and body.get("setup") == "/setup",
                  f"{st} {str(body)[:120]}")

            class _NoRedirect(_u0.HTTPRedirectHandler):
                def redirect_request(self, *a, **k):
                    return None
            loc0 = None
            try:
                rc0 = _u0.build_opener(_NoRedirect).open(base0 + "/", timeout=5).status
            except _ue0.HTTPError as e:
                rc0, loc0 = e.code, e.headers.get("Location")
            check("S0: / redirects to /setup", rc0 == 302 and loc0 == "/setup", f"{rc0} {loc0}")
            st, page = _get("/setup")
            check("S0: /setup page served", st == 200 and b"Pharos setup" in page, str(st))
            st, d = _get("/api/fs/drives")
            check("S0: drives listed", st == 200 and bool(d.get("drives")), str(d)[:120])
            st, d = _get("/api/fs/list?path=" + _u0.quote(str(lib0)))
            check("S0: sub-folders listed, files not",
                  st == 200 and {x["name"] for x in d.get("dirs", [])} == {"Models", "MyGame"}
                  and "notes.txt" not in str(d), str(d)[:200])
            st, d = _get("/api/fs/list?path=" + _u0.quote("\\\\attacker.example\\share"))
            check("S0: a UNC path is refused by the folder browser", st == 400, str(st))
            st, d = _get("/api/fs/list?path=" + _u0.quote(str(lib0 / "Models" / "Props" / "crate.fbx")))
            check("S0: a file is refused by the folder browser", st == 400, str(st))
            st, d = _post("/api/setup/survey", {"root": str(lib0 / "nope")})
            check("S0: survey refuses a missing folder", st == 400, f"{st} {d}")
            st, d = _post("/api/setup/survey", {"root": str(lib0), "registry_dir": str(reg0)})
            check("S0: survey accepted", st == 202, f"{st} {d}")
            p = _wait_job(240)
            check("S0: survey finished", p.get("state") == "done", _tail(p))
            if p.get("state") != "done":
                raise _S0Abort()
            check("S0: survey log carries the init output",
                  any("library map" in ln for ln in p.get("lines", [])), _tail(p))
            cfg0 = json.loads(cfg_path.read_text(encoding="utf-8-sig")) if cfg_path.is_file() else {}
            check("S0: config written by the page's survey",
                  _same_path(cfg0.get("library_root", ""), str(lib0)), str(cfg0.get("library_root")))
            st, state = _get("/api/setup/state")
            check("S0: configured, still setup mode, the Unity decision pending",
                  state.get("configured") is True and state.get("mode") == "setup"
                  and state.get("pending") == ["MyGame"],
                  str({k: state.get(k) for k in ("configured", "mode", "pending")}))
            st, m = _get("/api/setup/map")
            got0 = {x["folder"]: x for x in m.get("packs", [])}
            check("S0: the map lists the model folder and the Unity project",
                  got0.get("Models", {}).get("kind") == "3d-assets"
                  and got0.get("MyGame", {}).get("kind") == "unity"
                  and got0.get("MyGame", {}).get("state") == "project",
                  str({k: (v["kind"], v["state"]) for k, v in got0.items()}))
            check("S0: no purchase layer in a library without one",
                  not any(x["kind"] == "purchases" for x in got0.values()))
            st, d = _post("/api/setup/confirm", {})
            check("S0: indexing refused while a decision pends",
                  st == 400 and d.get("pending") == ["MyGame"], f"{st} {d}")
            st, d = _post("/api/setup/map", {"folder": "Models", "kind": "3D Asset", "confirmed": True})
            check("S0: a row saved through the setup map",
                  st == 200 and d.get("pack", {}).get("confirmed") is True, f"{st} {d}")
            st, d = _post("/api/setup/map", {"folder": "MyGame", "action": "index-files"})
            check("S0: Unity decision recorded",
                  st == 200 and d.get("pack", {}).get("action") == "index-files", f"{st} {d}")
            st, d = _post("/api/setup/confirm", {})
            check("S0: indexing started", st == 202, f"{st} {d}")
            p = _wait_job(400)
            check("S0: indexing finished", p.get("state") == "done", _tail(p))
            if p.get("state") != "done":
                raise _S0Abort()
            res0 = p.get("result") or {}
            check("S0: doctor READY for the new user", res0.get("verdict") == "READY", str(res0)[:300])
            check("S0: models counted (loose FBX + the Unity Assets folder)",
                  (res0.get("counts") or {}).get("meshes", 0) >= 4, str(res0.get("counts")))
            st, state = _get("/api/setup/state")
            check("S0: server left setup mode", state.get("mode") == "serving", str(state.get("mode")))
            st, body = _get("/api/meshes?q=crate&limit=5")
            check("S0: the data API answers after setup",
                  st == 200 and body.get("total", 0) >= 1, f"{st} {str(body)[:120]}")
            st, body = _get("/api/stats")
            check("S0: no purchases counted", st == 200 and not (body.get("sections") or {}).get("collection"),
                  str(body)[:200])
            st, page = _get("/")
            check("S0: dashboard renders", st == 200, str(st))
        except _S0Abort:
            print("  S0 aborted: the rest of the setup flow is skipped")
        finally:
            srv0.kill()
            try:
                srv0.wait(timeout=10)
            except Exception:                              # noqa: BLE001
                pass
            log0.close()
        if cfg_path.is_file():
            cfg_path.unlink()          # step 1 inits the main fixture from scratch

        # 1. init as a subprocess: detection + config write (--force;
        #    the real config is backed up above)
        r = subprocess.run(
            [sys.executable, str(REPO / "pharos.py"), "init", str(lib),
             "--registry-dir", str(reg), "--force"],
            capture_output=True, text=True, cwd=str(REPO), timeout=300)
        check("init exits 0", r.returncode == 0, r.stderr[-150:])
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        check("config library_root", _same_path(cfg["library_root"], str(lib)),
              f"cfg={cfg['library_root']}")
        check("init detected collection csv",
              cfg.get("collection_csv") == "purchases.csv")

        # 2. NOW import the app (all module-level config binds = fixture)
        from asset_service import config
        from asset_service import init as pharos_init
        check("is_configured", config.is_configured())
        check("init detected model folder hint",
              "MyModels" in pharos_init.detect(lib)["mesh_folders"])
        det = pharos_init.detect(lib)
        check("A1: nested pack discovered",
              "TestPack" in det.get("manifest_packs_found", []),
              str(det.get("manifest_packs_found")))
        check("A1: manifest root = the nested parent dir",
              str(lib / "UE Packs") in det.get("manifest_roots", []),
              str(det.get("manifest_roots")))
        check("A1: config carries the manifest root",
              any(_same_path(str(lib / "UE Packs"), m)
                  for m in cfg.get("manifest_roots", [])),
              str(cfg.get("manifest_roots")))
        # S2: an unexported kit sets kitbash_root (chain 2 could not start
        # without hand-editing the config on the laptop)
        check("S2: raw KitBash3D kit detected -> kitbash_root",
              _same_path(cfg.get("kitbash_root") or "", str(lib / "Kits")),
              str(cfg.get("kitbash_root")))

        # A-gen: the classification rules that once broke strangers
        check("GEN: Animation section survives the .fbx tie-break "
              "(marker evidence)",
              det["sections"].get("animation") == ["Animation"],
              str(det["sections"]))
        check("GEN: static FBX-only folder is a MODEL folder, not "
              "animation", "MyModels" in det["mesh_folders"]
              and "MyModels" not in det["sections"].get("animation", []),
              str(det["mesh_folders"]))
        check("GEN: config carries scan_folders for ingest",
              "MyModels" in (cfg.get("scan_folders") or []),
              str(cfg.get("scan_folders")))
        # A2: loose files at the library root are reported loudly
        check("GEN: root-level files reported (invisible to sections)",
              det.get("root_files", {}).get(".fbx") == 1,
              str(det.get("root_files")))
        # A3: weighted section picks (textures wins on asset count, not
        # alphabetical order; the CSV folder never wins a section)
        check("GEN: textures pick is the real texture folder",
              cfg["sections"].get("textures") == "Textures_Materials",
              cfg["sections"].get("textures"))
        # A9: init without --force on a DIFFERENT root fails loudly
        (tmp / "other_root").mkdir(exist_ok=True)
        r = subprocess.run(
            [sys.executable, str(REPO / "pharos.py"), "init",
             str(tmp / "other_root")],
            capture_output=True, text=True, cwd=str(REPO), timeout=120)
        check("GEN: init refuses a different root without --force",
              r.returncode == 2 and "DIFFERENT library" in (r.stdout or ""),
              f"rc={r.returncode}")

        # 2. importers on a fresh registry (degradation path)
        from asset_service import db, collection_import, textures_import, \
            audio_import, meshes_import
        dbp = str(reg / "assets.sqlite")
        conn = db.init_db(dbp)
        check("fresh db bootstraps (schema v6)",
              conn.execute("PRAGMA user_version").fetchone()[0] == 6)
        conn.close()
        check("collection imports", collection_import.import_collection(dbp) == 1)
        check("textures import", textures_import.import_textures(dbp) >= 1)
        # no crawl jsonl -> returns the kept-row count, wipes nothing
        # (laptop-run finding: this used to raise AFTER deleting)
        check("missing audio index keeps table",
              audio_import.import_audio(dbp, root=lib / "Nope") == 0)
        meshes_import.import_meshes(dbp)   # must not wipe/lock anything

        # 3. API surface: empty mesh/audio sections serve zero, not errors
        from asset_service import (api_anim, api_audio, api_collection, api_library,
                                   api_meshes, api_textures)
        config.DB_PATH = dbp
        st = api_library.stats()
        check("stats sections live",
              st["sections"]["collection"] == 1
              and st["sections"]["meshes"] == 0, str(st["sections"]))
        m = api_meshes.search({"q": ["a"]})
        check("q=a -> 0 (token-bomb regression)", m["total"] == 0)
        a = api_audio.search({"q": [""]})
        check("empty audio section serves 200-shape", a["total"] == 0)

        # B9: a semicolon CSV (German Excel default) parses, not
        # N rows of empty strings reported as success
        import sqlite3 as _sq9
        semic = lib / "Collected Files" / "semicolons.csv"
        semic.write_text(
            "Name;Product URL;Price (USD)\n"
            "Semi Mill;https://example.com/s;4.99\n", encoding="utf-8")
        db2 = str(reg / "semi.sqlite")
        db.init_db(db2)
        n2 = collection_import.import_collection(db2, csv_path=semic)
        conn2 = _sq9.connect(db2)
        semi_name = conn2.execute(
            "SELECT name FROM collection").fetchone()
        conn2.close()
        check("B9: semicolon CSV parses (delimiter sniffed)",
              n2 == 1 and semi_name and semi_name[0] == "Semi Mill",
              f"n={n2} name={semi_name}")

        # 4. scanner: real FBX dims on the fixture mesh
        rc_scan = subprocess.run(
            [sys.executable, str(REPO / "service/asset_service/scanner.py"),
             str(lib / "MyModels")], capture_output=True, text=True,
            cwd=str(REPO))
        check("scanner exit 0", rc_scan.returncode == 0,
              rc_scan.stderr[-120:] if rc_scan.returncode else "")
        m2 = api_meshes.search({})
        check("scanner meshes queryable", m2["total"] == 3,
              f"total={m2['total']}")
        # The token-bomb check above runs while the meshes table is EMPTY, so
        # it passes with or without the guard (0 rows either way).  With rows
        # present the guard is the only thing standing between `q=a` and the
        # whole library (verified by mutation: guard removed -> total=3).
        check("q=a -> 0 with rows indexed (token-bomb regression)",
              api_meshes.search({"q": ["a"]})["total"] == 0,
              f"total={api_meshes.search({'q': ['a']})['total']}")
        plate = next((i for i in m2["items"] if i["name"] == "plate"), None)
        check("plate row present", plate is not None)
        if plate:
            check("FBX dims extracted (metres)",
                  abs(plate["bbox_m"][0] - 1.0) < 0.05
                  and abs(plate["bbox_m"][1] - 1.0) < 0.05,
                  str(plate["bbox_m"]))
            check("triangles exact", plate["triangles"] == FBX_TRIANGLES,
                  str(plate["triangles"]))

        # B1: unmeasured meshes must be EXCLUDED from dimension filters.
        # The fixture's OBJ rows parse fine, so plant a genuinely
        # unmeasured row (corrupt FBX -> all-zero dims) first.
        import sqlite3 as _sq1
        _c0 = _sq1.connect(dbp)
        _c0.execute(
            "INSERT INTO meshes (name,pack,source,kind,fbx,on_disk,bytes,"
            "triangles,vertices,submeshes,bbox_x,bbox_y,bbox_z,max_dim,"
            "materials,texture_count,texture_files,tags,meta) VALUES "
            "('ghost','MyModels','scan','mesh','x://ghost.fbx',1,1,0,0,0,"
            "0,0,0,0,'[]',0,'[]','[]','{\"stems\":[],\"themes\":[],"
            "\"facets\":{}}')")
        _c0.commit()
        _c0.close()
        mf = api_meshes.search({"min_dim": ["0.9"], "max_dim": ["1.1"]})
        check("B1: dims filter returns only measured hits",
              all(0.9 <= max(i["bbox_m"]) <= 1.1 for i in mf["items"])
              and any(i["name"] == "plate" for i in mf["items"])
              and not any(i["name"] == "ghost" for i in mf["items"]),
              f"items={[i['name'] for i in mf['items']]} "
              f"unmeasured={mf.get('unmeasured_excluded')}")
        check("B1: unmeasured count disclosed",
              mf.get("unmeasured_excluded", 0) >= 1,
              str(mf.get("unmeasured_excluded")))
        # B7: unicode names are findable by their accented and plain forms
        _c = _sq1.connect(dbp)
        _c.execute(
            "INSERT INTO meshes (name,pack,source,kind,fbx,on_disk,bytes,"
            "triangles,vertices,submeshes,bbox_x,bbox_y,bbox_z,max_dim,"
            "materials,texture_count,texture_files,tags,meta) VALUES "
            "('Vâse Ümlaut','Misc','scan','mesh','x://v.fbx',1,1,1,3,0,"
            "1,1,1,1,'[]',0,'[]','[\"vâse\",\"umlaut\"]',"
            "'{\"stems\":[\"vâse\"],\"themes\":[],\"facets\":{}}')")
        _c.commit()
        _c.close()
        u1 = api_meshes.search({"q": ["vâse"]})
        u2 = api_meshes.search({"q": ["vase"]})
        check("B7: accented query finds accented asset",
              any("âse" in (i["name"] or "") for i in u1["items"])
              or u1["total"] >= 1, f"q=vâse total={u1['total']}")
        check("B7: plain query finds accented asset too",
              u2["total"] >= 1, f"q=vase total={u2['total']}")
        # B8: OR-fallback items carry the same fields as primary items --
        # the short ones by default, the full ones with detail=1 (0.10)
        mf_all = api_meshes.search({"q": ["plate lid"]})   # AND fails -> OR
        fb_items = mf_all["items"]
        # the precondition is a check of its own: if 'plate lid' ever stops
        # being a fallback, the two B8 checks below must not vanish silently
        check("B8 precondition: 'plate lid' is an OR fallback",
              bool(fb_items) and mf_all.get("mode") == "or-fallback",
              f"mode={mf_all.get('mode')} items={len(fb_items)}")
        if fb_items and mf_all.get("mode") == "or-fallback":
            check("B8: OR-fallback items keep key/bbox_m",
                  all(i.get("key") and len(i.get("bbox_m") or []) == 3
                      for i in fb_items),
                  str([i.get("key") for i in fb_items][:2]))
            fb_full = api_meshes.search({"q": ["plate lid"],
                                         "detail": ["1"]})["items"]
            check("B8: detail=1 fallback items keep fbx/view_url/recipe",
                  all(i.get("fbx") and i.get("view_url")
                      and "recipe" in i for i in fb_full),
                  str([sorted(i)[:6] for i in fb_full][:1]))

        # ---- Lane B: 1.3 (NULL triangles), 1.4, 1.6b-d, 1.7, 1.2 mask ----
        # Planted crawl rows: the rebuild below wipes them anyway; they are
        # also deleted at the end of this block. The NULL-triangle row goes
        # in LAST (the old code raised TypeError on every mesh query).
        _cb = _sq1.connect(dbp)
        _plant = ("INSERT INTO meshes (name,pack,source,kind,fbx,on_disk,"
                  "bytes,triangles,vertices,submeshes,bbox_x,bbox_y,bbox_z,"
                  "max_dim,materials,texture_count,texture_files,tags,meta,"
                  "recipe) VALUES (?,'FixturePack','leartes','mesh',?,1,1,"
                  "?,3,0,?,?,?,?,'[]',0,'[]','[]',"
                  "'{\"stems\":[],\"themes\":[],\"facets\":{}}',?)")
        _recipe = json.dumps({"slots": [], "resolved": True,
                              "primary_slot": None,
                              "primary": {"albedo": "x/pole_alb.png",
                                          "mask": "x/pole_mask.png"}})
        _cb.execute(_plant, ("FixturePole", "x://pole.fbx", 12,
                             0.5, 0.5, 20.0, 20.0, _recipe))
        _cb.execute(_plant, ("FixtureFlat", "x://flat.fbx", 2,
                             2.0, 2.0, 0.0, 2.0, None))
        _cb.commit()
        # 1.4: the registry is Z-up -- height is bbox Z
        h1 = api_meshes.search({"q": ["fixturepole"], "min_h": ["5"]})
        check("1.4: min_h filters on Z (standing 20 m pole found)",
              h1["total"] == 1 and h1["items"][0]["bbox_m"][2] == 20.0,
              f"total={h1['total']} "
              f"h={[i['bbox_m'][2] for i in h1['items']]}")
        h2 = api_meshes.search({"q": ["fixtureflat"], "min_h": ["0.1"]})
        h2_all = api_meshes.search({"q": ["fixtureflat"]})["total"]
        check("1.4: zero-height row excluded by min_h=0.1",
              h2["total"] == 0 and h2_all == 1,
              f"filtered={h2['total']} unfiltered={h2_all}")
        # 1.2 mask role: not a named material map (excluded like `other`)
        _hp = api_meshes.search({"q": ["fixturepole"],
                                 "detail": ["1"]})["items"]
        _hero = _hp[0]["hero_textures"] if _hp else {}
        check("1.2 mask: HTTP hero_textures excludes mask",
              "albedo" in _hero and "mask" not in _hero, str(_hero))
        # 1.6b: one variant group per query word ('crates' hits 'crate')
        _pl = api_meshes.search({"q": ["crates"]})
        check("1.6b: plural query stays AND (crates -> crate)",
              _pl.get("mode") == "and" and _pl.get("exact", 0) >= 1,
              f"mode={_pl.get('mode')} exact={_pl.get('exact')}")
        # 1.6c: textures carry mode/exact; the related cluster answers
        # only when NO query word matches anything
        _cb.execute(
            "INSERT INTO textures (name,grp,sub,source,folder,files,images,"
            "file_count,bytes,first_image,thumb,tags,meta) VALUES "
            "('Plaster Fixture','Misc','Walls','crawl','x://plaster','[]',"
            "'[]',0,0,'','','[\"plaster\"]','{\"stems\":[\"plaster\"],"
            "\"themes\":[],\"facets\":{}}')")
        _cb.commit()
        _tb = api_textures.search({"q": ["brick zzzz"]})
        check("1.6c: textures 'brick zzzz' -> or-fallback, exact 0",
              _tb.get("mode") == "or-fallback" and _tb.get("exact") == 0
              and _tb["total"] >= 1,
              f"mode={_tb.get('mode')} exact={_tb.get('exact')} "
              f"total={_tb['total']}")
        _ts = api_textures.search({"q": ["stucco"]})
        check("1.6c: related cluster only when no query word matches",
              not any(i["name"] == "Plaster Fixture" for i in _tb["items"])
              and any(i["name"] == "Plaster Fixture" for i in _ts["items"]),
              f"brick_zzzz={[i['name'] for i in _tb['items']]} "
              f"stucco={[i['name'] for i in _ts['items']]}")
        _cb.execute("DELETE FROM textures WHERE name='Plaster Fixture'")
        _cb.commit()

        # 1.7: every texture file is indexed, previewable or not
        def _tex_files(q):
            its = api_textures.search({"q": [q], "size": ["100"]})
            return [f for i in its["items"] for f in (api_textures.item(
                {"id": [str(i["id"])]}).get("files") or [])]
        _hf = _tex_files("hdri")
        check("1.7: q=hdri lists the HDR beside a subfolder",
              any(f.endswith("sky_2k.hdr") for f in _hf), str(_hf))
        _bf = _tex_files("basalt")
        check("1.7: preview-less (EXR-only) set indexed",
              any(f.endswith("basalt_4k.exr") for f in _bf), str(_bf))
        _brf = _tex_files("brick")
        check("1.7: macOS metadata never listed as set files",
              any(f.endswith("brick_albedo.png") for f in _brf)
              and not any(Path(f).name == ".DS_Store"
                          or Path(f).name.startswith("._") for f in _brf),
              str(_brf))
        # scanner: .hdr is a texture file (separate registry)
        from asset_service import scanner as _scn
        _hs = tmp / "hdr_scan"
        _hs.mkdir()
        (_hs / "pano.hdr").write_bytes(b"#?RADIANCE\n")
        (_hs / "pano.jpg").write_bytes(b"\xff\xd8 fake")
        _hdb = str(reg / "hdr_scan.sqlite")
        _scn.scan_folder(_hs, db_path=_hdb)
        _c = _sq1.connect(_hdb)
        _hsf = [r[0] for r in _c.execute("SELECT files FROM textures")]
        _c.close()
        check("1.7: scanner indexes .hdr beside its preview",
              any("pano.hdr" in f for f in _hsf), str(_hsf))
        # S1: an FBX the parser cannot read is UNKNOWN geometry -> NULL
        # triangles/vertices (a stored 0 passed every max_tri filter)
        _bs = tmp / "bad_scan"
        _bs.mkdir()
        (_bs / "broken.fbx").write_bytes(b"not an fbx at all")
        _bdb = str(reg / "bad_scan.sqlite")
        _scn.scan_folder(_bs, db_path=_bdb)
        _c = _sq1.connect(_bdb)
        _btv = _c.execute("SELECT triangles, vertices FROM meshes").fetchall()
        _c.close()
        check("S1: unparseable FBX in a scan folder -> triangles/vertices "
              "NULL (not 0)", _btv == [(None, None)], str(_btv))
        # 1.3: a scanned manifest's engine count (render LOD0) must not
        # beat the FBX's own triangles (separate registry)
        _sm = tmp / "scan_manifest" / "Exports"
        (_sm / "FBX").mkdir(parents=True)
        (_sm / "FBX" / "m.fbx").write_bytes(_min_fbx())
        (_sm / "manifest.json").write_text(json.dumps({
            "schema": "pharos.pack.export/v2", "pack": "FixtureScan",
            "meshes": [{"name": "m", "kind": "StaticMesh", "fbx": "FBX/m.fbx",
                        "triangles": 999, "vertices": 999,
                        "bbox_m": [1.0, 1.0, 1.0]}]}), encoding="utf-8")
        _mdb = str(reg / "scan_manifest.sqlite")
        _scn.scan_folder(_sm, db_path=_mdb)
        _c = _sq1.connect(_mdb)
        _mtri = [r[0] for r in _c.execute("SELECT triangles FROM meshes")]
        _c.close()
        check("1.3: scanner takes triangles from the FBX, not the manifest",
              _mtri == [FBX_TRIANGLES], str(_mtri))

        # MCP server in-process (the test_pack_verify loader pattern)
        _srv, _mcp_err = None, None
        try:
            import importlib.util as _ilu
            _spec = _ilu.spec_from_file_location(
                "pharos_mcp_server_fresh",
                str(REPO / "service" / "pharos_mcp_server.py"))
            _srv = _ilu.module_from_spec(_spec)
            _spec.loader.exec_module(_srv)
            _srv.config.DB_PATH = dbp
        except Exception as exc:                       # noqa: BLE001
            _srv, _mcp_err = None, exc
        if _srv is None:
            if os.environ.get("PHAROS_REQUIRE_MCP") == "1":
                check("MCP server loads (PHAROS_REQUIRE_MCP=1)", False,
                      str(_mcp_err))
            else:
                print(f"  [SKIP] MCP checks (1.4/1.6d/1.3/mask) NOT run -- "
                      f"no mcp package: {_mcp_err}")
        else:
            _mh = json.loads(_srv.pharos_search_meshes(min_height=5))
            check("1.4: MCP min_height filters on Z (standing pole)",
                  [i["name"] for i in _mh["items"]] == ["FixturePole"],
                  str([i["name"] for i in _mh["items"]]))
            _mp = json.loads(_srv.pharos_search_meshes(query="fixturepole"))
            # search items are short (0.10): the recipe of a chosen mesh
            # comes from pharos_get_meshes, by its stable key
            _mk = [i["key"] for i in _mp["items"]][:1]
            _mg = json.loads(_srv.pharos_get_meshes(_mk)) if _mk else {}
            _mhero = ((_mg.get("items") or [{}])[0].get("hero_textures") or {})
            check("1.2 mask: MCP hero_textures excludes mask",
                  "albedo" in _mhero and "mask" not in _mhero, str(_mhero))

        # 1.3: unknown triangles are NULL (never 0): a max_tri filter must
        # exclude them and disclose the count; sort=triangles puts them last
        _cb.execute(_plant, ("FixtureNullTri", "x://nulltri.fbx", None,
                             1.0, 1.0, 1.0, 1.0, None))
        _cb.commit()
        try:
            _nt = api_meshes.search({"max_tri": ["1000"]})
            _ns = api_meshes.search({"sort": ["triangles"]})
            _nt_ok = (not any(i["name"] == "FixtureNullTri"
                              for i in _nt["items"])
                      and _nt.get("unmeasured_excluded", 0) >= 1
                      and _ns["items"][-1]["name"] == "FixtureNullTri")
            _nt_d = (f"excluded={_nt.get('unmeasured_excluded')} "
                     f"last={_ns['items'][-1]['name']}")
        except TypeError as exc:
            _nt_ok, _nt_d = False, f"TypeError: {exc}"
        check("1.3: NULL triangles: max_tri excludes + discloses, sorts last",
              _nt_ok, _nt_d)
        if _srv is not None:
            _mt = json.loads(_srv.pharos_search_meshes(max_triangles=1000))
            check("1.3 (guard): MCP max_triangles excludes NULL triangles",
                  _mt["total"] >= 1 and not any(
                      i["name"] == "FixtureNullTri" for i in _mt["items"]),
                  str([i["name"] for i in _mt["items"]]))
        _cb.execute("DELETE FROM meshes WHERE name IN "
                    "('FixturePole','FixtureFlat','FixtureNullTri')")
        _cb.commit()
        _cb.close()

        # 5. scanner rows survive a server-style rebuild
        meshes_import.import_meshes(dbp)
        m3 = api_meshes.search({})
        check("scan rows survive rebuild", m3["total"] == 5)

        # 5a. crawler rows + scan rows across TWO rebuilds (laptop-run
        # finding: preserving scan rows WITH their ids collided fatally
        # with crawler auto-increment ids on the second import)
        af = lib / "_Agent_Files"
        af.mkdir(exist_ok=True)
        recs = [{"name": "FixtureCrate", "pack": "FixturePack", "source": "leartes",
                 "fbx": str(lib / "MyModels" / "crate.obj"), "exists": True,
                 "triangles": 1, "vertices": 3, "bbox_m": [2.0, 1.0, 0.0],
                 "materials": [], "texture_files": []}]
        (af / "models.jsonl").write_text(
            "\n".join(json.dumps(x) for x in recs) + "\n", encoding="utf-8")
        meshes_import.import_meshes(dbp)
        meshes_import.import_meshes(dbp)      # the collision case
        m4 = api_meshes.search({})
        # 5 rows, not 6: the crawler row names crate.obj, a file the
        # scanner indexed too. One file keeps ONE row -- the richer one
        # (0.10; the scan row and the measured row disagreed on triangles
        # and size for the same file). The other 4 scan rows survive.
        check("crawler + scan rows stable across double rebuild",
              m4["total"] == 5, f"total={m4['total']}")
        _crate = [i["source"] for i in m4["items"]
                  if i["key"].endswith("MyModels/crate.obj")]
        check("one row per file: the richer source replaces the scan row",
              _crate == ["leartes"], str(_crate))
        srcs = {i["source"] for i in m4["items"]}
        check("both sources present after double rebuild",
              "scan" in srcs and "leartes" in srcs, str(srcs))

        # 5a2. one cp1252 byte in the crawler jsonl must not abort the
        # geometry rebuild (audio got the fallback chain first; meshes
        # used strict utf-8 and died with 0 rows)
        bad = ('{"name": "café crate", "pack": "FixturePack", '
               '"source": "leartes", "fbx": "café_crate.obj", '
               '"exists": true, "triangles": 1, "vertices": 3, '
               '"bbox_m": [1.0, 1.0, 1.0], "materials": [], '
               '"texture_files": []}').encode("cp1252")
        (af / "models.jsonl").write_bytes(
            (af / "models.jsonl").read_bytes() + bad + b"\n")
        try:
            meshes_import.import_meshes(dbp)
            cp_ok = True
        except UnicodeDecodeError:
            cp_ok = False
        m5 = api_meshes.search({})
        check("cp1252 jsonl survives the geometry rebuild",
              cp_ok and m5["total"] == 6, f"total={m5['total']}")

        # 5c. A5: scanner audio keeps the folder taxonomy
        r = subprocess.run(
            [sys.executable, str(REPO / "service/asset_service/scanner.py"),
             str(lib / "Audio_Assets")], capture_output=True, text=True,
            cwd=str(REPO), timeout=120)
        check("scanner audio exit 0", r.returncode == 0,
              (r.stderr or "")[-100:])

        # 5b. A3+A4: importers must run as DIRECT SCRIPTS on a fresh
        # registry dir (go-live finding: NameError / unable-to-open-db).
        # audio_import without a crawl jsonl now KEEPS scanner rows
        # (laptop-run finding: it used to wipe the table, then fail).
        for mod in ("meshes_import.py", "textures_import.py",
                    "collection_import.py"):
            r = subprocess.run(
                [sys.executable,
                 str(REPO / "service/asset_service" / mod), dbp],
                capture_output=True, text=True, cwd=str(REPO), timeout=120)
            check(f"direct-script {mod}", r.returncode == 0,
                  (r.stderr or "")[-100:])
        # measure.py is quoted verbatim by doctor's fix line
        # ("python pharos.py measure --clips <animation folder>"): the
        # documented command must run as a script too
        r = subprocess.run(
            [sys.executable, str(REPO / "service/asset_service/measure.py"),
             "--clips", str(lib / "Animation")],
            capture_output=True, text=True, cwd=str(REPO), timeout=300)
        check("direct-script measure.py --clips (doctor's fix form)",
              r.returncode == 0 and "clips:" in (r.stdout or ""), (r.stderr or "")[-140:])
        r = subprocess.run(
            [sys.executable,
             str(REPO / "service/asset_service" / "audio_import.py"), dbp],
            capture_output=True, text=True, cwd=str(REPO), timeout=120)
        a_kept = api_audio.search({"q": [""]})["total"]
        check("audio_import no-jsonl: exit 0, keeps scanner rows",
              r.returncode == 0 and a_kept >= 1
              and "no crawl index" not in (r.stdout or ""),     # not worth a line
              f"rc={r.returncode} kept={a_kept}")

        a2 = api_audio.search({"q": [""]})
        check("A5: audio indexed from folders", a2["total"] >= 2,
              f"total={a2['total']}")
        cats = {i.get("cat") for i in a2["items"]}
        check("A5: folder taxonomy preserved (cat=Alarms)",
              "Alarms" in cats, str(cats))
        meta = next((i for i in a2["items"] if i["name"] == "meta"), None)
        check("F9: LIST-chunk WAV duration correct (~2.0s)",
              meta is not None and meta.get("dur")
              and abs(meta["dur"] - 2.0) < 0.05,
              f"dur={meta.get('dur') if meta else None}")

        # 5g. audio scan-row retention WITH a crawl jsonl present. The
        # docs claim scanner rows survive every importer rebuild; the
        # audio table's UNIQUE(rel) forbids two rows for one file, so the
        # contract is: the crawl row REPLACES the scan row for files the
        # jsonl knows (richer sr/ch/dur), and scan-only files survive.
        # (Before the source column existed, this rebuild wiped BOTH.)
        import sqlite3 as _sq
        (lib / "Audio_Assets" / "library_files.jsonl").write_text(
            json.dumps({"p": "Alarms/beep.wav", "cat": "Alarms", "sub": "",
                        "ext": ".wav", "bytes": 16044, "dur": 1.0,
                        "sr": 8000, "ch": 1}) + "\n", encoding="utf-8")
        # 1.6a: a category keyword that is in no cluster/theme list
        (lib / "Audio_Assets" / "library_index.json").write_text(
            json.dumps({"categories": {"Alarms": {
                "description": "fixture alarms",
                "keywords": ["zqfixtureword"]}}}), encoding="utf-8")
        audio_import.import_audio(dbp)
        _c = _sq.connect(dbp)
        _c.row_factory = _sq.Row
        _arows = {r["rel"]: r["source"]
                  for r in _c.execute("SELECT rel, source FROM audio")}
        _c.close()
        check("audio rebuild: crawl row replaces overlapped scan row",
              _arows.get("Alarms/beep.wav") == "crawl", str(_arows))
        check("audio rebuild: scan-only row survives",
              _arows.get("Alarms/meta.wav") == "scan", str(_arows))
        check("audio rows carry source markers (no NULL)",
              len(_arows) == 2 and None not in _arows.values(),
              str(_arows))
        # 1.5: a rebuild keeps every file's id (agents persist ids; the
        # DELETE + AUTOINCREMENT re-insert renumbered the table per boot)
        _c = _sq.connect(dbp)
        _ids1 = dict(_c.execute("SELECT rel, id FROM audio").fetchall())
        _c.close()
        audio_import.import_audio(dbp)
        _c = _sq.connect(dbp)
        _ids2 = dict(_c.execute("SELECT rel, id FROM audio").fetchall())
        _beep = _c.execute("SELECT meta, desc FROM audio "
                           "WHERE rel='Alarms/beep.wav'").fetchone()
        _c.close()
        check("1.5: audio ids stable across imports",
              len(_ids1) == 2 and _ids1 == _ids2, f"{_ids1} -> {_ids2}")
        # 1.6a: stems come from the file's own name/category/sub only
        _zq = api_audio.search({"q": ["zqfixtureword"]})
        check("1.6a: category keywords do not flood audio stems",
              _zq["total"] == 0 and _beep is not None
              and _beep[1] == "fixture alarms"          # index WAS read
              and "zqfixtureword" not in json.loads(_beep[0])["stems"],
              f"total={_zq['total']} row={_beep}")
        # 1.6c: audio + collection responses carry mode/exact
        _ab = api_audio.search({"q": ["beep"]})
        _cm = api_collection.search({"q": ["mill"]})
        check("1.6c: audio + collection carry mode/exact",
              _ab.get("mode") == "and" and _ab.get("exact", 0) >= 1
              and _cm.get("mode") == "and" and _cm.get("exact", 0) >= 1,
              f"audio={_ab.get('mode')}/{_ab.get('exact')} "
              f"collection={_cm.get('mode')}/{_cm.get('exact')}")
        # 1.6d: MCP search drops 1-char tokens (q=a matched every row)
        if _srv is not None:
            _bomb = {fn.__name__: json.loads(fn(query="a"))["total"]
                     for fn in (_srv.pharos_search_meshes,
                                _srv.pharos_search_textures,
                                _srv.pharos_search_audio,
                                _srv.pharos_search_collection,
                                _srv.pharos_search_animations)}
            _real = json.loads(_srv.pharos_search_meshes(query="plate"))
            check("1.6d: MCP q=a -> 0 on all five search tools",
                  not any(_bomb.values()) and _real["total"] >= 1,
                  f"{_bomb} plate={_real['total']}")

        # 5d. F3: model files beat image counts in the census
        det2 = pharos_init.detect(lib)
        check("F3: CGTrader-style folder classified as model folder",
              "Downloads" in det2["mesh_folders"],
              str(det2["mesh_folders"]))

        # 5e. textures retention: scanner texture sets survive a
        # server-style rebuild (readiness-review blocker: the importer
        # used to DELETE FROM textures unconditionally)
        from asset_service import textures_import as _ti
        r = subprocess.run(
            [sys.executable, str(REPO / "service/asset_service/scanner.py"),
             str(lib / "Textures_Materials")], capture_output=True,
            text=True, cwd=str(REPO), timeout=120)
        check("scanner texture pass exit 0", r.returncode == 0,
              (r.stderr or "")[-80:])
        t_after_scan = api_textures.search({"q": [""]})["total"]
        _ti.import_textures(dbp)          # rebuild with root present
        _ti.import_textures(dbp)          # and again
        t_after_rebuild = api_textures.search({"q": [""]})["total"]
        check("texture sets survive double rebuild",
              t_after_rebuild >= t_after_scan and t_after_scan >= 2,
              f"scan={t_after_scan} rebuild={t_after_rebuild}")
        import sqlite3 as _sq
        _c = _sq.connect(dbp)
        _srcs = {r[0] for r in _c.execute(
            "SELECT DISTINCT source FROM textures")}
        _c.close()
        check("texture rows carry source markers (scan + crawl, no NULL)",
              "scan" in _srcs and "crawl" in _srcs and None not in _srcs,
              str(_srcs))

        # 5e2. re-scanning the same folder must not duplicate texture
        # sets (INSERT OR REPLACE was a plain INSERT without a unique
        # index; every ingest doubled the rows)
        r = subprocess.run(
            [sys.executable, str(REPO / "service/asset_service/scanner.py"),
             str(lib / "Textures_Materials")], capture_output=True,
            text=True, cwd=str(REPO), timeout=120)
        _c = _sq.connect(dbp)
        _trows = [tuple(x) for x in _c.execute(
            "SELECT name, folder FROM textures WHERE source='scan'")]
        _dupes = len(_trows) - len(set(_trows))
        _c.close()
        check("re-scan does not duplicate texture sets",
              r.returncode == 0 and _dupes == 0 and len(_trows) >= 1,
              f"rows={len(_trows)} dupes={_dupes}")

        # 5f. Host-header guard (DNS-rebinding blocker): the server must
        # 403 any non-loopback Host on GET/POST/HEAD
        import time as _time
        import urllib.request as _ur
        # S3 fixture: one top-level folder nothing claims -- the boot banner
        # must list it, and never the indexed scan folders (it told agents
        # to re-scan those -> duplicates). The banner is captured to a log.
        (lib / "Unsorted").mkdir(exist_ok=True)
        (lib / "Unsorted" / "readme.txt").write_text("x", encoding="utf-8")
        _boot_log = tmp / "boot.log"
        _boot_fh = open(_boot_log, "w", encoding="utf-8")
        srv = subprocess.Popen(
            [sys.executable, str(REPO / "pharos.py"), "serve",
             "--no-open", "--port", "8844"],
            cwd=str(REPO), stdout=_boot_fh, stderr=subprocess.STDOUT)
        try:
            base = "http://127.0.0.1:8844/api/stats"
            ok_code = None
            for _ in range(30):
                _time.sleep(0.5)
                try:
                    ok_code = _ur.urlopen(base, timeout=2).status
                    break
                except Exception:
                    continue
            check("fixture server boots", ok_code == 200, str(ok_code))
            req = _ur.Request(base, headers={"Host": "evil.example:8844"})
            try:
                _ur.urlopen(req, timeout=3)
                bad_code = 200
            except _ur.HTTPError as e:
                bad_code = e.code
            check("Host guard: rebinding host -> 403", bad_code == 403,
                  str(bad_code))

            # CSRF hardening on the mutating endpoints: a cross-site page
            # can SEND requests to the loopback server even though it can
            # never read the responses (the Host guard). Foreign Origin
            # must 403, opaque content types must 415, and a well-formed
            # JSON request must pass the guard and reach the handler
            # (handler-level 400 "nothing to do" proves it got through).
            def _post(headers, body=b"{}"):
                req2 = _ur.Request("http://127.0.0.1:8844/api/pack_tags",
                                   data=body, headers=headers, method="POST")
                try:
                    return _ur.urlopen(req2, timeout=3).status
                except _ur.HTTPError as e:
                    return e.code
            check("CSRF: foreign Origin POST -> 403",
                  _post({"Origin": "http://evil.example"}) == 403)
            check("CSRF: non-JSON content-type POST -> 415",
                  _post({"Content-Type": "text/plain"}) == 415)
            check("CSRF: JSON POST passes guard (handler 400 = no-op)",
                  _post({"Content-Type": "application/json"}) == 400)

            # probes must never trigger the state-changing side effect:
            # HEAD on open_explorer is a 405, not an Explorer launch
            req3 = _ur.Request(
                "http://127.0.0.1:8844/api/open_explorer?path=Animation"
                "%2FWalkPacks%2Fwalk01.fbx", method="HEAD")
            try:
                _ur.urlopen(req3, timeout=3)
                head_code = 200
            except _ur.HTTPError as e:
                head_code = e.code
            check("open_explorer HEAD -> 405 (probes never launch)",
                  head_code == 405, str(head_code))
        finally:
            srv.terminate()
            try:
                srv.wait(timeout=30)
            except subprocess.TimeoutExpired:
                srv.kill()
            _boot_fh.close()
        _boot = _boot_log.read_text(encoding="utf-8", errors="replace")
        _ni = next((ln for ln in _boot.splitlines()
                    if ln.startswith("NOT INDEXED")), "")
        _listed = ([s.strip() for s in _ni.split(":", 1)[1].split(",")]
                   if _ni else [])
        _want = pharos_init._not_indexed_dirs(
            lib, json.loads(cfg_path.read_text(encoding="utf-8")), dbp)
        check("S3: boot banner NOT INDEXED list == init._not_indexed_dirs",
              "INGESTION COMPLETE" in _boot and _listed == _want
              and "Unsorted" in _listed and "MyModels" not in _listed,
              f"banner={_listed} want={_want}")

        # 6. docs generation (fixture _Agent_Files, then clean it up)
        from asset_service import agent_docs
        paths = agent_docs.generate(dbp, repo_hint=str(REPO))
        start_file = config.AGENT_FILES / "AGENT_START_HERE.md"
        body = paths[0].read_text(encoding="utf-8")
        import sqlite3 as _sq6
        _c6 = _sq6.connect(dbp)
        _rows6 = [(p, sr, (f or "")[-40:]) for (p, sr, f) in
                  _c6.execute("SELECT pack, source, fbx FROM meshes ORDER BY pack, fbx")]
        _c6.close()
        # four packs: MyModels, Misc, the converted FixturePack, and
        # Downloads -- a configured model folder no ingest had scanned,
        # which the server boot above scanned itself (a pack dropped in
        # is indexed at the next start)
        check("AGENT_START_HERE generated with live counts",
              "Meshes" in body and "(4 packs)" in body,
              body[body.find("| Meshes"):][:40] + " rows=" + str(_rows6))
        # E1: the generated docs carry the CONFIGURED port, not a
        # hardcoded 8765; and the honest zero-section wording
        check("E1: docs carry the configured port",
              f":{config.NETWORK['port']}/api/stats" in body,
              body.split("api/stats")[0][-40:])
        check("A10: docs distinguish zero from not-indexed",
              "doctor" in body and "never indexed" in body,
              body[-500:-300])

        # The docs are derived: a re-run overwrites them in place (no
        # dying on an existing file, the old Windows rename bug) and
        # leaves no backup copies behind.
        start_file.write_text("stale", encoding="utf-8")
        gen2 = agent_docs.generate(dbp, repo_hint=str(REPO))
        gen3 = agent_docs.generate(dbp, repo_hint=str(REPO))
        baks = [b.name for b in config.AGENT_FILES.glob("AGENT_*.md.*")]
        check("docs regenerate in place, no backup copies",
              bool(gen2) and bool(gen3) and not baks
              and start_file.read_text(encoding="utf-8") != "stale",
              f"copies={baks}")

        # 6a. a warm start (nothing changed, the importers skipped) still
        # rewrites pages whose build command names a Blender that is gone:
        # a Blender upgrade changes no folder, and the docs check used to
        # run only behind the importers. One boot first to settle (the
        # boot above added a folder to the map after stamping, so the next
        # one runs the importers), then the page, then the warm boot.
        import re as _re6

        def _boot6(port, log_path):
            with open(log_path, "w", encoding="utf-8") as fh:
                proc = subprocess.Popen(
                    [sys.executable, str(REPO / "pharos.py"), "serve",
                     "--no-open", "--port", str(port)],
                    cwd=str(REPO), stdout=fh, stderr=subprocess.STDOUT)
                try:
                    code = None
                    for _ in range(90):
                        _time.sleep(0.5)
                        try:
                            code = _ur.urlopen(f"http://127.0.0.1:{port}/api/stats", timeout=2).status
                            break
                        except Exception:
                            continue
                finally:
                    proc.terminate()
                    try:
                        proc.wait(timeout=30)
                    except subprocess.TimeoutExpired:
                        proc.kill()
            return code, log_path.read_text(encoding="utf-8", errors="replace")

        def _starts(log):
            return [ln.strip()[:120] for ln in log.splitlines()
                    if any(k in ln for k in ("importers", "imported", "import skipped",
                                             "agent docs", "scan", "folders"))][:8]

        up_a, log_a = _boot6(8847, tmp / "boot_settle.log")
        scene_page = config.AGENT_FILES / "SCENE_BUILD.md"
        gone = (tmp / "gone" / "blender.exe").as_posix()
        page6, n_sub = _re6.subn(r'"[^"\n]+" --background --factory-startup --python',
                                 f'"{gone}" --background --factory-startup --python',
                                 scene_page.read_text(encoding="utf-8"))
        scene_page.write_text(page6, encoding="utf-8")
        up_b, log_b = _boot6(8848, tmp / "boot_warm.log")
        check("warm start rewrites agent pages that name a Blender which is gone",
              n_sub == 1 and up_a == 200 and up_b == 200
              and "importers skipped" in log_b and "agent docs regenerated" in log_b
              and gone not in scene_page.read_text(encoding="utf-8"),
              f"sub={n_sub} up={up_a},{up_b} settle={_starts(log_a)} warm={_starts(log_b)}")

        # 6b. doctor: the one-command setup check must parse, report live
        # section counts, and pass on a correctly-prepared fixture install
        r = subprocess.run(
            [sys.executable, str(REPO / "pharos.py"), "doctor", "--json"],
            capture_output=True, text=True, cwd=str(REPO), timeout=120)
        check("doctor exits 0 on a working fixture install",
              r.returncode == 0, (r.stderr or "")[-120:])
        try:
            d = json.loads(r.stdout)
        except ValueError:
            d = {}
        check("doctor --json parses with a verdict",
              d.get("verdict") in ("READY", "READY-WITH-GAPS"),
              str(d.get("verdict")))
        check("doctor reports live section counts",
              any(c["name"] == "section:meshes" and c["status"] == "ok"
                  for c in d.get("checks", [])),
              str([c for c in d.get("checks", [])
                   if c["name"] == "section:meshes"]))

        # 6c. ingest --dry-run lists the safe chains and runs nothing;
        # a real ingest chains scanner/indexer/importers/docs and prints
        # the ASK YOUR USER decision block
        r = subprocess.run(
            [sys.executable, str(REPO / "pharos.py"), "ingest", "--dry-run"],
            capture_output=True, text=True, cwd=str(REPO), timeout=120)
        check("ingest dry-run lists commands, runs nothing",
              r.returncode == 0 and "scanner.py" in r.stdout
              and "(dry-run: skipped)" in r.stdout,
              (r.stderr or "")[-120:])
        # 1.8 fixture: a RAW UE pack (Content/ with .uasset, no Exports)
        # next to the converted TestPack, which keeps its own raw content
        # like real converted packs do; plus a top-level folder nothing
        # claims. Planted after init, so the config's scan_folders win.
        # TestPack's Content sits 3 levels below its Exports/ (discovery
        # reaches that deep); RawPack's plugin Content is part of RawPack.
        for _p in (lib / "UE Packs" / "RawPack" / "Content" / "Props",
                   lib / "UE Packs" / "RawPack" / "Plugins" / "FX_Plugin"
                   / "Content",
                   lib / "UE Packs" / "TestPack" / "Src" / "TestProj"
                   / "Content" / "Props"):
            _p.mkdir(parents=True)
            (_p / "SM_FX_Stub.uasset").write_bytes(b"stub")
        (lib / "Unsorted").mkdir(exist_ok=True)       # (planted at 5f)
        (lib / "Unsorted" / "readme.txt").write_text("x", encoding="utf-8")
        # R2: the hand-written crawler stand-in (5a) knows nothing of
        # TestPack; on a real library models.jsonl only ever comes from
        # build_agent_index -- remove it, so this ingest runs like the
        # laptop's first one (converted pack, no index yet)
        (config.AGENT_FILES / "models.jsonl").unlink(missing_ok=True)
        r = subprocess.run(
            [sys.executable, str(REPO / "pharos.py"), "ingest"],
            capture_output=True, text=True, cwd=str(REPO), timeout=600)
        _ing_out = r.stdout or ""
        check("ingest exits 0 with decision block",
              r.returncode == 0 and "ASK YOUR USER" in r.stdout,
              (r.stderr or "")[-140:])
        _ask = (r.stdout or "").split("ASK YOUR USER", 1)[-1]
        _q2 = next((ln for ln in _ask.splitlines()
                    if ln.strip().startswith("2.")), "")
        check("1.8: ASK offers conversion for the raw pack only",
              "UE Packs/RawPack" in _q2 and "convert" in _q2
              and "TestPack" not in _q2 and "Plugins" not in _q2
              and "already converted" in _ask,
              f"q2={_q2.strip()[:160]!r}")
        _q6 = next((ln for ln in _ask.splitlines()
                    if "match no section" in ln), "")
        check("1.8: ASK lists the unclaimed top-level folder only",
              "Unsorted" in _q6 and "MyModels" not in _q6
              and "UE Packs" not in _q6 and "Animation" not in _q6,
              f"line={_q6.strip()[:160]!r}")
        _c = _sq.connect(dbp)
        _anim = _c.execute("SELECT COUNT(*) FROM clips WHERE "
                           "folder LIKE 'Animation%'").fetchone()[0]
        _mesh_n = _c.execute("SELECT COUNT(*) FROM meshes").fetchone()[0]
        _c.close()
        check("ingest indexed animation packs",
              _anim >= 1, f"anim={_anim}")
        check("ingest kept meshes intact across rebuild",
              _mesh_n >= 3, f"meshes={_mesh_n}")

        # B10: a purchase is NOT 'local' just because its CSV folder exists
        # (ingest did that; for the reference library every gallery folder
        # exists, so all 259 purchases read as downloaded while 38 were)
        _c = _sq.connect(dbp)
        _avail = _c.execute(
            "SELECT availability FROM collection "
            "WHERE name='Old Mill'").fetchone()
        _c.close()
        check("B10: a gallery folder alone does not make a purchase local",
              not (_avail and _avail[0] == "local"), str(_avail))

        # ---- R2: converted packs import by themselves, exactly once ------
        def _rows_for(fbx: Path) -> list:
            _c = _sq.connect(dbp)
            rows = [(s, json.loads(rc or "{}").get("resolved"))
                    for (f, s, rc) in _c.execute(
                        "SELECT fbx, source, recipe FROM meshes")
                    if f and _same_path(f, str(fbx))]
            _c.close()
            return rows
        # the laptop: missing (no index build), or TWICE after a hand-run
        # index build -- the scan copy without its recipe
        _tp = _rows_for(lib / "UE Packs" / "TestPack" / "Exports" / "FBX"
                        / "SM_FX_PackCrate.fbx")
        check("R2: converted pack mesh imported exactly once, with its "
              "recipe, source=leartes (scanner skipped the pack)",
              _tp == [("leartes", True)]
              and "converted pack folder(s)" in _ing_out, f"rows={_tp}")
        # a pack converted AFTER init, in a folder init never saw: the next
        # ingest adds its root to the config (additive) and imports it
        _np_fbx = _write_converted_pack(lib / "Converted" / "NewPack",
                                        "SM_FX_NewCrate")
        r = subprocess.run(
            [sys.executable, str(REPO / "pharos.py"), "ingest"],
            capture_output=True, text=True, cwd=str(REPO), timeout=600)
        _roots = json.loads(cfg_path.read_text(
            encoding="utf-8")).get("manifest_roots") or []
        _np = _rows_for(_np_fbx)
        check("R2: pack converted after init -> root ADDED to the config, "
              "mesh imported by the next ingest",
              r.returncode == 0 and _np == [("leartes", True)]
              and any(_same_path(m, str(lib / "Converted")) for m in _roots)
              and any(_same_path(m, str(lib / "UE Packs")) for m in _roots),
              f"rc={r.returncode} roots={_roots} rows={_np}")
        # review: a pack COPIED in keeps its original, OLDER timestamps
        # (Explorer / zip / robocopy): the "index newer than every
        # manifest" shortcut skipped it for good; and a hand-typed
        # manifest_roots STRING was saved back as single characters
        _oc_fbx = _write_converted_pack(lib / "UE Packs" / "OldCopy",
                                        "SM_FX_OldCopy")
        _old_t = os.path.getmtime(cfg_path) - 86400
        for _p in (lib / "UE Packs" / "OldCopy").rglob("*"):
            os.utime(_p, (_old_t, _old_t))
        _cfg_raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        _cfg_raw["manifest_roots"] = str(lib / "UE Packs")
        cfg_path.write_text(json.dumps(_cfg_raw), encoding="utf-8")
        r = subprocess.run(
            [sys.executable, str(REPO / "pharos.py"), "ingest"],
            capture_output=True, text=True, cwd=str(REPO), timeout=600)
        _oc = _rows_for(_oc_fbx)
        check("R2: pack copied in with OLD timestamps is still indexed",
              r.returncode == 0 and _oc == [("leartes", True)],
              f"rc={r.returncode} rows={_oc}")
        _mr = json.loads(cfg_path.read_text(
            encoding="utf-8")).get("manifest_roots")
        check("R2: a hand-typed manifest_roots string is not saved back "
              "as single characters",
              isinstance(_mr, list) and _mr
              and all(len(str(m)) > 3 for m in _mr), str(_mr)[:120])
        shutil.rmtree(lib / "UE Packs" / "OldCopy")
        shutil.rmtree(lib / "Converted" / "NewPack")    # indexed above
        r = subprocess.run(
            [sys.executable, str(REPO / "pharos.py"), "ingest"],
            capture_output=True, text=True, cwd=str(REPO), timeout=600)
        _gone = _rows_for(_oc_fbx) + _rows_for(_np_fbx)
        check("R2: removed converted packs lose their mesh rows",
              r.returncode == 0 and _gone == [],
              f"rc={r.returncode} rows={_gone} "
              f"tail={(r.stdout or '')[-400:] if r.returncode else ''!r}")

        # ---- R1: old or foreign registries (~/.pharos/registry is shared
        # machine-wide; the laptop reused one from an earlier library) ----
        def _cfg_set(**kv):
            c = json.loads(cfg_path.read_text(encoding="utf-8"))
            c.update(kv)
            cfg_path.write_text(json.dumps(c), encoding="utf-8")

        def _pharos(*args, timeout=600):
            return subprocess.run(
                [sys.executable, str(REPO / "pharos.py"), *args],
                capture_output=True, text=True, cwd=str(REPO),
                timeout=timeout)

        def _old_registry(d: Path, under: Path) -> str:
            """A registry from an older Pharos: no `source` column in any
            table, one mesh + one texture row whose paths lie in `under`."""
            d.mkdir()
            p = str(d / "assets.sqlite")
            c = _sq.connect(p)
            c.executescript(
                "CREATE TABLE meshes (id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " name TEXT NOT NULL, pack TEXT, kind TEXT, fbx TEXT,"
                " on_disk INTEGER, bytes INTEGER, triangles INTEGER,"
                " vertices INTEGER, submeshes INTEGER, bbox_x REAL,"
                " bbox_y REAL, bbox_z REAL, max_dim REAL, materials TEXT,"
                " texture_count INTEGER, texture_files TEXT, tags TEXT,"
                " meta TEXT);"
                "CREATE TABLE textures (id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " name TEXT NOT NULL, grp TEXT, sub TEXT, folder TEXT,"
                " files TEXT, images TEXT, file_count INTEGER, bytes INTEGER,"
                " first_image TEXT, thumb TEXT, tags TEXT, meta TEXT);"
                "CREATE TABLE audio (id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " name TEXT NOT NULL, cat TEXT, sub TEXT, rel TEXT UNIQUE,"
                " ext TEXT, bytes INTEGER, dur REAL, sr INTEGER, ch INTEGER,"
                " playable INTEGER, desc TEXT, tags TEXT, meta TEXT);")
            c.execute("INSERT INTO meshes (name, pack, kind, fbx) VALUES "
                      "('old', 'Old', 'mesh', ?)",
                      ((under / "Old" / "old.fbx").as_posix(),))
            c.execute("INSERT INTO textures (name, grp, sub, folder) VALUES "
                      "('Old Set', 'Old', 'Scanned', ?)",
                      ((under / "Old" / "OldSet").as_posix(),))
            c.commit()
            c.close()
            return p

        def _q(p: str, sql: str):
            c = _sq.connect(p)
            try:
                return c.execute(sql).fetchone()
            except _sq.OperationalError as exc:        # table/column absent
                return f"{exc}"
            finally:
                c.close()

        # old schema, rows under THIS library: must migrate, not crash
        # (laptop: every scanner run died with 'no such column: source'),
        # and an unstamped registry that belongs gets stamped
        # (resolved like every real writer's paths: macOS /var -> /private)
        _old = _old_registry(tmp / "reg_old", lib.resolve())
        _cfg_set(registry_dir=str(tmp / "reg_old"))
        r = _pharos("ingest")
        _o = (r.stdout or "") + (r.stderr or "")
        _scan_n = _q(_old, "SELECT COUNT(*) FROM meshes WHERE source='scan'")
        check("R1: old-schema registry (no `source` columns): scanner + "
              "ingest complete, no crash",
              r.returncode == 0 and "no such column" not in _o
              and isinstance(_scan_n, tuple) and _scan_n[0] >= 1,
              f"rc={r.returncode} scan_rows={_scan_n} "
              f"crash={'no such column' in _o}")
        _stamp = _q(_old, "SELECT value FROM registry_meta "
                          "WHERE key='library_root'")
        check("R1: unstamped registry whose rows lie under the root -> "
              "accepted and stamped",
              isinstance(_stamp, tuple) and _same_path(_stamp[0], str(lib)),
              str(_stamp))

        # stamped for ANOTHER root: every writer stops with one message
        # and writes nothing (today: exit 0 and the two libraries mixed)
        _fdb = str(tmp / "reg_foreign" / "assets.sqlite")
        db.init_db(_fdb).close()
        _c = _sq.connect(_fdb)
        _c.executescript(meshes_import.MESHES_DDL)
        _c.execute("CREATE TABLE IF NOT EXISTS registry_meta (key TEXT PRIMARY KEY, "
                   "value TEXT)")
        _c.execute("INSERT INTO registry_meta VALUES ('library_root', ?)",
                   (str(tmp / "other_root"),))
        _c.execute("INSERT INTO meshes (name, pack, source, kind, fbx) "
                   "VALUES ('other', 'Other', 'scan', 'mesh', ?)",
                   ((tmp / "other_root" / "other.fbx").as_posix(),))
        _c.commit()
        _c.close()
        _cfg_set(registry_dir=str(tmp / "reg_foreign"))
        r = _pharos("ingest")
        r_scan = subprocess.run(
            [sys.executable, str(REPO / "service/asset_service/scanner.py"),
             str(lib / "MyModels")], capture_output=True, text=True,
            cwd=str(REPO), timeout=120)
        try:
            srv_rc = _pharos("serve", "--no-open", "--port", "8845",
                             timeout=60).returncode
        except subprocess.TimeoutExpired:
            srv_rc = None          # the server booted on the foreign registry
        # doctor's own fix line for the anim gap: the clip measure must
        # refuse the foreign registry too (one writer once flipped doctor
        # to READY by writing into it)
        r_idx = subprocess.run(
            [sys.executable, str(REPO / "pharos.py"), "measure", "--clips",
             str(lib / "Animation")],
            capture_output=True, text=True, cwd=str(REPO), timeout=120)
        try:
            _doc = {c["name"] + ":" + c["status"] for c in json.loads(
                _pharos("doctor", "--json").stdout)["checks"]}
        except ValueError:
            _doc = set()
        _fn = _q(_fdb, "SELECT COUNT(*) FROM meshes")
        check("R1: registry stamped for another root -> ingest exit 2 with "
              "ONE clear message, nothing written",
              r.returncode == 2 and "belongs to another library" in r.stdout
              and str(tmp / "other_root") in r.stdout
              and "derived data" in r.stdout and "--registry-dir" in r.stdout
              and _fn == (1,),
              f"rc={r.returncode} meshes={_fn} out={r.stdout.strip()[:240]!r}")
        check("R1: scanner CLI, clip measure and server boot refuse the foreign "
              "registry (exit 2); doctor fails its registry check",
              r_scan.returncode == 2 and srv_rc == 2
              and r_idx.returncode == 2 and "registry:fail" in _doc,
              f"scanner={r_scan.returncode} serve={srv_rc} "
              f"measure={r_idx.returncode} "
              f"doctor={sorted(d for d in _doc if d.startswith('registry'))}")
        # the laptop's exact case: an OLD, UNSTAMPED registry whose rows all
        # lie under another root
        _old_registry(tmp / "reg_laptop", tmp / "other_root")
        _cfg_set(registry_dir=str(tmp / "reg_laptop"))
        r = _pharos("ingest")
        check("R1: unstamped old registry with every row under another root "
              "(laptop case) -> ingest exit 2",
              r.returncode == 2 and "belongs to another library" in r.stdout,
              f"rc={r.returncode} out={r.stdout.strip()[:160]!r}")
        _cfg_set(registry_dir=str(reg))

        # 6c2. anim section token-bomb guard (every other section had
        # it; q=??? used to return the WHOLE library). q=walk>=1 proves
        # the section is non-empty, so the 0 is the guard, not emptiness
        av = api_anim.search({"q": ["???"]})
        check("anim q=??? -> 0 (token-bomb, animation section)",
              av["total"] == 0, f"total={av['total']}")
        av2 = api_anim.search({"q": ["walk"]})
        check("anim q=walk still finds clips (non-vacuous)",
              av2["total"] >= 1, f"total={av2['total']}")

        # 6c3. ingest must survive a library with NO purchase CSV
        # (fresh libraries crashed with FileNotFoundError before
        # textures/audio/meshes ever ran)
        lib2 = tmp / "lib_nocsv"
        (lib2 / "Animation").mkdir(parents=True)
        (lib2 / "Animation" / "w.fbx").write_bytes(b"stubfbx")
        cfg_now = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg_now["library_root"] = str(lib2)
        # a second library gets its OWN registry (the correct usage): the
        # lib registry is stamped for lib, so sharing it now stops (R1)
        cfg_now["registry_dir"] = str(tmp / "reg_nocsv")
        cfg_path.write_text(json.dumps(cfg_now), encoding="utf-8")
        r = subprocess.run(
            [sys.executable, str(REPO / "pharos.py"), "ingest"],
            capture_output=True, text=True, cwd=str(REPO), timeout=600)
        out6 = (r.stdout or "") + (r.stderr or "")
        check("ingest survives a CSV-less library (exit 0, skip logged)",
              r.returncode == 0 and "purchases: no purchase list" in out6
              and "Errno" not in out6,
              f"rc={r.returncode} tail={out6.strip()[-90:]!r}")
        cfg_now["library_root"] = str(lib)
        cfg_now["registry_dir"] = str(reg)
        cfg_path.write_text(json.dumps(cfg_now), encoding="utf-8")

        # ...and a fresh install with no registry yet must get a plain,
        # actionable message, never a sqlite3 traceback
        cfg_now = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg_now["registry_dir"] = str(tmp / "no_such_registry")
        cfg_path.write_text(json.dumps(cfg_now), encoding="utf-8")
        r = subprocess.run(
            [sys.executable, str(REPO / "pharos.py"), "docs"],
            capture_output=True, text=True, cwd=str(REPO), timeout=120)
        out = (r.stdout or "") + (r.stderr or "")
        check("docs without a registry fails plainly (no traceback)",
              r.returncode == 1 and "Traceback" not in out
              and "cannot read the registry" in out,
              f"rc={r.returncode} out={out.strip()[-90:]!r}")

        # init --force onto a library WITHOUT converted packs, pointed at
        # lib's (stamped) registry. R2: the previous library's
        # manifest_roots / kitbash_root must not survive the switch
        # (laptop: init printed "manifest packs: (none)" and kept them).
        # R1: init only writes the config, but warns about that registry.
        r = _pharos("init", str(lib2), "--registry-dir", str(reg), "--force",
                    timeout=300)
        _cf = json.loads(cfg_path.read_text(encoding="utf-8"))
        check("R2: init --force onto a library without manifests leaves no "
              "stale manifest_roots/kitbash_root",
              r.returncode == 0 and _same_path(_cf["library_root"], str(lib2))
              and _cf.get("manifest_roots") == []
              and not _cf.get("kitbash_root"),
              f"rc={r.returncode} manifest_roots={_cf.get('manifest_roots')} "
              f"kitbash_root={_cf.get('kitbash_root')!r}")
        check("R1: init warns that the registry belongs to another library",
              "belongs to another library" in (r.stdout or "")
              and "--registry-dir" in (r.stdout or ""),
              next((ln for ln in (r.stdout or "").splitlines()
                    if "WARNING" in ln), "(no warning)")[:160])

        # release check: two sound folders; init weighs them and writes
        # sections.audio = the bigger one, but ingest scanned detect()'s
        # alphabetically FIRST folder (and printed picks the config never
        # got) -- the configured audio section stayed empty
        lib3 = tmp / "lib_twoaudio"
        for _d, _n in (("Ambience", 1), ("Sounds", 3)):
            (lib3 / _d).mkdir(parents=True)
            for _i in range(_n):
                (lib3 / _d / f"s{_i}.wav").write_bytes(b"RIFF0000WAVE")
        r = _pharos("init", str(lib3), "--registry-dir",
                    str(tmp / "reg_twoaudio"), "--force", timeout=300)
        _aud = json.loads(cfg_path.read_text(
            encoding="utf-8"))["sections"].get("audio")
        r = _pharos("ingest", "--dry-run", timeout=300)
        _scans = [ln for ln in (r.stdout or "").splitlines()
                  if ln.startswith("> ") and "scanner.py" in ln]
        check("release: ingest scans the CONFIGURED audio folder",
              _aud == "Sounds" and any(ln.rstrip().endswith("Sounds")
                                       for ln in _scans)
              and not any(ln.rstrip().endswith("Ambience") for ln in _scans),
              f"config audio={_aud!r} scans={[s[-40:] for s in _scans]}")
        shutil.rmtree(config.AGENT_FILES, ignore_errors=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        if backup is not None:
            cfg_path.write_bytes(backup)
        elif cfg_path.is_file():
            cfg_path.unlink()
    print("FRESH-INSTALL SMOKE:",
          "PASS" if not failures else f"FAIL {failures}",
          f"({checks_run} checks executed)")
    return 0 if not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
