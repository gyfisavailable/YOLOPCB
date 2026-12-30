"""干净对比：每次从同一份未布局板开始，量板框/内容/HPWL，并测"第二遍"增益。"""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path('.').resolve()
PY = ROOT / 'runtime/kicad/bin/python.exe'
CLI = ROOT / 'engine/cli.py'
WORK = ROOT / 'workspace/.v5test'
ZONES = WORK / 'z_good.json'
NETLIST = WORK / 'net/board.net'
sys.path.insert(0, str(ROOT / 'desktop'))


def cli(*args):
    merged = dict(os.environ, PYTHONPATH=str(ROOT / 'runtime/python-deps'),
                  PYTHONIOENCODING='utf-8')
    return subprocess.run([str(PY), '-u', str(CLI)] + list(args), cwd=str(ROOT), env=merged,
                          capture_output=True, text=True, encoding='utf-8', errors='replace')


def measure(project):
    import pcbnew as P
    board = P.LoadBoard(str(Path(project) / 'board.kicad_pcb'))
    bb = board.GetBoardEdgesBoundingBox()
    pads = [(P.ToMM(pad.GetPosition().x), P.ToMM(pad.GetPosition().y))
            for fp in board.GetFootprints() for pad in fp.Pads()]
    hpwl = 0.0
    for code, info in board.GetNetInfo().NetsByNetcode().items():
        if info.GetNetname().lstrip('/').startswith(('GND', 'VSS')):
            continue
        pts = [(P.ToMM(pad.GetPosition().x), P.ToMM(pad.GetPosition().y))
               for fp in board.GetFootprints() for pad in fp.Pads() if pad.GetNetCode() == code]
        if len(pts) >= 2:
            hpwl += (max(x for x, _ in pts) - min(x for x, _ in pts)
                     + max(y for _, y in pts) - min(y for _, y in pts))
    dx = max(x for x, _ in pads) - min(x for x, _ in pads)
    dy = max(y for _, y in pads) - min(y for _, y in pads)
    return {'board': round(P.ToMM(bb.GetWidth()) * P.ToMM(bb.GetHeight())),
            'board_wh': '%.0fx%.0f' % (P.ToMM(bb.GetWidth()), P.ToMM(bb.GetHeight())),
            'content_wh': '%.0fx%.0f' % (dx, dy), 'hpwl': round(hpwl)}


def fresh(tag, from_build):
    target = WORK / ('w_' + tag)
    shutil.rmtree(target, ignore_errors=True)
    if from_build:
        target.mkdir()
        shutil.copyfile(ZONES, target / 'zones.json')
        result = cli('build', '--netlist', str(NETLIST), '--out', str(target / 'board.kicad_pcb'))
        assert result.returncode == 0, (result.stderr or result.stdout)[-300:]
    else:
        shutil.copytree(WORK / 'p', target)
        shutil.rmtree(target / '.yolopcb', ignore_errors=True)
        shutil.copyfile(ZONES, target / 'zones.json')
    return target


def run(tag, project, engine='v05'):
    args = ['layout', '--project', str(project), '--engine', engine]
    args.append('--allow-routed')
    result = cli(*args)
    if result.returncode != 0:
        print('%-16s 失败: %s' % (tag, (result.stderr or result.stdout)[-200:]))
        return None
    m = measure(project)
    print('%-16s 面积 %5d mm2  板框 %-9s 内容 %-9s HPWL %4d mm'
          % (tag, m['board'], m['board_wh'], m['content_wh'], m['hpwl']))
    return m


for label, built in (('手调板', False), ('新建板', True)):
    project = fresh(label, built)
    run(label + ' v04', project, 'v04')
    project = fresh(label + '_v5', built)
    run(label + ' v05-1', project)
    run(label + ' v05-2', project)
