# -*- coding: utf-8 -*-
"""Netlist -> schematic, the way the migrated workflow expects it.

The netlist is the source of truth: it decides parts, pins and connectivity.
The schematic is generated for the user to look at, and is verified by
exporting a netlist back out of KiCad and comparing it connection by
connection with the input.

Pipeline: parse netlist -> resolve KiCad symbols -> layout on an A4 sheet ->
plan stubs/labels/NC -> write .kicad_sch -> export and compare.
"""
import json
import subprocess
import sys
import tempfile
from pathlib import Path

ENGINE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ENGINE), str(ENGINE / 'adapter'), str(ENGINE / 'schematic')]

import netlist_in  # noqa: E402
import sch_layout  # noqa: E402
import label_connect  # noqa: E402
import emit  # noqa: E402
import symbols as symbol_lib  # noqa: E402

UNIT = emit.MM_PER_UNIT     # 0.254 mm per layout unit
A4 = (1170, 825)


def _pin_actual(parts, pos):
    """Pin positions on the sheet (layout units), following the layout rotation."""
    result = {}
    for ref, (x, y, rot) in pos.items():
        for number, (dx, dy) in (parts[ref].get('pins') or {}).items():
            px, py = sch_layout.rot_pt(dx, dy, rot)
            result[(ref, str(number))] = (x + px, y + py)
    return result



def _outward(ref, number, pos, parts, pins_actual):
    """引脚在器件中心的哪一侧：右侧/上方 -> 标签朝右（0°），否则朝左（180°）。"""
    center = pos.get(ref)
    xy = pins_actual.get((ref, str(number)))
    if not center or not xy:
        return True
    return (xy[0] - center[0]) >= 0



def _separate(parts, pos, page, rounds=40, minimum=8.0):
    """把引脚落在一起（或过近）的器件推开，避免 ERC 的 pin_to_pin 短路。

    扫描器比布局引擎的包围盒更严格：只看真实引脚坐标，按位号顺序处理，
    后处理的器件让位（坐标吸附 5 单位网格）。
    """
    order = sorted(pos)
    nudged = []
    for _ in range(rounds):
        moved = False
        for index, a in enumerate(order):
            for b in order[index + 1:]:
                pa = [_pin_xy(parts, pos, a, n) for n in (parts[a].get('pins') or {})]
                pb = [_pin_xy(parts, pos, b, n) for n in (parts[b].get('pins') or {})]
                if not pa or not pb:
                    continue
                gap = min(((x1 - x2) ** 2 + (y1 - y2) ** 2) ** 0.5
                          for x1, y1 in pa for x2, y2 in pb)
                if gap >= minimum:
                    continue
                x, y, rot = pos[b]
                ny = y + 25
                if ny > page[1] - 140:
                    ny = max(60.0, y - 25)
                pos[b] = [x, ny, rot]
                if b not in nudged:
                    nudged.append(b)
                moved = True
        if not moved:
            break
    return pos, nudged


def _pin_xy(parts, pos, ref, number):
    x, y, rot = pos[ref]
    dx, dy = parts[ref]['pins'][number]
    px, py = sch_layout.rot_pt(dx, dy, rot)
    return (x + px, y + py)


def build(netlist_path, out_sch, project_name, root=None, style='labels',
          page=A4, symbols_root=None, log=print):
    report = {'stage': 'schematic'}
    model = netlist_in.parse_file(str(netlist_path))
    comps, nets = model['components'], model['nets']
    if not comps:
        raise RuntimeError('网表里没有元件：%s' % netlist_path)

    library = symbol_lib.Symbols(symbols_root or root or ENGINE.parent)
    parts, resolved, items = {}, {}, []
    for ref in sorted(comps):
        comp = comps[ref]
        lib_id = comp.get('lib_id') or ''
        if not lib_id:
            raise RuntimeError('%s 缺少 libsource，无法确定原理图符号；请在网表里补 lib_id' % ref)
        symbol = library.resolve(lib_id)
        resolved[lib_id] = symbol
        parts[ref] = {'pins': {number: [x / UNIT, -y / UNIT]
                               for number, (x, y) in symbol['pins'].items()},
                      'kinds': dict(symbol.get('kinds') or {}),
                      'fp': comp.get('footprint') or ''}

    sch_layout.set_parts(parts)
    pos = sch_layout.compute_layout({ref: ref for ref in comps}, nets, page=page)
    pos, nudged = _separate(parts, pos, page)
    pins_actual = _pin_actual(parts, pos)
    if nudged:
        log('引脚重合分离：%s' % ', '.join(nudged))
    plan = label_connect.plan({ref: ref for ref in comps}, nets, pos, parts, pins_actual,
                              style=style, keep_bottom=page[1] - 120,
                              title_zone=(page[0] - 450, page[1] - 150))

    for ref in sorted(pos):
        x, y, rot = pos[ref]
        items.append({
            'ref': ref, 'lib_id': comps[ref]['lib_id'],
            'value': comps[ref].get('value') or '',
            'footprint': comps[ref].get('footprint') or '',
            'x': round(x * UNIT, 3), 'y': round(y * UNIT, 3),
            'rot': int(rot) % 360,
            'pin_numbers': [str(n) for n in (parts[ref].get('pins') or {})],
        })

    # 连通性由"标签压在引脚端点上"承担：不画导线，就不会有导线穿过邻脚造成的误连。
    # 方向只影响文字朝外还是朝内，不影响电气。
    labels = []
    for net, pins in nets.items():
        if len(pins) < 2:
            continue
        for pin in pins:
            ref, number = pin.split('.', 1)
            xy = pins_actual.get((ref, number))
            if not xy:
                continue
            labels.append((net, xy[0] * UNIT, xy[1] * UNIT,
                           0 if _outward(ref, number, pos, parts, pins_actual) else 180))
    wires = []
    no_connects = []
    for ref, pin in plan['nc']:
        xy = pins_actual.get((ref, str(pin)))
        if xy:
            no_connects.append((xy[0] * UNIT, xy[1] * UNIT))

    # 电源网补 PWR_FLAG：否则 ERC 报 power_pin_not_driven（参考板也是这么处理的）
    def _bare(net):
        return net.lstrip('/').rsplit('/', 1)[-1]

    def _has_kind(pins, kind):
        return any((parts.get(p.split('.')[0], {}).get('kinds') or {}).get(p.split('.', 1)[1]) == kind
                   for p in pins)

    def _drives_power(pins):
        # 有电源输入脚的网同样需要 PWR_FLAG（例如 CH_VCC 这种私有电源网名）
        for pin in pins:
            ref, number = pin.split('.', 1)
            if (parts.get(ref, {}).get('kinds') or {}).get(number) == 'power_in':
                return True
        return False

    # 已经有 power_out 脚（如 LDO 的输出）的网不需要 PWR_FLAG，否则两个 power_out 相连会报错
    power_nets = sorted(net for net, pins in nets.items()
                        if len(pins) >= 2 and not _has_kind(pins, 'power_out')
                        and (label_connect.power_like(_bare(net)) or _drives_power(pins)))
    flag_symbol = library.resolve('power:PWR_FLAG')
    resolved['power:PWR_FLAG'] = flag_symbol
    for index, net in enumerate(power_nets):
        flag_x = 60 + (index % 6) * 70
        flag_y = page[1] - 70 - (index // 6) * 40
        items.append({'ref': '#FLG%02d' % (index + 1), 'lib_id': 'power:PWR_FLAG',
                      'value': 'PWR_FLAG', 'footprint': '',
                      'x': round(flag_x * UNIT, 3), 'y': round(flag_y * UNIT, 3), 'rot': 0,
                      'pin_numbers': ['1']})
        labels.append((net, flag_x * UNIT, flag_y * UNIT, 0))
    report['powerFlags'] = power_nets

    lib_texts = {lib_id: resolved[lib_id]['text'] for lib_id in resolved}
    emit.write_schematic(out_sch, project=project_name, symbols=lib_texts,
                         items=items, labels=labels, wires=wires,
                         no_connects=no_connects)
    report.update({
        'netlist': str(netlist_path), 'output': str(out_sch),
        'counts': {'components': len(items), 'nets': len(nets), 'labels': len(labels),
                   'wires': len(wires), 'noConnects': len(no_connects)},
        'warnings': list(plan.get('warns') or [])[:20] + list(model.get('warnings') or [])[:20],
    })
    return report


def _partition(nets):
    """Connection partition: net names differ between exports, pin groups do not."""
    return {frozenset(group) for group in nets.values() if len(group) >= 2}


def verify(netlist_path, sch_path, cli_path, log=print):
    """Export the generated schematic back to a netlist and compare partitions."""
    with tempfile.TemporaryDirectory() as folder:
        exported = Path(folder) / 'verify.net'
        completed = subprocess.run(
            [str(cli_path), 'sch', 'export', 'netlist', '--format', 'kicadsexpr',
             '-o', str(exported), str(sch_path)],
            capture_output=True, text=True, encoding='utf-8', errors='replace')
        if completed.returncode != 0 or not exported.exists():
            return {'ok': False, 'error': '原理图导出网表失败：%s' % (completed.stderr or completed.stdout)[-600:]}
        model = netlist_in.parse_file(str(exported))

    source = netlist_in.parse_file(str(netlist_path))
    want, got = _partition(source['nets']), _partition(model['nets'])
    missing = [sorted(g) for g in (want - got)][:10]
    extra = [sorted(g) for g in (got - want)][:10]
    source_refs = set(source['components'])
    got_refs = set(model['components'])
    return {
        'ok': not missing and not extra and source_refs == got_refs,
        'components': {'expected': len(source_refs), 'generated': len(got_refs),
                       'missing': sorted(source_refs - got_refs)[:10],
                       'extra': sorted(got_refs - source_refs)[:10]},
        'nets': {'expected': len(want), 'generated': len(got),
                 'missing': missing, 'extra': extra},
    }


def main():
    import argparse
    parser = argparse.ArgumentParser(description='网表 → KiCad 原理图')
    parser.add_argument('netlist')
    parser.add_argument('--out', required=True)
    parser.add_argument('--project', default='board')
    parser.add_argument('--style', choices=['labels', 'hybrid'], default='labels')
    parser.add_argument('--report')
    parser.add_argument('--verify', action='store_true', help='导出网表并比对')
    args = parser.parse_args()
    root = ENGINE.parent
    report = build(args.netlist, args.out, args.project, root=root, style=args.style)
    if args.verify:
        import paths
        report['verify'] = verify(args.netlist, args.out, paths.KICAD_CLI)
    if args.report:
        Path(args.report).write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding='utf-8')
    print(json.dumps(report, ensure_ascii=False, indent=1))


if __name__ == '__main__':
    main()
