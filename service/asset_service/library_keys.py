"""How a file of the library is named everywhere: by its path relative to
the library root, and a model by its key.

The registry holds three spellings of one root ('D:/Lib\\\\x', 'D:\\\\Lib\\\\x',
'D:/Lib/x'), so nothing may compare raw paths; and a model's id changes at
every import, so nothing may remember ids.
"""

from __future__ import annotations

from pathlib import Path

from asset_service import config


def lib_rel(path: str, root=None) -> str:
    """Library-relative spelling of a file path (forward slashes); the
    normalised absolute path for a file outside the library."""
    p = (path or "").replace("\\", "/")
    base = Path(root or config.LIBRARY_ROOT).as_posix().rstrip("/") + "/"
    return p[len(base):] if p.lower().startswith(base.lower()) else p


def mesh_keys(rows: list, root=None) -> None:
    """Give every mesh row (a dict with `fbx`, `name`, `object_name`) its
    stable `key`: the library-relative file path (`_file`), plus
    '#<object name>' when that file holds more than one of the rows (a
    .blend, a multi-object FBX: `container`). Ids are positional and
    change at every import, and (pack, name) is ambiguous for some rows;
    this pair is unique and survives rebuilds and a move of the library."""
    count: dict = {}
    for r in rows:
        r["_file"] = lib_rel(r["fbx"], root)
        k = r["_file"].lower()
        count[k] = count.get(k, 0) + 1
    for r in rows:
        r["container"] = count[r["_file"].lower()] > 1
        r["key"] = (r["_file"] + "#" + (r.get("object_name") or r["name"] or "")
                    if r["container"] else r["_file"])
