#!/usr/bin/env python3
# 排针外围化：把排针（H*/J*/CN*/USB* 等边缘件）统一放到“核心元件矩形”的边上
# 规则：
#   1. 非排针元件构成核心矩形 bbox
#   2. 每个排针按“所连核心元件的质心”选择最近的边（优先用信号网络，避免电源网络带偏）
#   3. 沿边滑动位置 = 该排针各焊盘到其网络（排除 GND）其它焊盘的距离之和最小（中位数）
#   4. 同边多排针按 HDR_GAP 排开并重新居中，夹在核心矩形跨度内（允许少量外溢）
#   5. 贴边朝向按实际焊盘方向选择（frame 无关）：横边 → pin1→pinN 对齐 +x（pin1 在左）；
#      纵边 → 对齐 +y（pin1 在上）。EasyEDA 排针本地帧沿 +x（老行为 rot=0/90 由此而来）；
#      KiCad 官方库沿 +y（同一规则自动换成 270/0）
# 用法: python3 place_headers.py <seed.json> <apply_headers.js>
# 复用: from place_headers import compute; moves = compute(seed_dict)   # KiCad 侧复用同一算法
import json
import math
import os
import re
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
from engine_v03 import parse_body_dims  # 仅复用封装名解析

HEADER_PREFIX = ('H', 'J', 'CN', 'USB', 'DC', 'BAT')  # 'SW' 是按键不是排针（会被 HDR_GAP 撑到 4000mil 长排）
GAP_HDR = 60        # 排针内边到核心矩形的间距
HDR_GAP = 100       # 同边相邻排针的 bbox 边到边最小间距
CLAMP_MARGIN = 80   # 沿边方向允许超出核心 bbox 的量
PAD_EXT = 28.0
SILK_MARGIN = 24.0
GRID = 5


def rot_pt(x, y, deg):
    # 实测的 EasyEDA PCB 旋转映射（y 向下）：90°->(-y,x) 180°->(-x,-y) 270°->(y,-x)
    r = deg % 360
    if r == 0:
        return (x, y)
    if r == 90:
        return (-y, x)
    if r == 180:
        return (-x, -y)
    if r == 270:
        return (y, -x)
    rr = math.radians(deg)
    return (x * math.cos(rr) + y * math.sin(rr), -x * math.sin(rr) + y * math.cos(rr))


def choose_edge_rot(offs, hor):
    """frame 无关的贴边朝向：让 pin1→pinN 方向对齐 横边 +x（pin1 在左）/ 纵边 +y（pin1 在上）。
    实测：EasyEDA 排针本地帧沿 +x（旧硬编码 rot=0/90 即由此而来）；KiCad 官方库沿 +y（差 90°）。"""
    keys = list(offs)
    if len(keys) < 2:
        return 0 if hor else 90
    p1 = offs.get('1') or offs[keys[0]]
    pn = max(offs.values(), key=lambda o: (o[0] - p1[0]) ** 2 + (o[1] - p1[1]) ** 2)
    vx, vy = pn[0] - p1[0], pn[1] - p1[1]
    if vx == 0 and vy == 0:
        return 0 if hor else 90
    D = (1.0, 0.0) if hor else (0.0, 1.0)
    best, bestd = (0 if hor else 90), None
    for r in (0, 90, 180, 270):
        wx, wy = rot_pt(vx, vy, r)
        dd = wx * D[0] + wy * D[1]
        if bestd is None or dd > bestd + 1e-9:
            best, bestd = r, dd
    return best


def is_header(ref):
    return ref.startswith(HEADER_PREFIX)


def is_power_net(net):
    n = (net or '').upper()
    if n in ('VCC', 'VDD', 'VBAT', 'VIN', 'VBUS', 'VSS', 'VEE'):
        return True
    return bool(re.match(r'^[+-]?\d+(\.\d+)?V\d*$', n))


def comp_offsets(comp):
    """从实际焊盘坐标归一化出 rot0 的焊盘偏移"""
    offs = {}
    for p in comp['pads']:
        rel = (p['x'] - comp['x'], p['y'] - comp['y'])
        offs[p['n']] = rot_pt(rel[0], rel[1], -comp['rot'])
    return offs


def pad_abs(off, rot, cx, cy):
    dx, dy = rot_pt(off[0], off[1], rot)
    return (cx + dx, cy + dy)


def bbox_of(comp, offs, x, y, rot, pext=None):
    pts = []
    pe = {}
    if pext is not None:
        pe = pext.get(comp['ref'], {})
    for n, off in offs.items():
        dx, dy = rot_pt(off[0], off[1], rot)
        px, py = x + dx, y + dy
        e = max(PAD_EXT, pe.get(n, 0.0) / 1.0)
        pts += [(px - e, py - e), (px + e, py - e),
                (px + e, py + e), (px - e, py + e)]
    dims = parse_body_dims(comp.get('fp'))
    if dims:
        hx, hy = dims[0] / 2 + SILK_MARGIN, dims[1] / 2 + SILK_MARGIN
        for (px, py) in [(-hx, -hy), (hx, -hy), (hx, hy), (-hx, hy)]:
            dx, dy = rot_pt(px, py, rot)
            pts.append((x + dx, y + dy))
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return (min(xs), min(ys), max(xs), max(ys))


def snap(v, g=GRID):
    return round(v / g) * g


def compute(seed):
    """排针外围化布局计算（纯算法，不含 I/O）：seed(dict) -> moves {ref: {x,y,rot}}
    排针 = ref 前缀 H/J/CN/USB/DC/BAT；核心矩形 = 非排针件；贴边+沿边滑动+HDR_GAP 排开。"""
    comps = {c['ref']: c for c in seed['components'] if c.get('pads')}
    nets = seed.get('nets', {})
    offs = {r: comp_offsets(c) for r, c in comps.items()}
    headers = [r for r in comps if is_header(r)]
    cores = [r for r in comps if not is_header(r)]
    if not headers or not cores:
        print('没有排针或没有核心件，跳过排针外围化')
        return {}

    padnet = {}
    pext = {}
    for c in seed['components']:
        for p in c['pads']:
            padnet[(c['ref'], p['n'])] = (p.get('net') or '')
            half = max(p.get('pw') or 0, p.get('ph') or 0) / 2.0
            pext.setdefault(c['ref'], {})[p['n']] = half
    cbs = [bbox_of(comps[r], offs[r], comps[r]['x'], comps[r]['y'], comps[r]['rot'], pext) for r in cores]
    cb = (min(v[0] for v in cbs), min(v[1] for v in cbs),
          max(v[2] for v in cbs), max(v[3] for v in cbs))
    print('核心矩形: (%.0f,%.0f)-(%.0f,%.0f)  %.0f x %.0f mil' %
          (cb[0], cb[1], cb[2], cb[3], cb[2] - cb[0], cb[3] - cb[1]))


    # 收集每个排针的：信号目标点 / 全部目标点（去 GND）
    info = {}
    for h in headers:
        sig, allt = {}, {}
        for n in offs[h]:
            net = padnet.get((h, n), '')
            if not net or 'GND' in net.upper():
                continue
            pts = []
            for pin in nets.get(net, []):
                ref2, n2 = pin.split('.')
                if ref2 == h or ref2 not in comps or is_header(ref2):
                    continue
                if (ref2, n2) in padnet:
                    ca = comps[ref2]
                    pts.append(pad_abs(offs[ref2][n2], ca['rot'], ca['x'], ca['y']))
            if pts:
                allt[n] = pts
                if not is_power_net(net):
                    sig[n] = pts
        info[h] = {'sig': sig, 'all': allt}

    for h in headers:
        use = info[h]['sig'] if info[h]['sig'] else info[h]['all']
        pts = [p for v in use.values() for p in v]
        if not pts:
            pts = [(comps[r]['x'], comps[r]['y']) for r in cores]
        cx = sum(p[0] for p in pts) / len(pts)
        cy = sum(p[1] for p in pts) / len(pts)
        info[h]['cent'] = (cx, cy)
        info[h]['d'] = {
            'top': abs(cy - cb[1]),
            'bottom': abs(cy - cb[3]),
            'left': abs(cx - cb[0]),
            'right': abs(cx - cb[2]),
        }

    # 容量感知的边分配（确定性）：确信度（最近/次近边距离差）高的先放；
    # 该边剩余可容纳长度不足时换次近边（对应"夹在核心矩形跨度内"的语义，防止一边倒导致夹取失效）
    span = {'top': cb[2] - cb[0] + 2 * CLAMP_MARGIN, 'bottom': cb[2] - cb[0] + 2 * CLAMP_MARGIN,
            'left': cb[3] - cb[1] + 2 * CLAMP_MARGIN, 'right': cb[3] - cb[1] + 2 * CLAMP_MARGIN}
    used = {e: 0.0 for e in span}

    def _need(h, e):
        hor_e = e in ('top', 'bottom')
        rot_e = choose_edge_rot(offs[h], hor_e)
        hb = bbox_of(comps[h], offs[h], 0, 0, rot_e, pext)
        ln = (hb[2] - hb[0]) if hor_e else (hb[3] - hb[1])
        return ln + (HDR_GAP if used[e] > 0 else 0), rot_e

    def _conf(h):
        ds = sorted(info[h]['d'].values())
        return ds[1] - ds[0]

    for h in sorted(headers, key=lambda x: (-_conf(x), x)):
        needs = {}
        for e in info[h]['d']:
            needs[e], _ = _need(h, e)
        chosen = None
        for e in sorted(info[h]['d'], key=lambda k: info[h]['d'][k]):
            if used[e] + needs[e] <= span[e]:
                chosen = e
                break
        if chosen is None:
            # 单件超跨度/所有边都满：优先放空边（仍按距离），否则放最近边（夹取阶段兜底）
            empt = [e for e in info[h]['d'] if used[e] <= 1e-9]
            pool = empt if empt else list(info[h]['d'])
            chosen = min(pool, key=lambda k: info[h]['d'][k])
        used[chosen] += needs[chosen]
        info[h]['edge'] = chosen
        print('  %-4s 信号质心(%6.0f,%6.0f) -> %s 边  dist=%s  余量=%.0f' % (
            h, info[h]['cent'][0], info[h]['cent'][1], chosen,
            {k: round(v) for k, v in info[h]['d'].items()}, span[chosen] - used[chosen]))

    moves = {}
    for edge in ('top', 'bottom', 'left', 'right'):
        hs = [h for h in headers if info[h]['edge'] == edge]
        if not hs:
            continue
        hor = edge in ('top', 'bottom')
        rot_by = {h: choose_edge_rot(offs[h], hor) for h in hs}
        # 每个排针理想中心位置（沿边方向：用全部目标点做中位数）
        want = []
        for h in hs:
            cds = []
            for n, pts in info[h]['all'].items():
                ox, oy = rot_pt(offs[h][n][0], offs[h][n][1], rot_by[h])
                for (tx, ty) in pts:
                    cds.append((tx - ox) if hor else (ty - oy))
            if not cds:
                cds = [comps[h]['x'] if hor else comps[h]['y']]
            cds.sort()
            want.append([h, cds[len(cds) // 2]])
        want.sort(key=lambda t: t[1])
        # 沿边方向 bbox 区间（含 pad ext）：origin=mid 时区间 = [mid+lo_off, mid+hi_off]
        lo_off, hi_off = {}, {}
        for h in hs:
            hb = bbox_of(comps[h], offs[h], 0, 0, rot_by[h], pext)
            lo_off[h] = hb[0] if hor else hb[1]
            hi_off[h] = hb[2] if hor else hb[3]
        ivs = [[h, mid + lo_off[h], mid + hi_off[h]] for h, mid in want]
        ivs.sort(key=lambda t: t[1])
        orig_c = sum((t[1] + t[2]) / 2.0 for t in ivs) / len(ivs)
        # 推开：外框边到边 >= HDR_GAP（按区间，兼容 pin1 为原点/不对称外框）
        for i in range(1, len(ivs)):
            need = ivs[i - 1][2] + HDR_GAP
            if ivs[i][1] < need:
                d = need - ivs[i][1]
                ivs[i][1] += d
                ivs[i][2] += d
        # 重新居中（按区间中心回到原中心均值）
        new_c = sum((t[1] + t[2]) / 2.0 for t in ivs) / len(ivs)
        dsh = orig_c - new_c
        for t in ivs:
            t[1] += dsh
            t[2] += dsh
        # 夹进范围（按区间）；区间比范围还长（超跨度长排针，本就不完全可行）→ 居中并靠碰撞检查告警
        lo, hi = (cb[0] - CLAMP_MARGIN, cb[2] + CLAMP_MARGIN) if hor else (cb[1] - CLAMP_MARGIN, cb[3] + CLAMP_MARGIN)
        if (ivs[-1][2] - ivs[0][1]) > (hi - lo):
            csh = (lo + hi) / 2.0 - (ivs[0][1] + ivs[-1][2]) / 2.0
        else:
            csh = 0.0
            if ivs[0][1] < lo:
                csh = lo - ivs[0][1]
            if ivs[-1][2] + csh > hi:
                csh = hi - ivs[-1][2]
        for t in ivs:
            t[1] += csh
            t[2] += csh
        want = [[t[0], t[1] - lo_off[t[0]]] for t in ivs]
        for h, mid in want:
            # 垂直方向：按排针 bbox 贴边（内边距核心矩形 GAP_HDR）
            hb0 = bbox_of(comps[h], offs[h], 0, 0, rot_by[h], pext)
            if edge == 'top':
                x, y = snap(mid), snap(cb[1] - GAP_HDR - hb0[3])
            elif edge == 'bottom':
                x, y = snap(mid), snap(cb[3] + GAP_HDR - hb0[1])
            elif edge == 'left':
                x, y = snap(cb[0] - GAP_HDR - hb0[2]), snap(mid)
            else:
                x, y = snap(cb[2] + GAP_HDR - hb0[0]), snap(mid)
            moves[h] = {'x': x, 'y': y, 'rot': rot_by[h]}
            print('  放置 %-4s -> (%6.0f,%6.0f) rot=%d' % (h, x, y, rot_by[h]))

    # 碰撞检查（bbox 层面）
    issues = []
    allb = {}
    for r in comps:
        mv = moves.get(r)
        if mv:
            allb[r] = bbox_of(comps[r], offs[r], mv['x'], mv['y'], mv['rot'], pext)
        else:
            allb[r] = bbox_of(comps[r], offs[r], comps[r]['x'], comps[r]['y'], comps[r]['rot'], pext)
    keys = list(allb)
    for i in range(len(keys)):
        for j in range(i + 1, len(keys)):
            a, b = allb[keys[i]], allb[keys[j]]
            dx = min(a[2], b[2]) - max(a[0], b[0])
            dy = min(a[3], b[3]) - max(a[1], b[1])
            if dx > 0 and dy > 0:
                issues.append((keys[i], keys[j], round(dx, 1), round(dy, 1)))
    if issues:
        print('警告：bbox 相交:', issues)
    else:
        print('碰撞检查：通过')
    return moves


def main(seed_path, apply_path):
    seed = json.load(open(seed_path, encoding='utf-8'))
    moves = compute(seed)
    js = f"""const MOVES = {json.dumps(moves, ensure_ascii=False)};
const log = [];
const tabId = await eda.dmt_EditorControl.openDocument('33bad2084ddedd9a');
await new Promise(r => setTimeout(r, 900));
const comps = await eda.pcb_PrimitiveComponent.getAll();
const byRef = {{}};
for (const c of comps) byRef[c.designator] = c;
for (const ref in MOVES) {{
  const c = byRef[ref];
  if (!c) {{ log.push(ref + ' not found'); continue; }}
  try {{ await eda.pcb_PrimitiveComponent.modify(c.primitiveId, {{ x: MOVES[ref].x, y: MOVES[ref].y, rotation: MOVES[ref].rot }}); log.push(ref + ' -> ' + MOVES[ref].x + ',' + MOVES[ref].y + ' rot ' + MOVES[ref].rot); }}
  catch (e) {{ log.push(ref + ' ERR ' + e.message); }}
}}
await eda.pcb_Document.save('33bad2084ddedd9a');
return log;
"""
    open(apply_path, 'w', encoding='utf-8').write(js)
    print('apply js ->', apply_path)
    return moves


if __name__ == '__main__':
    main(sys.argv[1], sys.argv[2])
