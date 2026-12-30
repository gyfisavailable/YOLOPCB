"""Run one KiCadRoutingTools batch against a private copy of the open board."""
import fnmatch
import json
import os
from collections import Counter
from pathlib import Path
import subprocess
import uuid

import pcbnew


def run_job(command, directory, env, log, cancelled):
    if cancelled.exists():raise ValueError('自动布线已停止。')
    with log.open('ab') as stream, subprocess.Popen(command, cwd=directory, env=env, stdout=stream,
            stderr=subprocess.STDOUT, creationflags=subprocess.CREATE_NO_WINDOW) as process:
        while process.poll() is None:
            if cancelled.exists():
                subprocess.run(['taskkill.exe', '/PID', str(process.pid), '/T', '/F'],
                               capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
                raise ValueError('自动布线已停止。')
            try:process.wait(timeout=.25)
            except subprocess.TimeoutExpired:pass
    return process.returncode


def check_repair(source, output, board, net, env, log, cancelled):
    # Grade both versions against the same saved rules. The router can write
    # different rules beside its output, even when only asked for copper.
    for suffix in ('.kicad_pro', '.kicad_dru'):
        original = source.with_suffix(suffix)
        if original.exists():output.with_suffix(suffix).write_bytes(original.read_bytes())
        else:output.with_suffix(suffix).unlink(missing_ok=True)
    reports = []
    for path in (source, output):
        table = board.parent / 'fp-lib-table'
        if table.exists():
            (path.parent / table.name).write_text(table.read_text(encoding='utf-8').replace(
                '${KIPRJMOD}', board.parent.as_posix()), encoding='utf-8')
        report = path.with_suffix('.drc.json')
        command = [env['KICAD_CLI'], 'pcb', 'drc', '--refill-zones', '--format', 'json',
                   '-o', str(report), str(path)]
        if run_job(command, path.parent, env, log, cancelled):
            raise ValueError('KiCad DRC 检查失败。')
        reports.append(json.loads(report.read_text(encoding='utf-8')))

    def summarize(report):
        problems = Counter((v['type'], v['severity'], v['description'],
                            tuple(sorted(i['uuid'] for i in v['items']))) for v in report['violations'])
        other = Counter()
        target = 0
        for gap in report['unconnected_items']:
            if gap['items'] and all('[' + net + ']' in i['description'] for i in gap['items']):
                target += 1
            else:other[tuple(sorted(i['uuid'] for i in gap['items']))] += 1
        return target, other, problems

    before, after = map(summarize, reports)
    if after[0] >= before[0] or after[1] - before[1] or after[2] - before[2]:
        raise ValueError(f'候选未采用：目标网络未连接 {before[0]} → {after[0]}，'
                         f'其他新增断点 {sum((after[1]-before[1]).values())}，'
                         f'新增或变化的 DRC 项 {sum((after[2]-before[2]).values())}。')
    return {'targetGapsBefore': before[0], 'targetGapsAfter': after[0],
            'report': str(output.with_suffix('.drc.json'))}


def route(interface, project, params):
    job = uuid.UUID(params['_yolopcbRoutingId']).hex
    state = project / '.yolopcb/mcp'
    cancelled = state / 'freerouting/jobs' / (job + '.cancel')
    directory = state / 'kicad-routing-tools' / job
    log = directory / 'route.log'
    root = Path(os.environ['YOLOPCB_ROOT']) / 'runtime/kicad-routing-tools'
    python = root / 'python/python.exe'
    if not python.is_file():
        python = root / 'venv/Scripts/python.exe'
    scripts = {'signal': 'route.py', 'differential': 'route_diff.py'}
    try:
        if not python.is_file():
            raise ValueError('请先运行 scripts/setup-kicad-routing-tools.ps1。')
        if not interface.board:
            raise ValueError('请先打开当前工程。')
        board = Path(interface.board.GetFileName()).resolve()
        if not board.is_relative_to(project) or not board.is_file():
            raise ValueError('当前 PCB 必须属于本工程。')
        if interface._dirty_state(str(board)).get('dirty'):
            raise ValueError('PCB 有待同步修改，请先保存并重新打开工程。')
        nets = params.get('nets', ['*'])
        repair = params.get('repair')
        available = [str(n) for n in interface.board.GetNetInfo().NetsByName().keys() if n]
        if repair is not None and (params.get('mode', 'signal') != 'signal' or len(nets) != 1
                or nets[0] not in available or any(c in nets[0] for c in '*?[')):
            raise ValueError('跨层补线需要指定单个普通网络的准确名称。')
        for pattern in nets:
            if not pattern or pattern.startswith('-') or not any(fnmatch.fnmatchcase(n, pattern) for n in available):
                raise ValueError('未匹配到有效网络：' + pattern)
        source = directory / 'input' / board.name
        output = directory / 'output' / board.name
        source.parent.mkdir(parents=True)
        output.parent.mkdir()
        originals = {}
        for suffix in ('.kicad_pcb', '.kicad_pro', '.kicad_dru'):
            file = board.with_suffix(suffix)
            originals[file] = file.read_bytes() if file.exists() else None
            if originals[file] is not None:
                source.with_suffix(suffix).write_bytes(originals[file])
                if suffix != '.kicad_pcb':
                    output.with_suffix(suffix).write_bytes(originals[file])
        env = os.environ.copy()
        env.pop('PYTHONPATH', None)
        env.pop('PYTHONHOME', None)
        env['PATH'] = str(Path(env['KICAD_CLI']).parent) + os.pathsep + env['PATH']
        command = [str(python), str(root / 'py_router' / scripts[params.get('mode', 'signal')]),
                   str(source), str(output), '--nets', *nets]
        if repair is not None:
            if repair['viaDrill'] >= repair['viaDiameter']:raise ValueError('过孔外径必须大于孔径。')
            flags = {'trackWidth': '--track-width', 'clearance': '--clearance', 'viaDiameter': '--via-size',
                     'viaDrill': '--via-drill', 'gridStep': '--grid-step', 'viaCost': '--via-cost'}
            command.extend(['--escalation', 'off'])
            for key, value in repair.items():command.extend([flags[key], str(value)])
        if run_job(command, directory, env, log, cancelled) or not output.is_file():
            with log.open('rb') as stream:
                stream.seek(max(0, log.stat().st_size - 1600))
                raise ValueError(stream.read().decode('utf-8', errors='replace').strip() or '未生成 PCB。')
        routed = pcbnew.LoadBoard(str(output))
        before = len(list(interface.board.GetTracks()))
        after = len(list(routed.GetTracks()))
        # KiCad normalizes generated items on load. Publish its own serialization
        # so that the workbench can verify the same model in the live editor.
        if not pcbnew.SaveBoard(str(output), routed):
            raise ValueError('KiCad 未能保存布线结果。')
        verification = check_repair(source, output, board, nets[0], env, log, cancelled) if repair is not None else {}
        if any((p.read_bytes() if p.exists() else None) != data for p, data in originals.items()):
            raise ValueError('布线期间工程已变更，请重新读取 PCB。')
        if cancelled.exists():
            raise ValueError('自动布线已停止。')
        os.replace(output, board)
        result = interface._handle_reload_board({'boardPath': str(board)})
        if not result.get('success'):
            os.replace(source, board)
            raise ValueError('布线结果回读失败。')
        return {'success': True, **verification, 'tracksAndViasBefore': before, 'tracksAndViasAfter': after,
                'log': str(log), 'message': '本批已执行，请以 KiCad DRC 核对连通性与违规。'}
    except (OSError, RuntimeError, ValueError, KeyError) as error:
        return {'success': False, 'message': str(error), 'log': str(log) if log.exists() else None}
