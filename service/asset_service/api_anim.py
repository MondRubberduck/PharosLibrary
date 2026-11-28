"""The animation section (/api/anim/..., /api/clips): clips with their
measured facts, and the character files of the library each one plays on.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from pathlib import Path
from typing import Optional

from asset_service import clips_import, config, db, library_keys, skeleton
from asset_service import textmatch as tm
from asset_service.api_common import (Params, listing, match_rows, page_of, parse_query,
                                      related_words, suggest)


# Concept clusters for tiered ("meta") search: exact title match first, then
# related motions from the same cluster (search "talking" -> "arguing",
# "presenting", ...). Curated + offline on purpose.
CLUSTERS = [
    {"talk", "speak", "chat", "converse", "conversation", "discuss", "argue",
     "argument", "present", "explain", "tell", "nag", "gossip", "complain",
     "whisper", "shout", "yell", "announce", "pitch", "speech"},
    {"listen", "hear", "agree", "nod", "disagree", "refuse", "deny", "accept",
     "approve", "attention", "attentive", "confirm"},
    {"greet", "hello", "wave", "welcome", "goodbye", "bye", "farewell", "handshake"},
    {"idle", "breathe", "breathing", "wait", "stand", "relax", "rest", "calm"},
    {"walk", "jog", "run", "sprint", "march", "stroll", "step", "pace", "strut"},
    {"dance", "groove", "party", "club", "rave", "jump", "skip", "hop", "climb"},
    {"fight", "punch", "kick", "attack", "block", "hit", "battle", "combat",
     "box", "sword", "stab", "slap"},
    {"sit", "seat", "chair", "crouch", "kneel", "lie"},
    {"angry", "anger", "sad", "cry", "laugh", "happy", "joy", "cheer", "excited",
     "agitated", "frustrated", "upset", "disgust", "surprised", "scared",
     "afraid", "fear", "smile", "grin", "smug"},
    {"carry", "hold", "lift", "pull", "push", "grab", "throw", "catch", "pick"},
    {"phone", "call", "telephone", "smartphone", "text"},
    {"clap", "applause", "applaud", "salute"},
    {"work", "type", "write", "office", "read", "book"},
    {"door", "open", "close", "knock", "enter", "exit"},
]


def _normalize_pack_id(raw: str) -> str:
    """Accept both 'pack::A/B' (db form) and 'pack::A::B' (older links)."""
    if not raw.startswith("pack::"):
        return raw
    return "pack::" + raw[len("pack::"):].replace("::", "/")


def _anim_prefix() -> str:
    """Pack-id prefix for the animation section, FROM THE CONFIG. The
    section name is configurable; this prefix was hardcoded 'Animation'
    in six queries, so any library with a different folder name read
    '0 clips' everywhere. substr-prefix matching (not LIKE) also makes
    the bare-section id 'pack::<name>' (clips directly in the section
    folder) count, which LIKE '.../%' never matched."""
    return "pack::" + (config.SECTIONS.get("animation") or "Animation")


# Retarget body for skeleton-only clips: one library's own asset, looked up
# at this layout UNDER THE CONFIGURED animation section. Libraries without
# it preview bones-only (the pages get '' from the server, never a literal).
RIG_SUBPATH = "Actor/motion-dummy_male/Render_Dummy.fbx"


def rig_rel(section: Optional[str] = None,
             root: Optional[Path] = None) -> str:
    """Library-relative rig path, or '' when that file does not exist."""
    sec = section or config.SECTIONS.get("animation") or "Animation"
    rel = f"{sec}/{RIG_SUBPATH}"
    return rel if ((root or config.LIBRARY_ROOT) / rel).is_file() else ""


def preview_key(rel: str) -> str:
    return hashlib.sha1(rel.encode("utf-8")).hexdigest()[:20]


def pack_files(params: dict) -> dict:
    """FBX/BVH files of one pack for the live 3D viewer."""
    pack_id = _normalize_pack_id((params.get("pack") or [""])[0])
    if not pack_id.startswith("pack::"):
        return {"files": [], "name": ""}
    conn = db.connect(config.DB_PATH)
    folder = pack_id[len("pack::"):]
    files: list = []
    if clips_import.has_rows(conn):
        files = [r[0] for r in conn.execute(
            "SELECT rel FROM clips WHERE folder = ? ORDER BY rel LIMIT 400", (folder,))]
    conn.close()
    return {"name": _pretty_folder(folder), "files": files}


_skel_cache: dict = {}          # (path, size, mtime) -> bone names


def clip_rows() -> list:
    """Every clip of the animation section as a dict: the measured rows
    of `clips` (duration, fps, frames, root motion, skeleton); [] until
    `pharos.py measure --clips` (ingest runs it) wrote them."""
    prefix = _anim_prefix()
    section = prefix[len("pack::"):]
    conn = db.connect(config.DB_PATH)
    rows: list = []
    try:
        if clips_import.has_rows(conn):
            # the configured section's clips only: rows of a renamed or a
            # second folder stay in the table but are not this section
            for r in conn.execute(
                    "SELECT rel, folder, name, bytes, frames, fps, duration_s, "
                    "root_motion, has_mesh, bones, skeleton, family, bone_names "
                    "FROM clips WHERE (folder = ? OR substr(folder, 1, ?) = ?)"
                    + clips_import.body_filter(conn) + " ORDER BY rel",
                    (section, len(section) + 1, section + "/")):
                d = dict(r)
                d["pack"] = "pack::" + (d["folder"] or "")
                rows.append(d)
        return rows
    finally:
        conn.close()


def _pretty_folder(folder: str) -> str:
    last = folder.rsplit("/", 1)[-1]
    return re.sub(r"[-_]+", " ", last).strip() or folder


def _stored_skeletons(rows: list, bodies: dict, root: Path) -> dict:
    """The skeleton variants of each pack folder and the characters that
    fit them, from the clips table's stored bone names: no file is opened
    for a clip; a body without stored names is read once."""
    body_names = {b: (names if names is not None else skeleton.cached_names(b, _skel_cache))
                  for b, names in bodies.items()}
    out: dict = {}
    for r in rows:
        try:
            names = json.loads(r.get("bone_names") or "[]")
        except ValueError:
            names = []
        if not names:
            continue
        folder = str(root / r["folder"])
        inner = r["rel"][len(r["folder"]) + 1:] if r["rel"].startswith(r["folder"] + "/") else r["rel"]
        sub = inner.split("/")[0] if "/" in inner else ""
        recs = out.setdefault(folder, {})
        sig = r.get("skeleton") or skeleton.signature(names)
        if sig not in recs:
            recs[sig] = {"family": r.get("family") or skeleton.family(names),
                         "bones": len(names), "signature": sig,
                         "subfolders": [], "clips": 0,
                         "bodies": [b for b, bn in body_names.items()
                                    if skeleton.fits(names, bn)]}
        if sub not in recs[sig]["subfolders"]:
            recs[sig]["subfolders"].append(sub)
        recs[sig]["clips"] += 1
    return {folder: list(recs.values()) for folder, recs in out.items()}


def _skeletons() -> dict:
    """pack id -> the skeleton(s) its clips use and the character files of
    this library whose bones match (from the stored bone names of the
    clips table; a few dozen file reads for an older index)."""
    rows = clip_rows()
    if not rows:
        return {}
    conn = db.connect(config.DB_PATH)
    try:
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(meshes)")}
            fcol = "facts" if "facts" in cols else "NULL"
            body_rows = conn.execute(
                f"SELECT fbx, {fcol} AS facts FROM meshes WHERE kind='SkeletalMesh' "
                "AND on_disk=1 AND fbx != ''").fetchall()
        except sqlite3.OperationalError:
            body_rows = []         # no mesh table yet
    finally:
        conn.close()
    root = config.LIBRARY_ROOT
    bodies: dict = {}
    for r in body_rows:
        try:
            names = (json.loads(r["facts"] or "{}") or {}).get("bone_names")
        except ValueError:
            names = None
        bodies[str(r["fbx"])] = names        # None = read the file once
    # the character files the clip measure found in the section itself
    # (a rigged mesh without motion): their bone names are stored. This
    # section's rows only (a renamed folder leaves its rows behind), and
    # only files that are there
    section = _anim_prefix()[len("pack::"):]
    conn = db.connect(config.DB_PATH)
    try:
        known = {os.path.normcase(os.path.normpath(b)) for b in bodies}
        for r in conn.execute("SELECT rel, bone_names FROM clips WHERE (folder = ? OR substr(folder, 1, ?) = ?)"
                              + clips_import.body_filter(conn, bodies=True),
                              (section, len(section) + 1, section + "/")):
            path = str(root / r["rel"])
            if os.path.normcase(os.path.normpath(path)) in known or not (root / r["rel"]).is_file():
                continue                 # the scanner's row names the same file; or gone
            try:
                names = json.loads(r["bone_names"] or "[]") or None
            except ValueError:
                names = None
            bodies[path] = names
    except sqlite3.OperationalError:
        pass
    finally:
        conn.close()
    rig = rig_rel()
    if rig:
        bodies.setdefault(str(root / rig), None)
    found = _stored_skeletons(rows, bodies, root)
    out = {}
    for folder, records in found.items():
        pack = "pack::" + library_keys.lib_rel(folder)
        out[pack] = [{"family": rec["family"], "bones": rec["bones"],
                      # a folder-per-clip layout lists hundreds of names
                      "subfolders": rec["subfolders"][:24],
                      "subfolders_total": len(rec["subfolders"]),
                      "clips": rec["clips"],
                      "bodies": sorted({library_keys.lib_rel(b) for b in rec["bodies"]})}
                     for rec in records]
    return out


def tree() -> dict:
    """Left-panel outliner: the Animation subfolders = packs, with clip counts."""
    rows = clip_rows()
    by: dict = {}
    for r in rows:
        by[r["pack"]] = by.get(r["pack"], 0) + 1
    skel = _skeletons()
    folders = []
    for pack in sorted(by):
        folder = pack[len("pack::"):]
        f = {"pack": pack, "folder": folder, "name": _pretty_folder(folder),
             "clips": by[pack]}
        if pack in skel:
            f["skeletons"] = skel[pack]
        folders.append(f)
    return {"rig_body": rig_rel() or None,
            "rig_note": "the preview body for Character-Creator-family "
                        "clips. It does NOT fit every clip: each folder "
                        "lists its own `skeletons` (family, bone count and "
                        "the character files in this library whose bones "
                        "match); null = no rig in this library",
            "measured": bool(rows),
            "folders": folders}


def search(params: dict) -> dict:
    """All animation clips, searched like every other section: every query
    word must match (tier 1 = all as whole words of the clip title, tier 2
    = via folder words, part of a longer word or an alias); only when no
    clip matches every word are single-word matches served (tier 3,
    mode 'or-fallback'). Clips of a RELATED motion ('walk' -> jog, run)
    follow at the end as tier 3 and are not counted in `exact`.

    Measured facts per clip (from `pharos.py measure`): duration_s, fps,
    frames, root_motion (true/false/null), family, bones, has_mesh.
    Filters: min_dur / max_dur (seconds; unmeasured clips are excluded
    and counted in unmeasured_excluded), root_motion=1|0, family=."""
    P = Params(params)
    q_raw = P.s("q").strip()
    q = q_raw.lower()
    prefix = _anim_prefix()
    # `packs`: pack ids, pipe-separated; the folder spelling the tree also
    # shows ('<section>/Walks') is accepted. An entry that names no pack
    # was dropped silently and the UNFILTERED list came back.
    packs = []
    for p in (x.strip() for x in P.s("packs").split("|")):
        if p:
            packs.append(p if p.startswith("pack::") else "pack::" + p)
    page, size = P.page_size(24)
    min_dur, max_dur = P.num("min_dur", 0.0), P.num("max_dur", 1e9)
    dur_filter = min_dur > 0 or max_dur < 1e9
    want_rm = P.s("root_motion").strip().lower()
    want_family = P.s("family").strip().lower()
    rows = clip_rows()
    if packs:
        known = {r["pack"] for r in rows}
        for p in packs:
            if p not in known:
                P.warn(f"packs: {p!r} is no animation pack (ids: /api/anim/tree)")
        # none left: match nothing (no pack has the empty id), never all
        packs = [p for p in packs if p in known] or [""]
        rows = [r for r in rows if r["pack"] in packs]
    unmeasured = 0
    if dur_filter or want_rm or want_family:
        kept = []
        for r in rows:
            if dur_filter:
                if r.get("duration_s") is None:
                    unmeasured += 1
                    continue
                if not (min_dur <= r["duration_s"] <= max_dur):
                    continue
            if want_rm in ("1", "true", "yes") and r.get("root_motion") != 1:
                continue
            if want_rm in ("0", "false", "no") and r.get("root_motion") != 0:
                continue
            if want_family and (r.get("family") or "").lower() != want_family:
                continue
            kept.append(r)
        rows = kept

    query = parse_query(q_raw, P)
    if query.empty:
        # every token was dropped (single letters / punctuation) -- such a
        # query must match nothing, never the whole library
        return P.done(listing(q, page, size, 0, "and", [], key="clips",
                              root=config.LIBRARY_ROOT.as_posix()))
    for r in rows:
        base = r["rel"].rsplit("/", 1)[-1].rsplit(".", 1)[0]
        r["folder"] = r["pack"][len(prefix):]
        r["title"] = " ".join(
            {"f": "female", "m": "male"}.get(t, t)
            for t in re.split(r"[-_]+", base))
        # the folder path between the section and the file carries meaning
        # the file name does not ('UN05/Root' = UE5 skeleton, root motion)
        path = r["rel"].rsplit("/", 1)[0] if "/" in r["rel"] else ""
        r["_ctx"] = tm.searchable(tm.stems(path), tm.tokens(path))
    name_of = lambda r: r["title"]                            # noqa: E731
    matched, mode = match_rows(rows, query, name_of, lambda r: r["_ctx"],
                                glued=True)
    exact = len(matched) if (query and mode == "and") else 0
    if not query:
        exact = len(matched)
    if mode == "and":
        matched.sort(key=lambda e: (e["tier"], -e["score"], e["r"]["folder"],
                                    e["r"]["title"]))
    if query:
        # related motions from the same concept cluster, after the matches
        related = related_words(query, CLUSTERS)
        have = {id(e["r"]) for e in matched}
        tail = [{"r": r, "tier": 3} for r in rows if id(r) not in have
                and related & tm.name_forms(r["title"])[0]
                and not tm.excluded(query, r["title"], r["_ctx"])]
        tail.sort(key=lambda e: (e["r"]["folder"], e["r"]["title"]))
        matched = matched + tail
    items = []
    for e in page_of(matched, page, size):
        r = e["r"]
        key = preview_key(r["rel"])
        pv = (config.PREVIEW_DIR / (key + ".webm")).is_file()
        rate = None
        meta = config.PREVIEW_DIR / (key + ".json")
        if meta.is_file():
            try:
                rate = json.loads(meta.read_text(encoding="utf-8")).get("rate")
            except (OSError, ValueError):
                rate = None
        item = {"rel": r["rel"], "pack": r["pack"], "folder": r["folder"],
                "title": r["title"],
                "name": r["title"],   # alias: every other section uses name
                "bytes": r["bytes"], "tier": e["tier"],
                "preview": pv, "rate": rate, "key": key,
                "duration_s": r.get("duration_s"), "fps": r.get("fps"),
                "frames": r.get("frames"),
                "root_motion": (None if r.get("root_motion") is None
                                else bool(r["root_motion"])),
                "family": r.get("family"), "bones": r.get("bones"),
                "has_mesh": bool(r.get("has_mesh"))}
        items.append(item)
    total = len(matched)
    resp = listing(q, page, size, total,
                   "or-fallback" if (query and exact == 0 and total) else "and",
                   items, key="clips", exact=exact,
                   # a clip's file is root + "/" + rel
                   root=config.LIBRARY_ROOT.as_posix())
    if items:
        # the character files a clip can play on, per folder on this page
        # (the same skeleton match /api/anim/tree lists): finding a body
        # used to take a second call and a guess
        skel = _skeletons()
        resp["bodies"] = {               # keyed like each clip's `pack`
            pk: [{"family": rec["family"], "subfolders": rec["subfolders"],
                  "bodies": rec["bodies"]} for rec in skel[pk]]
            for pk in dict.fromkeys(it["pack"] for it in items)
            if skel.get(pk)}
    if dur_filter:
        resp["unmeasured_excluded"] = unmeasured
    suggest(resp, query, rows, name_of, matched[0]["tier"] if matched else 0)
    return P.done(resp)


def store_preview(rel: str, webm: bytes, rate: float = 0.0) -> str:
    """Keep the preview loop a page rendered for a clip (and the speed it
    was filmed at); returns its key, the name /preview/<key>.webm serves."""
    config.PREVIEW_DIR.mkdir(parents=True, exist_ok=True)
    key = preview_key(rel)
    (config.PREVIEW_DIR / (key + ".webm")).write_bytes(webm)
    if rate > 0:
        (config.PREVIEW_DIR / (key + ".json")).write_text(json.dumps({"rate": rate}), encoding="utf-8")
    return key
