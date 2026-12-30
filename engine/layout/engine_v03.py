import json
import math
import os
import random
import re
import sys

BASE = os.path.dirname(os.path.abspath(__file__))

PAD_PAD = 45.0
GRID = 5.0
GAP_MIN = 15.0
SILK_MARGIN = 24.0
PAD_EXT = 28.0
MM2 = 39.3701


def parse_body_dims(fp):
    if not fp:
        return None
    mm = MM2
    bd = re.search(r'BD(\d+(?:\.\d+)?)', fp)
    if bd:
        d = float(bd.group(1)) * mm
        return (d, d)
    # KiCad 官方库把尺寸写进封装名：SOIC-16_3.9x9.9mm / Fuse_1206_3216Metric
    box = re.search(r'(\d+(?:\.\d+)?)x(\d+(?:\.\d+)?)mm', fp)
    if box:
        return (float(box.group(1)) * mm, float(box.group(2)) * mm)
    metric = re.search(r'_(\d{4})Metric', fp)
    if metric:
        code = metric.group(1)
        return (int(code[:2]) / 10.0 * mm, int(code[2:]) / 10.0 * mm)
    l = re.search(r'[_-]L(\d+(?:\.\d+)?)', fp)
    w = re.search(r'[_-]W(\d+(?:\.\d+)?)', fp)
    if l and w:
        return (float(l.group(1)) * mm, float(w.group(1)) * mm)
    table = [('0402', (39, 20)), ('0603', (63, 31)), ('0805', (79, 49)), ('1206', (126, 63)),
             ('SOT-23', (114, 51)), ('SOT-323', (80, 40)), ('SOT-223', (252, 134)),
             ('SOP', (197, 157)), ('SOIC', (197, 157)), ('SSOP', (240, 200)),
             ('TO-92', (189, 146)), ('TO-220', (400, 360)), ('TO-252', (252, 220)),
             ('QFN', (200, 200)), ('DFN', (160, 160)), ('SOD', (100, 60)), ('DO-214', (180, 100))]
    for k, (a, b) in table:
        if k in fp:
            return (a, b)
    return None
W_OVERLAP = 20.0
W_BOUNDS = 20.0
W_DECOUPLE = 1.0
POWER_NETS = {'VCC', 'GND', 'VDD', 'VBAT', '+3V3', '+5V', 'VSS', 'VEE', 'VIN', 'VBUS'}
EDGE_PREFIX = ('H', 'J', 'P', 'SW', 'S', 'K', 'CN', 'X', 'USB', 'DC', 'BAT', 'TP', 'M')


def is_power(net):
    if not net:
        return False
    n = net.upper()
    if n in POWER_NETS:
        return True
    if n.endswith('GND') or n.endswith('VCC') or n.endswith('VDD') or n.endswith('VSS'):
        return True
    if re.match(r'^[+-]?\d+(\.\d+)?V\d*$', n):
        return True
    return False


def power_kind(net):
    if not net:
        return None
    n = net.upper()
    if 'GND' in n or n in ('VSS', 'VEE'):
        return 'gnd'
    if n in ('VCC', 'VDD', 'VBAT', 'VIN', 'VBUS', 'PWR') or n.startswith('+') or re.match(r'^\d+(\.\d+)?V\d*$', n):
        return 'vcc'
    return None


def rot(v, deg):
    # 与 EasyEDA 实际旋转约定一致（经验映射，见 engine_v04 探针验证）：
    # 90°: (x,y)->(y,-x); 180°: (-x,-y); 270°: (-y,x)
    r = deg % 360
    x, y = v
    if r == 0:
        return (x, y)
    if r == 90:
        return (y, -x)
    if r == 180:
        return (-x, -y)
    if r == 270:
        return (-y, x)
    rr = math.radians(deg)
    return (x * math.cos(rr) - y * math.sin(rr), x * math.sin(rr) + y * math.cos(rr))


def snap(v):
    return round(v / GRID) * GRID


def pad_pos(offs, rot_deg, cx, cy, pad_n):
    ox, oy = rot(offs[pad_n], rot_deg)
    return (cx + ox, cy + oy)


def pad_pos_p(pad, rot_deg, cx, cy):
    """按单条焊盘记录（rot0 规范偏移）算世界坐标。
    支持同号多焊盘（如 Type-C 外壳 EH=7 有 4 个），旧 pad_pos 的 dict 接口做不到。"""
    ox, oy = rot((pad['dx'], pad['dy']), rot_deg)
    return (cx + ox, cy + oy)


def dist(a, b):
    return math.hypot(a[0] - b[0], a[1] - b[1])


class Board:
    def __init__(self, data):
        self.comps = {c['ref']: c for c in data['components'] if c.get('pads')}
        self.nets = {}
        for net, pins in data['nets'].items():
            valid = [p for p in pins if p.split('.')[0] in self.comps]
            if len(valid) >= 2:
                self.nets[net] = valid
        self.offs = {}
        self.pads = {}
        for ref, c in self.comps.items():
            offs = {}
            plist = []
            for p in c['pads']:
                o = rot((p['x'] - c['x'], p['y'] - c['y']), -c['rot'])
                ox, oy = round(o[0], 3), round(o[1], 3)
                # 旧接口：dict 按脚号键，同号只保留第一个（兼容历史调用）
                offs.setdefault(p['n'], (ox, oy))
                # 新接口：完整焊盘列表，重复脚号全部保留（bbox/HPWL 必须用它）
                plist.append({'n': p['n'], 'net': p.get('net') or '',
                              'dx': ox, 'dy': oy,
                              'hx': p.get('hx') or PAD_EXT, 'hy': p.get('hy') or PAD_EXT,
                              'layer': p.get('layer')})
            self.offs[ref] = offs
            self.pads[ref] = plist
        self.long_dim = {}
        for ref, c in self.comps.items():
            crt = c.get('crt')
            if crt:
                self.long_dim[ref] = max(crt[2] - crt[0], crt[3] - crt[1])
            else:
                dims = parse_body_dims(c.get('fp'))
                self.long_dim[ref] = max(dims) if dims else None
        self.small_thresh = 90.0
        self.bbpts = {}
        for ref, c in self.comps.items():
            pts = []
            for p in self.pads[ref]:
                px, py = p['dx'], p['dy']
                pts += [(px - PAD_EXT, py - PAD_EXT), (px + PAD_EXT, py - PAD_EXT),
                        (px + PAD_EXT, py + PAD_EXT), (px - PAD_EXT, py + PAD_EXT)]
            crt = c.get('crt')
            if crt:
                # courtyard 是封装自带的"本体 + 焊接余量"边界，DRC 也按它判重叠，
                # 比"按封装名猜本体尺寸"可靠；焊盘角点仍保留作为下限兜底。
                pts += [(crt[0], crt[1]), (crt[2], crt[1]),
                        (crt[2], crt[3]), (crt[0], crt[3])]
            else:
                dims = parse_body_dims(c.get('fp'))
                if dims:
                    hx, hy = dims[0] / 2 + SILK_MARGIN, dims[1] / 2 + SILK_MARGIN
                    pts += [(-hx, -hy), (hx, -hy), (hx, hy), (-hx, hy)]
            self.bbpts[ref] = pts
        self.pos = {ref: [c['x'], c['y'], c['rot']] for ref, c in self.comps.items()}
        self.refnets = {}
        for net, pins in self.nets.items():
            for pin in pins:
                ref = pin.split('.')[0]
                self.refnets.setdefault(ref, set()).add(net)
        self.padnet = {ref: {p['n']: p['net'] for p in c['pads']} for ref, c in self.comps.items()}
        self.bbox_cache = {}

        self.chips = {r for r in self.comps if len(self.comps[r]['pads']) >= 6 and not r.startswith(EDGE_PREFIX)}
        self.netless = {r for r in self.comps if not self.refnets.get(r)}
        self.frozen = set(self.chips) | self.netless
        for r in self.comps:
            if r.startswith(EDGE_PREFIX):
                self.frozen.add(r)
        extra = set(x for x in os.environ.get('YOLOPCB_FROZEN', '').split(',') if x)
        self.frozen |= (extra & set(self.comps))
        self.movable = [r for r in self.comps if r not in self.frozen]

        pts = []
        for ref in self.comps:
            x, y, r = self.pos[ref]
            b = self.bbox(ref, x, y, r)
            pts += [(b[0], b[1]), (b[2], b[3])]
        if pts:
            self.bounds = (min(p[0] for p in pts) - 200, min(p[1] for p in pts) - 200,
                           max(p[0] for p in pts) + 200, max(p[1] for p in pts) + 200)
        else:
            self.bounds = (-1e6, -1e6, 1e6, 1e6)

        self.chip_pins = {'vcc': [], 'gnd': []}
        for ref in self.chips:
            x, y, r = self.pos[ref]
            for p in self.pads[ref]:
                k = power_kind(p['net'])
                if k:
                    self.chip_pins[k].append(pad_pos_p(p, r, x, y))

        self.decouple = {}
        for ref in self.movable:
            nets_c = {n for n in self.refnets.get(ref, set())}
            if nets_c and all(is_power(n) for n in nets_c):
                self.decouple[ref] = True

        self.netval = {net: self.calc_net(net) for net in self.nets}
        self.ov = self.calc_overlap_total()
        self.dc = {ref: self.calc_dc(ref) for ref in self.decouple}
        self.bnd = self.calc_bounds_total()

    def bbox(self, ref, x, y, r):
        key = (ref, r)
        if key not in self.bbox_cache:
            pts = [rot(p, r) for p in self.bbpts[ref]]
            if pts:
                xs = [p[0] for p in pts]
                ys = [p[1] for p in pts]
                self.bbox_cache[key] = (min(xs), min(ys), max(xs), max(ys))
            else:
                self.bbox_cache[key] = (-PAD_PAD, -PAD_PAD, PAD_PAD, PAD_PAD)
        b = self.bbox_cache[key]
        return (b[0] + x, b[1] + y, b[2] + x, b[3] + y)

    def calc_net(self, net):
        pts = []
        occ = {}
        for pin in self.nets[net]:
            ref, num = pin.split('.', 1)
            k = occ.get((ref, num), 0)
            occ[(ref, num)] = k + 1
            plist = [p for p in self.pads.get(ref, []) if str(p['n']) == num]
            if not plist:
                continue
            # 同号多焊盘按出现次序一一对应（如 J4 的 4 个外壳脚 7）
            pad = plist[k] if k < len(plist) else plist[-1]
            x, y, r = self.pos[ref]
            pts.append(pad_pos_p(pad, r, x, y))
        if len(pts) < 2:
            return 0.0
        w = max(p[0] for p in pts) - min(p[0] for p in pts)
        h = max(p[1] for p in pts) - min(p[1] for p in pts)
        return w + h

    @staticmethod
    def rect_sep(a, b):
        dx = max(a[0] - b[2], b[0] - a[2])
        dy = max(a[1] - b[3], b[1] - a[3])
        return max(dx, dy)

    def pair_required(self, ref_a, ref_b):
        la = self.long_dim.get(ref_a)
        lb = self.long_dim.get(ref_b)
        if la is not None and lb is not None and la <= self.small_thresh and lb <= self.small_thresh:
            return max(GAP_MIN, 1.75 * min(la, lb) - 2 * SILK_MARGIN)
        return GAP_MIN

    def pair_pen(self, ref_a, ref_b, ba=None, bb=None):
        if ba is None:
            x, y, r = self.pos[ref_a]
            ba = self.bbox(ref_a, x, y, r)
        if bb is None:
            x, y, r = self.pos[ref_b]
            bb = self.bbox(ref_b, x, y, r)
        sep = self.rect_sep(ba, bb)
        req = self.pair_required(ref_a, ref_b)
        if sep < req:
            return req - sep
        return 0.0

    def calc_overlap_total(self):
        refs = list(self.comps)
        boxes = {}
        for r in refs:
            x, y, rot_ = self.pos[r]
            boxes[r] = self.bbox(r, x, y, rot_)
        total = 0.0
        for i in range(len(refs)):
            for j in range(i + 1, len(refs)):
                total += self.pair_pen(refs[i], refs[j], boxes[refs[i]], boxes[refs[j]])
        return total

    def calc_dc(self, ref):
        total = 0.0
        x, y, r = self.pos[ref]
        for p in self.pads[ref]:
            k = power_kind(p['net'])
            if not k or not self.chip_pins[k]:
                continue
            q = pad_pos_p(p, r, x, y)
            total += min(dist(q, pin) for pin in self.chip_pins[k])
        return total

    def calc_bounds_total(self):
        total = 0.0
        l, t, rr, bb = self.bounds
        for ref in self.comps:
            x, y, r = self.pos[ref]
            b = self.bbox(ref, x, y, r)
            total += max(0, l - b[0]) + max(0, b[2] - rr) + max(0, t - b[1]) + max(0, b[3] - bb)
        return total

    def total_score(self):
        s = sum(self.netval.values())
        s += W_OVERLAP * self.ov
        s += W_DECOUPLE * sum(self.dc.values())
        s += W_BOUNDS * self.bnd
        return s

    def try_move(self, ref, nx, ny, nr):
        ox, oy, orot = self.pos[ref]
        ob = self.bbox(ref, ox, oy, orot)
        nb = self.bbox(ref, nx, ny, nr)
        d_net = 0.0
        for net in self.refnets.get(ref, ()):
            old = self.netval[net]
            saved = self.pos[ref]
            self.pos[ref] = [nx, ny, nr]
            new = self.calc_net(net)
            self.pos[ref] = saved
            d_net += new - old
        d_ov = 0.0
        for other in self.comps:
            if other == ref:
                continue
            xo, yo, ro = self.pos[other]
            bb = self.bbox(other, xo, yo, ro)
            d_ov += self.pair_pen(ref, other, nb, bb) - self.pair_pen(ref, other, ob, bb)
        d_dc = 0.0
        if ref in self.decouple:
            saved = self.pos[ref]
            self.pos[ref] = [nx, ny, nr]
            newd = self.calc_dc(ref)
            self.pos[ref] = saved
            d_dc = newd - self.dc[ref]
        l, t, rr, bb = self.bounds
        d_bnd = (max(0, l - nb[0]) + max(0, nb[2] - rr) + max(0, t - nb[1]) + max(0, nb[3] - bb)) \
            - (max(0, l - ob[0]) + max(0, ob[2] - rr) + max(0, t - ob[1]) + max(0, ob[3] - bb))
        total = d_net + W_OVERLAP * d_ov + W_DECOUPLE * d_dc + W_BOUNDS * d_bnd
        return total, {'net': d_net, 'ov': d_ov, 'dc': d_dc, 'bnd': d_bnd}

    def commit(self, ref, nx, ny, nr, parts):
        self.pos[ref] = [nx, ny, nr]
        for net in self.refnets.get(ref, ()):
            self.netval[net] = self.calc_net(net)
        self.ov += parts['ov']
        if ref in self.decouple:
            self.dc[ref] += parts['dc']
        self.bnd += parts['bnd']


def optimize(data, iters=8000, seed=42, verbose=True):
    random.seed(seed)
    b = Board(data)
    if not b.movable:
        return b, b.pos, {'log': ['no movable components']}
    score0 = b.total_score()
    best_score = score0
    best_pos = {r: list(v) for r, v in b.pos.items()}
    t0 = 120.0
    t_end = 0.2
    T = t0
    cool = (t_end / t0) ** (1.0 / max(iters, 1))
    accepted = 0
    for i in range(iters):
        ref = random.choice(b.movable)
        x, y, r = b.pos[ref]
        if random.random() < 0.15:
            nx, ny, nr = x, y, (r + random.choice((90, 180, 270))) % 360
        else:
            reach = 150 if random.random() < 0.08 else 40
            nx = snap(x + random.uniform(-reach, reach))
            ny = snap(y + random.uniform(-reach, reach))
            nr = r
        d, parts = b.try_move(ref, nx, ny, nr)
        if d <= 0 or random.random() < math.exp(-d / max(T, 1e-6)):
            b.commit(ref, nx, ny, nr, parts)
            accepted += 1
            if b.total_score() < best_score:
                best_score = b.total_score()
                best_pos = {rr: list(v) for rr, v in b.pos.items()}
        T *= cool
    final_score = b.total_score()
    if best_score < final_score:
        for r, v in best_pos.items():
            b.pos[r] = list(v)
        for net in b.nets:
            b.netval[net] = b.calc_net(net)
        b.ov = b.calc_overlap_total()
        b.dc = {ref: b.calc_dc(ref) for ref in b.decouple}
        b.bnd = b.calc_bounds_total()
    out = {
        'score0': round(score0, 1),
        'score_best': round(b.total_score(), 1),
        'hpwl_before': round(score0, 1) if False else None,
        'iters': iters,
        'accepted': accepted,
        'movable': len(b.movable),
        'frozen': {'chips': sorted(b.chips), 'edge_and_netless': sorted(b.frozen - b.chips)}
    }
    return b, best_pos, out


def main(in_path, out_path, apply_path=None, iters=8000, starts=1):
    data = json.load(open(in_path, encoding='utf-8'))
    b0 = Board(data)
    hpwl0 = sum(b0.netval.values())
    ov0 = b0.ov
    dc0 = sum(b0.dc.values())
    b = best_pos = info = None
    best_sc = None
    for k in range(starts):
        bk, posk, infok = optimize(data, iters=iters, seed=42 + k * 104729)
        sc = bk.total_score()
        if best_sc is None or sc < best_sc:
            best_sc = sc
            b, best_pos, info = bk, posk, infok
    hpwl1 = sum(b.netval.values())
    ov1 = b.ov
    dc1 = sum(b.dc.values())
    moves = {}
    for ref, v in b.pos.items():
        x0, y0, r0 = b0.pos[ref]
        if abs(v[0] - x0) > 0.01 or abs(v[1] - y0) > 0.01 or v[2] != r0:
            moves[ref] = {'x': v[0], 'y': v[1], 'rot': v[2]}
    out = {
        'mode': 'opt',
        'input': os.path.basename(in_path),
        'components': len(b.comps),
        'movable': len(b.movable),
        'iters': info['iters'],
        'starts': starts,
        'accepted': info['accepted'],
        'score': {
            'hpwl_before': round(hpwl0, 1),
            'hpwl_after': round(hpwl1, 1),
            'improve_pct': round(100 * (hpwl0 - hpwl1) / max(hpwl0, 1), 1),
            'overlap_before': round(ov0, 1),
            'overlap_after': round(ov1, 1),
            'decouple_before': round(dc0, 1),
            'decouple_after': round(dc1, 1),
            'total_before': round(b0.total_score(), 1),
            'total_after': round(b.total_score(), 1),
        },
        'moves': moves,
        'frozen': info['frozen'],
    }
    json.dump(out, open(out_path, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    print(f"[opt] {os.path.basename(in_path)}: comps={len(b.comps)} movable={len(b.movable)} starts={starts}")
    print(f"      HPWL {hpwl0:.0f} -> {hpwl1:.0f} ({out['score']['improve_pct']}%)  overlaps {ov0:.0f}->{ov1:.0f}  decouple {dc0:.0f}->{dc1:.0f}")
    if apply_path:
        _write_apply(moves, apply_path)
    return out


def _write_apply(moves, apply_path):
    moves_js = json.dumps(moves, ensure_ascii=False)
    js = f"""const MOVES = {moves_js};
const log = [];
const comps = await eda.pcb_PrimitiveComponent.getAll();
const byRef = {{}};
for (const c of comps) byRef[c.designator] = c;
for (const ref in MOVES) {{
  const m = MOVES[ref];
  const c = byRef[ref];
  if (!c) {{ log.push(ref + ' not found'); continue; }}
  try {{ await eda.pcb_PrimitiveComponent.modify(c.primitiveId, {{ x: m.x, y: m.y, rotation: m.rot }}); log.push(ref + ' moved'); }}
  catch (e) {{ log.push(ref + ' ERR ' + e.message); }}
}}
await eda.pcb_Document.save('33bad2084ddedd9a');
return log;
"""
    open(apply_path, 'w', encoding='utf-8').write(js)


if __name__ == '__main__':
    args = sys.argv[1:]
    _in = args[0]
    _out = args[1]
    _iters = 8000
    _apply = None
    _starts = 1
    i = 2
    while i < len(args):
        if args[i] == '--iters' and i + 1 < len(args):
            _iters = int(args[i + 1])
            i += 2
        elif args[i] == '--apply' and i + 1 < len(args):
            _apply = args[i + 1]
            i += 2
        elif args[i] == '--starts' and i + 1 < len(args):
            _starts = int(args[i + 1])
            i += 2
        else:
            i += 1
    main(_in, _out, _apply, _iters, _starts)
