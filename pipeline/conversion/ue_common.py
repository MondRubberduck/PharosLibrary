"""What the two scripts that run inside Unreal Editor share (export_pack.py
and relink_materials.py): reading the job, reading a struct field however
the engine exposes it, naming a texture, the exclude rule.

No `unreal` import: plain Python on the engine's objects. Unreal runs a
script without putting its folder on sys.path, so each script inserts
this folder before importing from here.
"""

import json
import os


def load_job() -> dict:
    """The job the shell driver hands over: JSON in AMCONV_JOB."""
    raw = os.environ.get("AMCONV_JOB", "")
    if not raw:
        raise RuntimeError("no job given: the driver puts the job, as JSON, into AMCONV_JOB")
    return json.loads(raw)


def field(obj, *names):
    """The first of `names` the object has a value for, as an attribute or
    an editor property (Unreal structs vary in what they expose); None
    when it has none of them."""
    if obj is None:
        return None
    for n in names:
        try:
            v = getattr(obj, n)
            if v is not None:
                return v
        except Exception:
            pass
        try:
            v = obj.get_editor_property(n)
            if v is not None:
                return v
        except Exception:
            pass
    return None


def tex_obj_path(tex):
    """'/Game/A/B.T' -> '/Game/A/B'; None for no texture or no path."""
    if tex is None:
        return None
    try:
        pn = tex.get_path_name()
    except Exception:
        return None
    if not pn:
        return None
    return pn.split(".")[0] if "." in pn.rsplit("/", 1)[-1] else pn


def is_excluded(package_path, exclude) -> bool:
    """True when a segment of the path equals one of the excluded folder
    names (`exclude`: lower-case names; the match ignores case)."""
    if not exclude or not package_path:
        return False
    segs = [s.lower() for s in package_path.split("/") if s]
    return any(e in segs for e in exclude)
