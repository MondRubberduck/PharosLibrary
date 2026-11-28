"""The models section (/api/meshes...): geometry-aware search and the
full record of a chosen model -- what an agent needs to build a scene.
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Optional
from urllib.parse import quote as url_quote

from asset_service import api_collection, api_library, config, db, served_files, library_map, sheets
from asset_service import textmatch as tm
from asset_service.api_common import Params, parse_query, suggest


_EMPTY_RECIPE = {"slots": [], "primary": {}, "resolved": False,
                 "primary_slot": None}


# what matching and a list item need; the heavy JSON columns (recipe,
# materials: ~40 MB on a 12k-mesh library) are read only for the rows that
# are actually returned
# 'SM_Crate_LOD1', 'Tree LOD2'; 'UCX_Wall', 'Rock_Collision'; 'Rock_col'
_LOD_RE = re.compile(r"(?:^|[^a-z0-9])lod[ _-]?(\d{1,2})(?![0-9])", re.I)


_COLLIDER_RE = re.compile(
    r"(?:^|[^a-z0-9])(?:ucx|ubx|ucp|usp|collider|collision)(?:[^a-z0-9]|$)",
    re.I)


# a bare 'col' only as a separate word of the RAW name: the prettified
# name splits camelCase, and a model named 'PaperCol' became a collider
_COL_RE = re.compile(r"(?:^|[_.\s-])col(?:[_.\s-]|\d|$)", re.I)


# an advertising billboard is a real 3D model; an impostor is a stand-in
_CARD_RE = re.compile(r"impost[eo]r", re.I)


def _mesh_flags(r: dict) -> None:
    """Rows an agent rarely wants when it asks for the lowest-poly or the
    biggest model: a lower LOD copy, a collision hull, a flat card (a
    2-triangle billboard or decal, an impostor). Read from the names and
    the box."""
    text = f"{r.get('name') or ''} {r.get('object_name') or ''}"
    raw = r.get("object_name") or Path(r.get("fbx") or "").stem
    m = _LOD_RE.search(text)
    r["_lod"] = int(m.group(1)) if m else 0
    # the same model without its LOD word: a LOD1 is a lower copy only
    # where its pack also holds the full one (_mesh_light_rows checks)
    r["_base"] = _LOD_RE.sub(" ", r.get("name") or "").strip().lower()
    r["_collider"] = bool(_COLLIDER_RE.search(text) or _COL_RE.search(raw))
    box = (r.get("bbox_x"), r.get("bbox_y"), r.get("bbox_z"))
    r["_card"] = bool(_CARD_RE.search(text)) or (
        r.get("triangles") is not None and r["triangles"] <= 12
        and None not in box and min(abs(b) for b in box) < 0.001)


_MESH_LIGHT = ("id,name,pack,source,kind,fbx,on_disk,triangles,bbox_x,"
               "bbox_y,bbox_z,max_dim,texture_count,tags,meta")


_MESH_HEAVY = ("id", "vertices", "submeshes", "materials", "recipe",
               "bbox_min_x", "bbox_min_y", "bbox_min_z",
               "bbox_max_x", "bbox_max_y", "bbox_max_z")


_MESH_SORTS = ("relevance", "name", "max_dim", "-max_dim",
               "triangles", "-triangles")


def _mesh_light_rows() -> list:
    """Every mesh row WITHOUT its heavy JSON columns. Each request used to
    SELECT * and json-decode recipe + materials + texture_files of ALL rows
    (56 MB, ~0.7 s) before filtering -- for an answer of 8 items."""
    conn = db.connect(config.DB_PATH)
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(meshes)")}
        if not cols:
            return []       # table not created yet (importer skipped)
        wired = ("(instr(recipe,'\"resolved\":true')"
                 "+instr(recipe,'\"resolved\": true'))>0"
                 if "recipe" in cols else "0")
        obj = "object_name" if "object_name" in cols else "NULL"
        facts = "facts" if "facts" in cols else "NULL"
        rows = [dict(r) for r in conn.execute(
            f"SELECT {_MESH_LIGHT},{obj} AS object_name,{wired} AS wired,"
            f"{facts} AS facts FROM meshes ORDER BY pack, name")]
    except sqlite3.OperationalError:
        rows = []
    finally:
        conn.close()
    for r in rows:
        for key, kind in (("tags", list), ("meta", dict), ("facts", dict)):
            try:
                v = json.loads(r.get(key) or "null")
            except (ValueError, TypeError):
                v = None
            r[key] = v if isinstance(v, kind) else kind()
        # the object's own name is a name too: agents paste
        # 'KB3D_XYZ_PropFuseBox_A_grp' or 'SM_Wagon', and the prettified
        # name alone lacked their prefix and code words
        obj = r.get("object_name")
        if obj and obj != r["name"]:
            r["_mname"] = f"{r['name']} {obj}"
    _mesh_keys(rows)
    look = library_map.Lookup(api_library.tag_rows())
    for r in rows:
        r["_ptag"] = look(r["_file"])
        _mesh_flags(r)
    full = {(r["pack"], r["_base"]) for r in rows if not r["_lod"]}
    for r in rows:
        if r["_lod"] and (r["pack"], r["_base"]) not in full:
            r["_lod"] = 0          # its only copy: it IS the model
    lods: dict = {}
    for r in rows:
        if r["_lod"]:
            k = (r["pack"], r["_base"])
            lods[k] = lods.get(k, 0) + 1
    for r in rows:
        r["_lods"] = 0 if r["_lod"] else lods.get((r["pack"], r["_base"]), 0)
        # a flat quad is flagged `card` but only an impostor is ranked
        # down: the same rule marks real 2-triangle floors and wall planes
        r["_junk"] = bool(r["_lod"] or r["_collider"] or _CARD_RE.search(
            f"{r.get('name') or ''} {r.get('object_name') or ''}"))
    return rows


def _mesh_heavy(ids: list) -> dict:
    """id -> heavy columns, for the handful of rows being returned."""
    out: dict = {}
    if not ids:
        return out
    conn = db.connect(config.DB_PATH)
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(meshes)")}
        want = [c for c in _MESH_HEAVY if c in cols]
        for i in range(0, len(ids), 400):          # SQLite variable limit
            chunk = ids[i:i + 400]
            for r in conn.execute(
                    f"SELECT {','.join(want)} FROM meshes WHERE id IN "
                    f"({','.join('?' * len(chunk))})", chunk):
                out[r["id"]] = dict(r)
    except sqlite3.OperationalError:
        pass
    finally:
        conn.close()
    for h in out.values():
        try:
            h["materials"] = json.loads(h.get("materials") or "[]")
        except (ValueError, TypeError):
            h["materials"] = []
        try:
            h["recipe"] = json.loads(h.get("recipe") or "null")
        except (ValueError, TypeError):
            h["recipe"] = None
        if not isinstance(h["recipe"], dict):
            h["recipe"] = dict(_EMPTY_RECIPE)
    return out


def _mesh_keys(rows: list) -> None:
    """Give every row its stable `key`: the library-relative file path,
    plus '#<object name>' when that file holds more than one indexed
    object (a .blend or a multi-object FBX). Ids are positional and change
    at every import, and (pack, name) is ambiguous for some rows; this
    pair is unique and survives rebuilds and a move of the library."""
    count: dict = {}
    for r in rows:
        r["_file"] = served_files.lib_rel(r["fbx"])
        k = r["_file"].lower()
        count[k] = count.get(k, 0) + 1
    for r in rows:
        r["container"] = count[r["_file"].lower()] > 1
        r["key"] = (r["_file"] + "#" + (r.get("object_name") or r["name"] or "")
                    if r["container"] else r["_file"])


def _mesh_item(r: dict, tier: int) -> dict:
    """The SHORT list item: what an agent needs to choose.
    The material recipe is 60-80% of a full item and only matters for the
    few meshes that get picked -- ask for it with detail=1 or
    /api/meshes/item?key=...

    A third of the item used to repeat itself: `fbx` was `key` with the
    library root in front, `max_dim_m` and `height_m` are read off
    `bbox_m` (Z-up: z is the height), `id` changes at every import and
    `on_disk` was 1 on every row. The answer carries `root` once; full
    records carry `fbx` and `id`. About 370 bytes (~90 tokens)."""
    item = {
        "key": r["key"], "name": r["name"], "pack": r["pack"],
        "source": r["source"], "kind": r["kind"],
        # Z-up; null when nothing measured the file (a .blend without the
        # Blender measure): a zero box read as "0.00 m" on the Models page
        "bbox_m": ([r["bbox_x"], r["bbox_y"], r["bbox_z"]]
                   if (r["bbox_x"] or r["bbox_y"] or r["bbox_z"]) else None),
        "triangles": r["triangles"],
        "texture_count": r["texture_count"],
        "wired": bool(r.get("wired")),    # a resolved material recipe exists
        "themes": r["meta"].get("themes") or [],
        "tier": tier,
    }
    if r["_file"] and r["_file"] == (r["fbx"] or "").replace("\\", "/"):
        # outside every library root (a scanned outside folder): the key is
        # already the absolute path, so root + key does not apply
        item["fbx"] = r["_file"]
    if not r["on_disk"]:
        # the index lists the file, but it was not there when indexed
        item["missing_file"] = True
    if r.get("_lod"):
        item["lod"] = r["_lod"]           # a lower-detail copy (LOD0 = full)
    if r.get("_collider"):
        item["collider"] = True           # a collision hull, not a model
    if r.get("_card"):
        item["card"] = True               # flat: billboard, decal, floor quad
    if r.get("container"):
        # the file holds several objects: this one's exact name is needed
        # to import it (names above are prettified)
        item["container"] = True
        item["object_name"] = r.get("object_name") or r["name"]
    if (r["meta"].get("facets") or {}).get("dim_suspect"):
        item["dim_suspect"] = True
    f = r.get("facts") or {}
    if f.get("pivot"):
        item["pivot"] = f["pivot"]        # where the origin sits in the box
    if f.get("units"):
        item["units"] = f["units"]        # the source file's unit
    if f.get("up_axis"):
        item["up_axis"] = f.get("geo_up_axis") or f["up_axis"]
    if f.get("skin") or r["kind"] == "SkeletalMesh":
        item["skin"] = True               # a skinned character
        if f.get("bones"):
            item["bones"] = f["bones"]
    if f.get("scale_suspect"):
        item["scale_suspect"] = True      # over 60 m or under 1 cm
    if f.get("category_hint"):
        item["category"] = "/".join(f["category_hint"])
    if r.get("_lods"):
        item["lods"] = r["_lods"]         # lower-detail copies in the pack
    render = sheets.tile_url(r["key"])
    if render:
        item["render"] = render           # a 256 px picture of this model
    pt = r.get("_ptag")             # the owner's pack tags, when set
    if pt and pt["styles"]:
        item["styles"] = pt["styles"]
    if pt and pt["tags"]:
        item["pack_tags"] = pt["tags"]
    return item


def _mesh_full(r: dict, tier: int, heavy: dict) -> dict:
    """The full item: short item + recipe, material names, placement
    corners, the absolute `fbx`, the registry `id` and `view_url`."""
    h = heavy or {}
    item = _mesh_item(r, tier)
    mats = h.get("materials")
    fbx = (r["fbx"] or "").replace("\\", "/")     # one spelling, not three
    item.update({
        "id": r["id"], "fbx": fbx,
        "vertices": h.get("vertices"), "submeshes": h.get("submeshes"),
        "materials": mats if isinstance(mats, list) else [],
        "object_name": r.get("object_name") or None,
        "format": Path(r["fbx"] or "").suffix.lower().lstrip("."),
        "view_url": "/viewer?file=" + url_quote(fbx),
        **mesh_extras({**r, **h}),
    })
    return item


def mesh_extras(r: dict) -> dict:
    """Manifest-derived fields added 2026-09-16 (additive to the mesh item).

    `hero_textures` keeps its old shape (role -> absolute map path) but is now
    read out of the real per-slot wiring instead of guessed from the flat
    `texture_files` list, which gave every mesh of a pack the same recipe (e.g.
    one inspected mansion pack: its first eight meshes all resolved to the
    same debris texture). A mesh
    whose wiring did not resolve gets {} -- an absent recipe, not a wrong one.
    `recipe` is the full per-slot truth; `bbox_min`/`bbox_max` are the file's
    own corners in metres (Z-up), `placed_bbox` the corners where the builder
    puts the model (see placed_bbox), or None when there is no box.
    """
    recipe = r.get("recipe")
    if not isinstance(recipe, dict):
        recipe = dict(_EMPTY_RECIPE)
    hero = {}
    if recipe.get("resolved"):
        primary = recipe.get("primary") or {}
        for role, path in primary.items():
            if role in ("packed_channels", "other", "mask", "albedo_alpha"):
                continue          # not a named material map
            hero[role] = path
        if "opacity" in hero:
            hero["alpha"] = hero["opacity"]      # legacy bucket name
        if "packed" in hero and primary.get("packed_channels"):
            hero["packed_channels"] = primary["packed_channels"]
    meta = r.get("meta") or {}
    try:
        facts = json.loads(r.get("facts") or "{}") if isinstance(r.get("facts"), str) \
            else (r.get("facts") or {})
    except ValueError:
        facts = {}
    return {
        "dim_suspect": bool((meta.get("facets") or {}).get("dim_suspect")),
        "recipe": recipe, "hero_textures": hero,
        "bbox_min": _bbox_triple(r, "bbox_min"),
        "bbox_max": _bbox_triple(r, "bbox_max"),
        "placed_bbox": placed_bbox(r, facts)}


def _bbox_triple(r: dict, prefix: str):
    """[x, y, z] for bbox_min/bbox_max, or None if the manifest had no box."""
    vals = [r.get(f"{prefix}_{ax}") for ax in ("x", "y", "z")]
    return None if all(v is None for v in vals) else vals


def placed_bbox(r: dict, facts) -> Optional[list]:
    """[[min], [max]] in metres, Z-up, where the builder puts the model
    when it is placed at the origin without rotation or scale. The
    measure takes every mesh through its node transforms and drops the
    one loose root's translation, as the builder does, so the measured
    corners ARE the placed corners for FBX and glTF (one loose object: its
    origin at the position; several: their layout kept). An OBJ holding
    one object is re-pivoted to the centre of its footprint on its base.
    None for a row that was not measured from the file (no pivot fact: a
    manifest row whose exported file was never scanned)."""
    lo, hi = _bbox_triple(r, "bbox_min"), _bbox_triple(r, "bbox_max")
    if not lo or not hi or any(v is None for v in lo + hi):
        return None
    facts = facts or {}
    if not facts.get("pivot"):
        return None
    r4 = lambda v: round(float(v), 4)                                 # noqa: E731
    if Path(r.get("fbx") or "").suffix.lower() == ".obj" and (facts.get("mesh_models") or 1) == 1:
        size = [float(h) - float(l) for l, h in zip(lo, hi)]
        return [[r4(-size[0] / 2), r4(-size[1] / 2), 0.0], [r4(size[0] / 2), r4(size[1] / 2), r4(size[2])]]
    return [[r4(v) for v in lo], [r4(v) for v in hi]]


def _spread_packs(entries: list) -> None:
    """Order AND matches by relevance, then deal them out pack by pack.

    Results used to be sorted by pack name: weak matches from an early
    pack came before exact ones, and for 'wall' 44 of the first 50 came
    from one pack out of 945 matches. Within a tier every pack now
    contributes its best match first, then its second best, and so on."""
    entries.sort(key=lambda e: (e["tier"], e["r"].get("_junk", False),
                                -e["score"], len(e["r"]["name"] or ""),
                                (e["r"]["name"] or "").lower(),
                                e["r"]["pack"] or ""))
    # lower LODs, collision hulls and flat cards are dealt out after
    # every real model of the tier, not as a pack's first turn
    seen: dict = {}
    for e in entries:
        junk = e["r"].get("_junk", False)
        k = (e["tier"], junk, e["r"]["pack"])
        e["turn"] = seen.get(k, 0)
        seen[k] = e["turn"] + 1
    entries.sort(key=lambda e: (e["tier"], e["r"].get("_junk", False),
                                e["turn"]))                 # stable


def search(params: dict) -> dict:
    """Geometry-aware mesh search.

    Filters: q (name words, stem-aware, '-word' excludes; the owner's pack
    tags count as words), pack, source, kind, theme, style (the owner's
    pack tags: Photorealistic, Stylized, Low Poly; a comma list needs
    all), min_dim/max_dim (metres, on the largest axis),
    min_h/max_h (bbox Z: the registry is Z-up), max_tri (triangle
    budget), textures=1 (only textured), folder (a library map folder:
    models below it), pivot (base-centre | corner |
    centre | top | outside | other: where the origin sits), skin=1|0
    (skinned characters only / none), lod=0 (no lower-detail copies),
    units (cm | m | in ...: the source file's unit), sort, page, size.
    Items are SHORT by default; detail=1 adds recipe, material names and
    corners. Size and triangle filters exclude rows without that
    measurement (unknown triangles are NULL) and disclose the count as
    `unmeasured_excluded`; pivot and units filters exclude unmeasured
    rows the same way.
    """
    P = Params(params)
    q_raw = P.s("q").strip()
    q = q_raw.lower()
    pack = P.s("pack")
    source = P.s("source")
    kind = P.s("kind")
    theme = P.s("theme", "themes")
    want_styles = []
    for s in P.s("style", "styles").split(","):
        if s.strip():
            m = library_map.marker(s)
            if not m:
                P.warn(f"style={s.strip()!r} is not a style; use one of: "
                       f"{', '.join(library_map.MARKERS)} (0 results)")
            want_styles.append(m)
    min_dim, max_dim = P.num("min_dim", 0.0), P.num("max_dim", 1e9)
    min_h, max_h = P.num("min_h", 0.0), P.num("max_h", 1e9)
    max_tri = P.num("max_tri", 1e12)
    only_tex = P.flag("textures")
    want_folder = P.s("folder").replace("\\", "/").strip("/").lower()
    want_pivot = P.s("pivot").strip().lower()
    want_skin = P.s("skin").strip().lower()
    want_units = P.s("units").strip().lower()
    lod0_only = P.s("lod").strip() == "0"
    detail = P.flag("detail")
    sort = P.s("sort")
    page, size = P.page_size(20)
    if sort and sort not in _MESH_SORTS:
        P.warn(f"sort={sort!r} is not supported and was ignored; "
               f"use one of: {', '.join(_MESH_SORTS)}")
        sort = ""

    query = parse_query(q_raw, P)
    if query.empty:
        # every token was dropped -- match nothing, never the whole library
        return P.done({"total": 0, "exact": 0, "mode": "and", "page": page,
                       "size": size, "q": q,
                       "root": config.LIBRARY_ROOT.as_posix(), "items": []})

    # a dimension/height/triangle filter is a MEASUREMENT query: rows
    # without that measurement must be EXCLUDED, never silently passed
    # through (unmeasured assets with max_dim 0 once won every size filter)
    dim_filter = (min_dim > 0 or max_dim < 1e9)
    h_filter = (min_h > 0 or max_h < 1e9)
    tri_filter = max_tri < 1e12
    unmeasured = 0

    rows = _mesh_light_rows()
    pack = P.pick("pack", pack, {r["pack"] for r in rows})
    kind = P.pick("kind", kind, {r["kind"] for r in rows})
    source = P.pick("source", source, {r["source"] for r in rows})
    pack_l, kind_l, source_l = pack.lower(), kind.lower(), source.lower()
    # theme=: one theme or a comma list (any of them); names as listed by
    # /api/meshes/themes, letter case ignored
    themes = set()
    if theme:
        have = {t for r in rows for t in (r["meta"].get("themes") or [])}
        themes = {P.pick("theme", t, have) for t in theme.split(",")
                  if t.strip()}

    def words_match(r) -> bool:
        """Every query word matches (and no '-word' excludes) -- for rows a
        filter removed before the words were checked."""
        meta, pt = r["meta"], r.get("_ptag")
        name = r.get("_mname") or r["name"] or ""
        ctx = tm.searchable(r["tags"], meta.get("stems"), meta.get("themes"))
        extra = tm.searchable(meta.get("ctx"), pt["words"] if pt else ())
        if tm.excluded(query, name, ctx, extra):
            return False
        return not query or all(tm.hits(query, name, ctx, extra))

    matched = []        # every query word matches
    partial = []        # only some do: served as OR fallback
    filtered = []       # removed by a filter: told about when nothing is left
    unknown = []        # a measurement filter cannot judge them (unmeasured)
    for r in rows:
        meta = r["meta"]
        pt = r.get("_ptag")
        out = bool(
            (pack and (r["pack"] or "").lower() != pack_l)
            or (source and (r["source"] or "").lower() != source_l)
            or (kind and (r["kind"] or "").lower() != kind_l)
            or (themes and not themes & set(meta.get("themes") or []))
            or (want_styles and not (pt and all(s in pt["styles"]
                                                for s in want_styles))))
        ptw = pt["words"] if pt else ()
        if not out and only_tex and not r["texture_count"]:
            out = True
        if not out and want_folder:
            f_low = (r.get("_file") or "").lower()
            if not (f_low == want_folder or f_low.startswith(want_folder + "/")):
                out = True
        facts = r.get("facts") or {}
        fact_unknown = False
        if not out and lod0_only and r.get("_lod"):
            out = True
        skinned = bool(facts.get("skin")) or (r["kind"] or "") == "SkeletalMesh"
        if not out and want_skin in ("1", "true", "yes") and not skinned:
            out = True
        if not out and want_skin in ("0", "false", "no") and skinned:
            out = True
        if not out and want_pivot:
            if not facts.get("pivot"):
                fact_unknown = True
            elif facts["pivot"].lower() != want_pivot:
                out = True
        if not out and want_units:
            if not facts.get("units"):
                fact_unknown = True
            elif facts["units"].lower() != want_units:
                out = True
        if fact_unknown and not out:
            unknown.append(r)
            continue
        if not out and tri_filter and r["triangles"] is not None \
                and r["triangles"] > max_tri:
            out = True
        unmeasured_row = False
        if not out and (dim_filter or h_filter):
            if not r["max_dim"]:
                unmeasured_row = True
            elif not (min_dim <= r["max_dim"] <= max_dim):
                out = True
            # height is Z; a measured zero height fails min_h (a bbox_y
            # guard here once let zero-height rows pass every filter)
            elif h_filter and not (min_h <= (r["bbox_z"] or 0) <= max_h):
                out = True
        if not out and not unmeasured_row and tri_filter:
            if r["triangles"] is None:        # unknown, never 0
                unmeasured_row = True
        if out or unmeasured_row:
            (filtered if out else unknown).append(r)
            continue
        name = r.get("_mname") or r["name"] or ""
        if not query:
            if not (query.exclude and tm.excluded(
                    query, name, tm.searchable(r["tags"], meta.get("stems"),
                                               meta.get("themes")),
                    tm.searchable(meta.get("ctx"), ptw))):
                matched.append({"r": r, "tier": 0, "score": 0, "_hits": []})
            continue
        ctx = tm.searchable(r["tags"], meta.get("stems"), meta.get("themes"))
        extra = tm.searchable(meta.get("ctx"), ptw)
        if tm.excluded(query, name, ctx, extra):
            continue
        hits = tm.hits(query, name, ctx, extra)
        if all(hits):
            matched.append({"r": r, "tier": tm.tier(hits),
                            "score": sum(hits) + tm.bonus(query, name),
                            "_hits": hits})
        elif any(hits):
            partial.append({"r": r, "tier": 3, "score": sum(hits),
                            "_hits": hits})

    # the unmeasured rows that MATCH: counting every unmeasured row of the
    # library reported hidden rows that had nothing to do with the query
    unmeasured = sum(1 for r in unknown if words_match(r))

    mode = "and"
    if query and not matched and filtered:
        # the words match, the filters removed it: a silent switch to the
        # partial matches below once put sci-fi chairs into a medieval room
        n_out = sum(1 for r in filtered if words_match(r))
        if n_out:
            used = ", ".join(
                f"{k}={v[0]}" for k, v in params.items()
                if k in _MESH_FILTERS and v and v[0]
                and v[0].strip().lower() not in ("0", "false", "no", "off"))
            P.warn(f"{n_out} model(s) match every query word but not your "
                   f"filters ({used}); "
                   + ("the items below match only SOME words"
                      if partial else "nothing passes them"))
    if query and not matched and partial:
        # AND found nothing: the query was a list, not a phrase ("lamp sign
        # hydrant"). Serve rows that hit SOME word, ranked by word rarity.
        matched = partial
        tm.rarity_rank(matched, query)
        mode = "or-fallback"

    # max_dim = largest first (the 0.x meaning), -max_dim = smallest first;
    # triangles = fewest first, -triangles = most first. A sort orders the
    # matches WITHIN each relevance tier (sorted by triangles alone, eleven
    # logs and loaves came before the first cart), lower LODs, collision
    # hulls and flat cards after real models; unmeasured rows come last.
    if sort in ("max_dim", "-max_dim"):
        sign = -1 if sort == "max_dim" else 1
        matched.sort(key=lambda e: (e["tier"], not e["r"]["max_dim"],
                                    e["r"]["_junk"],
                                    sign * (e["r"]["max_dim"] or 0)))
    elif sort in ("triangles", "-triangles"):
        sign = 1 if sort == "triangles" else -1
        matched.sort(key=lambda e: (e["tier"],
                                    e["r"]["triangles"] is None,
                                    e["r"]["_junk"],
                                    sign * (e["r"]["triangles"] or 0)))
    elif sort == "name" or not query:
        matched.sort(key=lambda e: (e["r"]["pack"] or "",
                                    (e["r"]["name"] or "").lower()))
    elif mode == "and":
        _spread_packs(matched)
    # (an OR fallback keeps its rarity order)

    total = len(matched)
    exact = total if mode == "and" else 0
    lo = (page - 1) * size
    window = matched[lo:lo + size]
    not_returned = []
    if detail:
        items, not_returned = _full_items(
            [(e["r"], e["tier"]) for e in window], P)
    else:
        items = [_mesh_item(e["r"], e["tier"]) for e in window]
    resp = {"total": total, "exact": exact, "mode": mode,
            "page": page, "size": size, "q": q,
            # a model's file is root + "/" + key (a container key minus
            # its last '#object'; a key outside the library is absolute)
            "root": config.LIBRARY_ROOT.as_posix(), "items": items}
    if not_returned:
        resp["not_returned"] = not_returned
    if query and page == 1 and not pack:
        # one pack asked for: purchases elsewhere are not the question
        owned = _owned_not_downloaded(q_raw, want_styles)
        if owned is not None:
            resp["owned_not_downloaded"] = owned
    if query and total > len(items):
        # where the matches are: narrow with pack= instead of paging
        by_pack: dict = {}
        for e in matched:
            by_pack[e["r"]["pack"]] = by_pack.get(e["r"]["pack"], 0) + 1
        resp["packs"] = [{"pack": k, "n": v} for k, v in sorted(
            by_pack.items(), key=lambda kv: (-kv[1], kv[0] or ""))[:10]]
    suggest(resp, query, rows, lambda r: r["name"] or "",
             matched[0]["tier"] if matched else 0)
    if dim_filter or h_filter or tri_filter or want_pivot or want_units:
        # disclose the hidden set: rows excluded because no measurement
        # exists (the agent should know it is filtering over measured
        # assets only, and how much it cannot see)
        resp["unmeasured_excluded"] = unmeasured
    return P.done(resp)


# purchase groups that are not 3D models an agent can place, or whose
# store listing is gone
_NOT_REQUESTABLE = ("tool", "print", "listing removed")


def _owned_not_downloaded(q_raw: str, styles=()):
    """Purchases the owner has but has not downloaded that match every
    query word and the search's style. Model search lists files on disk
    only, so this is where an agent learns that a match is one download
    away and can ask the owner for it instead of settling or modelling.
    `total: 0` means "checked, none"; None (no block) means the purchase
    list could not be read. Model themes and size filters do not apply:
    they are model facts a purchase does not have yet (most theme names,
    e.g. 'structure' or 'prop', are no words of any purchase)."""
    words = [q_raw]
    if "Stylized" in styles:
        words.append("stylized")
    if "Low Poly" in styles:
        words.append("low poly")
    if "Photorealistic" in styles:
        words.append("-stylized -low-poly")
    q_all = " ".join(w for w in words if w)
    try:
        c = api_collection.search({"q": [q_all], "avail": ["notdown"],
                                  "size": ["500"]})
    except Exception:  # noqa: BLE001 -- no purchase list must not break a model search
        return None
    if c.get("mode") != "and":
        return {"total": 0}
    hits = [i for i in c.get("items") or []
            if not any(w in (i.get("group") or "").lower()
                       for w in _NOT_REQUESTABLE)]
    if not hits:
        return {"total": 0}
    return {"total": len(hits),
            "items": [{"id": i["id"], "name": i["name"], "store": i["store"],
                       "group": i["group"], "image_count": i["image_count"],
                       "url": i["url"]} for i in hits[:3]],
            "more": "/api/collection/items?avail=notdown&q=" + url_quote(q_all)}


_MESH_FILTERS = ("pack", "source", "kind", "theme", "themes", "style",
                 "styles", "min_dim", "max_dim", "min_h", "max_h", "max_tri",
                 "textures", "pivot", "skin", "lod", "units", "folder")


_FULL_BUDGET = 80_000      # bytes of full records per answer (~20k tokens)


_FULL_MAX_KEYS = 50


def _full_items(entries: list, P=None) -> tuple:
    """Full records for (row, tier) pairs, kept under _FULL_BUDGET bytes.

    One building's recipe can be 100 KB; ten of them were a 240 KB answer
    that an agent's tool limit (about 25,000 tokens) turned into an error.
    Records past the budget are not dropped silently: their keys come
    back in `not_returned`, to ask for again."""
    heavy = _mesh_heavy([r["id"] for r, _ in entries])
    items, rest, used = [], [], 0
    for r, tier in entries:
        if rest:
            rest.append(r["key"])
            continue
        item = _mesh_full(r, tier, heavy.get(r["id"]))
        n = len(json.dumps(item, ensure_ascii=False))
        if items and used + n > _FULL_BUDGET:
            rest.append(r["key"])
            continue
        items.append(item)
        used += n
    if rest and P is not None:
        P.warn(f"{len(rest)} full record(s) not returned to keep this answer "
               f"under ~{_FULL_BUDGET // 4000}k tokens: ask again for the keys "
               "in not_returned")
    return items, rest


def item(params: dict) -> dict:
    """Full items (recipe, material names, corners) for the
    meshes an agent has CHOSEN: ?key=<key> (repeatable) or ?id=<id>.
    Search results stay short; this is where the recipe lives.

    A key is percent-encoded as a whole in a URL ('#' -> %23). A key that
    arrives cut at its '#' (a client dropped the fragment) names a
    multi-object file: the answer then lists that file's object keys as
    `candidates` instead of a bare 404. An absolute file path is accepted
    as a key."""
    P = Params(params)
    keys = [k for k in (params.get("key") or []) if k]
    P.used.update(("key", "id"))
    ids = set()
    for v in params.get("id") or []:
        try:
            ids.add(int(v))
        except ValueError:
            P.warn(f"id={v!r} is not a number: ignored")
    if not keys and not ids:
        return {"error": "bad id", "detail": "pass key=<key from a search "
                                               "result> (repeatable) or id="}
    over = keys[_FULL_MAX_KEYS:]
    keys = keys[:_FULL_MAX_KEYS]
    rows = _mesh_light_rows()
    by_key = {r["key"].lower(): r for r in rows}
    by_file: dict = {}
    for r in rows:
        if r.get("container"):
            by_file.setdefault(r["_file"].lower(), []).append(r["key"])
    found, missing, candidates = [], [], {}
    for k in keys:
        norm = served_files.lib_rel(k).lower()
        r = by_key.get(norm)
        if r is None:
            if norm in by_file:
                candidates[k] = by_file[norm][:50]
            missing.append(k)
        elif r not in found:
            found.append(r)
    for r in rows:
        if r["id"] in ids and r not in found:
            found.append(r)
    if not found:
        out = {"error": "not found", "missing": missing}
        if candidates:
            out["candidates"] = candidates
            out["detail"] = ("a key that names a multi-object file was cut at "
                             "its '#': percent-encode the whole key (%23)")
        return P.done(out)
    items, rest = _full_items([(r, 0) for r in found], P)
    out = {"items": items}
    if over:
        P.warn(f"at most {_FULL_MAX_KEYS} keys per call: {len(over)} not "
               "looked up (in not_returned)")
    if rest or over:
        out["not_returned"] = rest + over
    if missing:
        out["missing"] = missing
    if candidates:
        out["candidates"] = candidates
    return P.done(out)


def packs() -> dict:
    """Exact pack names + counts -- discover before filtering by pack.

    `slots_resolved` / `slots_total` / `wiring_ratio` are the pack's material
    wiring health as reported by its export manifest (Leartes) or derived from
    the `<material>_<suffix>` texture join (KitBash3D). `wiring_method` says
    which of those produced the number, and keeps "absent" apart from "present
    but not measured yet":
      "ue-param"     manifest present, with an engine-resolved `wiring` block
      "basename"     KitBash3D: derived from the `<material>_<suffix>` join
      "v1-manifest"  manifest file present, but it carries no `wiring` block
                     (a pre-relink export) -- ratio None, never fabricated
      "no-manifest"  no manifest file at all (CGTrader, TurboSquid, ...)
    The label is written by the importer (meshes_import), so a v1 manifest can
    no longer be mistaken for a pack that has no manifest on disk.

    `purchases` lists every purchase record whose folder holds files of the
    pack: its store images are the cheapest way to see what a pack looks
    like (/api/collection/item?id=...). Several purchases can share one
    folder, so it is a list, never a guess.
    """
    conn = db.connect(config.DB_PATH)
    rows = [dict(r) for r in conn.execute(
        "SELECT pack, source, COUNT(*) AS n, MAX(max_dim) AS tallest "
        "FROM meshes GROUP BY pack, source ORDER BY pack")]
    # the distinct folders of each pack's files (one sample file named only
    # the first sub-pack of a pack that spans several purchases)
    folders: dict = {}
    for pk, fbx in conn.execute("SELECT DISTINCT pack, fbx FROM meshes"):
        d = (fbx or "").replace("\\", "/").rsplit("/", 1)[0].lower()
        folders.setdefault(pk, set()).add(d)
    wiring: dict = {}
    if conn.execute("SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name='mesh_pack_wiring'").fetchone():
        wiring = {r["pack"]: dict(r) for r in conn.execute(
            "SELECT pack, slots_total, slots_resolved, wiring_ratio, method "
            "FROM mesh_pack_wiring")}
    try:
        bought = [dict(r) for r in conn.execute(
            "SELECT id, name, image_count, asset_path FROM collection "
            "WHERE asset_path IS NOT NULL AND asset_path != ''")]
    except sqlite3.OperationalError:
        bought = []         # no purchases table / older schema
    conn.close()
    for r in rows:
        w = wiring.get(r["pack"]) or {}
        r["slots_total"] = w.get("slots_total")
        r["slots_resolved"] = w.get("slots_resolved")
        r["wiring_ratio"] = w.get("wiring_ratio")
        r["wiring_method"] = w.get("method")
    # merge same-name packs that appear once per source (a pack with both
    # 'blend' and 'native' rows is ONE pack to a pack= filter caller)
    merged: dict = {}
    for r in rows:
        m = merged.setdefault(r["pack"], {**r, "sources": [], "n": 0})
        m["sources"].append(r["source"])
        m["n"] += r["n"]
        if r.get("tallest") and (not m.get("tallest")
                                 or r["tallest"] > m["tallest"]):
            m["tallest"] = r["tallest"]
    look = library_map.Lookup(api_library.tag_rows())
    for m in merged.values():
        m["source"] = "+".join(sorted(set(m.pop("sources")))) or None
        dirs = folders.get(m["pack"]) or set()
        styles, ptags = set(), []
        for d in dirs:
            pt = look(served_files.lib_rel(d) + "/f")
            if pt:
                styles.update(pt["styles"])
                ptags += [x for x in pt["tags"] if x not in ptags]
        if styles:
            m["styles"] = [s for s in library_map.MARKERS if s in styles]
        if ptags:
            m["pack_tags"] = ptags
        hits = []
        for b in bought:
            base = (b["asset_path"] or "").replace("\\", "/").rstrip("/").lower()
            if base and any(d == base or d.startswith(base + "/")
                            for d in dirs):
                # the image files themselves: /api/collection/item?id=
                hits.append({"id": b["id"], "name": b["name"],
                             "image_count": b["image_count"]})
        if hits:
            m["purchases"] = hits
    return {"packs": sorted(merged.values(), key=lambda m: m["pack"] or "")}


def themes() -> dict:
    counts: dict = {}
    for r in _mesh_light_rows():
        for t in (r["meta"].get("themes") or []):
            counts[t] = counts.get(t, 0) + 1
    return {"themes": [{"name": k, "n": v}
                       for k, v in sorted(counts.items(),
                                          key=lambda kv: -kv[1])]}
