"""The audio section (/api/audio/...): sounds by category, with their
duration.
"""

from __future__ import annotations

import json
import sqlite3

from asset_service import config, db
from asset_service.api_common import Params, match_rows, parse_query, row_context, suggest


CLUSTERS = [
    {"explosion", "blast", "boom", "firework", "demolition", "destroy"},
    {"gunshot", "gun", "firearm", "pistol", "rifle", "shotgun", "shoot"},
    {"weapon", "reload", "melee", "sword", "bow", "knife", "blade"},
    {"footstep", "step", "walk", "run", "boot", "sprint"},
    {"ui", "button", "click", "notification", "terminal", "computer",
     "menu", "beep", "interface"},
    {"whoosh", "transition", "riser", "swoosh", "swish", "stinger"},
    {"ambiance", "ambient", "background", "bed", "atmosphere", "room",
     "street", "crowd"},
    {"rain", "thunder", "storm", "snow", "wind", "lightning", "weather"},
    {"water", "fire", "flame", "river", "ocean", "stream", "nature",
     "forest"},
    {"animal", "creature", "monster", "roar", "growl", "bird", "dog",
     "dragon", "beast", "screech"},
    {"voice", "scream", "grunt", "breath", "crowd", "human", "laugh",
     "pain"},
    {"vehicle", "car", "motorcycle", "boat", "aircraft", "train", "tank",
     "engine", "helicopter", "plane", "truck"},
    {"machine", "mechanical", "robot", "steampunk", "device", "motor",
     "servo"},
    {"music", "loop", "stem", "instrument", "guitar", "piano", "drum"},
    {"horror", "creepy", "gore", "magic", "dark", "scary", "haunt"},
    {"impact", "hit", "crash", "smash", "collision", "slam", "punch"},
    {"alarm", "siren", "warning", "buzzer", "emergency", "klaxon"},
    {"scifi", "sci", "drone", "robot", "energy", "laser", "tech"},
    {"foley", "door", "cloth", "paper", "kitchen", "tool", "prop"},
]


def _rows() -> list:
    conn = db.connect(config.DB_PATH)
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM audio ORDER BY cat, sub, name")]
    except sqlite3.OperationalError:
        rows = []       # table not created yet (importer skipped) -> empty
    finally:
        conn.close()
    for r in rows:
        for key in ("tags", "meta"):
            try:
                r[key] = json.loads(r.get(key) or "[]")
            except (ValueError, TypeError):
                r[key] = []
    return rows


def tree() -> dict:
    rows = _rows()
    cats: dict = {}
    for r in rows:
        c = cats.setdefault(r["cat"], {"n": 0, "desc": "", "subs": {}})
        c["n"] += 1
        if r.get("desc") and not c["desc"]:
            c["desc"] = r["desc"]
        c["subs"][r["sub"]] = c["subs"].get(r["sub"], 0) + 1
    return {"total": len(rows),
            "cats": [{"name": k, "n": v["n"], "desc": v["desc"],
                      "subs": [{"name": s, "n": n}
                               for s, n in sorted(v["subs"].items())]}
                     for k, v in sorted(cats.items())]}


def search(params: dict) -> dict:
    P = Params(params)
    q_raw = P.s("q").strip()
    q = q_raw.lower()
    cat = P.s("cat")
    sub = P.s("sub")
    min_dur = P.num("min_dur", 0.0) or P.num("min_duration", 0.0)
    max_dur = P.num("max_dur", 0.0) or P.num("max_duration", 0.0)
    page, size = P.page_size(24)
    query = parse_query(q_raw, P)
    if query.empty:
        return P.done({"total": 0, "exact": 0, "mode": "and", "page": page,
                       "size": size, "q": q, "items": []})
    all_rows = _rows()
    cat = P.pick("cat", cat, {r["cat"] for r in all_rows})
    sub = P.pick("sub", sub, {r["sub"] for r in all_rows})
    rows = []
    for r in all_rows:
        if cat and r["cat"] != cat:
            continue
        if sub and r["sub"] != sub:
            continue
        if min_dur and (r["dur"] or 0) < min_dur:
            continue
        # an unknown duration (0 / NULL) is not "short": it fails max_dur
        if max_dur and not (0 < (r["dur"] or 0) <= max_dur):
            continue
        rows.append(r)
    name_of = lambda r: r["name"] or ""                       # noqa: E731
    matched, mode = match_rows(rows, query, name_of, row_context,
                                CLUSTERS)
    if mode == "and":
        matched.sort(key=lambda e: (e["tier"], -e["score"], e["r"]["cat"],
                                    e["r"]["sub"],
                                    (e["r"]["name"] or "").lower()))
    lo = (page - 1) * size
    items = [{"id": e["r"]["id"], "name": e["r"]["name"],
              "cat": e["r"]["cat"], "sub": e["r"]["sub"],
              "dur": e["r"]["dur"], "playable": e["r"]["playable"],
              "rel": e["r"]["rel"], "tier": e["tier"]}
             for e in matched[lo:lo + size]]
    total = len(matched)
    resp = {"total": total, "exact": total if mode == "and" else 0,
            "mode": mode, "page": page, "size": size, "q": q,
            # a sound's file is root + "/" + rel
            "root": config.AUDIO_ROOT.as_posix(), "items": items}
    suggest(resp, query, rows, name_of,
             matched[0]["tier"] if matched else 0)
    return P.done(resp)


def item(params: dict) -> dict:
    try:
        aid = int((params.get("id") or ["0"])[0])
    except ValueError:
        return {"error": "bad id"}
    rows = _rows()
    r = next((x for x in rows if x["id"] == aid), None)
    if r is None:
        return {"error": "not found"}
    r["relfull"] = (config.AUDIO_ROOT / r["rel"]).as_posix()
    r["tags"] = [t for t in r["tags"]][:18]
    return r
