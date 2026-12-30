#!/usr/bin/env python3
# =============================================================================
# 原理图布局引擎：给"通网表"的元件自动摆放（好看优先）
# =============================================================================
# 思路（对标 PCB 的 engine_v04：确定性骨架 + 局部优化 + 对位后处理）：
#   0. init='pin'（默认，推荐）：结构化初始化——元件贴着"所连引脚"放并朝向该引脚
#      （锚点优先非电源网/hub/短网），加锚定引力（>60mil 罚）+ 退火收敛
#      → 元件聚在对应引脚旁，人可读；init='bfs' 为旧的质心初始化
#   1. 排针（H*/J*/CN*/USB*）先按"所连目标质心"贴到页面四边（固定，不参与优化）
#   2. 其它元件初始放于其连接目标的质心，模拟退火优化：
#        代价 = 线长(HPWL，GND 减权) + 包围盒重叠/过近惩罚 + 出界惩罚
#   3. 后处理：
#        a. 吸附 5mil 网格
#        b. 引脚对位（把 |Δx|≤40 的连接对拉直成竖线/横线 → 直线导线）
#        c. 重叠消解（按最小分离轴推开）
#   4. 输出 {ref: (x, y, rot)}，可直接喂 sch_draw.Sch.place()
#
# 用法（CLI）: python3 sch_layout.py spec.json [out_moves.json]
# spec.json:
#   {"components": {"U1": "CS1238-SOP14", "C1": "CAP-100nF-0603", ...},
#    "nets": {"+3V3": ["U1.1", "C1.1", ...], "GND": [...], ...},
#    "page": [1170, 825]}                      # A4 默认
#   hub 可省略（自动取连接最多者）
# =============================================================================
import json
import math
import os
import random
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
# 立创零件表只在 EasyEDA 侧存在；KiCad 侧的几何由 symbols.py 从 .kicad_sym 解析后注入。
PARTS = {}
_PARTS_FILE = os.path.join(HERE, 'sch_parts.json')
if os.path.exists(_PARTS_FILE):
    PARTS = json.load(open(_PARTS_FILE, encoding='utf-8'))['parts']


def set_parts(table):
    """注入器件几何表（{part: {'pins': {n: [dx, dy]}, 'fp': ...}}，单位 0.254mm）"""
    global PARTS
    PARTS = table


def reload_parts():
    """器件库被 resolver 更新后刷新（默认 import 时加载一次）"""
    global PARTS
    if not os.path.exists(_PARTS_FILE):
        return
    PARTS = json.load(open(_PARTS_FILE, encoding='utf-8'))['parts']

GRID = 5
MARGIN = 50          # 页面边距（上/左/右）
TITLE_W = 450        # 图框右下标题栏宽（mil）
TITLE_H = 150        # 图框右下标题栏高（mil）
BOTTOM_MARGIN = 120  # 普通区域底部留白（下方还要放 stub+端口）
PORT_ALLOW = 60      # 标题栏横向范围内的额外留白


def bottom_limit(cx, W=1170, H=825):
    """组件 bbox 底部限位（按 bbox 中心 x 判断是否在标题栏上方）"""
    if cx > W - TITLE_W:
        return H - TITLE_H - PORT_ALLOW
    return H - BOTTOM_MARGIN
PAD = 14             # 元件包围盒外扩（容纳引脚编号/名字）
MIN_GAP = 45         # 元件包围盒最小间隙（紧凑排布，兼顾标签可读）
HEADER_PREFIX = ('H', 'J', 'CN', 'USB', 'SW', 'K')
HDR_EDGE_GAP = 60    # 排针内侧离页面边
HDR_EDGE_ALONG = 260 # 同边排针最小中心距
ITER = 6000
POWER_NETS = ('GND', 'VCC', 'VDD', '+3V3', '+5V', 'VSS', 'VBAT', 'VIN')


def rot_pt(x, y, deg):
    r = deg % 360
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


def is_header(ref):
    return ref.startswith(HEADER_PREFIX)


def is_power(net):
    return net.upper() in POWER_NETS


class Item:
    def __init__(self, ref, part):
        self.ref = ref
        self.part = part
        self.pins = PARTS[part].get('pins') or {}
        self.x = 0.0
        self.y = 0.0
        self.rot = 0
        self.header = is_header(ref)   # 仅用于统计，不参与特殊处理
        self.fixed = False
        self.edge = None
        self.label_pad = 0             # 引脚侧额外占位（stub+端口/旗标宽度，labels 风格用）

    def pin(self, n):
        off = self.pins.get(str(n))
        if off is None:
            return None
        dx, dy = rot_pt(off[0], off[1], self.rot)
        return (self.x + dx, self.y + dy)

    def local(self, n):
        off = self.pins.get(str(n))
        if off is None:
            return None
        return rot_pt(off[0], off[1], self.rot)

    DIR_VEC = {'left': (-1, 0), 'right': (1, 0), 'up': (0, 1), 'down': (0, -1)}

    def pin_dir(self, n):
        """引脚朝外方向（库内 dirs 为 rot0 基准，按当前 rot 旋转后取轴）"""
        d = (PARTS[self.part].get('dirs') or {}).get(str(n))
        if d:
            dx, dy = self.DIR_VEC[d]
            rdx, rdy = rot_pt(dx, dy, self.rot)
            if abs(rdx) >= abs(rdy):
                return 'right' if rdx > 0 else 'left'
            return 'up' if rdy > 0 else 'down'
        p = self.local(n)
        if not p:
            return None
        if abs(p[0]) >= abs(p[1]):
            return 'right' if p[0] > 0 else 'left'
        return 'up' if p[1] > 0 else 'down'

    def bbox(self):
        xs, ys = [], []
        for n in self.pins:
            p = self.pin(n)
            xs.append(p[0]); ys.append(p[1])
        if not xs:
            xs = [self.x]; ys = [self.y]
        b = [min(xs) - PAD, min(ys) - PAD, max(xs) + PAD, max(ys) + PAD]
        if self.label_pad and self.pins:
            # 引脚朝向哪一侧，该侧额外外扩（容纳引线 + 端口/旗标）
            dirs = {self.pin_dir(n) for n in self.pins}
            if 'left' in dirs:
                b[0] -= self.label_pad
            if 'right' in dirs:
                b[2] += self.label_pad
            if 'down' in dirs:
                b[1] -= self.label_pad
            if 'up' in dirs:
                b[3] += self.label_pad
        return tuple(b)

    def half(self):
        b = self.bbox()
        return ((b[2] - b[0]) / 2, (b[3] - b[1]) / 2)


def _anchor_list_for(items, resolved, hub):
    """每个元件 -> 排序后的锚点候选 [(锚器件, 锚引脚, 本脚, 是否电源, 网络引脚数)]"""
    out = {}
    for r in items:
        if r == hub:
            continue
        cands = []
        for net, lst in resolved.items():
            if not any(rr == r for (rr, _nn) in lst):
                continue
            my = [nn for (rr, nn) in lst if rr == r]
            if not my:
                continue
            for (rr, nn) in lst:
                if rr == r or rr not in items:
                    continue
                cands.append((0 if not is_power(net) else 1,
                              0 if rr == hub else 1, len(lst), rr, nn, my[0]))
        if cands:
            cands.sort(key=lambda a: (a[0], a[1], a[2]))
            out[r] = [(c[3], c[4], c[5], c[0] == 1, c[2]) for c in cands]
    return out


def _anchors_for(items, resolved, hub):
    """每个元件 -> 首选锚 (锚器件, 锚引脚, 本元件连接脚)"""
    lst = _anchor_list_for(items, resolved, hub)
    return {r: (v[0][0], v[0][1], v[0][2]) for r, v in lst.items()}


def _rect_overlap(a, b):
    return min(a[2], b[2]) - max(a[0], b[0]) > 0 and min(a[3], b[3]) - max(a[1], b[1]) > 0


def _init_pin_anchored(items, resolved, adj, ordered, hub, W, H, placed):
    """紧凑贴合排布（确定性，多级回退）：
    1) 首选锚在 hub 上的 2 脚件：按边分列（列距 DCOL、纵向等距 S、顺序=引脚顺序）
    2) 依赖循环：首选锚已放置 -> 沿锚件方向延伸（链式）；否则回退到已放置的次级锚
    3) 多脚件/排针：就近螺旋插空"""
    alist = _anchor_list_for(items, resolved, hub)
    DCOL, S = 72, 70

    def _pin_dir_of(it, n):
        d = it.pin_dir(n)
        if d:
            return {'left': (-1, 0), 'right': (1, 0), 'up': (0, 1), 'down': (0, -1)}[d]
        off = it.pins[n]
        dx, dy = rot_pt(off[0], off[1], it.rot)
        if abs(dx) >= abs(dy):
            return (1 if dx > 0 else -1, 0)
        return (0, 1 if dy > 0 else -1)

    def _rot_facing(it, mp, d):
        best = None
        for rot in (0, 90, 180, 270):
            w = rot_pt(it.pins[mp][0], it.pins[mp][1], rot)
            dot = w[0] * d[0] + w[1] * d[1]
            if best is None or dot < best[0]:
                best = (dot, rot)
        return best[1]

    def _in_page(it):
        b = it.bbox()
        return b[0] >= MARGIN and b[2] <= W - MARGIN and b[1] >= MARGIN and b[3] <= H - MARGIN

    def _free(it):
        if not _in_page(it):
            return False
        b = it.bbox()
        return not any(_rect_overlap(b, items[o].bbox()) for o in placed)

    def _slots(desired, lo, hi, spacing):
        ys, cur = [], None
        for v in desired:
            v = v if cur is None else max(v, cur + spacing)
            ys.append(v)
            cur = v
        over = ys[-1] - hi
        if over > 0:
            ys = [y - over for y in ys]
        for i in range(len(ys) - 1, 0, -1):
            if ys[i] - ys[i - 1] < spacing:
                ys[i - 1] = ys[i] - spacing
        return ys if ys and ys[0] >= lo else None

    def _slot_place(r, anchor):
        """按指定锚引脚就近插空（旋转朝向锚）"""
        a_ref, a_pin, mp = anchor[0], anchor[1], anchor[2]
        if mp not in items[r].pins or a_ref not in placed:
            return False
        it = items[r]
        d = _pin_dir_of(items[a_ref], a_pin)
        it.rot = _rot_facing(it, mp, d)
        off = rot_pt(it.pins[mp][0], it.pins[mp][1], it.rot)
        ax, ay = items[a_ref].pin(a_pin)
        perp = (d[1], -d[0])
        cands = []
        for layer in range(6):
            D = 62 + layer * 50
            for k in (0, 1, -1, 2, -2, 3, -3, 4, -4, 5, -5):
                cands.append((D + abs(k) * 50, D, k * 50))
        cands.sort()
        for _rank, D, perp_off in cands:
            it.x = ax + d[0] * D + perp[0] * perp_off - off[0]
            it.y = ay + d[1] * D + perp[1] * perp_off - off[1]
            if _free(it):
                placed.add(r)
                return True
        return False

    # hub 直连（非电源网，画线相连）的元件集合
    hub_attached = set()
    for net, lst in resolved.items():
        if is_power(net):
            continue
        if any(rr == hub for (rr, _n) in lst):
            for (rr, _n) in lst:
                if rr != hub:
                    hub_attached.add(rr)

    # ---- 1) A 组：每个元件贴着所连 hub 引脚就近插空 ----
    a_parts = []
    for r in ordered:
        if r in placed or r.startswith(HEADER_PREFIX) or len(items[r].pins) > 2:
            continue
        if r not in hub_attached:
            continue
        cands = alist.get(r) or []
        hub_anchor = next((c for c in cands if c[0] == hub), None)
        if not hub_anchor:
            continue
        px, py = items[hub].pin(hub_anchor[1])
        d = _pin_dir_of(items[hub], hub_anchor[1])
        a_parts.append((py if d[1] == 0 else px, r, hub_anchor))
    a_parts.sort(key=lambda t: (t[0], t[1]))
    for _pos, r, hub_anchor in a_parts:
        for c in alist[r]:
            if c[0] == hub and _slot_place(r, c):
                break

    # ---- 1.5) 互锚小组（如 R1<->D1）：各取最近可用锚先落一件 ----
    for r in ordered:
        if r in placed or r.startswith(HEADER_PREFIX) or r not in hub_attached:
            continue
        cands = alist.get(r) or []
        if not cands or cands[0][0] in placed:
            continue
        for c in cands[1:]:
            if c[0] in placed and _slot_place(r, c):
                break
            if not c[0].startswith(HEADER_PREFIX) and c[0] in items and c[0] not in placed:
                pass
        # 次级锚都未放置且首选锚是另一个未放置元件 -> 用对手的次级锚（hub）落位
        if r not in placed and cands:
            partner = cands[0][0]
            pc = (alist.get(partner) or [])
            for c in pc:
                if c[0] == hub and _slot_place(r, (hub, c[1], cands[0][2])):
                    break

    # ---- 2) 依赖循环（链式延伸 / 次级锚回退）----
    progress = True
    while progress:
        progress = False
        for r in ordered:
            if r in placed or r.startswith(HEADER_PREFIX) or r not in hub_attached:
                continue
            cands = alist.get(r)
            if not cands:
                continue
            it = items[r]
            first = cands[0]
            if first[0] in placed and first[2] in it.pins:      # 链式：沿锚件方向延伸
                a_ref, a_pin, mp = first[0], first[1], first[2]
                ap = items[a_ref].pin(a_pin)
                ac = (items[a_ref].x, items[a_ref].y)
                dx, dy = ap[0] - ac[0], ap[1] - ac[1]
                n = abs(dx) + abs(dy) or 1
                d = (round(dx / n), round(dy / n))
                if d == (0, 0):
                    d = _pin_dir_of(items[a_ref], a_pin)
                it.rot = _rot_facing(it, mp, d)
                off = rot_pt(it.pins[mp][0], it.pins[mp][1], it.rot)
                for dist in (72, 130, 190):
                    it.x = ap[0] + d[0] * dist - off[0]
                    it.y = ap[1] + d[1] * dist - off[1]
                    if _free(it):
                        break
                placed.add(r)
                progress = True
                continue
            for c in cands:                                     # 次级锚回退
                if c[0] in placed and _slot_place(r, c):
                    progress = True
                    break

    # ---- 2.3) 串联链补位：链的一端已放（贴 hub），另一端沿链方向拉成一条直线 ----
    #      （2 脚非电源网、两端都不是排针 -> 视为串联链；如 MCU--R4--D2）
    chain_of = {}
    for net, lst in resolved.items():
        if is_power(net) or len(lst) != 2:
            continue
        (r1, p1), (r2, p2) = lst[0], lst[1]
        if r1 == r2 or r1.startswith(HEADER_PREFIX) or r2.startswith(HEADER_PREFIX):
            continue
        chain_of[r1] = (r2, p1, p2)
        chain_of[r2] = (r1, p2, p1)
    for r in list(placed):
        if r == hub or r not in chain_of:
            continue
        pr, p_r_chain, p_partner = chain_of[r]
        if pr in placed or pr not in items or p_r_chain not in items[r].pins \
                or p_partner not in items[pr].pins:
            continue
        d = _pin_dir_of(items[r], p_r_chain)          # 链脚朝外方向
        base = items[r].pin(p_r_chain)
        itp = items[pr]
        itp.rot = _rot_facing(itp, p_partner, d)
        off = rot_pt(itp.pins[p_partner][0], itp.pins[p_partner][1], itp.rot)
        for gap in (72, 112, 152, 192, 232, 272):
            itp.x = base[0] + d[0] * gap - off[0]
            itp.y = base[1] + d[1] * gap - off[1]
            if _free(itp):
                placed.add(pr)
                break

    # ---- 2.5) 排针：按所连引脚质心分左右边缘，并左右平衡分配
    #      （labels 风格下 bbox 已含引线+标签占位 → 自动给向外引线留出页面内空间）----
    hdrs = [x for x in ordered if x.startswith(HEADER_PREFIX)]
    hinfo = []
    for r in hdrs:
        pts = []
        for net, lst in resolved.items():
            if not any(rr == r for (rr, _nn) in lst):
                continue
            for (rr, nn) in lst:
                if rr != r and rr in placed:
                    pts.append(items[rr].pin(nn))
        cx = sum(p[0] for p in pts) / len(pts) if pts else W / 2
        cy = sum(p[1] for p in pts) / len(pts) if pts else H / 2
        hinfo.append((r, cx, cy))
    hinfo.sort(key=lambda t: -items[t[0]].half()[1])       # 高的排针先放
    sides, big_on = {}, {'left': False, 'right': False}
    for r, cx, cy in hinfo:
        h = items[r].half()[1] * 2
        want = 'left' if cx < W / 2 else 'right'
        other = 'right' if want == 'left' else 'left'
        if h > 120 and big_on[want]:                        # 大排针左右各一，避免同侧堆不下
            want = other
        sides[r] = want
        if h > 120:
            big_on[want] = True

    def _try_side(r, cy, side_left):
        it = items[r]
        # 排针本体贴页面边，引脚朝页面内侧（引线/导线不横穿排针本体）
        it.rot = 180 if side_left else 0
        bb = it.bbox()
        rel_min, rel_max = bb[0] - it.x, bb[2] - it.x      # bbox 相对原点（原点不一定居中）
        # 额外留出 33：端口长度候选会被迫加档时仍不出页面（B 组标签）
        x0 = (MARGIN + 45 - rel_min) if side_left else (W - MARGIN - 45 - rel_max)
        hh = (bb[3] - bb[1]) / 2
        for dy in (0, 1, -1, 2, -2, 3, -3, 4, -4, 5, -5, 6, -6, 7, -7, 8, -8):
            it.x, it.y = x0, cy + dy * 64 - hh
            if _free(it):
                return True
        return False

    for r, _cx, cy in hinfo:
        if _try_side(r, cy, sides[r] == 'left') or _try_side(r, cy, sides[r] != 'left'):
            placed.add(r)

    # ---- 2.7) B 组（只接电源/网络的元件）：统一整齐排布 ----
    def _put(it, left, top):
        b = it.bbox()
        it.x += left - b[0]
        it.y += top - b[1]

    def _chain_key(r):
        for net, lst in resolved.items():
            if is_power(net) or len(lst) != 2:
                continue
            if not any(rr == r for (rr, _nn) in lst):
                continue
            other = [rr for (rr, _nn) in lst if rr != r]
            if other:
                return min(r, other[0])
        return r

    b_parts = sorted((r for r in ordered
                      if r not in placed and not r.startswith(HEADER_PREFIX)),
                     key=lambda r: (_chain_key(r), r))

    def _vcc_rot(it):
        """竖放并让电源脚朝上、地脚朝下（rot270: pin1 上；rot90: pin2 上）"""
        vcc_pin = gnd_pin = None
        for pn in it.pins:
            net = None
            for n2, pl in resolved.items():
                if '%s.%s' % (it.ref, pn) in [('%s.%s' % (rr, nn)) for (rr, nn) in pl]:
                    net = n2
                    break
            if not net or not is_power(net):
                continue
            if net.upper().startswith(('GND', 'AGND', 'DGND', 'VSS', 'VEE')):
                gnd_pin = pn
            else:
                vcc_pin = pn
        if vcc_pin == '1':
            return 90
        if vcc_pin == '2':
            return 270
        if gnd_pin == '2':
            return 90
        if gnd_pin == '1':
            return 270
        return 90

    # 先组单元：2 脚非电源网连接的成对件 -> 竖直串联成一个整体（电源在上）
    b_all = [r for r in ordered if r not in placed and not r.startswith(HEADER_PREFIX)]
    used = set()
    units = []
    for r in sorted(b_all, key=lambda x: (_chain_key(x), x)):
        if r in used:
            continue
        partner = None
        for net, lst in resolved.items():
            if is_power(net) or len(lst) != 2:
                continue
            if not any(rr == r for (rr, _nn) in lst):
                continue
            other = [rr for (rr, _nn) in lst if rr != r]
            if other and other[0] in b_all:
                partner = other[0]
                break
        if partner and partner not in used:
            def _pwr_key(x):
                for pn in items[x].pins:
                    for net, lst in resolved.items():
                        if is_power(net) and ('%s.%s' % (x, pn)) in ['%s.%s' % (rr, nn) for (rr, nn) in lst]:
                            if net.upper().startswith(('GND', 'AGND', 'DGND', 'VSS', 'VEE')):
                                return 1
                            return -1
                return 0
            pair = sorted([r, partner], key=lambda x: (_pwr_key(x), x))
            units.append(pair)
            used |= {r, partner}
        else:
            units.append([r])
            used.add(r)

    # 货架排布：底行起、行高按该行实际最大高度，避免"换行高度不足"造成叠压
    shelf_top = H - MARGIN - 30
    shelf_h = 0.0
    row_x = MARGIN + 20

    def _place_shelf(unit):
        nonlocal shelf_top, shelf_h, row_x
        us = [items[r] for r in unit]
        for it2 in us:
            if len(it2.pins) <= 2:
                it2.rot = _vcc_rot(it2)
        ws = [it2.bbox()[2] - it2.bbox()[0] for it2 in us]
        hs = [it2.bbox()[3] - it2.bbox()[1] for it2 in us]
        w = max(ws)
        h = sum(hs) + (24 if len(unit) == 2 else 0)
        for _try in range(400):
            if row_x + w > W - MARGIN - 10:
                row_x = MARGIN + 20
                shelf_top -= shelf_h + 40
                shelf_h = 0.0
                continue
            top = min(shelf_top, bottom_limit(row_x + w / 2, W, H))
            ok = True
            for i, it2 in enumerate(us):
                bw = it2.bbox()[2] - it2.bbox()[0]
                _put(it2, row_x + (w - bw) / 2, top)
                b2 = it2.bbox()
                if b2[3] > bottom_limit((b2[0] + b2[2]) / 2, W, H):
                    ok = False
                    break
                if not _free(it2):
                    ok = False
                    break
                top -= hs[i] + (24 if len(unit) == 2 else 0)
            if ok:
                row_x += w + 40
                shelf_h = max(shelf_h, h)
                return True
            row_x += 40
        return False

    _DBG = bool(os.environ.get('YOLOPCB_LDBG'))
    if _DBG:
        print('  [dbg] B组单元顺序: %s' % [(u, [round(v) for v in (items[u[0]].x, items[u[0]].y)]) for u in units])
    for unit in units:
        if _place_shelf(unit):
            for r in unit:
                placed.add(r)
            if _DBG:
                print('  [dbg] 货架放置 %s -> %s' % (unit, [(r, round(items[r].x), round(items[r].y), items[r].rot) for r in unit]))
        elif _DBG:
            print('  [dbg] 货架放不下 %s' % (unit,))

    # ---- 3) 其余（多脚/无锚）：质心螺旋插空 ----
    for r in ordered:
        if r in placed:
            continue
        it = items[r]
        pts = []
        for net, lst in resolved.items():
            if not any(rr == r for (rr, _nn) in lst):
                continue
            for (rr, nn) in lst:
                if rr != r and rr in placed:
                    pts.append(items[rr].pin(nn))
        if not pts:
            cands = alist.get(r, [])
            placed_c = [c for c in cands if c[0] in placed]
            if placed_c:
                pts = [items[placed_c[0][0]].pin(placed_c[0][1])]
        cx, cy = (sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts)) \
            if pts else (W / 2 + 280, H / 2)
        it.rot = 0
        hw, hh = it.half()
        for ring in range(14):
            done = False
            for ddx in range(-ring, ring + 1):
                for ddy in range(-ring, ring + 1):
                    if max(abs(ddx), abs(ddy)) != ring:
                        continue
                    it.x, it.y = cx + ddx * 58 - hw, cy + ddy * 64 - hh
                    if _free(it):
                        done = True
                        break
                if done:
                    break
            if done:
                break
        placed.add(r)


def compute_layout(components, nets, page=(1170, 825), hub=None, seed=7, verbose=True, init='pin',
                   label_pad=0):
    random.seed(seed)
    W, H = page
    items = {r: Item(r, p) for r, p in components.items()}
    if label_pad:
        for it in items.values():
            it.label_pad = label_pad
    # 网络 -> [(ref, pin)]
    resolved = {}
    for net, pins in nets.items():
        lst = []
        for pin in pins:
            if '.' not in pin:
                continue
            r, n = pin.split('.', 1)
            if r in items and str(n) in items[r].pins:
                lst.append((r, str(n)))
        if len(lst) >= 2:
            resolved[net] = lst

    # ---- 主芯片（hub）居中 ----
    if hub is None:
        deg = {r: 0 for r in items}
        for net, lst in resolved.items():
            for (r, n) in lst:
                deg[r] += 1
        hub = max(deg, key=deg.get)
    items[hub].x = round(W / 2 / GRID) * GRID
    items[hub].y = round(H / 2 / GRID) * GRID
    items[hub].rot = 0
    items[hub].fixed = True

    # ---- 邻接表 + 层级（初始化共用）----
    from collections import deque
    adj = {r: set() for r in items}
    for net, lst in resolved.items():
        for (r1, _n1) in lst:
            for (r2, _n2) in lst:
                if r1 != r2:
                    adj[r1].add(r2)
    level = {hub: 0}
    dq = deque([hub])
    while dq:
        r = dq.popleft()
        for r2 in adj[r]:
            if r2 not in level:
                level[r2] = level[r] + 1
                dq.append(r2)
    for r in items:
        if r not in level:
            level[r] = 999
    ordered = sorted((r for r in items if r != hub), key=lambda r: (level[r], r))
    placed = {hub}
    if init == 'bfs':
        for r in ordered:
            nb = [(items[x].x, items[x].y) for x in adj[r] if x in placed]
            if nb:
                items[r].x = sum(p[0] for p in nb) / len(nb) + random.uniform(-40, 40)
                items[r].y = sum(p[1] for p in nb) / len(nb) + random.uniform(-40, 40)
            else:
                ang = random.uniform(0, 6.28)
                items[r].x = W / 2 + 220 * math.cos(ang)
                items[r].y = H / 2 + 160 * math.sin(ang)
            placed.add(r)
    else:
        _init_pin_anchored(items, resolved, adj, ordered, hub, W, H, placed)

    anchors = _anchors_for(items, resolved, hub)

    def cost():
        c = 0.0
        # 锚定引力：元件不得离所连引脚太远（>130mil 才罚，保可读性）
        for r, (ar, an, mp) in anchors.items():
            if r not in items or ar not in items:
                continue
            a = items[r].pin(mp)
            b = items[ar].pin(an)
            if a and b:
                d = abs(a[0] - b[0]) + abs(a[1] - b[1])
                if d > 60:
                    c += (d - 60) * 8.0
        # 线长（HPWL）
        for net, lst in resolved.items():
            xs = []; ys = []
            for (r, n) in lst:
                p = items[r].pin(n)
                if p:
                    xs.append(p[0]); ys.append(p[1])
            if not xs:
                continue
            w = 0.4 if is_power(net) else 1.0
            c += w * ((max(xs) - min(xs)) + (max(ys) - min(ys)))
            # 对位引力：近似对齐（<=60mil）的连接对，越接近直线代价越低
            if not is_power(net):
                for a_i in range(len(lst)):
                    for b_i in range(a_i + 1, len(lst)):
                        pa = items[lst[a_i][0]].pin(lst[a_i][1])
                        pb = items[lst[b_i][0]].pin(lst[b_i][1])
                        if not pa or not pb:
                            continue
                        dx = abs(pa[0] - pb[0]); dy = abs(pa[1] - pb[1])
                        if 0 < dx <= 60 and dy >= 60:
                            c += dx * 3.0
                        if 0 < dy <= 60 and dx >= 60:
                            c += dy * 3.0
        # hub 引脚侧向引力：接在 hub 引脚上的元件应位于"引脚朝外"方向（防横穿芯片）
        hub_item = items[hub]
        for net, lst in resolved.items():
            if is_power(net):
                continue
            hub_pins = [(r, n) for (r, n) in lst if r == hub]
            if not hub_pins:
                continue
            for (hr, hn) in hub_pins:
                hp = hub_item.pin(hn)
                off = hub_item.pins[hn]
                dx, dy = rot_pt(off[0], off[1], hub_item.rot)
                if abs(dx) >= abs(dy):
                    d = (1 if dx > 0 else -1, 0)
                else:
                    d = (0, 1 if dy > 0 else -1)
                for (r2, n2) in lst:
                    if r2 == hub:
                        continue
                    cp = items[r2].pin(n2)
                    proj = (cp[0] - hp[0]) * d[0] + (cp[1] - hp[1]) * d[1]
                    if proj < 40:
                        c += (40 - proj) * 4.0
        # 包围盒重叠/过近 + 出界
        bs = {r: items[r].bbox() for r in items}
        for r, a in bs.items():
            blim = bottom_limit((a[0] + a[2]) / 2, W, H)
            c += 60.0 * (max(0, MARGIN - a[0]) + max(0, a[2] - (W - MARGIN))
                         + max(0, MARGIN - a[1]) + max(0, a[3] - blim))
        keys = list(items)
        for i in range(len(keys)):
            a = bs[keys[i]]
            for j in range(i + 1, len(keys)):
                b = bs[keys[j]]
                gx = max(a[0] - b[2], b[0] - a[2])   # >0 = x 向分离
                gy = max(a[1] - b[3], b[1] - a[3])
                deficit = MIN_GAP - max(gx, gy)
                if deficit > 0:
                    c += 10.0 * deficit
        return c

    # ---- 模拟退火（仅 bfs；pin 模式为确定性贴合摆放）----
    if init != 'pin':
        cur = cost()
        best = cur
        best_pos = {r: (items[r].x, items[r].y, items[r].rot) for r in items}
        movable = [r for r in items if not items[r].fixed]
        T = 40.0
        for it_i in range(ITER):
            r = random.choice(movable)
            it = items[r]
            ox, oy, orot = it.x, it.y, it.rot
            if random.random() < 0.25:
                it.rot = (it.rot + random.choice((-90, 90))) % 360
            else:
                step = max(5, int(T / 2))
                it.x += random.randint(-step, step)
                it.y += random.randint(-step, step)
            nc = cost()
            if nc <= cur or random.random() < math.exp(-(nc - cur) / max(T, 0.1)):
                cur = nc
                if nc < best:
                    best = nc
                    best_pos = {r: (items[r].x, items[r].y, items[r].rot) for r in items}
            else:
                it.x, it.y, it.rot = ox, oy, orot
            T *= 0.9994
        for r, (x, y, rot) in best_pos.items():
            items[r].x, items[r].y, items[r].rot = x, y, rot

    # ---- 后处理 a: 网格吸附 ----
    def snap_all():
        for r, it in items.items():
            if not it.fixed:
                it.x = round(it.x / GRID) * GRID
                it.y = round(it.y / GRID) * GRID

    # ---- 后处理 b: 引脚对位（拉直，偏移取整 5mil 保栅格）----
    def align_pass(rounds=3):
        for _round in range(rounds):
            pairs = []
            for net, lst in resolved.items():
                if is_power(net):
                    continue
                for i in range(len(lst)):
                    for j in range(i + 1, len(lst)):
                        (r1, n1), (r2, n2) = lst[i], lst[j]
                        if items[r1].fixed and items[r2].fixed:
                            continue
                        p1, p2 = items[r1].pin(n1), items[r2].pin(n2)
                        if not p1 or not p2:
                            continue
                        dx, dy = p2[0] - p1[0], p2[1] - p1[1]
                        target = r1 if not items[r1].fixed else r2
                        if 0 < abs(dx) <= 80 and abs(dy) >= 80:
                            pairs.append((abs(dx), target, 'x', dx))
                        if 0 < abs(dy) <= 80 and abs(dx) >= 80:
                            pairs.append((abs(dy), target, 'y', dy))
                        if 0 < abs(dx) <= 80 and 0 < abs(dy) <= 80:
                            if abs(dx) <= abs(dy):
                                pairs.append((abs(dx), target, 'x', dx))
                            else:
                                pairs.append((abs(dy), target, 'y', dy))
            pairs.sort(key=lambda t: t[0])
            done = set()
            for _, r, axis, d in pairs:
                if r in done:
                    continue
                it = items[r]
                ox, oy = it.x, it.y
                d5 = round(d / 5) * 5
                if d5 == 0:
                    continue
                if axis == 'x':
                    it.x += d5
                else:
                    it.y += d5
                b2 = it.bbox()
                inb = (b2[0] >= MARGIN and b2[2] <= W - MARGIN and b2[1] >= MARGIN
                       and b2[3] <= bottom_limit((b2[0] + b2[2]) / 2, W, H))
                if overlap_ok() and inb:
                    done.add(r)
                else:
                    it.x, it.y = ox, oy

    snap_all()
    def overlap_ok():
        bs = {r: items[r].bbox() for r in items}
        keys = list(items)
        for i in range(len(keys)):
            a = bs[keys[i]]
            for j in range(i + 1, len(keys)):
                b = bs[keys[j]]
                dx = min(a[2], b[2]) - max(a[0], b[0])
                dy = min(a[3], b[3]) - max(a[1], b[1])
                if dx > -MIN_GAP and dy > -MIN_GAP and dx > 0 and dy > 0:
                    return False
        return True

    # ---- 后处理 c: 重叠消解（并行松弛，收敛稳定）----
    def resolve_overlaps(rounds=80):
        for _ in range(rounds):
            disp = {r: [0.0, 0.0] for r in items}
            conflict = 0
            keys = list(items)
            bs = {r: items[r].bbox() for r in items}
            for i in range(len(keys)):
                for j in range(i + 1, len(keys)):
                    ra, rb = keys[i], keys[j]
                    a, b = bs[ra], bs[rb]
                    gx = max(a[0] - b[2], b[0] - a[2])
                    gy = max(a[1] - b[3], b[1] - a[3])
                    if gx < MIN_GAP and gy < MIN_GAP:
                        conflict += 1
                        need = MIN_GAP - max(gx, gy) + 10
                        axis = 0 if gx >= gy else 1
                        ca = ((a[0] + a[2]) / 2, (a[1] + a[3]) / 2)
                        cb = ((b[0] + b[2]) / 2, (b[1] + b[3]) / 2)
                        sign = 1 if ca[axis] >= cb[axis] else -1
                        fa, fb = items[ra].fixed, items[rb].fixed
                        if not fa and not fb:
                            disp[ra][axis] += sign * need / 2
                            disp[rb][axis] -= sign * need / 2
                        elif not fa:
                            disp[ra][axis] += sign * need
                        elif not fb:
                            disp[rb][axis] -= sign * need
            if conflict == 0:
                return
            for r, d in disp.items():
                if items[r].fixed:
                    continue
                it = items[r]
                ox, oy = it.x, it.y

                def _ok():
                    b = it.bbox()
                    return not (b[0] < MARGIN or b[2] > W - MARGIN or
                                b[1] < MARGIN or
                                b[3] > bottom_limit((b[0] + b[2]) / 2, W, H))

                moved = False
                for sx, sy in ((1, 1), (1, 0), (0, 1), (0.5, 0.5)):
                    it.x = ox + d[0] * 0.6 * sx
                    it.y = oy + d[1] * 0.6 * sy
                    if _ok():
                        moved = True
                        break
                if not moved:
                    it.x, it.y = ox, oy      # 都不行才回退
    def clamp_in():
        for _ in range(40):
            changed = False
            for r, it in items.items():
                if it.fixed:
                    continue
                b = it.bbox()
                if b[0] < MARGIN:
                    it.x += MARGIN - b[0]; changed = True
                if b[2] > W - MARGIN:
                    it.x -= b[2] - (W - MARGIN); changed = True
                if b[1] < MARGIN:
                    it.y += MARGIN - b[1]; changed = True
                blim = bottom_limit((b[0] + b[2]) / 2, W, H)
                if b[3] > blim:
                    it.y -= b[3] - blim; changed = True
            if not changed:
                break

    if init == 'pin':
        # 确定性摆放已按引脚就近、无重叠：只做吸附+边界+保险消解，
        # 不做对位（align_pass 会把元件拉离所贴引脚）
        for _ in range(2):
            snap_all()
            clamp_in()
            resolve_overlaps(rounds=120)
        snap_all()
        clamp_in()
        resolve_overlaps(rounds=80)
        snap_all()
    else:
        # 收尾循环：消解 -> 夹取 -> 对位
        for _ in range(4):
            snap_all()
            resolve_overlaps(rounds=200)
            snap_all()
            clamp_in()
            align_pass(4)
        # clamp 会把底部越界件上顶，可能造成新重叠 -> 必须再消解；以消解收尾保证 0 重叠
        for _ in range(3):
            snap_all()
            clamp_in()
            resolve_overlaps(rounds=200)
            snap_all()

    # ---- 统计 ----
    hpwl = 0.0
    aligned = total = 0
    for net, lst in resolved.items():
        xs = []; ys = []
        for (r, n) in lst:
            p = items[r].pin(n)
            if p:
                xs.append(p[0]); ys.append(p[1])
        if xs:
            hpwl += (max(xs) - min(xs)) + (max(ys) - min(ys))
        if is_power(net):
            continue
        for i in range(len(lst)):
            for j in range(i + 1, len(lst)):
                p1 = items[lst[i][0]].pin(lst[i][1])
                p2 = items[lst[j][0]].pin(lst[j][1])
                if p1 and p2:
                    total += 1
                    if p1[0] == p2[0] or p1[1] == p2[1]:
                        aligned += 1
    overlaps = 0
    keys = list(items)
    for i in range(len(keys)):
        for j in range(i + 1, len(keys)):
            a = items[keys[i]].bbox(); b = items[keys[j]].bbox()
            if min(a[2], b[2]) - max(a[0], b[0]) > 0 and min(a[3], b[3]) - max(a[1], b[1]) > 0:
                overlaps += 1
                if verbose:
                    print("   重叠: %s <-> %s" % (keys[i], keys[j]))
    if verbose:
        print("布局完成: 元件 %d | 总线长 %.0f mil | 直连对 %d/%d | 重叠 %d" % (len(items), hpwl, aligned, total, overlaps))
    return {r: (int(round(items[r].x)), int(round(items[r].y)), int(items[r].rot)) for r in items}


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        return
    spec = json.load(open(sys.argv[1], encoding='utf-8'))
    pos = compute_layout(spec['components'], spec['nets'],
                         page=tuple(spec.get('page', (1170, 825))),
                         hub=spec.get('hub'))
    print(json.dumps(pos, ensure_ascii=False, indent=1))
    if len(sys.argv) > 2:
        json.dump(pos, open(sys.argv[2], 'w'), ensure_ascii=False, indent=1)
        print("moves ->", sys.argv[2])


if __name__ == '__main__':
    main()
