"""pharos.py — repo-root CLI launcher (no install, no PYTHONPATH needed).

    python pharos.py setup         start the server and open the setup page
    python pharos.py init [ROOT]   the same first step from a terminal: survey
                                   the folder, write pharos_config.json
    python pharos.py ingest        run the safe import chains; relay the
                                   decision questions (UE crawl? blends?) to the user
    python pharos.py serve         start the pages + API on 127.0.0.1:8765
    python pharos.py doctor        check setup end-to-end, print exact fixes
    python pharos.py map           the library map: show | set | refresh | pending
    python pharos.py convert | extract | previews
                                   the engine chains the map's decisions allow
    python pharos.py docs          regenerate the agent entry files (_Agent_Files)
    python pharos.py survey | measure
                                   classify folders, print a file's facts: both
                                   read-only (measure --clips / --index write)

`python pharos.py` alone prints the full list (asset_service/__main__.py).
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "service"))

from asset_service.__main__ import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
