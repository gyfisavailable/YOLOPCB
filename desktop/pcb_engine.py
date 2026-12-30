"""Run the bundled PCB layout/routing engine (Kicad's own python) as a child process.

The engine writes the .kicad_pcb file itself, so every call runs inside a
DesignSync batch: the host checkpoints first, then reloads the native editor and
verifies the file it produced, and rolls back the whole batch on failure.
"""
import json
import os
import subprocess
from pathlib import Path


class EngineCancelled(RuntimeError):
    pass


def _cli(root):
    return Path(root) / 'engine' / 'cli.py'


def _python(root):
    return Path(root) / 'runtime' / 'kicad' / 'bin' / 'python.exe'


def _environment(root):
    env = os.environ.copy()
    deps = str(Path(root) / 'runtime' / 'python-deps')
    env['PYTHONPATH'] = deps + (os.pathsep + env['PYTHONPATH'] if env.get('PYTHONPATH') else '')
    env['PYTHONIOENCODING'] = 'utf-8'
    env['PYTHONUTF8'] = '1'
    env.pop('KICAD_RUNNING', None)
    return env


def command(root, action, project_dir, engine='v04', mp=30, keep='', extra=(), netlist=None):
    args = [_python(root), '-u', _cli(root), action, '--project', str(project_dir)]
    if action == 'schematic':
        if netlist:
            args += ['--netlist', str(netlist)]
        args.append('--verify')
    elif action == 'layout':
        args += ['--engine', engine, '--allow-routed']
        if keep:
            args += ['--keep', keep]
    elif action == 'route':
        args += ['--mp', str(mp)]
    elif action == 'verify':
        pass
    else:
        raise ValueError('未知的引擎操作：%s' % action)
    args += list(extra)
    return [str(a) for a in args]


def run(root, action, project_dir, *, engine='v04', mp=30, keep='', cancelled=None, extra=(), netlist=None):
    """Run one engine stage; raises on failure, returns the stage report."""
    project_dir = Path(project_dir)
    argv = command(root, action, project_dir, engine=engine, mp=mp, keep=keep,
                   extra=extra, netlist=netlist)
    log_path = project_dir / '.yolopcb' / 'engine' / (action + '.log')
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, 'w', encoding='utf-8', errors='replace') as log:
        process = subprocess.Popen(argv, cwd=str(project_dir), env=_environment(root),
                                   stdout=log, stderr=subprocess.STDOUT,
                                   creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        try:
            while True:
                if cancelled is not None and cancelled():
                    raise EngineCancelled('%s 已停止；已提交的修改会保留在上一个检查点之后。' % action)
                if process.poll() is not None:
                    break
                try:
                    process.wait(timeout=.25)
                except subprocess.TimeoutExpired:
                    continue
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=10)

    report_path = project_dir / '.yolopcb' / 'engine' / (action + '.json')
    report = None
    if report_path.exists():
        try:
            report = json.loads(report_path.read_text(encoding='utf-8'))
        except ValueError:
            report = None
    if process.returncode != 0:
        tail = log_path.read_text(encoding='utf-8', errors='replace')[-1200:]
        raise RuntimeError('引擎执行失败（%s，退出码 %s）：%s' % (action, process.returncode, tail))
    if report is None:
        raise RuntimeError('引擎未生成报告：%s' % report_path)
    report['log'] = str(log_path)
    return report
