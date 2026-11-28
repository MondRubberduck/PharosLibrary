"""Which files of the library the server hands out, and how it finds
them: the jail every file route goes through (inside the library, never a
network share), the texture a model names by a path that is not there,
and the library-relative spelling of a path.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

from asset_service import config, library_map

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}     # what a page can show


# the sounds /audiofile hands the page's player, with their content type
AUDIO_CTYPE = {".wav": "audio/wav", ".ogg": "audio/ogg", ".mp3": "audio/mpeg",
               ".flac": "audio/flac", ".m4a": "audio/mp4",
               ".aif": "audio/aiff", ".aiff": "audio/aiff"}


PREVIEW_EXTS = {".fbx", ".bvh"}          # animation clips: played by the viewer, filmed by /batchrender


VIEWER_EXTS = PREVIEW_EXTS | {".obj", ".glb", ".gltf"}    # what /file hands the 3D viewer


TEXTURE_EXTS = {".png", ".jpg", ".jpeg", ".bmp", ".webp"}


RESOURCE_EXTS = TEXTURE_EXTS | {".avif", ".mtl", ".bin"}   # what /res/ hands the viewer next to a model


def foreign_share(p: Path, extra=()) -> bool:
    """A UNC path on a share neither the library nor one of `extra` (a
    section folder the config may put on a share of its own) lives on.
    Resolving it would open the share: a web page's <img> can carry such a
    path, and an SMB connection hands out credentials. Refused before
    resolve()."""
    drive = p.drive
    if not drive.startswith(("\\\\", "//")):
        return False
    return not any(Path(root).drive.lower() == drive.lower()
                   for root in (config.LIBRARY_ROOT, *extra))


def safe_asset_file(path_str: str, allowed: set) -> Optional[Path]:
    """A path (absolute, or relative to the library) as an existing file
    inside the library with an allowed extension; None for anything else."""
    p = Path(path_str)
    if foreign_share(p):
        return None
    if not p.is_absolute():
        p = config.LIBRARY_ROOT / p
    try:
        p = p.resolve()
    except OSError:
        return None
    if p.suffix.lower() not in allowed or not jailed(p, config.LIBRARY_ROOT):
        return None
    return p if p.is_file() else None


def _inside(path: Path, root, allowed) -> Optional[Path]:
    """`path` as an existing file inside `root` with an allowed extension
    (a share `root` is not on is never opened); None for anything else."""
    try:
        p = None if foreign_share(path, (root,)) else path.resolve()
    except OSError:
        return None
    if p is None or p.suffix.lower() not in allowed or not jailed(p, root) or not p.is_file():
        return None
    return p


def texture_image(path_str: str) -> Optional[Path]:
    """An image for /timg: anywhere in the library (the sets found inside
    model packs), or in the textures folder when the config puts that
    outside the library (an absolute or '..' section, a junction): the
    route served that folder alone before 1.0.3. Never another file, and
    never a network share the textures folder is not on."""
    t = safe_asset_file(path_str, IMAGE_EXTS)
    if t is None and Path(path_str).is_absolute():
        t = _inside(Path(path_str), Path(config.TEX_ROOT), IMAGE_EXTS)
    return t


def collection_image(path_str: str) -> Optional[Path]:
    """A product image for /cimg: inside the purchases folder."""
    return _inside(Path(path_str), config.COLLECTION_ROOT, IMAGE_EXTS)


def audio_file(path_str: str) -> Optional[Path]:
    """A sound for /audiofile: inside the audio folder (the pages send
    paths relative to it)."""
    p = Path(path_str)
    return _inside(p if p.is_absolute() else config.AUDIO_ROOT / p, config.AUDIO_ROOT, AUDIO_CTYPE)


def jailed(t, root) -> bool:
    """True when resolved path t sits inside root (real containment, not
    a string-prefix match -- 'Audio_Assets_backup' must not pass a jail
    meant for 'Audio_Assets')."""
    try:
        t.resolve().relative_to(root.resolve())
        return True
    except (ValueError, OSError, RuntimeError):
        return False


RES_INDEX: dict = {}        # folder path -> {lower file name: [Path, ...]}


_RES_INDEX_CAP = 200_000     # files looked at per folder, at most


_NAMED_EXTS = TEXTURE_EXTS | {".avif"}


def _res_index(folder: Path) -> dict:
    """Every texture under `folder` by lower-cased file name, walked once
    per server run."""
    key = str(folder.resolve()).lower()
    index = RES_INDEX.get(key)
    if index is None:
        index = {}
        seen = 0
        for dirpath, dirnames, filenames in os.walk(folder):
            # by name on every file system: Linux lists a folder in no
            # order, and among same-named textures the first one found
            # used to win (a 2k map served where Windows served the 1k)
            dirnames[:] = sorted((d for d in dirnames if not d.startswith((".", "_Agent_Files"))),
                                 key=str.lower)
            for fn in sorted(filenames, key=str.lower):
                if Path(fn).suffix.lower() in _NAMED_EXTS:
                    index.setdefault(fn.lower(), []).append(Path(dirpath) / fn)
            seen += len(filenames)
            if seen > _RES_INDEX_CAP:
                break
        RES_INDEX[key] = index
    return index


def _suffix_match(path: Path, want: list) -> int:
    """How many trailing folder names of `path` agree with `want` (the
    folders the file named): the 2k texture for a path that said 2k."""
    segs = [x.lower() for x in path.parent.parts]
    n = 0
    while n < len(want) and n < len(segs) and segs[-1 - n] == want[-1 - n]:
        n += 1
    return n


def resource_by_name(rel: str) -> Optional[Path]:
    """A texture the model names by a path that is not there (OBJ kits
    keep the author's absolute paths, textures get moved): the same file
    name under the model's library-map folder, then the folders above it
    (a kit downloaded in parts keeps its textures in a sibling part), never
    a top-level folder or the root. Among same-named files the one whose
    folders agree with the path the file gave wins."""
    rel = rel.replace("\\", "/")
    parts = [x for x in rel.split("/") if x and x not in (".", "..")]
    name = parts[-1] if parts else ""
    if Path(name).suffix.lower() not in _NAMED_EXTS:
        return None
    root = config.LIBRARY_ROOT
    # the model's folder: the longest leading run of segments that is a
    # folder in the library (after it comes the path the file made up)
    model_dir = ""
    for n in range(1, len(parts)):
        cand = "/".join(parts[:n])
        if (root / cand).is_dir():
            model_dir = cand
        else:
            break
    if not model_dir:
        return None                      # no model folder: nothing to search
    want = [x.lower() for x in parts[len(model_dir.split("/")):-1]]
    node = library_map.Lookup(library_map.load()).node(model_dir + "/x")
    folder = node["folder"] if node and node["folder"] != "." else model_dir
    folders = [folder]
    while folder.count("/") >= 2 and len(folders) < 4:
        folder = folder.rsplit("/", 1)[0]
        folders.append(folder)
    for f in folders:
        top = root / f
        if not jailed(top, root) or not top.is_dir():
            continue
        cands = _res_index(top).get(name.lower()) or []
        if cands:
            # the best folder match; among equals the first by folder
            # names (a path string sorts tex2 before tex on Windows, whose
            # separator is a backslash, and after it elsewhere)
            best = max(sorted(cands, key=lambda c: [x.lower() for x in c.parts]),
                       key=lambda c: _suffix_match(c, want))
            if best.is_file() and jailed(best, root):
                return best
    return None


def lib_rel(path: str, root=None) -> str:
    """Library-relative spelling of a file path (forward slashes); the
    normalised absolute path for a file outside the library. The registry
    holds three spellings of one root ('D:/Lib\\\\x', 'D:\\\\Lib\\\\x', 'D:/Lib/x'),
    so nothing may compare raw paths."""
    p = (path or "").replace("\\", "/")
    base = Path(root or config.LIBRARY_ROOT).as_posix().rstrip("/") + "/"
    return p[len(base):] if p.lower().startswith(base.lower()) else p
