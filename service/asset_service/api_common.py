"""What every list endpoint shares: the request's parameters with honest
feedback, the one AND-first word matcher, the related-word clusters and
the "did you mean" hint; and what the table-backed sections share: the
row loader, the lookup by id and the envelope of a list answer.

Word matching itself lives in textmatch.py: ONE implementation for the
importers, the HTTP endpoints and the MCP tools (it used to exist five
times with different rules -- 'benches' found nothing in a library with
38 benches).
"""

from __future__ import annotations

import difflib
import json
import sqlite3

from asset_service import config, db
from asset_service import textmatch as tm


class Params:
    """Request parameters with honest feedback.

    A mistyped or unsupported filter used to be dropped silently and the
    UNFILTERED result came back looking authoritative (max_dur=3 returned
    the same sounds as no filter at all). Every list endpoint now reads
    its parameters through this class and reports what it could not use
    in `warnings`."""

    def __init__(self, params: dict):
        self.params = params or {}
        self.used: set = set()
        self.warnings: list = []

    def s(self, *names: str) -> str:
        """First present alias, as a string ('' when absent)."""
        self.used.update(names)
        for n in names:
            v = self.params.get(n)
            if v:
                return v[0]
        return ""

    def num(self, name: str, default: float) -> float:
        self.used.add(name)
        v = self.params.get(name)
        if not v or v[0] == "":
            return default
        try:
            return float(v[0])
        except ValueError:
            self.warn(f"{name}={v[0]!r} is not a number: filter ignored")
            return default

    def page_size(self, default: int) -> tuple:
        self.used.update(("page", "size"))
        out = []
        for name, dflt, hi in (("page", 1, 10 ** 9), ("size", default, 500)):
            v = self.params.get(name)
            try:
                n = int(v[0]) if v and v[0] != "" else dflt
            except ValueError:
                self.warn(f"{name}={v[0]!r} is not a number: using {dflt}")
                n = dflt
            out.append(min(hi, max(1, n)))
        return out[0], out[1]

    def flag(self, name: str) -> bool:
        """1 / true / yes / on -> True; anything else unknown is reported
        (textures=true used to be ignored and returned every mesh)."""
        v = self.s(name).strip().lower()
        if v in ("1", "true", "yes", "on"):
            return True
        if v not in ("", "0", "false", "no", "off"):
            self.warn(f"{name}={v!r} is not 1 or 0: ignored")
        return False

    def pick(self, label: str, value: str, have) -> str:
        """`value` matched case-insensitively against the values the
        section HAS. An unknown value still filters (to nothing) and is
        reported with the closest names: '0 results' must not read as
        'the library has none'."""
        v = (value or "").strip()
        if not v:
            return ""
        known = {h.lower(): h for h in have if h}
        if v.lower() in known:
            return known[v.lower()]
        near = difflib.get_close_matches(v, list(known.values()), n=3,
                                         cutoff=0.5)
        self.warn(f"no row has {label}={value!r}"
                  + (f"; did you mean {near}?" if near else ""))
        return v

    def warn(self, text: str) -> None:
        self.warnings.append(text)

    def done(self, resp: dict) -> dict:
        unknown = sorted(k for k in self.params if k not in self.used)
        if unknown:
            self.warn("ignored unknown parameter(s): " + ", ".join(unknown)
                      + " -- accepted here: " + ", ".join(sorted(self.used)))
        if self.warnings:
            resp["warnings"] = self.warnings
        return resp


def parse_query(q_raw: str, P) -> "tm.Query":
    """Parse a search string; warn when it leaves no usable word (single
    letters and punctuation are ignored), so a 0 is not read as 'absent'."""
    query = tm.Query(q_raw)
    if query.empty:
        P.warn(f"q={q_raw!r} has no usable search word (single letters and "
               "punctuation are ignored)")
    return query


def related_words(query, clusters) -> set:
    """Words of every concept cluster the query touches, minus the query
    itself: 'stucco' -> plaster, brick, facade ... (curated, offline)."""
    if not query:
        return set()
    qstems = query.stems
    out: set = set()
    for cl in clusters:
        cst: set = set()
        for w in cl:
            cst |= tm.variants(w)
        if qstems & cst:
            out |= cst
    return {w for w in out - qstems if len(w) >= 3}


def match_rows(rows, query, name_of, context_of, clusters=(),
               glued: bool = False, extra_of=None) -> tuple:
    """The one AND-first matcher behind every list endpoint.

    Returns (matched, mode): entries {'r', 'tier', 'score', '_hits'}.
      tier 1/2  every query word matches (1 = all as whole name words)
      tier 3    OR fallback -- served ONLY when no row matches every word;
                ranked by word rarity (documented for all sections, but
                only the mesh endpoint used to do it: the others listed
                fallback hits alphabetically)
      tier 3    related-cluster rows -- served only when no query word
                matches anything at all
    No query word -> every row, tier 0, minus '-word' exclusions.
    `extra_of`: a row's second word set (the owner's tags on its pack),
    which matches like context but never as a name."""
    extra = extra_of or (lambda r: frozenset())
    if not query:
        return [{"r": r, "tier": 0, "score": 0, "_hits": []} for r in rows
                if not (query.exclude and tm.excluded(
                    query, name_of(r), context_of(r), extra(r)))], "and"
    related = related_words(query, clusters)
    matched, partial, adjacent = [], [], []
    for r in rows:
        name = name_of(r)
        ctx = context_of(r)
        more = extra(r)
        if tm.excluded(query, name, ctx, more):
            continue
        hits = tm.hits(query, name, ctx, more, glued=glued)
        if all(hits):
            matched.append({"r": r, "tier": tm.tier(hits),
                            "score": sum(hits) + tm.bonus(query, name),
                            "_hits": hits})
        elif any(hits):
            partial.append({"r": r, "tier": 3, "score": sum(hits),
                            "_hits": hits})
        elif related and (related & tm.name_forms(name)[0] or related & ctx):
            adjacent.append({"r": r, "tier": 3, "score": 0, "_hits": hits})
    if matched:
        return matched, "and"
    if partial:
        tm.rarity_rank(partial, query)
        return partial, "or-fallback"
    return adjacent, ("or-fallback" if adjacent else "and")


def suggest(resp: dict, query, rows, name_of, best_tier: int = 0) -> None:
    """Unless a whole-word name match exists, name the closest words the
    section DOES contain for query words it does not know ('barel' ->
    'barrel'): a thin or empty answer must not read as "not in the
    library"."""
    if not query or best_tier == 1:
        return
    vocab = set()
    for r in rows:
        vocab.update(tm.tokens(name_of(r)))
    # only for words the section does not contain at all
    missing = {g["word"] for g in query.groups if not (g["exact"] & vocab)}
    near = tm.did_you_mean(query, vocab, missing) if missing else {}
    if near:
        resp["did_you_mean"] = near


def row_context(r: dict) -> set:
    """A row's searchable words besides its name: tags, themes, stems."""
    meta = r.get("meta") or {}
    return tm.searchable(r.get("taglist") if "taglist" in r else r.get("tags"),
                         meta.get("themes"), meta.get("stems"))


def table_rows(table: str, order: str, json_columns=("tags", "meta")) -> list:
    """Every row of a section's table as a dict, in `order`, the named
    JSON columns decoded ([] where one is empty or damaged). [] while the
    importer has not created the table."""
    conn = db.connect(config.DB_PATH)
    try:
        rows = [dict(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY {order}")]
    except sqlite3.OperationalError:
        rows = []
    finally:
        conn.close()
    for r in rows:
        for key in json_columns:
            try:
                r[key] = json.loads(r.get(key) or "[]")
            except (ValueError, TypeError):
                r[key] = []
    return rows


def row_by_id(load_rows, params: dict) -> tuple:
    """(row, None) for ?id=<n>, or (None, the error answer): 'bad id' for
    an id that is no number, 'not found' for one no row has."""
    try:
        wanted = int((params.get("id") or ["0"])[0])
    except ValueError:
        return None, {"error": "bad id"}
    row = next((r for r in load_rows() if r["id"] == wanted), None)
    return (row, None) if row is not None else (None, {"error": "not found"})


def page_of(matched: list, page: int, size: int) -> list:
    return matched[(page - 1) * size:page * size]


def listing(q: str, page: int, size: int, total: int, mode: str, items: list,
            key: str = "items", exact=None, **extra) -> dict:
    """The envelope of every list answer. `exact`: how many rows match
    every query word (all of them unless the answer is an OR fallback)."""
    if exact is None:
        exact = total if mode == "and" else 0
    return {"total": total, "exact": exact, "mode": mode, "page": page,
            "size": size, "q": q, **extra, key: items}
