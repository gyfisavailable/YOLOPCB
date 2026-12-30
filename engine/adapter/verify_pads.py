# -*- coding: utf-8 -*-
"""pad 级回环验收（用 engine 自己的 rot_pt 背书旋转约定）

检查：engine 模型预测的焊盘世界坐标 == KiCad 实际回读坐标
（seed_before + placements -> 预测；seed_after -> 实测）

用法（workflow venv）：python verify_pads.py <ws> <seed_before> <placements> <seed_after> <out.json>
"""
import json
import math
import sys
from pathlib import Path


def main(ws, sb, pl, sa, out):
    sys.path.insert(0, str(Path(ws) / 'scripts' / 'layout'))
    import engine_v04 as E

    before = json.load(open(sb, encoding='utf-8'))
    after = json.load(open(sa, encoding='utf-8'))
    placements = json.load(open(pl, encoding='utf-8'))
    cb = {c['ref']: c for c in before['components']}
    ca = {c['ref']: c for c in after['components']}

    rep = {'n_checked': 0, 'max_pos_delta': 0.0, 'max_rot_delta': 0.0,
           'max_pad_delta': 0.0, 'issues': [], 'worst': []}
    for ref, mv in sorted(placements.items()):
        if ref not in cb or ref not in ca:
            rep['issues'].append(ref + ': missing in seed')
            continue
        c0, c1 = cb[ref], ca[ref]
        dpos = math.hypot(c1['x'] - mv['x'], c1['y'] - mv['y'])
        dr = (c1['rot'] - mv['rot']) % 360
        dr = min(dr, 360 - dr)
        rep['max_pos_delta'] = max(rep['max_pos_delta'], dpos)
        rep['max_rot_delta'] = max(rep['max_rot_delta'], dr)
        if dpos > 0.51 or dr > 0.51:
            rep['issues'].append('%s: posΔ=%.2f rotΔ=%.1f' % (ref, dpos, dr))

        p0, p1 = {}, {}
        for p in c0['pads']:
            p0.setdefault(str(p['n']), []).append(p)
        for p in c1['pads']:
            p1.setdefault(str(p['n']), []).append(p)
        for n, lst in p1.items():
            l0 = p0.get(n, [])
            if len(l0) != len(lst):
                rep['issues'].append('%s.%s pad count %d vs %d' % (ref, n, len(l0), len(lst)))
                continue
            for i, pa in enumerate(lst):
                pb = l0[i]
                loc = E.rot_pt(pb['x'] - c0['x'], pb['y'] - c0['y'], -c0['rot'])
                px, py = E.rot_pt(loc[0], loc[1], mv['rot'])
                ex, ey = mv['x'] + px, mv['y'] + py
                d = math.hypot(pa['x'] - ex, pa['y'] - ey)
                if d > rep['max_pad_delta']:
                    rep['max_pad_delta'] = d
                    rep['worst'] = rep['worst'][-4:] + [
                        '%s.%s#%d: pred(%.2f,%.2f) got(%.2f,%.2f) Δ%.3f'
                        % (ref, n, i, ex, ey, pa['x'], pa['y'], d)]
        rep['n_checked'] += 1

    # 网络一致性
    if set(before['nets'].keys()) == set(after['nets'].keys()):
        rep['nets_ok'] = True
    else:
        rep['nets_ok'] = False
        rep['nets_diff'] = {
            'lost': sorted(set(before['nets']) - set(after['nets'])),
            'gained': sorted(set(after['nets']) - set(before['nets']))}

    Path(out).write_text(json.dumps(rep, ensure_ascii=False, indent=1), encoding='utf-8')
    print(json.dumps(rep, ensure_ascii=False, indent=1))
    ok = (not rep['issues']) and rep['max_pos_delta'] <= 0.51 and rep['max_rot_delta'] <= 0.51 \
        and rep['max_pad_delta'] <= 0.51 and rep.get('nets_ok')
    print('VERIFY_PADS:', 'PASS' if ok else 'FAIL')
    return 0 if ok else 2


if __name__ == '__main__':
    sys.exit(main(*sys.argv[1:6]))
