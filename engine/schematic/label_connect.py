#!/usr/bin/env python3
# =============================================================================
# 连线层：混合连线（导线优先 + 标签兜底 + 电源旗标 + 未用脚 NC）
# =============================================================================
# 策略（style='hybrid'，默认）：
#   1. 信号网先布导线：按曼哈顿距离从小到大试连（并查集防环），
#      只接受"干净"的走线：不穿他人引脚、不 T 接既有导线（X 交叉允许）、
#      不进右下标题栏区、长度 ≤ max_wire；直连/L/Z 候选里取最短。
#   2. 每个导线连通组只放 **一个** 网络端口（带 stub）来命名整网；
#      连不成导线的孤立引脚各自 stub+端口。
#   3. 电源网：每脚 stub + Power/Ground 旗标（常规做法）。
#   4. 未参与任何 >=2 脚网络的引脚：NC。
#   style='labels' 时退回"每脚一个端口"的纯标签模式。
#
# 用法（API）:
#   from label_connect import plan
#   plan = plan(components, nets, pos, parts, pins_actual,
#               keep_bottom=775, title_zone=(720, 675), style='hybrid')
#   plan['wires']  [(x1,y1,x2,y2)...] / ['flags'] / ['ports'] / ['nc'] / ['pin_ops']
# =============================================================================
import os
import re
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
from sch_layout import rot_pt  # noqa

POWER_WORDS = {'GND', 'AGND', 'DGND', 'GNDA', 'GNDD', 'VSS', 'VEE', 'VCC', 'VDD',
               'VBAT', 'VIN', 'VBUS', 'VUSB', 'VREF', 'AVDD', 'DVDD', 'AVCC', 'VCCIO'}
_PWR_RE = re.compile(r'^(?:V(?:CC|DD|SS|BAT|IN|BUS|USB|REF|IO|MOT|SYS|LED|PANEL|BACKLIGHT)[A-Z0-9_]*'
                     r'|[+-][A-Z0-9._]+|\d+V\d*)$')

# 端口箭头延伸方向（实测 createNetPort 图形 bbox）：rot0=+x 90=-y 180=-x 270=+y
_PORT_ROT = {'right': 0, 'left': 180, 'up': 270, 'down': 90}
# 端口图元相对锚点的图形范围 (minX, maxX, minY, maxY)（实测）
_ARROW = {'right': (9.5, 40.5, -5.5, 5.5), 'left': (-40.5, -9.5, -5.5, 5.5),
          'up': (-5.5, 5.5, 9.5, 40.5), 'down': (-5.5, 5.5, -40.5, -9.5)}


def power_like(name):
    n = str(name or '').strip().upper()
    if not n:
        return False
    if n in POWER_WORDS:
        return True
    return bool(_PWR_RE.match(n))


def _pin_dir(off, rot):
    dx, dy = rot_pt(off[0], off[1], rot)
    if abs(dx) >= abs(dy):
        return 'right' if dx > 0 else 'left'
    return 'up' if dy > 0 else 'down'


def _stub_end(px, py, dirn, L=30):
    if dirn == 'up':
        return px, py + L
    if dirn == 'down':
        return px, py - L
    if dirn == 'left':
        return px - L, py
    return px + L, py


# 引线长度：基础长 + 档位间距（端口箭头长 31 → port 档距必须 >31；旗标/网名 stub 不需要那么大间距）
STUB_BASE = {'wirename': 20, 'flag': 25, 'port': 30}
STUB_STEP = {'wirename': 16, 'flag': 25, 'port': 40}


def _stub_len(axis_val, tier, base=30, step=40):
    b = base if axis_val % 10 == 0 else base - 5
    return b + step * tier


def _rect_hit(a, b):
    return min(a[2], b[2]) - max(a[0], b[0]) > 0 and min(a[3], b[3]) - max(a[1], b[1]) > 0


def _seg_pt_dist(a, b, p):
    import math
    ax, ay = a
    bx, by = b
    px, py = p
    dx, dy = bx - ax, by - ay
    L2 = dx * dx + dy * dy
    if L2 < 1e-9:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / L2))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def _seg_T_hit(a, b, c, d):
    """T 型接触：任一端点落在另一条线段上（X 交叉不算，EDA 中不连通）"""
    return (_seg_pt_dist(c, d, a) <= 0.6 or _seg_pt_dist(c, d, b) <= 0.6 or
            _seg_pt_dist(a, b, c) <= 0.6 or _seg_pt_dist(a, b, d) <= 0.6)


def _seg_seg_dist(a, b, c, d):
    def ccw(p, q, r):
        return (r[1] - p[1]) * (q[0] - p[0]) - (q[1] - p[1]) * (r[0] - p[0])

    def inter(p1, p2, p3, p4):
        return ((ccw(p3, p4, p1) > 0) != (ccw(p3, p4, p2) > 0)) and \
               ((ccw(p1, p2, p3) > 0) != (ccw(p1, p2, p4) > 0))

    if inter(a, b, c, d):
        return 0.0
    return min(_seg_pt_dist(a, b, c), _seg_pt_dist(a, b, d),
               _seg_pt_dist(c, d, a), _seg_pt_dist(c, d, b))


def _seg_rect_hit(a, b, rect):
    x0, y0, x1, y1 = rect
    for p in (a, b):
        if x0 <= p[0] <= x1 and y0 <= p[1] <= y1:
            return True
    corners = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
    for i in range(4):
        if _seg_seg_dist(a, b, corners[i], corners[(i + 1) % 4]) <= 0.6:
            return True
    return False


def plan(components, nets, pos, parts, pins_actual, base_len=30,
         keep_bottom=None, title_zone=None, style='hybrid', max_wire=280, max_power_wire=0,
         centers=None, pin_rots=None, keep_single_nets=None):
    """keep_bottom: 全局底部禁入线；title_zone=(x_min, y_top)：右下标题栏区，
    该区域内的端口/旗标锚点不得低于 y_top，导线不得穿过。
    keep_single_nets: 跨页网络名集合——这些网的"页内单脚项"也进 geo
    （打网名 stub/旗标按网名全局并网；否则单脚项会被漏名甚至误标 NC）。"""
    warns = []
    wires, flags, ports = [], [], []
    pin_ops = {}
    net_wires = {}                             # net -> [导线段]（修复用）
    net_label = {}                             # net -> (kind, tuple)
    free_pts = list(pins_actual.values())      # 所有引脚（stub/导线避让用）

    def _blimit(x):
        if title_zone and x > title_zone[0]:
            return title_zone[1]
        return keep_bottom if keep_bottom is not None else 10 ** 9

    # ---- 网络 -> 引脚 ----
    pin_net = {}
    kns = keep_single_nets or ()
    for net, pins in nets.items():
        if len(pins) < 2 and net not in kns:
            continue
        for p in pins:
            ref, pn = p.split('.', 1)
            if ref in components:
                pin_net[(ref, str(pn))] = net

    geo = {}
    for (ref, pn), net in sorted(pin_net.items()):
        part = parts.get(components[ref], {})
        off = (part.get('pins') or {}).get(pn)
        if off is None:
            warns.append('%s.%s: 器件库无此引脚几何，跳过' % (ref, pn))
            continue
        xy = pins_actual.get((ref, pn))
        if xy is None:
            warns.append('%s.%s: 未取得实测坐标，跳过' % (ref, pn))
            continue
        c_xy = (centers or {}).get(ref)
        r_rot = (pin_rots or {}).get((ref, str(pn)))
        dirn = None
        if r_rot is not None:
            # 实测引脚朝向（EDA 引脚 rotation：0=+x 90=+y 180=-x 270=-y）= 引脚朝外方向
            dirn = {0: 'right', 90: 'up', 180: 'left', 270: 'down'}.get(int(r_rot) % 360)
        if dirn is None and c_xy and c_xy[0] is not None:
            # 用实测几何算方向（不受旋转语义差异影响）
            dx, dy = xy[0] - c_xy[0], xy[1] - c_xy[1]
            if abs(dx) >= abs(dy):
                dirn = 'right' if dx > 0 else 'left'
            else:
                dirn = 'up' if dy > 0 else 'down'
        if dirn is None:
            rot = pos.get(ref, (0, 0, 0))[2]
            dirn = _pin_dir(off, rot)
        axis = xy[0] if dirn in ('left', 'right') else xy[1]
        geo[(ref, pn)] = {'xy': xy, 'dirn': dirn, 'axis': axis, 'net': net}

    # ---- 1) 信号网先布导线（hybrid） ----
    routed_groups = {}          # net -> [[key, ...], ...]
    seg_all = []                # 已布导线段
    seg_net = {}                # 段 -> net（避让时只避让异网）
    pin_net_of = {k: g['net'] for k, g in geo.items()}
    pin_xy = {k: g['xy'] for k, g in geo.items()}
    if style == 'hybrid':
        sig_nets = {}
        for key, g in geo.items():
            sig_nets.setdefault(g['net'], []).append(key)   # 电源网也布导线（组内共享一个旗标）

        def _route(a, b, endpoints, segs, cur_net):
            ax, ay = a
            bx, by = b
            cands = []
            if ax == bx or ay == by:
                cands.append([a, b])
            else:
                cands.append([a, (bx, ay), b])
                cands.append([a, (ax, by), b])
                for oy in dict.fromkeys([round((ay + by) / 2 / 5) * 5, round((ay + by) / 2 / 5) * 5 - 30,
                                         round((ay + by) / 2 / 5) * 5 + 30]):
                    cands.append([a, (ax, oy), (bx, oy), b])
                for ox in dict.fromkeys([round((ax + bx) / 2 / 5) * 5, round((ax + bx) / 2 / 5) * 5 - 30,
                                         round((ax + bx) / 2 / 5) * 5 + 30]):
                    cands.append([a, (ox, ay), (ox, by), b])

            def ok(u, v):
                for kk, pp in pin_xy.items():
                    if kk in endpoints:
                        continue
                    if pin_net_of.get(kk) == cur_net:
                        continue
                    if _seg_pt_dist(u, v, pp) <= 0.6:
                        return False
                for c, d in segs:
                    if seg_net.get((c, d)) == cur_net:
                        continue
                    if _seg_T_hit(u, v, c, d):
                        return False
                if title_zone and _seg_rect_hit(u, v, (title_zone[0], title_zone[1], 10 ** 9, 10 ** 9)):
                    return False
                return True

            best = None
            for pts in cands:
                pts = [pts[0]] + [p for i, p in enumerate(pts[1:]) if p != pts[i]]
                if all(ok(u, v) for u, v in zip(pts, pts[1:])):
                    L = sum(abs(u[0] - v[0]) + abs(u[1] - v[1]) for u, v in zip(pts, pts[1:]))
                    if best is None or L < best[0]:
                        best = (L, pts)
            return best[1] if best else None

        for net in sorted(sig_nets):
            keys = sorted(sig_nets[net])
            parent = {k: k for k in keys}

            def find(k):
                while parent[k] != k:
                    parent[k] = parent[parent[k]]
                    k = parent[k]
                return k

            edges = []
            for i in range(len(keys)):
                for j in range(i + 1, len(keys)):
                    a, b = geo[keys[i]]['xy'], geo[keys[j]]['xy']
                    edges.append((abs(a[0] - b[0]) + abs(a[1] - b[1]), keys[i], keys[j]))
            edges.sort()
            for dist, k1, k2 in edges:
                lim = max_power_wire if power_like(net) else max_wire
                if lim <= 0 or dist > lim or find(k1) == find(k2):
                    continue
                a, b = geo[k1]['xy'], geo[k2]['xy']
                r = _route(a, b, {a, b}, seg_all, net)
                if not r:
                    continue
                for u, v in zip(r, r[1:]):
                    wires.append((u[0], u[1], v[0], v[1]))
                    net_wires.setdefault(net, []).append((u[0], u[1], v[0], v[1]))
                    seg_all.append((u, v))
                    seg_net[(u, v)] = net
                na, nb = find(k1), find(k2)
                parent[na] = nb
            groups = {}
            for k in keys:
                groups.setdefault(find(k), []).append(k)
            routed_groups[net] = sorted(groups.values(), key=lambda g: g[0])

    # ---- 2) stub + 标签/旗标（逐档避让） ----
    tier, tgroups = {}, {}
    for key, g in geo.items():
        tgroups.setdefault((key[0], g['dirn']), []).append(key)
    for keys in tgroups.values():
        keys.sort(key=lambda k: geo[k]['axis'])
        prev_axis, prev_tier = None, 0
        for k in keys:
            axis = geo[k]['axis']
            t = 0 if (prev_axis is None or abs(axis - prev_axis) >= 25) else 1 - prev_tier
            tier[k] = t
            prev_axis, prev_tier = axis, t

    placed_boxes = []
    named_stubs = set()

    def _place_label(key, net, kind, force=False):
        """key 引脚的 stub+端口/旗标；逐档选长度。返回 True=已放置；
        所有候选被占则（非 force）返回 False，由调用方换引脚"""
        g = geo[key]
        xy, dirn = g['xy'], g['dirn']
        stp = STUB_STEP.get(kind, 40)
        base = _stub_len(g['axis'], tier.get(key, 0), STUB_BASE.get(kind, base_len), stp)
        L = base
        for k in range(4):
            cand = base + stp * k
            ex, ey = _stub_end(xy[0], xy[1], dirn, cand)
            if dirn == 'up' and ey + 40.5 > _blimit(xy[0]):
                break
            seg = (xy, (ex, ey))
            bad = any(_seg_pt_dist(*seg, pin_xy[kk]) <= 0.6
                      for kk in pin_xy if kk != key and pin_net_of.get(kk) != net)
            if not bad:
                bad = any(_seg_T_hit(*seg, *sg) for sg in seg_all
                          if seg_net.get(sg) != net)
            if not bad and kind == 'port':
                box = _port_box(xy, dirn, cand)
                bad = any(_rect_hit(box, b) for b in placed_boxes)
            if not bad:
                L = cand
                break
        else:
            if not force:
                return False
            warns.append('%s.%s 标签无干净位置，用最短（可能轻微叠压）' % key)
        ex, ey = _stub_end(xy[0], xy[1], dirn, L)
        wires.append((xy[0], xy[1], ex, ey))
        net_wires.setdefault(net, []).append((xy[0], xy[1], ex, ey))
        seg_all.append((xy, (ex, ey)))
        seg_net[(xy, (ex, ey))] = net
        if kind == 'wirename':
            named_stubs.add((xy[0], xy[1], ex, ey))
            pin_ops[key] = {'wire': (xy[0], xy[1], ex, ey), 'flag': None, 'port': None}
            return True
        op = {'wire': (xy[0], xy[1], ex, ey), 'flag': None, 'port': None}
        if kind == 'flag':
            fkind = 'Ground' if net.upper().startswith(('GND', 'AGND', 'DGND', 'VSS', 'VEE')) else 'Power'
            fl = (fkind, net, ex, ey, _flag_rot(fkind, dirn))
            flags.append(fl)
            op['flag'] = fl
            net_label.setdefault(net, []).append(('flag', fl))
        else:
            po = (net, ex, ey, _PORT_ROT[dirn])
            ports.append(po)
            op['port'] = po
            net_label.setdefault(net, []).append(('port', po))
            placed_boxes.append(_port_box(xy, dirn, L))
        pin_ops[key] = op
        return True

    # 电源网：hybrid 模式用"带网名短线"（比旗标快 ~10 倍，实测 4 个 GND 旗标 1.9s vs 4 条命名线 0.2s）；
    #          labels 模式仍用旗标（每脚一个旗标语义更清晰）
    power_label_kind = 'wirename' if style == 'hybrid' else 'flag'
    for net in sorted(routed_groups):
        if not power_like(net):
            continue
        for group in routed_groups[net]:
            for key in group:
                if _place_label(key, net, power_label_kind):
                    break
            else:
                _place_label(group[0], net, power_label_kind, force=True)

    # 信号网：hybrid=每个连通组放一个带网名 stub（网名全局互连，无需端口）；labels=每脚端口
    wire_only = []
    if style == 'hybrid':
        for net in sorted(routed_groups):
            if power_like(net):
                continue
            for group in routed_groups[net]:
                for key in group:
                    if _place_label(key, net, 'wirename'):
                        break
                else:
                    _place_label(group[0], net, 'wirename', force=True)
    else:
        for key in sorted(geo):
            kind = 'flag' if power_like(geo[key]['net']) else 'port'
            if not _place_label(key, geo[key]['net'], kind):
                _place_label(key, geo[key]['net'], kind, force=True)

    # ---- 3) NC：符号引脚 - 已用引脚 ----
    used = set(geo.keys())
    nc = []
    for ref, key in components.items():
        part = parts.get(key, {})
        for pn in sorted((part.get('pins') or {}).keys(), key=lambda s: (len(s), s)):
            if (ref, pn) not in used:
                nc.append((ref, pn))
    net_repair = {}
    for net, ws in net_wires.items():
        lbs = net_label.get(net, [])
        net_repair[net] = {'wires': ws,
                           'flags': [lb for (k, lb) in lbs if k == 'flag'],
                           'ports': [lb for (k, lb) in lbs if k == 'port'],
                           'named_wire': True}
    # wire_only 网络：给该网第一段导线带上网名（wire.create 的 net 参数），
    # 这样不靠标签也能在网络表/PCB 里保留名字
    seg2net = {}
    for net, ws in net_wires.items():
        for w in ws:
            if tuple(w) in named_stubs:
                seg2net.setdefault(tuple(w), net)
    wire_names = [seg2net.get(tuple(w)) for w in wires]
    for ws in net_repair.values():
        ws['wire_names'] = [seg2net.get(tuple(w)) for w in ws['wires']]
    return {'wires': wires, 'flags': flags, 'ports': ports, 'nc': nc,
            'warns': warns, 'pin_ops': pin_ops, 'net_repair': net_repair,
            'wire_only': wire_only, 'wire_names': wire_names}


def _port_box(xy, dirn, L):
    ex, ey = _stub_end(xy[0], xy[1], dirn, L)
    a = _ARROW[dirn]
    return (ex + a[0], ey + a[2], ex + a[1], ey + a[3])


def _flag_rot(kind, dirn):
    """旗标图形沿出线方向朝外延伸（实测 bbox）。
    Power: 0=+y 90=+x 180=-y 270=-x；Ground: 0=-y 90=-x 180=+y 270=+x"""
    if kind == 'Power':
        return {'left': 270, 'right': 90, 'up': 0, 'down': 180}[dirn]
    return {'left': 90, 'right': 270, 'up': 180, 'down': 0}[dirn]


def _seg_cross(a, b, c, d):
    def ccw(p, q, r):
        return (r[1] - p[1]) * (q[0] - p[0]) - (q[1] - p[1]) * (r[0] - p[0])
    d1, d2, d3, d4 = ccw(c, d, a), ccw(c, d, b), ccw(a, b, c), ccw(a, b, d)
    return ((d1 > 0) != (d2 > 0)) and ((d3 > 0) != (d4 > 0))


def count_crossings(plan):
    """导线段之间的 X 交叉对数（共享端点/共线的连接不算）"""
    segs = [((w[0], w[1]), (w[2], w[3])) for w in plan['wires']]
    n = 0
    for i in range(len(segs)):
        for j in range(i + 1, len(segs)):
            a, b = segs[i]
            c, d = segs[j]
            if len({a, b, c, d}) < 4:
                continue
            if _seg_cross(a, b, c, d):
                n += 1
    return n


def optimize_crossings(components, nets, pos, parts, pins_actual,
                       keep_bottom=None, title_zone=None, style='hybrid',
                       passes=4, step=40, max_power_wire=0, max_wire=280, centers=None,
                       pin_rots=None):
    """局部搜索：微移/翻转 2 脚件，降低导线交叉数。
    返回 (pos2, pins2, n_before, n_after)（全部离线模拟，不碰 EDA）"""
    def rebuild(pos_dict):
        pa = {}
        for ref, key in components.items():
            x, y, rot = pos_dict[ref]
            for pn, off in parts[key]['pins'].items():
                dx, dy = rot_pt(off[0], off[1], rot)
                pa[(ref, pn)] = (x + dx, y + dy)
        return pa

    def evaluate(pos_dict):
        pa = rebuild(pos_dict)
        pl = plan(components, nets, pos_dict, parts, pa, base_len=30,
                  keep_bottom=keep_bottom, title_zone=title_zone, style=style,
                  max_power_wire=max_power_wire, max_wire=max_wire, centers=centers,
                  pin_rots=pin_rots)
        return count_crossings(pl), pl, pa

    pos = {k: tuple(v) for k, v in pos.items()}
    n_before, _, _ = evaluate(pos)
    n_cur = n_before
    for _pass in range(passes):
        improved = False
        for ref in sorted(components):
            key = components[ref]
            if len(parts.get(key, {}).get('pins', {})) > 2:
                continue
            base = pos[ref]
            best = None
            for ddx, ddy in ((0, 0), (step, 0), (-step, 0), (0, step), (0, -step),
                             (step, -step), (-step, -step), (step, step), (-step, step)):
                cand = dict(pos)
                cand[ref] = (base[0] + ddx, base[1] + ddy, base[2])
                n1, _, _ = evaluate(cand)
                if best is None or n1 < best[0]:
                    best = (n1, cand[ref])
            if best and best[0] < n_cur:
                pos[ref] = best[1]
                n_cur = best[0]
                improved = True
        if not improved:
            break
    _, _, pins2 = evaluate(pos)
    return pos, pins2, n_before, n_cur


def main():
    import json
    if len(sys.argv) < 5:
        print('用法: python3 label_connect.py <model.json> <moves.json> <pins.json> <parts.json> [out.json] [--labels]')
        return
    model = json.load(open(sys.argv[1], encoding='utf-8'))
    pos = {k: tuple(v) for k, v in json.load(open(sys.argv[2], encoding='utf-8')).items()}
    pins_actual = {}
    for k, v in json.load(open(sys.argv[3], encoding='utf-8')).items():
        ref, pn = k.split('.', 1)
        pins_actual[(ref, pn)] = (v[0], v[1])
    parts = json.load(open(sys.argv[4], encoding='utf-8'))['parts']
    components = {ref: c.get('part') for ref, c in model['components'].items()}
    style = 'labels' if '--labels' in sys.argv else 'hybrid'
    p = plan(components, model['nets'], pos, parts, pins_actual, style=style)
    print('导线 %d | 旗标 %d | 端口 %d | NC %d | 警告 %d' % (
        len(p['wires']), len(p['flags']), len(p['ports']), len(p['nc']), len(p['warns'])))
    for w in p['warns']:
        print('  !', w)
    if len(sys.argv) > 5 and not sys.argv[5].startswith('--'):
        json.dump(p, open(sys.argv[5], 'w', encoding='utf-8'), ensure_ascii=False, indent=1)


if __name__ == '__main__':
    main()
