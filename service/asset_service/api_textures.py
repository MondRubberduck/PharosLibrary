"""The textures section (/api/textures/...): texture sets with their
measured pixel size and map roles.
"""

from __future__ import annotations

import json
import sqlite3

from asset_service import config, db, served_files, textures_import
from asset_service.api_common import Params, match_rows, parse_query, row_context, suggest


CLUSTERS = [
    {"wall", "walls", "brick", "bricks", "plaster", "stucco", "facade",
     "concrete", "cement", "masonry", "bunker"},
    {"wood", "planks", "timber", "parquet", "bark", "shingles", "floor",
     "flooring"},
    {"metal", "steel", "rust", "rusted", "iron", "copper", "bronze",
     "galvanized", "treadplate"},
    {"ground", "dirt", "soil", "sand", "gravel", "desert", "terrain",
     "farmland", "petrified"},
    {"grass", "moss", "plant", "plants", "foliage", "leaves", "ivy",
     "hedge", "flower", "trees"},
    {"fabric", "cloth", "leather", "textile", "silk", "wool", "carpet",
     "wicker", "blanket", "jeans"},
    {"stone", "marble", "granite", "tiles", "cobblestone", "pavement",
     "slate"},
    {"water", "ice", "snow", "rain", "raindrops", "frost", "dune", "dunes"},
    {"destruction", "debris", "rubble", "damaged", "broken", "cracked",
     "bones", "scrapyard", "stain", "grunge", "smudge"},
    {"scifi", "sci", "panel", "futuristic", "military"},
    {"medieval", "ancient", "old"},
    {"sky", "skies", "cloud", "night", "skybox", "moon"},
    {"road", "roads", "asphalt", "street", "manhole", "city", "building",
     "highrise", "roof", "roofing", "doors", "windows", "shops"},
    {"glass", "backlit", "window"},
    {"decal", "decals", "overlay", "poster", "posters", "pixel", "art"},
]


def _rows() -> list:
    conn = db.connect(config.DB_PATH)
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM textures ORDER BY grp, sub, name")]
    except sqlite3.OperationalError:
        rows = []       # table not created yet (importer skipped) -> empty
    finally:
        conn.close()
    for r in rows:
        for key in ("tags", "meta", "files", "images"):
            try:
                r[key] = json.loads(r.get(key) or "[]")
            except (ValueError, TypeError):
                r[key] = []
    return rows


def tree() -> dict:
    rows = _rows()
    groups: dict = {}
    for r in rows:
        g = groups.setdefault(r["grp"], {"n": 0, "subs": {}})
        g["n"] += 1
        g["subs"][r["sub"]] = g["subs"].get(r["sub"], 0) + 1
    return {"total": len(rows),
            "groups": [{"name": k, "n": v["n"],
                        "subs": [{"name": s, "n": n}
                                 for s, n in sorted(v["subs"].items())]}
                       for k, v in sorted(groups.items())]}


def search(params: dict) -> dict:
    P = Params(params)
    q_raw = P.s("q").strip()
    q = q_raw.lower()
    grp = P.s("group")
    sub = P.s("sub")
    res = P.s("res", "resolution").strip().upper()
    if res.isdigit():                     # res=4096 means the 4K label
        res = textures_import._res_label(int(res))
    min_px = P.num("min_px", 0.0)
    has = [h.strip() for h in P.s("has").lower().split(",") if h.strip()]
    page, size = P.page_size(24)
    query = parse_query(q_raw, P)
    if query.empty:
        return P.done({"total": 0, "exact": 0, "mode": "and", "page": page,
                       "size": size, "q": q, "items": []})
    from urllib.parse import quote as _q
    all_rows = _rows()
    grp = P.pick("group", grp, {r["grp"] for r in all_rows})
    sub = P.pick("sub", sub, {r["sub"] for r in all_rows})
    if res:
        res = P.pick("res", res, {(r["meta"] or {}).get("res") for r in all_rows
                                  if isinstance(r["meta"], dict)}).upper()
    if has:
        roles = set()
        for r in all_rows:
            if isinstance(r["meta"], dict):
                roles.update((r["meta"].get("maps") or {}).keys())
        for h in has:
            if h not in roles:
                P.warn(f"has={h!r}: no set has that map role; roles: "
                       + ", ".join(sorted(roles)))
    rows = []
    unmeasured = 0
    for r in all_rows:
        if grp and r["grp"] != grp:
            continue
        if sub and r["sub"] != sub:
            continue
        meta = r["meta"] if isinstance(r["meta"], dict) else {}
        if res and (meta.get("res") or "").upper() != res:
            continue
        if min_px:
            # a pixel filter is a MEASUREMENT query: unmeasured sets are
            # excluded and counted, never passed through
            px = meta.get("px")
            if not (isinstance(px, list) and px):
                unmeasured += 1
                continue
            if max(px) < min_px:
                continue
        if has and not all(h in (meta.get("maps") or {}) for h in has):
            continue
        rows.append(r)
    name_of = lambda r: r["name"] or ""                       # noqa: E731
    matched, mode = match_rows(rows, query, name_of, row_context,
                                CLUSTERS)
    if mode == "and":
        matched.sort(key=lambda e: (e["tier"], -e["score"], e["r"]["grp"],
                                    e["r"]["sub"],
                                    (e["r"]["name"] or "").lower()))
    items = []
    lo = (page - 1) * size
    for e in matched[lo:lo + size]:
        r = e["r"]
        meta = r["meta"] if isinstance(r["meta"], dict) else {}
        entry = {
            "id": r["id"], "name": r["name"], "grp": r["grp"], "sub": r["sub"],
            "image_count": len(r["images"]),
            "res": meta.get("res") or "",
            "thumb": "/timg?path=" + _q(r["thumb"]) if r["thumb"] else "",
            "tier": e["tier"]}
        if meta.get("px"):
            entry["px"] = meta["px"]              # measured, not the folder name
        if meta.get("maps"):
            entry["maps"] = sorted(meta["maps"])  # roles; paths: /api/textures/item
        # the set's folder: a scene manifest's textures[] needs it
        entry["folder"] = served_files.lib_rel(r["folder"] or "")
        items.append(entry)
    total = len(matched)
    resp = {"total": total, "exact": total if mode == "and" else 0,
            "mode": mode, "page": page, "size": size, "q": q,
            # a set's folder is root + "/" + folder
            "root": config.LIBRARY_ROOT.as_posix(), "items": items}
    if min_px:
        resp["unmeasured_excluded"] = unmeasured
    suggest(resp, query, rows, name_of,
             matched[0]["tier"] if matched else 0)
    return P.done(resp)


def item(params: dict) -> dict:
    try:
        tid = int((params.get("id") or ["0"])[0])
    except ValueError:
        return {"error": "bad id"}
    from urllib.parse import quote as _q
    rows = _rows()
    r = next((x for x in rows if x["id"] == tid), None)
    if r is None:
        return {"error": "not found"}
    meta = r["meta"] if isinstance(r["meta"], dict) else {}
    r["images"] = ["/timg?path=" + _q(i) for i in r["images"]]
    total_mb = (r.get("bytes") or 0) / 1e6
    r["size_str"] = (f"{total_mb:.0f} MB" if total_mb >= 1
                     else f"{(r.get('bytes') or 0) / 1e3:.0f} KB")
    r["tags"] = [t for t in r["tags"] if t not in
                 ("loose", "files", "4k", "textures", "gumroad")][:16]
    r["res"] = meta.get("res") or ""
    r["px"] = meta.get("px")
    r["res_source"] = meta.get("res_source") or ""
    r["maps"] = meta.get("maps") or {}
    r["desc"] = meta.get("desc") or ""
    r["themes"] = meta.get("themes") or []
    return r
