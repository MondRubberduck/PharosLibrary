"""The one runner behind `python -B tests/test_<name>.py`.

Every `test_*` function of the calling module runs; each prints PASS,
FAIL or SKIP; the exit code is 1 when one failed. A failure names its
file, line and source line (an assertion without a message once printed
a test's name and nothing else, on a platform nobody had at hand) and is
marked on the run page when a GitHub job runs it. Any exception is a
failure of that test only: the rest still run.
"""
import os
import traceback
import unittest
from pathlib import Path


class Skip(unittest.SkipTest):
    """A check that cannot run on this machine (no Blender, no bash, no
    MCP package): the runner prints SKIP, never PASS, for it; pytest
    skips it too."""


def run(namespace: dict) -> None:
    failures = 0
    for name, fn in sorted(namespace.items()):
        if not (name.startswith("test_") and callable(fn)):
            continue
        try:
            fn()
            print(f"PASS {name}")
        except unittest.SkipTest as exc:
            print(f"SKIP {name}: {exc}")
        except Exception as exc:       # noqa: BLE001 -- report, go on
            failures += 1
            kind = "" if isinstance(exc, AssertionError) else f"{type(exc).__name__}: "
            tb = traceback.extract_tb(exc.__traceback__)[-1]
            where = f" [{Path(tb.filename).name}:{tb.lineno}: {(tb.line or '').strip()[:160]}]"
            print(f"FAIL {name}: {kind}{exc}{where}")
            if os.environ.get("GITHUB_ACTIONS"):      # readable on the run page
                print(f"::error title=FAIL {name}::{kind}{str(exc)[:300]}{where}".replace("\n", " "))
    raise SystemExit(1 if failures else 0)
