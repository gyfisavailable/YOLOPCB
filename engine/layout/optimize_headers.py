#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""排针重映射（嘉立创EDA / 平台中立版）

在“布局之后、布线之前”运行：用已布局板的实际几何，把“哪个信号挂哪个排针脚”
重新指派，最小化 芯片脚焊盘 → 排针焊盘 的总距离。

与 KiCad 侧 platform/kicad/optimize_headers.py 的区别：
  - 排针 ref / 针数 / 芯片 / 电源网全部可配置（不再写死 J1/J2 20P、U1、40 槽）；
  - 支持 design.json（推荐）、KiCad .net、Protel2（EasyEDA 导出）三种输入；
  - 输出 header_map.json；--apply 时：
      * design.json：原地改写（自动 .bak）；
      * 网表：生成 <stem>.design.json + <stem>.remapped.net（给 sch_build.py 用）。

用法:
  python3 scripts/layout/optimize_headers.py <design.json|netlist> <seed.json> \
      [--headers J3,J4] [--chip U1] [--power GND:4,+3V3:2,+5V:1] [--apply]

  seed.json = EasyEDA export_with_holes.js 的 result（components[].pads[] 绝对坐标 mil）

注意:
  - 只改 --headers 指定的排针节点；其它连接器（Type-C/SWD/BOOT 等）不动；
  - 电源网按“当前排针上的针数”保留（GND 4 针就还是 4 针），成本按 0 计；
  - NC（未连接）针作为填充槽，成本 0，自动占对信号最差的槽位；
  - 所有距离单位 = mil（seed 的坐标系）。
"""
import argparse
import json
import math
import re
import sys
from pathlib import Path

ENGINE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ENGINE / 'adapter'))

POWER_NAMES = {'GND', '+3V3', '+5V', '+3V3A', 'VDDA', 'VCC', 'VDD', 'VBUS'}


def nat(s):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r'(\d+)', str(s))]


def nat_node(s):
    ref, pin = s.split('.', 1)
    return (nat(ref), nat(pin))


# ---------------------------------------------------------------- 几何
def load_geo(seed_path, headers):
    d = seed_path if isinstance(seed_path, dict) else json.loads(
        Path(seed_path).read_text(encoding='utf-8'))
    comps = d['components']
    geo = {}
    header_slots = {}
    header_pads = {}
    for c in comps:
        ref = c['ref']
        for p in c['pads']:
            pin = str(p['n'])
            geo.setdefault((ref, pin), (float(p['x']), float(p['y'])))
            if ref in headers:
                header_pads.setdefault(ref, []).append(
                    {'pin': pin, 'x': float(p['x']), 'y': float(p['y']),
                     'net': p.get('net') or ''})
    for ref in headers:
        pads = header_pads.get(ref, [])
        if not pads:
            raise SystemExit('排针 %s 在 seed 中不存在' % ref)
        # 同一脚号多焊盘（Type-C 外壳等）只取第一个；普通排针脚号唯一
        uniq = {}
        dup = 0
        for p in pads:
            if p['pin'] in uniq:
                dup += 1
                continue
            uniq[p['pin']] = p
        if dup:
            print('  [warn] %s 有 %d 个重复脚号，按脚号去重（第一个焊盘）' % (ref, dup))
        header_slots[ref] = sorted(uniq.values(), key=lambda p: nat(p['pin']))
    return geo, header_slots


# ---------------------------------------------------------------- 匈牙利
def hungarian(cost):
    """e-maxx O(n^3)；cost[i][j]；返回 assign[i]=j"""
    n = len(cost)
    INF = float('inf')
    u = [0.0] * (n + 1)
    v = [0.0] * (n + 1)
    p = [0] * (n + 1)
    way = [0] * (n + 1)
    for i in range(1, n + 1):
        p[0] = i
        j0 = 0
        minv = [INF] * (n + 1)
        used = [False] * (n + 1)
        while True:
            used[j0] = True
            i0 = p[j0]
            delta = INF
            j1 = -1
            for j in range(1, n + 1):
                if not used[j]:
                    cur = cost[i0 - 1][j - 1] - u[i0] - v[j]
                    if cur < minv[j]:
                        minv[j] = cur
                        way[j] = j0
                    if minv[j] < delta - 1e-12:
                        delta = minv[j]
                        j1 = j
            for j in range(0, n + 1):
                if used[j]:
                    u[p[j]] += delta
                    v[j] -= delta
                else:
                    minv[j] -= delta
            j0 = j1
            if p[j0] == 0:
                break
        while True:
            j1 = way[j0]
            p[j0] = p[j1]
            j0 = j1
            if j0 == 0:
                break
    ans = [-1] * n
    for j in range(1, n + 1):
        if p[j] > 0:
            ans[p[j] - 1] = j - 1
    return ans


# ---------------------------------------------------------------- 输入
def design_from_netlist(net_path):
    import netlist_in
    model = netlist_in.parse_file(str(net_path))
    comps = []
    for ref in sorted(model['components'], key=nat):
        c = model['components'][ref]
        ent = {'ref': ref, 'value': c.get('value') or '',
               'footprint': c.get('footprint') or ''}
        if c.get('lcsc'):
            ent['lcsc'] = c['lcsc']
        comps.append(ent)
    nets = []
    for name in sorted(model['nets'], key=nat):
        nets.append({'name': name,
                     'nodes': sorted(set(model['nets'][name]), key=nat_node)})
    return {'meta': {'name': Path(net_path).stem,
                     'note': '由 %s 导入' % Path(net_path).name},
            'components': comps, 'nets': nets}


def load_design(path):
    p = Path(path)
    if p.suffix.lower() == '.json':
        d = json.loads(p.read_text(encoding='utf-8'))
        if not isinstance(d.get('nets'), list) or not isinstance(d.get('components'), list):
            raise SystemExit('不是 design.json（缺 components/nets 列表）')
        return d, 'design'
    return design_from_netlist(p), 'netlist'


def auto_headers(design, seed, min_pins=8):
    """按 design 的 footprint 名 + seed 的脚数自动找排针。"""
    seed_pins = {}
    for c in seed['components']:
        seed_pins[c['ref']] = len({str(p['n']) for p in c['pads']})
    out = []
    for c in design['components']:
        ref = c['ref']
        fp = (c.get('footprint') or '').upper()
        val = (c.get('value') or '').upper()
        if not (ref.startswith('J') or ref.startswith('P')):
            continue
        if not any(k in fp for k in ('HDR', 'PINHEADER', 'HEADER')):
            continue
        if seed_pins.get(ref, 0) < min_pins:
            continue
        out.append(ref)
    return sorted(out, key=nat)


def parse_power(spec, netinfo):
    """--power GND:4,+3V3:2 -> {name: count}; 缺省按当前排针针数保留。"""
    if spec:
        out = {}
        for part in spec.split(','):
            part = part.strip()
            if not part:
                continue
            if ':' not in part:
                raise SystemExit('--power 格式应为 NET:COUNT，例如 GND:4,+3V3:2')
            name, cnt = part.split(':', 1)
            out[name.strip()] = int(cnt)
        return out
    out = {}
    for name, info in netinfo.items():
        if name in POWER_NAMES:
            out[name] = len(info['hdr'])
    return out


# ---------------------------------------------------------------- 求解
def optimize(design, seed, headers, chip, power_spec, keep_power=True):
    geo, header_slots = load_geo(seed, headers)
    slots = []
    for ref in headers:
        for p in header_slots[ref]:
            slots.append({'ref': ref, 'pin': p['pin'], 'x': p['x'], 'y': p['y']})
    slot_index = {(s['ref'], s['pin']): i for i, s in enumerate(slots)}

    netinfo = {}
    for net in design['nets']:
        hdr, chip_pins, src = [], [], []
        for node in net['nodes']:
            if '.' not in node:
                continue
            ref, pin = node.split('.', 1)
            if ref in headers:
                hdr.append((ref, pin))
            elif ref == chip:
                chip_pins.append(pin)
            else:
                src.append((ref, pin))
        if hdr:
            netinfo[net['name']] = {'hdr': hdr, 'chip': chip_pins, 'src': src}

    missing = sorted({hp for info in netinfo.values() for hp in info['hdr']
                      if hp not in slot_index}, key=lambda x: (nat(x[0]), nat(x[1])))
    if missing:
        raise SystemExit('netlist 中这些排针脚在 seed 里不存在: %s'
                         % ','.join('%s.%s' % h for h in missing[:20]))

    power = parse_power(power_spec, netinfo)

    # 默认保留电源网在当前排针上的位置（电源输入/去耦位置通常有结构含义）；
    # --move-power 才允许它们去抢“对信号最差”的槽位。
    fixed = {}
    if keep_power:
        for name in power:
            for hp in netinfo.get(name, {}).get('hdr', []):
                if hp in slot_index:
                    fixed[hp] = name
    free_slots = [s for s in slots if (s['ref'], s['pin']) not in fixed]

    units = []
    for name in sorted(netinfo, key=nat):
        if name in power:
            if keep_power:
                continue
            cnt = power.get(name, len(netinfo[name]['hdr']))
        else:
            cnt = len(netinfo[name]['hdr'])
        units += [name] * cnt
    nc = len(free_slots) - len(units)
    if nc < 0:
        raise SystemExit('排针空槽 %d < 网络占用 %d（netlist 与 seed 不匹配？）'
                         % (len(free_slots), len(units)))
    units += ['NC'] * nc

    def cost_of(name, slot):
        if name == 'NC' or name in power:
            return 0.0
        pts = [geo.get((chip, pin)) for pin in netinfo[name]['chip']]
        pts = [p for p in pts if p]
        if not pts:
            return 0.0
        return min(math.hypot(p[0] - slot['x'], p[1] - slot['y']) for p in pts)

    cost = [[cost_of(nm, s) for s in free_slots] for nm in units]
    assign = hungarian(cost)

    newmap = dict(fixed)
    for ui, si in enumerate(assign):
        s = free_slots[si]
        newmap[(s['ref'], s['pin'])] = units[ui]
    # 未参与求解的槽位（既非 fixed、也非 free 单元）理论上不存在；兜底 NC
    for s in slots:
        newmap.setdefault((s['ref'], s['pin']), 'NC')

    before = after = 0.0
    rows = []
    for name in sorted(netinfo, key=nat):
        is_pwr = name in power
        if is_pwr:
            anchors = [geo.get(s) for s in netinfo[name]['src']]
        else:
            anchors = [geo.get((chip, pin)) for pin in netinfo[name]['chip']]
        anchors = [p for p in anchors if p]
        oldpins = netinfo[name]['hdr']
        newpins = [p for p, n2 in newmap.items() if n2 == name]

        def dist(pins):
            vals = []
            for a in anchors:
                for hp in pins:
                    q = geo.get(hp)
                    if q:
                        vals.append(math.hypot(a[0] - q[0], a[1] - q[1]))
            return min(vals) if vals else 0.0

        d_old = dist(oldpins)
        d_new = dist(newpins)
        if not is_pwr:
            before += d_old
            after += d_new
        rows.append({'net': name, 'kind': 'power' if is_pwr else 'signal',
                     'chip': netinfo[name]['chip'],
                     'old': ['%s.%s' % h for h in oldpins],
                     'new': ['%s.%s' % h for h in sorted(newpins, key=lambda x: (nat(x[0]), nat(x[1])))],
                     'd_old': round(d_old), 'd_new': round(d_new)})

    rep = {
        'tool': 'optimize_headers_eda v1',
        'chip': chip,
        'headers': headers,
        'power': power,
        'total_slots': len(slots),
        'signals_before_mil': round(before),
        'signals_after_mil': round(after),
        'drop_pct': round(100 * (1 - after / max(1.0, before)), 1),
        'pin_table': {'%s.%s' % (s['ref'], s['pin']): newmap[(s['ref'], s['pin'])]
                      for s in sorted(slots, key=lambda x: (nat(x['ref']), nat(x['pin'])))},
        'power_pins': {'%s.%s' % (s['ref'], s['pin']): newmap[(s['ref'], s['pin'])]
                       for s in slots if newmap[(s['ref'], s['pin'])] in power},
        'nc_pins': ['%s.%s' % (s['ref'], s['pin']) for s in slots
                    if newmap[(s['ref'], s['pin'])] == 'NC'],
        'nets': rows,
    }
    return netinfo, newmap, rep


# ---------------------------------------------------------------- 应用
def apply_design(design, netinfo, newmap, headers):
    for net in design['nets']:
        name = net['name']
        if name not in netinfo:
            continue
        keep = [nd for nd in net['nodes'] if nd.split('.', 1)[0] not in headers]
        newpins = ['%s.%s' % (ref, pin) for (ref, pin), n2 in newmap.items()
                   if n2 == name]
        net['nodes'] = sorted(set(keep + newpins), key=nat_node)


def write_back(design, input_path, kind, out_dir, apply):
    p = Path(input_path)
    out_dir = Path(out_dir) if out_dir else p.parent
    rep_path = out_dir / (p.stem + '.header_map.json')
    if not apply:
        return rep_path, None, None
    bak = Path(str(p) + '.bak')
    if kind == 'design':
        if not bak.exists():
            bak.write_text(p.read_text(encoding='utf-8'), encoding='utf-8')
        p.write_text(json.dumps(design, ensure_ascii=False, indent=1), encoding='utf-8')
        return rep_path, p, None
    # 网表输入：生成 design.json + KiCad .net，供 sch_build.py 使用
    design_path = out_dir / (p.stem + '.design.json')
    design_path.write_text(json.dumps(design, ensure_ascii=False, indent=1),
                           encoding='utf-8')
    net_path = out_dir / (p.stem + '.remapped.net')
    import gen_netlist
    gen_netlist.export_net(str(design_path), str(net_path))
    return rep_path, design_path, net_path


def main():
    ap = argparse.ArgumentParser(description='排针重映射（EDA/平台中立）')
    ap.add_argument('input', help='design.json 或 KiCad .net / Protel2 网表')
    ap.add_argument('seed', help='EasyEDA export_with_holes.js 的 result（seed.json）')
    ap.add_argument('--headers', help='排针 ref，逗号分隔，例如 J3,J4；缺省自动找 HDR 封装 >=8 脚')
    ap.add_argument('--chip', default='U1', help='主芯片 ref（默认 U1）')
    ap.add_argument('--power', help='电源网及保留针数，例如 GND:4,+3V3:2,+5V:1；缺省按当前针数')
    ap.add_argument('--move-power', action='store_true',
                    help='允许电源网换针（默认保留电源网在当前排针上的位置）')
    ap.add_argument('--apply', action='store_true', help='写回（design.json 原地 / 网表生成新文件）')
    ap.add_argument('--out-dir', help='输出目录（默认输入所在目录）')
    args = ap.parse_args()

    design, kind = load_design(args.input)
    seed = json.loads(Path(args.seed).read_text(encoding='utf-8'))
    headers = ([h.strip() for h in args.headers.split(',') if h.strip()]
               if args.headers else auto_headers(design, seed))
    if not headers:
        raise SystemExit('未找到排针：请用 --headers J3,J4 指定')
    print('输入: %s (%s)' % (args.input, kind))
    print('芯片: %s  排针: %s' % (args.chip, ','.join(headers)))
    netinfo, newmap, rep = optimize(design, seed, headers, args.chip, args.power,
                                    keep_power=not args.move_power)
    print('电源网: %s%s' % (rep['power'],
                            '（保留原位）' if not args.move_power else '（允许换针）'))
    print('信号总距离: %d -> %d mil (降 %.1f%%)' % (
        rep['signals_before_mil'], rep['signals_after_mil'], rep['drop_pct']))
    print('--- 逐网（旧 -> 新）---')
    for r in rep['nets']:
        print('  %-8s [%-6s] %s -> %s   %d -> %d mil' % (
            r['net'], r['kind'], ','.join(r['old']), ','.join(r['new']),
            r['d_old'], r['d_new']))
    print('NC 针: %s' % (','.join(rep['nc_pins']) or '-'))

    rep_path, dpath, npath = write_back(design, args.input, kind, args.out_dir,
                                        args.apply)
    rep_path.write_text(json.dumps(rep, ensure_ascii=False, indent=1), encoding='utf-8')
    print('report ->', rep_path)
    if args.apply:
        apply_design(design, netinfo, newmap, headers)
        # 再写一次（apply 后的 design）
        if kind == 'design':
            Path(args.input).write_text(json.dumps(design, ensure_ascii=False, indent=1),
                                        encoding='utf-8')
        else:
            dpath.write_text(json.dumps(design, ensure_ascii=False, indent=1),
                             encoding='utf-8')
            import gen_netlist
            gen_netlist.export_net(str(dpath), str(npath))
        print('已改写:', dpath if kind == 'netlist' else args.input)
        if npath:
            print('  KiCad 网表:', npath)
    else:
        print('（dry-run；加 --apply 写回）')


if __name__ == '__main__':
    main()
