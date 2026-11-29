"""The purchases section (/api/collection/...): what the owner bought,
from the purchase crawler's CSV -- the ground truth of the Assets page.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import quote

from asset_service import config, db, kinds
from asset_service.api_common import (Params, listing, match_rows, page_of, parse_query, row_by_id,
                                      row_context, suggest, table_rows)
from asset_service.served_files import jailed


def _thumb_path(r):
    """Thumbnail the UI should show: human override if the file still
    exists, else the crawler's first image."""
    if r.get("thumb_override") and Path(r["thumb_override"]).is_file():
        return r["thumb_override"]
    return r["first_image"]


# concept clusters for tier-3 "adjacent" search over the collection
CLUSTERS = [
    {"scifi", "sci", "fi", "cyberpunk", "futuristic", "spaceship", "space",
     "starship", "mech", "robot", "technology", "lab"},
    {"medieval", "castle", "fortress", "kingdom", "knight", "fantasy", "magic"},
    {"horror", "haunted", "spooky", "creepy", "demonic", "demon", "hell",
     "crypt", "graveyard", "zombie"},
    {"nature", "forest", "jungle", "tree", "plant", "foliage", "rock",
     "stone", "mountain", "landscape", "grass"},
    {"city", "urban", "street", "town", "village", "building", "architecture",
     "skyscraper", "berlin"},
    {"winter", "snow", "ice", "arctic", "frozen"},
    {"desert", "sand", "dune", "canyon"},
    {"water", "aquatic", "underwater", "ocean", "sea", "island", "coast",
     "harbor", "docks"},
    {"interior", "room", "office", "apartment", "furniture", "house",
     "kitchen", "bathroom", "livingroom"},
    {"military", "gun", "weapon", "armor", "soldier", "war", "tank"},
    {"character", "human", "creature", "animal", "clothing", "outfit",
     "monk", "people"},
    {"vehicle", "car", "truck", "watercraft", "boat", "transportation"},
    {"ruins", "ruin", "destroyed", "apocalyptic", "post", "wreck", "abandoned",
     "derelict"},
    {"temple", "church", "religious", "shrine", "sacred"},
    {"japan", "japanese", "asian", "tokyo", "akairo"},
    {"victorian", "steampunk", "historical", "old", "ancient"},
    {"industrial", "factory", "machine", "warehouse", "industrial"},
]


def _rows() -> list:
    rows = table_rows("collection", "store, name", json_columns=())
    for r in rows:
        try:
            r["taglist"] = json.loads(r["tags"] or "[]")
        except ValueError:
            r["taglist"] = []
        try:
            r["meta"] = json.loads(r.get("meta") or "{}")
        except (ValueError, TypeError):
            r["meta"] = {}
    return rows


def tree() -> dict:
    rows = _rows()
    stores: dict = {}
    groups: dict = {}
    cats: dict = {}
    local = sum(1 for r in rows if r.get("availability") == "local")
    for r in rows:
        stores[r["store"]] = stores.get(r["store"], 0) + 1
        groups[r["type_group"]] = groups.get(r["type_group"], 0) + 1
        if r["type_cat"]:
            cats[r["type_cat"]] = cats.get(r["type_cat"], 0) + 1
    return {
        "local": local, "notdown": len(rows) - local,
        "total": len(rows),
        "stores": [{"name": k, "n": v} for k, v in sorted(stores.items())],
        "groups": [{"name": k, "n": v} for k, v in sorted(groups.items())],
        "cats": [{"name": k, "n": v} for k, v in sorted(cats.items())],
    }


def search(params: dict) -> dict:
    P = Params(params)
    q_raw = P.s("q").strip()
    q = q_raw.lower()
    store = P.s("store")
    group = P.s("group")
    cat = P.s("cat")
    avail_f = P.s("avail")
    page, size = P.page_size(24)
    query = parse_query(q_raw, P)
    if query.empty:
        # every token was dropped (single letters / punctuation) -- such a
        # query must match nothing, never the whole library
        return P.done(listing(q, page, size, 0, "and", []))

    all_rows = _rows()
    store = P.pick("store", store, {r["store"] for r in all_rows})
    group = P.pick("group", group, {r["type_group"] for r in all_rows})
    cat = P.pick("cat", cat, {r["type_cat"] for r in all_rows})
    # items show availability 'owned-not-downloaded': accept that spelling
    avail_f = {"local": "local", "notdown": "notdown",
               "owned-not-downloaded": "notdown",
               "not-downloaded": "notdown"}.get(avail_f.strip().lower(),
                                                avail_f.strip())
    if avail_f not in ("", "local", "notdown"):
        P.warn(f"avail={avail_f!r} is not local or notdown: ignored")
        avail_f = ""
    rows = []
    for r in all_rows:
        if store and r["store"] != store:
            continue
        if group and r["type_group"] != group:
            continue
        if cat and r["type_cat"] != cat:
            continue
        if avail_f == "local" and r["availability"] != "local":
            continue
        if avail_f == "notdown" and r["availability"] == "local":
            continue
        rows.append(r)
    name_of = lambda r: r["name"] or ""                       # noqa: E731
    matched, mode = match_rows(rows, query, name_of, row_context, CLUSTERS)
    if mode == "and":
        matched.sort(key=lambda e: (e["tier"], -e["score"], e["r"]["store"],
                                    (e["r"]["name"] or "").lower()))
    items = []
    for e in page_of(matched, page, size):
        r = e["r"]
        items.append({
            "id": r["id"], "name": r["name"], "store": r["store"],
            "group": r["type_group"], "cat": r["type_cat"], "sub": r["type_sub"],
            "seller": r["seller"], "price": r["price"], "url": r["url"],
            "image_count": r["image_count"],
            "availability": r.get("availability") or "",
            "thumb": "/cimg?path=" + quote(_thumb_path(r)) if _thumb_path(r) else "",
            "tier": e["tier"]})
    resp = listing(q, page, size, len(matched), mode, items)
    suggest(resp, query, rows, name_of, matched[0]["tier"] if matched else 0)
    return P.done(resp)


def item(params: dict) -> dict:
    r, error = row_by_id(_rows, params)
    if error:
        return error
    images = []
    folder = r["folder"] or ""
    if folder and Path(folder).is_dir():
        try:
            images = sorted(p.as_posix() for p in Path(folder).iterdir()
                            if p.is_file() and p.suffix.lower() in kinds.WEB_IMAGE)
        except OSError:
            images = []
    r["images"] = ["/cimg?path=" + quote(i) for i in images]
    r["image_paths"] = images
    if r.get("thumb_override") and not Path(r["thumb_override"]).is_file():
        r["thumb_override"] = None   # file vanished since the choice
    r["thumb_resolved"] = _thumb_path(r)
    r["availability"] = r.get("availability") or ""
    meta = r.get("meta") or {}
    r["themes"] = meta.get("themes") or []
    r["facets"] = meta.get("facets") or {}
    try:
        r["tags"] = json.loads(r["tags"] or "[]")
        if not isinstance(r["tags"], list):
            r["tags"] = []
    except ValueError:
        r["tags"] = []
    r.pop("taglist", None)
    r.pop("meta", None)
    return r


def tag(body: dict) -> dict:
    """Add or remove a tag on one collection item (human curation)."""
    try:
        iid = int(body.get("id") or 0)
    except (TypeError, ValueError):
        return {"error": "bad id"}
    tag = re.sub(r"[^a-z0-9 -]", "", (body.get("tag") or "").lower()).strip()
    mode = body.get("mode") or "add"
    if not tag or mode not in ("add", "remove"):
        return {"error": "bad tag"}
    conn = db.connect(config.DB_PATH)
    row = conn.execute("SELECT tags FROM collection WHERE id=?", (iid,)).fetchone()
    if row is None:
        conn.close()
        return {"error": "not found"}
    try:
        tags = json.loads(row["tags"] or "[]")
    except ValueError:
        tags = []
    if mode == "add" and tag not in tags:
        tags.append(tag)
    if mode == "remove" and tag in tags:
        tags.remove(tag)
    conn.execute("UPDATE collection SET tags=? WHERE id=?",
                 (json.dumps(tags, ensure_ascii=False), iid))
    conn.commit()
    conn.close()
    return {"ok": True, "tags": tags}


def set_thumb(body: dict) -> tuple:
    """Choose which of a purchase's own images the page shows (an empty
    `image` goes back to the crawler's first one) -> (answer, HTTP status).
    The image must be a file inside that purchase's folder."""
    try:
        iid = int(body.get("id") or 0)
    except (TypeError, ValueError):
        return {"error": "bad id"}, 400
    image = (body.get("image") or "").strip()
    conn = db.connect(config.DB_PATH)
    try:
        row = conn.execute("SELECT folder FROM collection WHERE id=?", (iid,)).fetchone()
        if row is None:
            return {"error": "not found"}, 404
        stored = None
        if image:
            try:
                target = Path(image).resolve()
            except OSError:
                return {"error": "bad path"}, 400
            if (not jailed(target, Path(row["folder"]))
                    or target.suffix.lower() not in kinds.WEB_IMAGE
                    or not target.is_file()):
                return {"error": "image not in this asset's folder"}, 400
            # the RESOLVED path: a relative string was stored as sent
            stored = str(target)
        conn.execute("UPDATE collection SET thumb_override=? WHERE id=?", (stored, iid))
        conn.commit()
        return {"ok": True, "thumb": stored}, 200
    finally:
        conn.close()
