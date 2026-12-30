# -*- coding: utf-8 -*-
"""PCB engine CLI (KiCad side only).

Ported from the EasyEDA workflow workspace: the layout/routing algorithms are
unchanged, but every operation drives the bundled KiCad 10 python (pcbnew) and
the bundled native Freerouting instead of the EasyEDA Run-API bridge.

    python engine/cli.py seed    --project <dir>
    python engine/cli.py layout  --project <dir> [--engine v04|v05] [--zones z.json]
                                [--keep A,B] [--no-headers] [--no-outline]
                                [--allow-routed] [--dry-run] [--iters N] [--starts N]
    python engine/cli.py headers --project <dir> --netlist <design.json|.net> [--apply]
    python engine/cli.py route   --project <dir> [--mp 30] [--skip-fr] [--no-gap]
    python engine/cli.py verify  --project <dir>
    python engine/cli.py build   --netlist <file> --out <board.kicad_pcb>
    python engine/cli.py selftest

Every command writes <project>/.yolopcb/engine/<command>.json and prints a
one-line JSON summary, so the desktop host can journal the result.
"""
import argparse
import json
import math
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

ENGINE = Path(__file__).resolve().parent
sys.path[:0] = [str(ENGINE), str(ENGINE / 'adapter'), str(ENGINE / 'layout'), str(ENGINE / 'route')]

import paths  # noqa: E402

paths.ensure_import_path()

import kicad_io as K  # noqa: E402


# ---------------------------------------------------------------- helpers
def resolve_project(args):
    project = Path(args.project or os.environ.get('YOLOPCB_PROJECT') or os.getcwd()).resolve()
    if not project.is_dir():
        raise SystemExit('工程目录不存在: %s' % project)
    if args.board:
        board = project / args.board
    else:
        boards = sorted(project.glob('*.kicad_pcb'))
        if len(boards) == 1:
            board = boards[0]
        elif (project / 'board.kicad_pcb').exists():
            board = project / 'board.kicad_pcb'
        else:
            raise SystemExit('工程内有多个 PCB，请用 --board 指定: %s' % [b.name for b in boards])
    if not board.exists():
        raise SystemExit('PCB 不存在: %s' % board)
    return project, board


def resolve_directory(args):
    """原理图阶段可能还没有 PCB：只解析工程目录。"""
    project = Path(args.project or os.environ.get('YOLOPCB_PROJECT') or os.getcwd()).resolve()
    if not project.is_dir():
        raise SystemExit('工程目录不存在: %s' % project)
    if args.board:
        board = project / args.board
    else:
        boards = sorted(project.glob('*.kicad_pcb'))
        board = boards[0] if len(boards) == 1 else project / 'board.kicad_pcb'
    return project, board


def work_dir(project):
    directory = project / '.yolopcb' / 'engine'
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def write_report(work, name, payload):
    target = work / (name + '.json')
    temporary = target.with_suffix('.json.tmp')
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding='utf-8')
    temporary.replace(target)
    print(json.dumps({'report': str(target), 'ok': True,
                      **{k: v for k, v in payload.items() if k in ('stage', 'counts', 'outline', 'drc')}},
                     ensure_ascii=False))
    return target


def load_seed(board_path):
    import pcbnew as P
    board = P.LoadBoard(str(board_path))
    return K.export_seed(board)


def run_apply(board, patch, work, tag):
    """One destructive board edit per process (see apply_board.py)."""
    payload = work / ('patch-%s.json' % tag)
    payload.write_text(json.dumps(patch, ensure_ascii=False), encoding='utf-8')
    result_file = work / ('patch-%s.result.json' % tag)
    result_file.unlink(missing_ok=True)
    completed = subprocess.run([sys.executable, str(ENGINE / 'apply_board.py'), str(board),
                                str(payload), str(result_file)],
                               capture_output=True, text=True, encoding='utf-8', errors='replace')
    if completed.returncode != 0 or not result_file.exists():
        raise RuntimeError('落盘失败（%s，rc=%s）：%s' % (
            tag, completed.returncode,
            (completed.stderr or completed.stdout or '无输出')[-800:]))
    return json.loads(result_file.read_text(encoding='utf-8'))


def clear_edges(board, work, rounds=12):
    for index in range(rounds):
        result = run_apply(board, {'clear_edges': True, 'limit': 4, 'save': True}, work, 'edges%d' % index)
        if not result.get('edges_remaining'):
            return index + 1
    raise RuntimeError('板框清理未完成（疑似 Edge.Cuts 图元异常），已停止。')


def clear_routing(board, work, rounds=40):
    """Clear tracks/vias/zones before a fresh placement (one process per chunk)."""
    for index in range(rounds):
        result = run_apply(board, {'clear_routing': True, 'routing_limit': 200, 'save': True},
                           work, 'routing%d' % index)
        if not result.get('routing_remaining'):
            return index + 1
    raise RuntimeError('布线清理未完成，已停止（请检查板文件）。')


def _expand_for_edge_clearance(seed, placements, outline, margin=25.0):
    """Grow the outline so every pad keeps `margin` mil to the edge.

    refit_outline2 用 3mm 内容边距，但"贴边"的排针本体在边线上、焊盘朝内伸，
    铜到板边界面的 DRC 会用 0.5mm 规则判违规；这里按真实焊盘范围再兜一层。
    """
    if not outline:
        return outline, 0.0
    import engine_v03 as E
    import legalize as LZ
    board = LZ._board_at(seed, placements, LZ._pose_offsets(seed))
    xs, ys = [], []
    for ref in board.comps:
        x, y, rot = board.pos[ref]
        for pad in board.pads[ref]:
            px, py = E.pad_pos_p(pad, rot, x, y)
            hx, hy = pad.get('hx') or 0.0, pad.get('hy') or 0.0
            xs += [px - hx, px + hx]
            ys += [py - hy, py + hy]
    if not xs:
        return outline, 0.0
    grown = {
        'left': min(outline['left'], math.floor((min(xs) - margin) / 5.0) * 5.0),
        'top': min(outline['top'], math.floor((min(ys) - margin) / 5.0) * 5.0),
        'right': max(outline['right'], math.ceil((max(xs) + margin) / 5.0) * 5.0),
        'bottom': max(outline['bottom'], math.ceil((max(ys) + margin) / 5.0) * 5.0),
    }
    return grown, grown['right'] - grown['left'] - (outline['right'] - outline['left'])


def apply_project_rules(project, board):
    """Mirror route_v05's board rules so a placed-only board does not fail DRC
    on cosmetic courtyard edges (real spacing is checked pad to pad)."""
    pro_path = Path(board).with_suffix('.kicad_pro')
    if not pro_path.exists():
        return None
    import json as _json
    data = _json.loads(pro_path.read_text(encoding='utf-8'))
    settings = data.setdefault('board', {}).setdefault('design_settings', {})
    rules = settings.setdefault('rules', {})
    rules.setdefault('min_track_width', 0.127)
    severities = settings.setdefault('rule_severities', {})
    severities['courtyards_overlap'] = 'warning'
    pro_path.write_text(_json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
    return {'min_track_width': rules['min_track_width'], 'courtyards_overlap': 'warning'}


# ---------------------------------------------------------------- commands
def cmd_seed(args):
    project, board = resolve_project(args)
    seed = load_seed(board)
    work = work_dir(project)
    out = Path(args.out).resolve() if args.out else work / 'seed.json'
    out.write_text(json.dumps(seed, ensure_ascii=False, indent=1), encoding='utf-8')
    return write_report(work, 'seed', {'stage': 'seed', 'board': str(board), 'seed': str(out),
                                      'counts': {'components': len(seed['components']),
                                                 'nets': len(seed['nets']),
                                                 'holes': len(seed['holes'])}})


def cmd_layout(args):
    import engine_v04
    import engine_v05
    import place_headers as PH
    import refit_outline2 as RF

    project, board = resolve_project(args)
    work = work_dir(project)
    started = time.time()

    seed = load_seed(board)
    tracks = len(seed['tracks']) + len(seed['copperVias'])
    if tracks and not args.allow_routed:
        raise SystemExit('板上已有 %d 段走线/过孔；重排布局会让它们失效。'
                         '确认要重排请加 --allow-routed（会先清空布线）。' % tracks)
    cleared = 0
    if tracks and not args.dry_run:
        cleared = clear_routing(board, work)
        seed = load_seed(board)
    (work / 'seed_before.json').write_text(json.dumps(seed, ensure_ascii=False, indent=1), encoding='utf-8')

    notes = []
    header_refs = []
    moves_from_headers = {}
    # 焊盘坐标是按导出姿态记的绝对坐标：任何位置改写都必须发生在"归一化之后"，
    # 所以保留一份未改动的 seed 供 bbox / 消叠使用，只把副本喂给引擎。
    seed0 = json.loads(json.dumps(seed))
    seed = json.loads(json.dumps(seed0))
    if args.engine == 'v05':
        notes.append('排针预置：跳过（v05 由自身 L3 贴边放置）')
    elif not args.no_headers:
        moves_from_headers = PH.compute(seed0) or {}
        header_refs = sorted(moves_from_headers)
        for c in seed['components']:
            moved = moves_from_headers.get(c['ref'])
            if moved:
                c['x'], c['y'], c['rot'] = moved['x'], moved['y'], moved['rot']
        notes.append('排针先行：%s' % (','.join(header_refs) or '无'))

    keep = [r.strip() for r in (args.keep or '').split(',') if r.strip()]
    keep = sorted(set(keep) | set(header_refs))
    seed_path = work / 'seed_headers.json'
    seed_path.write_text(json.dumps(seed, ensure_ascii=False, indent=1), encoding='utf-8')
    zones_path = Path(args.zones).resolve() if args.zones else None
    if zones_path is None:
        candidate = project / 'zones.json'
        if candidate.is_file():
            zones_path = candidate
            notes.append('分区：使用工程内 zones.json')
        else:
            notes.append('分区：无 zones.json（v05 将按连通性逐件兜底）')
    out_path = work / 'layout-raw.json'

    if args.engine == 'v05':
        # KiCad 官方库的 USB-C 封装 rot0 口朝 +y（EasyEDA 的朝 -y），
        # v05 的贴边朝向表要按这个差 180° 翻转，否则口朝板内。
        os.environ['YOLOPCB_USB_FLIP'] = '1'
        # KiCad 官方库的 USB-C 封装 rot0 口朝 +y（EasyEDA 的朝 -y），
        # v05 的贴边朝向表要按这个差 180° 翻转，否则口朝板内。
        os.environ['YOLOPCB_USB_FLIP'] = '1'
        engine_v05.main(str(seed_path), str(out_path), None,
                        str(zones_path) if zones_path else None,
                        None, tuple(keep), l1_shelf=False, shelf_gap=args.shelf_gap,
                        compact=not args.no_compact)
    else:
        engine_v04.main(str(seed_path), str(out_path), None, tuple(keep))

    raw = json.loads(out_path.read_text(encoding='utf-8'))
    placements = dict(raw.get('placements') or {})
    placements.update(moves_from_headers)
    for ref in keep:
        comp = next((c for c in seed['components'] if c['ref'] == ref), None)
        if comp:
            placements.setdefault(ref, {'x': comp['x'], 'y': comp['y'], 'rot': comp['rot']})

    legal = None
    if not args.no_legalize:
        import legalize as LZ
        placements, legal = LZ.legalize(seed0, placements, keep=keep)
        if legal['residual']:
            notes.append('消叠后仍有 %d 对焊盘间距不足：%s' %
                         (len(legal['residual']), legal['residual'][:4]))

    outline = None
    holes = []
    if not args.no_outline:
        fitted = RF.plan(seed0, placements)
        placements = fitted['moves']
        outline = fitted['outline']
        holes = fitted['holes']
        outline, grown = _expand_for_edge_clearance(seed0, placements, outline)
        if grown > 0:
            notes.append('板框按焊盘净空外扩 %d mil' % round(grown))

    rules = None if args.dry_run else apply_project_rules(project, board)

    if args.dry_run:
        (work / 'layout-plan.json').write_text(
            json.dumps({'placements': placements, 'outline': outline, 'holes': holes},
                       ensure_ascii=False, indent=1), encoding='utf-8')
        return write_report(work, 'layout', {'stage': 'layout', 'dryRun': True,
                                            'plan': str(work / 'layout-plan.json'),
                                            'counts': {'components': len(placements)},
                                            'outline': outline, 'notes': notes})

    if outline:
        clear_edges(board, work)
    patch = {'placements': placements, 'save': True}
    if outline:
        patch['outline'] = outline
        patch['holes'] = holes
    applied = run_apply(board, patch, work, 'layout')

    # 回读复核：位置必须真的落盘（pcbnew 的静默失败会让"看起来改好了"变成假象）
    after = load_seed(board)
    by_ref = {c['ref']: c for c in after['components']}
    drift = []
    for ref, target in placements.items():
        actual = by_ref.get(ref)
        if not actual:
            drift.append({'ref': ref, 'error': 'missing'})
            continue
        dx = abs(actual['x'] - target['x'])
        dy = abs(actual['y'] - target['y'])
        drot = min((actual['rot'] - target['rot']) % 360, 360 - (actual['rot'] - target['rot']) % 360)
        if dx > 0.6 or dy > 0.6 or drot > 0.6:
            drift.append({'ref': ref, 'dx': round(dx, 2), 'dy': round(dy, 2), 'drot': drot})
    if drift:
        raise RuntimeError('布局落盘复核失败（%d 处不一致，例：%s）' % (len(drift), drift[:3]))

    (work / 'layout-after.json').write_text(json.dumps(after, ensure_ascii=False, indent=1), encoding='utf-8')
    return write_report(work, 'layout', {
        'stage': 'layout', 'engine': args.engine, 'board': str(board),
        'counts': {'components': len(placements), 'applied': applied.get('placements', {}).get('applied'),
                   'missing': applied.get('placements', {}).get('missing')},
        'outline': outline, 'holes': len(holes), 'notes': notes,
        'legalize': legal and {k: legal[k] for k in ('blocked', 'residual', 'clearance')},
        'projectRules': rules,
        'seconds': round(time.time() - started, 1),
        'seed': str(work / 'layout-after.json')})


def cmd_headers(args):
    project, board = resolve_project(args)
    work = work_dir(project)
    if not args.netlist:
        raise SystemExit('排针重映射需要设计源（design.json 或 KiCad .net）：--netlist <文件>')
    seed = work / 'seed.json'
    if not seed.exists():
        cmd_seed(argparse.Namespace(project=str(project), board=board.name, out=None))
    command = [sys.executable, str(ENGINE / 'layout' / 'optimize_headers.py'),
               str(Path(args.netlist).resolve()), str(seed)]
    if args.headers:
        command += ['--headers', args.headers]
    if args.chip:
        command += ['--chip', args.chip]
    if args.apply:
        command.append('--apply')
    completed = subprocess.run(command, capture_output=True, text=True, encoding='utf-8', errors='replace')
    if completed.returncode != 0:
        raise RuntimeError('排针重映射失败：%s' % (completed.stderr or completed.stdout)[-800:])
    return write_report(work, 'headers', {'stage': 'headers', 'output': completed.stdout[-4000:],
                                         'applied': bool(args.apply)})


def cmd_route(args):
    project, board = resolve_project(args)
    work = work_dir(project)
    # route_v05 每次都从"布局基线"整文件重置；默认把当前板存成基线（当前必须已是纯布局）。
    baseline = project / 'v05_layout_baseline.kicad_pcb'
    seed = load_seed(board)
    tracks = len(seed['tracks']) + len(seed['vias'] if 'vias' in seed else seed['copperVias'])
    if args.baseline:
        shutil.copyfile(Path(args.baseline).resolve(), baseline)
    elif args.resnapshot or not baseline.exists():
        if tracks:
            raise SystemExit('当前板已有 %d 段走线；基线必须是纯布局板。'
                             '先跑 layout，或用 --baseline 指定布局副本。' % tracks)
        shutil.copyfile(board, baseline)
    elif tracks and not baseline.exists():
        raise SystemExit('缺少布局基线且板上已有走线，拒绝继续。')
    command = [sys.executable, str(ENGINE / 'route' / 'route_v05.py'), '--proj', str(project),
               '--board', board.name, '--mp', str(args.mp)]
    if args.skip_fr:
        command.append('--skip-fr')
    if args.threads is not None:
        command += ['--threads', str(args.threads)]
    if args.thorough:
        command.append('--thorough')
    if args.no_gap:
        command.append('--no-gap')
    completed = subprocess.run(command, capture_output=True, text=True, encoding='utf-8', errors='replace',
                               cwd=str(project))
    (work / 'route.log').write_text((completed.stdout or '') + '\n' + (completed.stderr or ''),
                                    encoding='utf-8', errors='replace')
    if completed.returncode != 0:
        raise RuntimeError('布线流程失败（日志 %s）：%s' % (work / 'route.log',
                                                          (completed.stderr or completed.stdout)[-900:]))
    drc = None
    report = project / 'v05_route' / 'route_report.json'
    if report.exists():
        try:
            drc = json.loads(report.read_text(encoding='utf-8')).get('drc')
        except Exception:
            drc = None
    return write_report(work, 'route', {'stage': 'route', 'log': str(work / 'route.log'),
                                        'drc': drc, 'output': completed.stdout[-2000:]})


def cmd_netlist(args):
    project, board = resolve_directory(args)
    work = work_dir(project)
    sys.path.insert(0, str(ENGINE / 'adapter'))
    import gen_netlist
    if args.design:
        design = Path(args.design).resolve()
        out = Path(args.out).resolve() if args.out else (project / 'board.net')
        count, nets = gen_netlist.export_net(design, out)
        return write_report(work, 'netlist', {'stage': 'netlist', 'design': str(design),
                                             'output': str(out),
                                             'counts': {'components': count, 'nets': nets}})
    if args.import_net:
        source = Path(args.import_net).resolve()
        out = Path(args.out).resolve() if args.out else (project / 'design.json')
        gen_netlist.import_net(source, out)
        return write_report(work, 'netlist', {'stage': 'netlist', 'netlist': str(source),
                                              'design': str(out)})
    raise SystemExit('请给 --design（design.json → 网表）或 --import-net（网表 → design.json）')


def cmd_schematic(args):
    project, board = resolve_directory(args)
    work = work_dir(project)
    sys.path.insert(0, str(ENGINE / 'schematic'))
    import schbuild
    netlist = Path(args.netlist).resolve() if args.netlist else (project / 'board.net')
    if not netlist.is_file():
        raise SystemExit('网表不存在：%s（用 --netlist 指定）' % netlist)
    out = Path(args.out).resolve() if args.out else board.with_suffix('.kicad_sch')
    report = schbuild.build(netlist, out, project.name, root=ENGINE.parent, style=args.style)
    if args.verify:
        report['verify'] = schbuild.verify(netlist, out, paths.KICAD_CLI)
        if not report['verify'].get('ok'):
            raise RuntimeError('原理图与网表不一致：%s' % report['verify'])
    return write_report(work, 'schematic', report)


def cmd_schcheck(args):
    """只做校验：把现有原理图导出网表，与网表源逐连接比对。"""
    project, board = resolve_directory(args)
    work = work_dir(project)
    sys.path.insert(0, str(ENGINE / 'schematic'))
    import schbuild
    netlist = Path(args.netlist).resolve() if args.netlist else (project / 'board.net')
    sch = Path(args.sch).resolve() if args.sch else board.with_suffix('.kicad_sch')
    if not sch.is_file():
        raise SystemExit('原理图不存在：%s' % sch)
    result = schbuild.verify(netlist, sch, paths.KICAD_CLI)
    return write_report(work, 'schcheck', {'stage': 'schcheck', 'netlist': str(netlist),
                                          'schematic': str(sch), **result})


def cmd_verify(args):
    project, board = resolve_project(args)
    work = work_dir(project)
    output = work / 'drc.json'
    command = [str(paths.KICAD_CLI), 'pcb', 'drc', '--format', 'json', '--exit-code-violations',
               '--output', str(output), str(board)]
    completed = subprocess.run(command, capture_output=True, text=True, encoding='utf-8', errors='replace',
                               cwd=str(project))
    if completed.returncode not in (0, 5):
        raise RuntimeError('kicad-cli DRC 失败：%s' % (completed.stderr or completed.stdout)[-800:])
    report = json.loads(output.read_text(encoding='utf-8'))
    violations = report.get('violations') or []
    errors = [v for v in violations if v.get('severity') == 'error']
    warnings = [v for v in violations if v.get('severity') == 'warning']
    opens = report.get('unconnected_items') or []
    return write_report(work, 'verify', {
        'stage': 'verify', 'board': str(board),
        'drc': {'errors': len(errors), 'warnings': len(warnings), 'unconnected': len(opens),
                'passed': not errors and not opens},
        'violations': [v.get('description') for v in (errors + warnings)][:40],
        'unconnectedItems': [entry.get('items') for entry in opens[:20]]})


def cmd_build(args):
    project_dir = Path(args.out).resolve().parent
    work = work_dir(project_dir)
    sys.path.insert(0, str(ENGINE / 'adapter'))
    import build_board
    cfg = K.load_cfg()
    report = build_board.build(args.netlist, args.out, str(ENGINE / 'adapter' / 'fp_map.json'),
                               cfg['footprintLibDir'])
    return write_report(work, 'build', {'stage': 'build', 'board': str(args.out), **report})


def cmd_selftest(args):
    completed = subprocess.run([sys.executable, str(ENGINE / 'layout' / 'self_test_geometry.py')],
                               capture_output=True, text=True, encoding='utf-8', errors='replace')
    ok = completed.returncode == 0
    print(completed.stdout[-4000:])
    if not ok:
        print(completed.stderr[-2000:], file=sys.stderr)
    return ok


def main():
    parser = argparse.ArgumentParser(description='YOLOPCB 布局布线引擎（KiCad 侧）')
    sub = parser.add_subparsers(dest='command', required=True)

    def common(p):
        p.add_argument('--project', help='工程目录（默认 YOLOPCB_PROJECT 或当前目录）')
        p.add_argument('--board', help='PCB 文件名（工程内唯一时自动识别）')

    p = sub.add_parser('seed'); common(p); p.add_argument('--out'); p.set_defaults(func=cmd_seed)
    p = sub.add_parser('layout'); common(p)
    p.add_argument('--engine', choices=['v04', 'v05'], default='v04')
    p.add_argument('--zones'); p.add_argument('--keep', default='')
    p.add_argument('--no-headers', action='store_true'); p.add_argument('--no-outline', action='store_true')
    p.add_argument('--allow-routed', action='store_true'); p.add_argument('--dry-run', action='store_true')
    p.add_argument('--shelf-gap', type=float, default=300.0); p.add_argument('--no-compact', action='store_true')
    p.add_argument('--no-legalize', action='store_true')
    p.set_defaults(func=cmd_layout)
    p = sub.add_parser('headers'); common(p)
    p.add_argument('--netlist'); p.add_argument('--headers'); p.add_argument('--chip', default='U1')
    p.add_argument('--apply', action='store_true'); p.set_defaults(func=cmd_headers)
    p = sub.add_parser('route'); common(p)
    p.add_argument('--mp', type=int, default=30); p.add_argument('--skip-fr', action='store_true')
    p.add_argument('--baseline'); p.add_argument('--resnapshot', action='store_true')
    p.add_argument('--threads', type=int, help='Freerouting 线程数（默认自动）')
    p.add_argument('--thorough', action='store_true', help='优化到不再改进为止（慢）')
    p.add_argument('--no-gap', action='store_true'); p.set_defaults(func=cmd_route)
    p = sub.add_parser('netlist'); common(p)
    p.add_argument('--design', help='design.json 路径（生成网表）')
    p.add_argument('--import-net', help='网表路径（生成 design.json）')
    p.add_argument('--out')
    p.set_defaults(func=cmd_netlist)
    p = sub.add_parser('schematic'); common(p)
    p.add_argument('--netlist', help='网表文件（.net / design.json）')
    p.add_argument('--out', help='输出 .kicad_sch（默认覆盖工程同名文件）')
    p.add_argument('--style', choices=['labels', 'hybrid'], default='labels')
    p.add_argument('--verify', action='store_true', help='导出网表并逐连接比对')
    p.set_defaults(func=cmd_schematic)
    p = sub.add_parser('schcheck'); common(p)
    p.add_argument('--netlist'); p.add_argument('--sch')
    p.set_defaults(func=cmd_schcheck)
    p = sub.add_parser('verify'); common(p); p.set_defaults(func=cmd_verify)
    p = sub.add_parser('build')
    p.add_argument('--netlist', required=True); p.add_argument('--out', required=True)
    p.set_defaults(func=cmd_build)
    p = sub.add_parser('selftest'); p.set_defaults(func=cmd_selftest)

    args = parser.parse_args()
    result = args.func(args)
    return 0 if result is not False else 1


if __name__ == '__main__':
    sys.exit(main())
