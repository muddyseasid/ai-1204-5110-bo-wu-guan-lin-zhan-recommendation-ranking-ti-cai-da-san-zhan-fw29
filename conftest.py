"""Pytest bootstrap: make the ``src`` layout importable without an editable install.

The project's documented runner is ``PYTHONPATH=src python3 -m unittest discover -s tests``;
this conftest additionally lets ``pytest`` collect the same suite from the repository root.
"""

from __future__ import annotations

import sys
from pathlib import Path

_SRC_DIR = Path(__file__).resolve().parent / "src"
if _SRC_DIR.is_dir() and str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))
