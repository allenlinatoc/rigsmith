"""Compatibility entry point for the Rigsmith command line."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from rigsmith.cli import main

raise SystemExit(main())
