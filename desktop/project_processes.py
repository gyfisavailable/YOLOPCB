"""Stop native processes belonging to one confirmed project deletion."""
import os
from pathlib import Path

import psutil


def stop_tree(process):
    try:
        children = process.children(recursive=True)
    except psutil.NoSuchProcess:
        return
    for target in [process, *children]:
        try:
            target.kill()
        except psutil.NoSuchProcess:
            pass
    _, alive = psutil.wait_procs([process, *children], timeout=5)
    if alive:
        raise RuntimeError(f'工程进程 {alive[0].pid} 仍未退出，请重试删除。')


def stop_project_tools(root, board):
    board = Path(board).resolve()
    root = Path(root).resolve()
    native = root / 'runtime/kicad/bin'
    documents = {board, board.with_suffix('.kicad_pro'), board.with_suffix('.kicad_sch')}
    server = root / 'agent/kicad-mcp-server.mjs'
    for process in psutil.process_iter(['name']):
        name = (process.info['name'] or '').lower()
        if name not in ('kicad.exe', 'pcbnew.exe', 'eeschema.exe', 'node.exe', 'python.exe'):
            continue
        try:
            args = process.cmdline()[1:]
            if name == 'node.exe':
                owned = len(args) == 3 and Path(args[0]) == server and Path(args[1]) == board.parent and args[2] == board.parent.name
            elif Path(process.exe()).parent == native:
                if name == 'python.exe':
                    owned = Path(process.environ().get('YOLOPCB_PROJECT', '')) == board.parent
                else:
                    owned = any(Path(arg) in documents for arg in args)
                    if not owned:
                        owned = Path(process.environ().get('YOLOPCB_GUI_PROJECT', '')) == board.parent
            else:
                owned = False
        except psutil.NoSuchProcess:
            continue
        except psutil.AccessDenied:
            # Other Windows users' processes cannot be identified as ours.
            continue
        if owned and process.pid != os.getpid():
            stop_tree(process)
