"""What the server does before it answers: the scans whose folders
changed, every importer, the folders table, the agent pages, the map.
A registry whose sources did not change is served as it is.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

from asset_service import __version__ as _PHAROS_VERSION
from asset_service import (api_library, audio_import, collection_import, config, db, folders_import,
                           library_map, meshes_import, textures_import)


def source_files() -> list:
    """The files whose change means the importers must run again."""
    af = config.AGENT_FILES
    files = [config._CONFIG_FILE, library_map.PATH, config.CSV_PATH,
             config.TEX_ROOT / "library_index.json", config.AUDIO_ROOT / "library_files.jsonl",
             config.AUDIO_ROOT / "library_index.json",
             af / "models.jsonl", af / "kb3d_models.jsonl", af / "native_models.jsonl",
             af / "availability.jsonl"]
    # the folders textures_import, audio_import and collection_import walk
    # themselves: a folder's mtime moves when a set or a file is added
    # directly in it, so the folders two levels down see new sets
    for root in (config.TEX_ROOT, config.AUDIO_ROOT, config.COLLECTION_ROOT):
        files += _dirs_below(root, 2)
    for root in config.MANIFEST_ROOTS:
        try:                   # the importer reads manifests at any depth
            files += list(Path(root).rglob("Exports/manifest.json"))
            files += list(Path(root).rglob("Exports/kit_manifest.json"))
        except OSError:
            pass
    return files


def _dirs_below(root, depth: int) -> list:
    """`root` and its sub-folders down to `depth` levels (folders only)."""
    out = []
    root = Path(root)
    if not root.is_dir():
        return out
    out.append(root)
    frontier = [root]
    for _ in range(depth):
        nxt = []
        for d in frontier:
            try:
                with os.scandir(d) as it:
                    for e in it:
                        if e.is_dir(follow_symlinks=False) and not e.name.startswith((".", "_")):
                            nxt.append(Path(e.path))
            except OSError:
                continue
        out += nxt
        frontier = nxt
        if len(out) > 5000:
            break
    return out


def scan_jobs(db_path: str) -> list:
    """The scans `pharos.py ingest` runs, for the server to run itself
    when their folder changed: (label, folder, command) for every model
    folder (scanner.py), the audio folder without a crawl index
    (scanner.py) and the animation section (measure.py --clips). The
    sections come from the config file as written (a folder the map left
    out has no entry; the defaults config fills in are not folders the
    owner chose). Every job writes into the server's registry."""
    root = Path(config.LIBRARY_ROOT)
    here = Path(__file__).resolve().parent
    try:
        raw = json.loads(Path(config._CONFIG_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    sec = raw.get("sections") or {}
    jobs = []
    for f in raw.get("scan_folders") or []:
        d = root / f
        if d.is_dir():
            jobs.append((f"models:{f}", d,
                         [sys.executable, str(here / "scanner.py"), str(d), "--db", str(db_path)]))
    audio = root / sec["audio"] if sec.get("audio") else None
    if audio and audio.is_dir() and not (audio / "library_files.jsonl").is_file():
        jobs.append(("audio", audio,
                     [sys.executable, str(here / "scanner.py"), str(audio), "--db", str(db_path)]))
    anim = root / sec["animation"] if sec.get("animation") else None
    if anim and anim.is_dir():
        jobs.append(("clips", anim, [sys.executable, str(here / "measure.py"), "--clips",
                                     str(anim), "--db", str(db_path)]))
    return jobs


def _registry_knows(db_path: str, label: str, folder) -> bool:
    """Whether the registry already holds rows from this scan's folder: a
    folder scanned by ingest before the server ever signed it is adopted,
    a folder that never got scanned is not."""
    conn = db.connect(db_path)
    try:
        if label == "audio":
            return bool(conn.execute("SELECT 1 FROM audio LIMIT 1").fetchone())
        if label == "clips":
            return bool(conn.execute("SELECT 1 FROM clips LIMIT 1").fetchone())
        for tbl in ("meshes", "meshes_parked"):
            try:
                for (fbx,) in conn.execute(f"SELECT fbx FROM {tbl} WHERE fbx IS NOT NULL AND fbx != ''"):
                    if db.path_under(fbx, folder):
                        return True
            except sqlite3.OperationalError:
                continue
        return False
    except sqlite3.OperationalError:
        return False
    finally:
        conn.close()


def rescan_changed(db_path: str, force: bool = False) -> int:
    """Run the scans whose folder changed since they last ran (all of them
    with `force`): a pack dropped into a model folder is indexed at the
    next start, as `pharos.py ingest` would index it (ingest signs the
    folders it scanned, so they are not scanned twice). A folder the
    registry already holds rows from but nobody signed is adopted as it
    is; one the registry knows nothing of is scanned. Returns how many
    scans ran."""
    jobs = scan_jobs(db_path)
    if not jobs:
        return 0
    conn = db.connect(db_path)
    try:
        last = {label: db.get_meta(conn, "scan_sig:" + label) for label, _, _ in jobs}
    finally:
        conn.close()
    ran = 0
    for label, folder, cmd in jobs:
        sig = db.folder_signature(folder)
        if not force:
            if sig == last.get(label):
                continue
            if last.get(label) is None and _registry_knows(db_path, label, folder):
                db.remember_scan(db_path, label, sig)
                continue
        print(f"{label}: the folder changed -- scanning {folder} ...", flush=True)
        try:
            r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               encoding="utf-8", errors="replace", timeout=7200)
        except (OSError, subprocess.TimeoutExpired) as exc:
            print(f"{label}: scan failed: {exc} -- again at the next start", flush=True)
            continue
        for line in (r.stdout or "").strip().splitlines()[-3:]:
            print("  " + line, flush=True)
        if r.returncode:
            print(f"{label}: scan exit {r.returncode} -- again at the next start", flush=True)
            continue
        db.remember_scan(db_path, label, sig)
        ran += 1
    return ran


def run(db_path: str, force: bool = False) -> dict:
    """What the server does before it answers: the scans whose folders
    changed (a new pack, a new clip), schema, every importer (each
    failing on its own), the folders table, the map, the registry stamp,
    the preview cache. Returns the per-section counts for the banner. A
    registry whose sources did not change since the last start (nothing
    ingested, scanned or measured; no folder, index, map, CSV or config
    change) is served as it is: a warm start takes well under a second
    instead of every importer again (`serve --rebuild` forces the scans
    and the importers)."""
    db.init_db(db_path)   # applies schema migrations
    counts = {"collection": 0, "textures": 0, "audio": 0, "meshes": 0}
    # a new Pharos on an old registry: the warm start would skip everything
    # (textures stayed 0 and bodies empty after an upgrade while doctor
    # said READY). One full pass, then the stamp
    try:
        conn = db.connect(db_path)
        stamped = db.get_meta(conn, "scanned_version")
        conn.close()
    except Exception:                                     # noqa: BLE001
        stamped = None
    new_version = stamped != _PHAROS_VERSION
    if new_version:
        print(f"Pharos {_PHAROS_VERSION} is new to this registry (was "
              f"{stamped or 'unstamped'}): scanning the folders and running the importers once",
              flush=True)
    try:
        scanned = rescan_changed(db_path, force or new_version)
        if new_version:
            # once per version (a scan that failed is unsigned and runs
            # again at the next start anyway); a failing importer must not
            # bring the whole scan back every start
            conn = db.connect(db_path)
            db.set_meta(conn, "scanned_version", _PHAROS_VERSION)
            conn.close()
    except Exception as exc:                                 # noqa: BLE001
        print(f"folder scan skipped: {exc}", flush=True)
        scanned = 0
    if new_version:
        force = True
    sig = db.sources_signature(db_path, source_files())
    conn = db.connect(db_path)
    served = db.get_meta(conn, "served_signature")
    conn.close()
    failed = False
    if sig == served and not force and not scanned:
        conn = db.connect(db_path)
        for tbl in ("collection", "textures", "audio", "meshes"):
            try:
                counts[tbl] = conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
            except sqlite3.OperationalError:
                counts[tbl] = 0
        conn.close()
        print("registry up to date -- importers skipped (no folder, index, map or "
              "config changed since the last start; python pharos.py serve --rebuild "
              "scans and imports everything again)", flush=True)
    else:
        steps = (("collection", lambda: collection_import.import_collection(db_path), "assets"),
                 ("textures", lambda: textures_import.import_textures(db_path), "sets"),
                 ("audio", lambda: audio_import.import_audio(db_path), "files"),
                 ("meshes", lambda: meshes_import.import_meshes(db_path), "records"))
        for name, fn, unit in steps:
            try:
                counts[name] = fn()
                print(f"{name} imported: {counts[name]} {unit}", flush=True)
            except Exception as exc:  # noqa: BLE001 -- a missing source must not kill the app
                # an absent purchase CSV is a state, not a failure
                if name == "collection" and isinstance(exc, FileNotFoundError):
                    print(library_map.purchases_absent(), flush=True)
                else:
                    print(f"{name} import skipped: {exc}", flush=True)
                    failed = True
        try:
            n_f = folders_import.build(db_path, config.LIBRARY_ROOT)
            print(f"folders: {n_f} node(s) with measured facts", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"folders skipped: {exc}", flush=True)
            failed = True
        try:
            conn = db.connect(db_path)
            # a pass with a failed step is not "served": the next start
            # runs the importers again (an empty signature matches nothing)
            db.set_meta(conn, "served_signature", "" if failed else sig)
            if not db.get_meta(conn, "sources_stamp_at"):
                import time as _time
                db.set_meta(conn, "sources_stamp_at",
                            _time.strftime("%Y-%m-%d %H:%M:%S", _time.gmtime()))
            conn.close()
        except Exception:                                 # noqa: BLE001
            pass
    if not failed:
        # the agent docs describe the code and the Blender in use: written
        # again whenever they lag either, on a warm start too (a Blender
        # upgrade changes no folder, so the importers are skipped and the
        # pages kept the old build command)
        try:
            from asset_service import agent_docs, doctor
            why = doctor.docs_stale(config.AGENT_FILES)
            if why:
                written = agent_docs.generate(db_path)
                print(f"agent docs regenerated ({why}): {len(written)} file(s)", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"agent docs not regenerated: {exc}", flush=True)
    try:
        added = api_library.sync_map()
        if added:
            print(f"library map: {added} new folder(s) listed in "
                  f"{library_map.PATH} (review them at /tags)", flush=True)
    except Exception as exc:  # noqa: BLE001 -- a locked file must not stop the app
        print(f"pack tags not updated: {exc}", flush=True)
    try:
        db.stamp_registry(db_path, config.LIBRARY_ROOT)   # this library's
    except Exception as exc:  # noqa: BLE001
        print(f"registry stamp skipped: {exc}", flush=True)
    # self-heal the preview cache: drop stub/empty recordings and orphaned
    # sidecars so a broken render can never linger as a black thumbnail
    if config.PREVIEW_DIR.is_dir():
        for junk in config.PREVIEW_DIR.glob("*.webm"):
            try:
                if junk.stat().st_size < 1024:
                    junk.unlink()
            except OSError:
                pass
        for orphan in config.PREVIEW_DIR.glob("*.json"):
            if not (config.PREVIEW_DIR / (orphan.stem + ".webm")).is_file():
                try:
                    orphan.unlink()
                except OSError:
                    pass
    try:
        _c = db.connect(db_path)
        counts["anim_packs"] = db.anim_clip_count(
            _c, config.SECTIONS.get("animation"), packs=True)
        _c.close()
    except Exception:                                     # noqa: BLE001
        counts["anim_packs"] = 0
    # explicit completion feedback: counts + folders nobody indexed, so a
    # human watching the console never wonders whether it worked
    print(f"INGESTION COMPLETE -- collection={counts['collection']}"
          f" textures={counts['textures']} audio={counts['audio']}"
          f" meshes={counts['meshes']} anim_packs={counts['anim_packs']}", flush=True)
    return counts
