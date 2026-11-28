"""The pages a human verifies with: the templates, the home page with
its counts and tile pictures, and the retarget body the 3D pages preview
skeleton-only clips on.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

from asset_service import api_anim, sheets


def audio_hero_uri() -> str:
    """Dark waveform SVG as the dashboard tile artwork."""
    import random
    from urllib.parse import quote as _uq
    rnd = random.Random(42)
    bars = []
    x = 40
    while x < 760:
        h = rnd.randint(14, 170)
        c = rnd.choice(["#2c5d8a", "#3a7ab0", "#25506f"])
        bars.append(
            f'<rect x="{x}" y="{225 - h // 2}" width="7" height="{h}" '
            f'rx="3" fill="{c}"/>')
        x += 13
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" width="800" '
           'height="450" viewBox="0 0 800 450">'
           '<rect width="800" height="450" fill="#0d1015"/>'
           + "".join(bars) + "</svg>")
    return "data:image/svg+xml;charset=utf-8," + _uq(svg)


STATIC_DIR = Path(__file__).resolve().parent / "static"   # vendored three.js


TPL_DIR = Path(__file__).resolve().parent / "templates"


def _load_tpl(name: str) -> str:
    return (TPL_DIR / name).read_text(encoding="utf-8")


ASSETS_PAGE = _load_tpl("assets.html")


TEXTURES_PAGE = _load_tpl("textures.html")


AUDIO_PAGE = _load_tpl("audio.html")


TAGS_PAGE = _load_tpl("tags.html")


SETUP_PAGE = _load_tpl("setup.html")


MODELS_PAGE = _load_tpl("models.html")


# the purchases tile exists only when the library has a purchase list
ASSETS_TILE = ('<a class="tile" href="/assets">\n <img src="{{ASSET_THUMB}}" alt="" '
                'onerror="this.style.opacity=0">\n <div class="edge"></div>\n <div class="label">'
                '<h1>Assets</h1><span>{{ASSET_PACKS}} purchases · galleries · store links</span>'
                '</div>\n</a>\n')


def fullest_sheet() -> Optional[str]:
    """The contact sheet with the most in it (the largest file) for the
    home page's Models tile. The first one by name was two grey figures on
    grey and the tile looked empty."""
    best = None
    try:
        for p in sheets.sheets_dir().glob("*.png"):
            if p.name.startswith("_"):
                continue
            try:
                k = (p.stat().st_size, p.name)
            except OSError:              # removed while listing
                continue
            if best is None or k > best:
                best = k
    except OSError:
        return None
    return best[1] if best else None


def with_rig(page: str) -> str:
    """Serve a page with its {{RIG_REL}} placeholder (the body of a JS
    double-quoted string) filled from api_anim.rig_rel()."""
    return page.replace("{{RIG_REL}}",
                        json.dumps(api_anim.rig_rel())[1:-1].replace("<", "\\u003c"))


VIEWER_PAGE = _load_tpl("viewer.html")


ANIM_PAGE = _load_tpl("animation.html")


DASH_PAGE = _load_tpl("dashboard.html")


BATCH_PAGE = _load_tpl("batchrender.html")
