"""asset_service - local, non-destructive asset registry (Pharos).

The commands (python pharos.py <command>, see __main__):
    init, survey, library_map (map), ingest, chains (convert | extract |
    previews), measure, doctor, agent_docs (docs), browse (serve | setup)

The server:
    browse              the HTTP routes
    startup             what runs before the first request: scans, importers
    api_meshes, api_textures, api_audio, api_collection, api_anim,
    api_library         one module per section: the answers of /api/...
    api_common          parameters, the one matcher, the list envelope
    served_files        what may be read from disk (the jail)
    pages               the HTML: templates and the home page
    setup_flow          the /setup page's survey and indexing jobs

The registry and what fills it:
    db                  SQLite schema, registry stamps, source signatures
    scanner             a folder's models, texture sets and sounds
    measure, fbx_dims   facts of a model or clip file, standard library only
    meshes_import, textures_import, audio_import, collection_import,
    clips_import, folders_import    one importer per table
    skeleton, imgmeta, material_roles, textmatch    what the importers know
    kinds, library_keys, config     extensions, keys and paths, shared by all

Scenes and pictures (Blender does the work, headless):
    scene_manifest      the scene file: schema, validation, budget
    scene_builder       builds a scene file into a .blend (runs in Blender)
    sheets, blender_render          contact sheets and model tiles
    blender_measure     the record Blender-side scripts write
    verify_importable   import probe for one file
    kb3d_paths          KitBash3D path and key rules

Everything in this package treats the library as read-only, except its
own _Agent_Files folder and the Exports folder of a pack it converts.
"""

__version__ = "1.1.0"

import sys as _sys

# Console output must never crash on a name outside the console's code
# page: agents read Pharos through a pipe, which on Windows is cp1252, and
# a CJK/emoji folder name killed init, ingest and the scanner mid-run.
for _stream in (_sys.stdout, _sys.stderr):
    try:
        _stream.reconfigure(errors="backslashreplace")
    except (AttributeError, ValueError):
        pass
