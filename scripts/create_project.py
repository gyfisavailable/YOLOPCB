"""Create an empty schematic/PCB project for an actual design workflow."""
import json
import sys
from pathlib import Path
import pcbnew

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'desktop'))
from project_files import ensure_project_files

board_path = Path(sys.argv[1])
if board_path.exists():
    raise SystemExit('Refusing to overwrite an existing board')
board_path.parent.mkdir(parents=True, exist_ok=True)
pcbnew.SaveBoard(str(board_path), pcbnew.BOARD())
project = ensure_project_files(board_path)
print(json.dumps({'project': str(project), 'schematic': str(board_path.with_suffix('.kicad_sch')), 'board': str(board_path)}))
