"""回归：没有芯片的板子（纯阻容/纯按键）也要能布局。

v05/v04 的内部骨架都假设存在"焊盘最多"的核心件（`m.chips`）。纯被动件板子上这个集合为空，
两处 `max(m.chips, ...)` 会抛 ValueError；v05 的无分区兜底路径还有第二处。
这个用例造一块 6 器件纯阻容板，跑 建板 → v05 布局 → 门禁校验，两遍引擎都要通过。

    python runtime/kicad/bin/python.exe engine/docs/test_passive_board.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PY = ROOT / 'runtime/kicad/bin/python.exe'
CLI = ROOT / 'engine/cli.py'


def cli(*args):
    env = dict(os.environ, PYTHONPATH=str(ROOT / 'runtime/python-deps'),
               PYTHONIOENCODING='utf-8')
    return subprocess.run([str(PY), '-u', str(CLI)] + list(args), cwd=str(ROOT), env=env,
                          capture_output=True, text=True, encoding='utf-8', errors='replace')


def main():
    work = Path(tempfile.mkdtemp(prefix='passive-'))
    project = work / 'p'
    project.mkdir()
    comps, nets = [], {'GND': []}
    for index in range(1, 4):
        comps += [{'ref': 'R%d' % index, 'value': '10k',
                   'footprint': 'Resistor_SMD:R_0603_1608Metric'},
                  {'ref': 'C%d' % index, 'value': '100nF',
                   'footprint': 'Capacitor_SMD:C_0603_1608Metric'}]
        nets['N%d' % index] = ['R%d.1' % index, 'C%d.1' % index]
        nets['GND'] += ['R%d.2' % index, 'C%d.2' % index]
    (project / 'design.json').write_text(json.dumps(
        {'meta': {'name': 'passive'}, 'components': comps,
         'nets': [{'name': net, 'nodes': pins} for net, pins in nets.items()]},
        ensure_ascii=False), encoding='utf-8')

    failures = 0
    steps = [
        ('netlist', ['netlist', '--project', str(project), '--design', str(project / 'design.json'),
                     '--out', str(project / 'board.net')]),
        ('build', ['build', '--netlist', str(project / 'board.net'),
                   '--out', str(project / 'board.kicad_pcb')]),
    ]
    for label, args in steps:
        result = cli(*args)
        if result.returncode != 0:
            failures += 1
            print('FAIL %s: %s' % (label, (result.stderr or result.stdout)[-300:]))

    for engine in ('v05', 'v04'):
        result = cli('layout', '--project', str(project), '--engine', engine)
        report = project / '.yolopcb/engine/layout.json'
        if result.returncode != 0 or not report.is_file():
            failures += 1
            print('FAIL 布局 %s: %s' % (engine, (result.stderr or result.stdout)[-300:]))
            continue
        data = json.loads(report.read_text(encoding='utf-8'))
        counts = data.get('counts') or {}
        if counts.get('applied') != 6:
            failures += 1
            print('FAIL 布局 %s 只落了 %s 个器件' % (engine, counts.get('applied')))
        else:
            print('OK   %s 布局（无芯片、无分区）落盘 6 器件，板框 %s' % (engine, data.get('outline')))

    result = cli('verify', '--project', str(project))
    if result.returncode != 0:
        failures += 1
        print('FAIL verify: %s' % (result.stderr or result.stdout)[-300:])
    else:
        data = json.loads((project / '.yolopcb/engine/verify.json').read_text(encoding='utf-8'))
        drc = data.get('drc') or {}
        if drc.get('errors'):
            failures += 1
            print('FAIL DRC 有 %s 个错误' % drc.get('errors'))
        else:
            print('OK   DRC: %d error / %d warning' % (drc.get('errors', 0), drc.get('warnings', 0)))

    shutil.rmtree(work, ignore_errors=True)
    print('结果: ' + ('PASS' if not failures else 'FAIL (%d 项)' % failures))
    return 1 if failures else 0


if __name__ == '__main__':
    sys.exit(main())
