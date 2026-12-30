"""Bundled runtime paths for the PCB engine.

Replaces the original ~/.yolopcb/{kicad,runtime}.json pair: everything the engine
needs ships inside this package, so a portable copy works without touching the
host machine or the user's system KiCad.
"""
import os
import sys
from pathlib import Path

ENGINE = Path(__file__).resolve().parent
ROOT = ENGINE.parent


def _path_env(name, default):
    value = os.environ.get(name)
    return Path(value).resolve() if value else Path(default)


KICAD_ROOT = _path_env('YOLOPCB_KICAD_ROOT', ROOT / 'runtime' / 'kicad')
KICAD_BIN = KICAD_ROOT / 'bin'
KICAD_CLI = KICAD_BIN / ('kicad-cli.exe' if sys.platform == 'win32' else 'kicad-cli')
KICAD_PYTHON = KICAD_BIN / ('python.exe' if sys.platform == 'win32' else 'python3')
FOOTPRINT_LIB_DIR = KICAD_ROOT / 'share' / 'kicad' / 'footprints'
FREEROUTING = _path_env('YOLOPCB_FREEROUTING', ROOT / 'runtime' / 'freerouting' / 'freerouting-cli.exe')
PYTHON_DEPS = _path_env('YOLOPCB_PYTHON_DEPS', ROOT / 'runtime' / 'python-deps')
ADAPTER_DIR = ENGINE / 'adapter'
LAYOUT_DIR = ENGINE / 'layout'
ROUTE_DIR = ENGINE / 'route'


def runtime_config():
    """Same shape as the original kicad.json + runtime.json, merged."""
    return {
        'cli': str(KICAD_CLI),
        'python': str(KICAD_PYTHON),
        'pythonPath': str(PYTHON_DEPS),
        'root': str(KICAD_ROOT),
        'footprintLibDir': str(FOOTPRINT_LIB_DIR),
        'freerouting': {'executable': str(FREEROUTING)},
    }


def ensure_import_path():
    """Make the flat module names used by the ported sources resolve."""
    for directory in (str(ADAPTER_DIR), str(LAYOUT_DIR), str(ROUTE_DIR)):
        if directory not in sys.path:
            sys.path.insert(0, directory)
    deps = str(PYTHON_DEPS)
    if deps not in sys.path:
        sys.path.append(deps)
