"""What a file is, by extension: the ONE table every module reads.

Six writers used to carry their own list of what counts as a 3D file,
and they disagreed: a folder detected as models because of .usd files was
then scanned for nothing, the scanner's docstring promised .usd it never
read, and .uasset counted as a mesh in one place and as Unreal content
in another. Stdlib only; sets, lower-case, with the dot.
"""

from __future__ import annotations

import re

# 3D model files, whatever tool wrote them
MODEL = frozenset((
    ".fbx", ".obj", ".glb", ".gltf", ".stl", ".ply", ".dae", ".abc", ".3ds",
    ".usd", ".usda", ".usdc", ".usdz", ".max", ".ma", ".mb"))
# the model files the stdlib scanner lists (and measures where it can)
MODEL_SCAN = frozenset((".fbx", ".obj", ".glb", ".gltf", ".stl"))
BLEND = frozenset((".blend",))
# animation clips (.fbx is both: the file's content decides)
CLIP = frozenset((".fbx", ".bvh", ".anim", ".c3d", ".trc"))
AUDIO = frozenset((
    ".wav", ".ogg", ".mp3", ".flac", ".m4a", ".aif", ".aiff", ".aac", ".wma"))
IMAGE = frozenset((
    ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".webp", ".bmp", ".exr",
    ".hdr", ".dds", ".tga", ".psd", ".gif", ".tx", ".sbsar"))
HDRI = frozenset((".hdr", ".exr"))
UNREAL = frozenset((".uasset", ".umap", ".uexp", ".ubulk", ".upk"))
UNITY = frozenset((".unity", ".prefab", ".unitypackage", ".mat"))
ARCHIVE = frozenset((".zip", ".rar", ".7z"))
# what a browser shows as a picture (thumbnails, product images) and
# what its player plays
WEB_IMAGE = frozenset((".jpg", ".jpeg", ".png", ".webp", ".gif"))
WEB_AUDIO = frozenset((".wav", ".ogg", ".mp3", ".flac", ".m4a"))

# How game assets name what is not a model of its own:
# a lower level of detail ('SM_Crate_LOD1', 'Tree LOD2'; group 1 = the level)
LOD_RE = re.compile(r"(?:^|[^a-z0-9])lod[ _-]?(\d{1,2})(?![0-9])", re.I)
# a collision hull ('UCX_Wall', 'Rock_Collision')
COLLIDER_RE = re.compile(
    r"(?:^|[^a-z0-9])(?:ucx|ubx|ucp|usp|collider|collision)(?:[^a-z0-9]|$)", re.I)
# a stand-in card (an advertising billboard is a real 3D model; an
# impostor is not)
CARD_RE = re.compile(r"impost[eo]r", re.I)
