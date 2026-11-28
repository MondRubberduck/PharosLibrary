"""The library as a whole: its totals (/api/stats), the library map
with the survey's guess beside every row (/api/pack_tags, the /tags and
/setup pages) and the folders with their measured facts (/api/folders).
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from asset_service import config, db, folders_import, library_map, sheets
from asset_service.library_map import DOMAINS


def stats() -> dict:
    conn = db.connect(config.DB_PATH)
    stats = db.db_stats(conn)
    stats["registry"] = str(config.DB_PATH)     # doctor tells two servers apart by it
    sections = {}
    for tbl in ("meshes", "textures", "audio", "collection"):
        try:
            sections[tbl] = conn.execute(
                f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
        except sqlite3.OperationalError:
            sections[tbl] = 0      # table not created yet (importer skipped)
    try:
        # clips were the one section missing here: an agent reading the
        # live totals saw no animation at all
        sections["animations"] = db.anim_clip_count(
            conn, config.SECTIONS.get("animation"))
    except sqlite3.OperationalError:
        sections["animations"] = 0
    stats["last_write"] = db.get_meta(conn, "sources_stamp_at")
    conn.close()
    status = None
    try:
        status_file = (Path(config.EXTENSION_STATUS_FILE).expanduser()
                       if config.EXTENSION_STATUS_FILE else None)
        if status_file is not None and status_file.is_file():
            status = json.loads(status_file.read_text(encoding="utf-8"))[:5]
    except (OSError, ValueError):
        status = None
    return {"stats": stats, "sections": sections, "extension_status": status,
            "domains": list(DOMAINS),
            "styles": [*library_map.MARKERS, "Neutral/Unclassified"]}


def tag_rows() -> dict:
    """The library map's rows; {} while it cannot be read (a search must
    not fail because a spreadsheet holds the file)."""
    try:
        return library_map.load()
    except OSError:
        return {}


_survey_cache: dict = {"nodes": {}}


def _survey_nodes() -> dict:
    """folder (lower) -> the latest survey node, from the last refresh."""
    return _survey_cache["nodes"]


def forget_survey() -> None:
    """The library changed under the server (the setup page surveyed
    another folder): the next map answer surveys again."""
    _survey_cache["nodes"] = {}


def sync_map() -> int:
    """Survey the library and give every folder a row in the map, so new
    packs appear after an ingest (a 0.10 pack_tags.csv is carried over
    once). Returns the number of rows added."""
    if not config.is_configured():
        return 0        # setup mode: there is no library to survey yet
    try:
        res = library_map.refresh(config.LIBRARY_ROOT)
    except library_map.TagFileBusy:
        return 0        # a spreadsheet holds the file: serve what load() reads
    if "error" in res:
        return 0
    _survey_cache["nodes"] = {n["folder"].lower(): n for n in res.get("nodes") or []}
    return res.get("map_added", 0)


def pack_tags() -> dict:
    """Every folder of the map with its kind, decision and the owner's
    tags, the survey's guess beside it, and the registry's counts."""
    if not config.is_configured():
        return {"file": "", "markers": list(library_map.MARKERS),
                "kinds": list(library_map.KINDS), "domains": list(DOMAINS),
                "pending": [], "packs": []}
    sync_map()
    rows = tag_rows()
    nodes = _survey_nodes()
    out = []
    for k, r in sorted(rows.items(), key=lambda kv: (kv[1]["folder"] != ".",
                                                     kv[1]["folder"].lower())):
        n = nodes.get(k)
        out.append({
            "folder": r["folder"], "name": r["name"], "kind": r["kind"],
            "state": r["state"], "include": r["include"], "action": r["action"],
            "confirmed": r["confirmed"],
            "options": library_map.decision_options(r["kind"], r["state"]),
            "effective_action": library_map.effective_action(r, rows),
            "styles": r["styles"], "domain": r["domain"], "tags": r["tags"],
            "note": r["note"],
            "found": bool(n and n.get("files")),
            "files": (n or {}).get("files") or 0,
            "survey": ({"kind": n["kind"], "confidence": n["confidence"],
                        "state": n.get("state", ""),
                        "evidence": n["evidence"]} if n else None),
            "guess": None, "thumb": None})
    return {"file": str(library_map.PATH), "markers": list(library_map.MARKERS),
            "kinds": list(library_map.KINDS), "domains": list(DOMAINS),
            "pending": [r["folder"] for r in library_map.pending(rows)],
            "packs": out}


def pack_tags_set(body: dict) -> tuple:
    """POST {folder, kind?, include?, action?, confirmed?, styles?, domain?,
    tags?, note?} -> (answer, HTTP status). A field left out stays as it
    is; "" / [] clears it."""
    folder = body.get("folder")
    if not isinstance(folder, str) or not folder.strip():
        return {"error": "folder missing"}, 400
    kw: dict = {}
    if "kind" in body:
        kind = library_map.kind_of(str(body.get("kind") or ""))
        if not kind:
            return {"error": f"unknown kind {body.get('kind')!r}; use: "
                             f"{', '.join(library_map.KINDS)}"}, 400
        kw["kind"] = kind
    if "state" in body:
        kw["state"] = str(body.get("state") or "").lower()
    for flag in ("include", "confirmed"):
        if flag in body:
            kw[flag] = bool(body.get(flag))
    if "action" in body:
        kw["action"] = str(body.get("action") or "").lower()
    styles = body.get("styles")
    if styles is not None:
        if not isinstance(styles, list):
            return {"error": "styles must be a list"}, 400
        bad = [s for s in styles if not library_map.marker(str(s))]
        if bad:
            return {"error": f"unknown style(s) {bad}; use: "
                             f"{', '.join(library_map.MARKERS)}"}, 400
        kw["styles"] = [library_map.marker(str(s)) for s in styles]
    domain = body.get("domain")
    if domain not in (None, "") and domain not in DOMAINS:
        return {"error": f"unknown domain {domain!r}; use: "
                         f"{', '.join(DOMAINS)}"}, 400
    if domain is not None:
        kw["domain"] = domain
    tags = body.get("tags")
    if tags is not None:
        kw["tags"] = library_map.split_tags(
            ", ".join(map(str, tags)) if isinstance(tags, list) else str(tags))
    if "note" in body:
        kw["note"] = str(body.get("note") or "")
    # one lock around the row and the config mirror: two quick changes on
    # the page are two threads, and the config file is written whole
    with library_map._LOCK:
        try:
            row = library_map.update(folder, **kw)
        except KeyError:
            return {"error": "no such folder in the library map"}, 404
        except ValueError as exc:
            return {"error": str(exc)}, 400
        except library_map.TagFileBusy as exc:
            return {"error": str(exc)}, 409
        # the config mirrors the map (sections, scan folders, skip dirs)
        try:
            cfg = config.load()
            weights = {k: n.get("files", 0) for k, n in _survey_nodes().items()}
            library_map.apply_to_config(tag_rows(), cfg, config.LIBRARY_ROOT,
                                        weights=weights)
            config.save(cfg)
        except OSError:
            pass
    keys = ("folder", "name", "kind", "state", "include", "action", "confirmed",
            "styles", "domain", "tags", "note")
    return {"ok": True, "pack": {k: row[k] for k in keys},
            "options": library_map.decision_options(row["kind"], row["state"])}, 200


def folders(params: dict) -> dict:
    """The library map with what was measured under each folder node:
    counts, units, up axis, pivot, LOD and variant groups, the vendor's
    own category words, license file, wiring health, Unity prefabs.
    `folder=` serves one folder with its `facts`."""
    folder = (params.get("folder") or [""])[0].strip()
    conn = db.connect(config.DB_PATH)
    try:
        rows = folders_import.rows(conn, folder or None)
    finally:
        conn.close()
    index = sheets.load_index()
    for r in rows:
        r["sheet"] = sheets.sheet_url(r["folder"])
        if r["sheet"]:
            r["sheet_tiles"] = len((index.get(r["folder"]) or {}).get("keys") or [])
    if folder and rows:
        # the keys behind the sheet's tiles (reading order), one folder at
        # a time: the all-folders answer stays small
        rows[0]["sheet_keys"] = ((index.get(rows[0]["folder"]) or {}).get("keys") or []
                                 if rows[0]["sheet"] else [])
    if folder:
        if not rows:
            return {"error": "not found", "folder": folder}
        return {"folder": rows[0], "root": config.LIBRARY_ROOT.as_posix()}
    return {"folders": rows, "total": len(rows), "root": config.LIBRARY_ROOT.as_posix()}
