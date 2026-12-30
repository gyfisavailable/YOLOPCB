# -*- coding: utf-8 -*-
"""KiCad 侧网表生成器（平台中立设计源 <-> KiCad 网表，2026-10-18）

设计源 `design.json`（平台中立、两平台共用）：
  {
    "meta": {"name": "...", "note": "..."},
    "components": [{"ref": "U1", "value": "...", "footprint": "<立创封装名>",
                     "lcsc": "C8734"}, ...],
    "nets": [{"name": "+5V", "nodes": ["U2.3", "C9.1", ...]}, ...]
  }

用法（stdlib，任何 python 均可）:
  python gen_netlist.py import-net <in.net>   <out.design.json>   # 既有网表 -> 设计源
  python gen_netlist.py export-net <design.json> <out.net>        # 设计源 -> KiCad 网表
  python gen_netlist.py check      <a.net>    <b.net>             # 两网表语义等价校验
确定性：器件按自然序、网络按名序排序输出。
"""
import json
import re
import sys
from datetime import date
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import netlist_in  # noqa: E402


def _nat(s):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r'(\d+)', str(s))]


# ---------------------------------------------------------------- import
def import_net(net_path, out_path):
    model = netlist_in.parse_file(str(net_path))
    comps = []
    for ref in sorted(model['components'], key=_nat):
        c = model['components'][ref]
        ent = {'ref': ref, 'value': c.get('value') or '',
               'footprint': c.get('footprint') or ''}
        if c.get('lib_id'):
            ent['lib_id'] = c['lib_id']      # 原理图重建靠它定位符号
        if c.get('lcsc'):
            ent['lcsc'] = c['lcsc']
        comps.append(ent)
    nets = []
    for name in sorted(model['nets'], key=_nat):
        nets.append({'name': name,
                     'nodes': sorted(set(model['nets'][name]), key=_nat)})
    design = {
        'meta': {'name': Path(net_path).stem,
                 'note': '平台中立设计源（由 %s 导入）' % Path(net_path).name},
        'components': comps,
        'nets': nets,
    }
    Path(out_path).write_text(json.dumps(design, ensure_ascii=False, indent=1),
                              encoding='utf-8')
    return design


# ---------------------------------------------------------------- export
def export_net(design_path, out_path):
    d = json.loads(Path(design_path).read_text(encoding='utf-8'))
    lines = ['(export (version "E")',
             '  (design',
             '    (source "%s")' % (d.get('meta', {}).get('name') or Path(design_path).stem),
             '    (date "%s")' % date.today().isoformat(),
             '    (tool "yolopcb-kicad-gen"))',
             '  (components']
    for c in sorted(d['components'], key=lambda x: _nat(x['ref'])):
        val = (c.get('value') or '').replace('"', "'")
        fp = (c.get('footprint') or '').replace('"', "'")
        lines.append('    (comp (ref "%s")' % c['ref'])
        lines.append('      (value "%s")' % val)
        lines.append('      (footprint "%s")' % fp)
        lib_id = c.get('lib_id') or ''
        if ':' in lib_id:
            lib_name, part = lib_id.split(':', 1)
        else:
            lib_name, part = 'Device', val
        lines.append('      (libsource (lib "%s") (part "%s"))' % (lib_name, part))
        if c.get('lcsc'):
            lines.append('      (property (name "LCSC") (value "%s")))' % c['lcsc'])
        else:
            lines.append('    )')
    lines.append('  )')
    lines.append('  (nets')
    for i, net in enumerate(sorted(d['nets'], key=lambda x: _nat(x['name'])), 1):
        lines.append('    (net (code "%d") (name "%s")' % (i, net['name']))
        for node in sorted(set(net['nodes']), key=_nat):
            ref, pin = node.split('.', 1)
            lines.append('      (node (ref "%s") (pin "%s") (pintype "passive"))'
                         % (ref, pin))
        lines.append('    )')
    lines.append('  ))')
    Path(out_path).write_text('\n'.join(lines) + '\n', encoding='utf-8')
    return len(d['components']), len(d['nets'])


# ---------------------------------------------------------------- check
def check(a_path, b_path):
    ma = netlist_in.parse_file(str(a_path))
    mb = netlist_in.parse_file(str(b_path))
    diffs = []
    ra, rb = set(ma['components']), set(mb['components'])
    for ref in sorted(ra - rb):
        diffs.append('组件仅存在 A: %s' % ref)
    for ref in sorted(rb - ra):
        diffs.append('组件仅存在 B: %s' % ref)
    for ref in sorted(ra & rb):
        ca, cb = ma['components'][ref], mb['components'][ref]
        for k in ('value', 'footprint'):
            if (ca.get(k) or '') != (cb.get(k) or ''):
                diffs.append('%s.%s: A=%r B=%r' % (ref, k, ca.get(k), cb.get(k)))
    na, nb = set(ma['nets']), set(mb['nets'])
    for n in sorted(na - nb):
        diffs.append('网络仅存在 A: %s' % n)
    for n in sorted(nb - na):
        diffs.append('网络仅存在 B: %s' % n)
    for n in sorted(na & nb):
        sa, sb = sorted(set(ma['nets'][n])), sorted(set(mb['nets'][n]))
        if sa != sb:
            only_a = sorted(set(sa) - set(sb))
            only_b = sorted(set(sb) - set(sa))
            diffs.append('网络 %s 节点差异: A独有 %s / B独有 %s' %
                         (n, only_a, only_b))
    n_pins = sum(len(v) for v in ma['nets'].values())
    print('A: %d 器件 / %d 网络 / %d 节点' % (len(ma['components']), len(ma['nets']), n_pins))
    print('B: %d 器件 / %d 网络 / %d 节点' %
          (len(mb['components']), len(mb['nets']),
           sum(len(v) for v in mb['nets'].values())))
    if diffs:
        print('差异 %d 处:' % len(diffs))
        for d in diffs[:40]:
            print('  -', d)
        return False
    print('语义等价: PASS')
    return True


def main():
    a = sys.argv[1:]
    if not a:
        print(__doc__)
        return
    if a[0] == 'import-net':
        d = import_net(a[1], a[2])
        print('design.json: %d 器件 / %d 网络 -> %s' %
              (len(d['components']), len(d['nets']), a[2]))
    elif a[0] == 'export-net':
        nc, nn = export_net(a[1], a[2])
        print('KiCad 网表: %d 器件 / %d 网络 -> %s' % (nc, nn, a[2]))
    elif a[0] == 'check':
        ok = check(a[1], a[2])
        raise SystemExit(0 if ok else 1)
    else:
        raise SystemExit('unknown cmd %s' % a[0])


if __name__ == '__main__':
    main()
