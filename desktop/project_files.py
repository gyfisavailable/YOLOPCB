"""Paired KiCad project documents, created only when absent."""
import json
import uuid
from pathlib import Path


def ensure_project_files(board_path):
    board = Path(board_path)
    project = board.with_suffix('.kicad_pro')
    schematic = board.with_suffix('.kicad_sch')
    if not project.exists():
        project.write_text(json.dumps({'meta': {'filename': project.name, 'version': 1}}), encoding='utf-8')
    if not schematic.exists():
        # KiCad 10.0.8 eeschema/sch_file_versions.h; blank documents have no
        # legacy content to migrate when first opened in the bundled runtime.
        schematic.write_text(f'''(kicad_sch (version 20260306) (generator "yolopcb") (generator_version "0.1")
  (uuid "{uuid.uuid4()}")
  (paper "A4")
  (lib_symbols)
  (sheet_instances (path "/" (page "1")))
  (embedded_fonts no)
)\n''', encoding='utf-8')
    return project
