"""The pages a human verifies with: the templates, the home page with
its counts and tile pictures, and the retarget body the 3D pages preview
skeleton-only clips on.
"""

from __future__ import annotations

import json
import random
import sqlite3
from pathlib import Path
from typing import Optional
from urllib.parse import quote

from asset_service import api_anim, config, db, sheets


def audio_hero_uri() -> str:
    """Dark waveform SVG as the dashboard tile artwork."""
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
    return "data:image/svg+xml;charset=utf-8," + quote(svg)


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


_PLAIN = {"/setup": SETUP_PAGE, "/assets": ASSETS_PAGE, "/textures": TEXTURES_PAGE,
          "/audio": AUDIO_PAGE, "/tags": TAGS_PAGE, "/models": MODELS_PAGE}
_WITH_RIG = {"/animation": ANIM_PAGE, "/batchrender": BATCH_PAGE, "/viewer": VIEWER_PAGE}


def html(path: str) -> Optional[str]:
    """The page a route serves; None when the route is no page."""
    if path == "/":
        return home()
    if path in _PLAIN:
        return _PLAIN[path]
    if path in _WITH_RIG:
        return with_rig(_WITH_RIG[path])
    return None


def home() -> str:
    """The home page: one tile per section with its counts and a picture
    (the config's curated picks first, else the first image there is)."""
    conn = db.connect(config.DB_PATH)

    def one(sql: str, args=()):
        """The first column of the first row; None for no row or no table."""
        try:
            row = conn.execute(sql, args).fetchone()
        except sqlite3.OperationalError:
            return None
        return row[0] if row else None

    try:
        section = config.SECTIONS.get("animation")
        clips = db.anim_clip_count(conn, section)
        clip_folders = db.anim_clip_count(conn, section, packs=True)
        purchases = one("SELECT COUNT(*) FROM collection") or 0
        models = one("SELECT COUNT(*) FROM meshes") or 0
        model_folders = one("SELECT COUNT(*) FROM folders WHERE meshes > 0 AND include = 1") or 0
        textures = one("SELECT COUNT(*) FROM textures") or 0
        sounds = one("SELECT COUNT(*) FROM audio") or 0
        hours = one("SELECT ROUND(SUM(dur)/3600.0, 1) FROM audio") or 0
        anim_pick = Path(config.DASHBOARD.get("animation_hero") or "")
        anim_img = anim_pick.as_posix() if anim_pick.is_file() else None
        asset_img = None
        for name in config.DASHBOARD.get("asset_hero_names") or []:
            asset_img = one("SELECT first_image FROM collection WHERE name=?", (name,))
            if asset_img:
                break
        asset_img = asset_img or one(
            "SELECT first_image FROM collection WHERE first_image IS NOT NULL "
            "AND first_image != '' ORDER BY id LIMIT 1")
        tex_img = None
        for pattern in config.DASHBOARD.get("texture_hero_patterns") or []:
            tex_img = one("SELECT thumb FROM textures WHERE thumb LIKE ? ORDER BY id LIMIT 1",
                          (f"%{pattern}%",))
            if tex_img:
                break
        tex_img = tex_img or one(
            "SELECT thumb FROM textures WHERE thumb IS NOT NULL AND thumb != '' ORDER BY id LIMIT 1")
    finally:
        conn.close()
    sheet = fullest_sheet()
    fill = {
        "{{ASSETS_TILE}}": ASSETS_TILE if purchases else "",
        "{{MODELS_THUMB}}": "/sheet/" + sheet if sheet else "/static/heroes/assets.svg",
        "{{MESH_COUNT}}": f"{models:,}",
        "{{MODEL_FOLDERS}}": str(model_folders),
        "{{ANIM_THUMB}}": "/cimg?path=" + quote(anim_img) if anim_img else "/static/heroes/animation.svg",
        "{{ASSET_THUMB}}": "/cimg?path=" + quote(asset_img) if asset_img else "/static/heroes/assets.svg",
        "{{TEX_THUMB}}": "/timg?path=" + quote(tex_img) if tex_img else "/static/heroes/textures.svg",
        "{{ANIM_CLIPS}}": str(clips),
        "{{ANIM_FOLDERS}}": str(clip_folders),
        "{{ASSET_PACKS}}": str(purchases),
        "{{TEX_COUNT}}": str(textures),
        "{{AUDIO_THUMB}}": audio_hero_uri(),
        "{{AUDIO_COUNT}}": str(sounds),
        "{{AUDIO_HOURS}}": str(hours),
    }
    page = DASH_PAGE
    for mark, value in fill.items():       # in this order: the purchases tile carries marks of its own
        page = page.replace(mark, value)
    return page
