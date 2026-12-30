#!/usr/bin/env python3
"""
engine_v04.py —— “可读性优先”布局引擎（分层分组 + 自底向上摆放）

与 v03（模拟退火 + HPWL）不同，v04 是确定性布局，等级/分组从网表拓扑推导：

  阶段1 读网表：核心芯片(pads>=6) / 电源网 / 网络邻接图
  阶段2 分层分组（L1→L2→L3）：
     P0 核心芯片
     P1 脚边关键件：①全网都是电源网(去耦) ②与芯片脚同网且全网仅此一个2脚无源件
     L1 串联链：网当节点、2脚件当边，无分叉路径 = 链（头=靠芯片脚端，尾=电源端）
     L2 功能块：桥接网分裂（试删一条网→并查集看断成几块→取最平衡切分→递归）
                 + 串联链/并联支路按共享网聚成
     L3 翼区/UI：块按锚点决定南/北/东/西翼区；UI 件（按键/LED）最后全局成排
  阶段3 自底向上摆放：
     ① L1 链摆成电气顺序直线（head→tail）
     ② P1 贴脚（去耦跨芯片电源脚；定时/复位件沿引脚方向外扩）
     ③ L2 块内件按引脚分道（货架内排，组内 1.75×0603≈110mil 等距，组间 150mil）
     ④ 网络型组（无芯片锚点，如封锁网络）放角落小网格
     ⑤ L3 UI 最后：通道按键一排（多余的复位键竖放侧面空位）、LED 与限流电阻成对一排
     ⑥ flush_row 货架压实（整排朝内容靠拢到目标间隙）
  阶段4 栅格吸附(5mil) + 重叠合法化

  关键稳定性约定（勿改）：
   - rot_pt 采用 EasyEDA 实际旋转映射：90°:(x,y)->(y,-x)  180°:(-x,-y)  270°:(-y,x)
   - 导入时对焊盘偏移做逆旋转规范化（导出数据是“已旋转”的）
   - choose_rot 按焊盘编号 1→2 取向量（导出顺序不固定）
   - 幂等：apply → 导出 → 重跑结果一致（已验证）

用法:
  python3 engine_v04.py <seed.json> <out_v04.json> --apply <apply_v04.js>
"""

import json, math, os, re, sys
from shapely.geometry import Polygon, Point, box
from shapely.ops import unary_union

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from engine_v03 import EDGE_PREFIX  # noqa: E402  连接器/按键前缀（不当核心芯片）

# ---------------- 参数（宽松默认，可调） ----------------
CLEARANCE = 45.0      # 器件间最小间隙（碰撞允许值）
SMALL_GAP = 110.0     # 小组内间距（1.75 × 0603 元件宽度 63mil）
GROUP_GAP = 150.0     # 组与组之间的间距（收紧）
GRID = 5.0            # 坐标吸附栅格
PAD_EXT = 28.0        # 焊盘外扩（碰撞盒）
HDR_PAD = 55.0        # 排针类（THT 排针/插座）额外碰撞体积：给插拔/焊盘留出净空
PIN_STEP = 40.0       # 贴脚外扩搜索步长（对齐友好）
SPOT_TRIES = 80       # 找空位搜索次数
SUBBLOCK_MAX = 6      # 超过该规模的支路块尝试桥接分裂
SPLIT_DEPTH = 3
POWER_NETS = {'VCC', 'GND', 'VDD', 'VBAT', '+3V3', '+5V', 'VSS', 'VEE', 'VIN', 'VBUS', 'VDD_LDO'}
MM2 = 39.3701


def is_power(net):
    if not net:
        return False
    n = net.upper()
    if n in POWER_NETS:
        return True
    if n.endswith('GND') or n.endswith('VCC') or n.endswith('VDD') or n.endswith('VSS'):
        return True
    return bool(re.match(r'^[+-]?\d+(\.\d+)?V\d*$', n))


def snap(v):
    return round(v / GRID) * GRID


def parse_body_dims(fp):
    if not fp:
        return None
    bd = re.search(r'BD(\d+(?:\.\d+)?)', fp)
    if bd:
        d = float(bd.group(1)) * MM2
        return (d, d)
    l = re.search(r'[_-]L(\d+(?:\.\d+)?)', fp)
    w = re.search(r'[_-]W(\d+(?:\.\d+)?)', fp)
    if l and w:
        return (float(l.group(1)) * MM2, float(w.group(1)) * MM2)
    table = [('0402', (39, 20)), ('0603', (63, 31)), ('0805', (79, 49)), ('1206', (126, 63)),
             ('SOT-23', (114, 51)), ('SOT-323', (80, 40)), ('TO-92', (189, 146)),
             ('SOD', (100, 60)), ('LED-SMD', (63, 31))]
    for k, (a, b) in table:
        if k in fp:
            return (a, b)
    return None


class Model:
    def __init__(self, data):
        self.comps = {}
        for c in data['components']:
            if not c.get('pads'):
                continue
            rot0 = c.get('rot', 0)
            pads = []
            for p in c['pads']:
                dx, dy = p['x'] - c['x'], p['y'] - c['y']
                # 导出数据里偏移量是"已按当前旋转摆过"的：逆旋转回规范姿态，
                # 否则重复应用时旋转会叠加错乱
                cdx, cdy = rot_pt(dx, dy, -rot0)
                pads.append({'n': p['n'], 'net': p.get('net') or '',
                             'dx': cdx, 'dy': cdy,
                             'hx': p.get('hx') or 15, 'hy': p.get('hy') or 15})
            self.comps[c['ref']] = {
                'fp': c.get('fp'), 'x': c['x'], 'y': c['y'], 'rot': rot0,
                'pads': pads,
                # courtyard 已是本地姿态（与 pads 的 dx/dy 同一坐标系），直接用
                'crt': c.get('crt'),
            }
        self.nets = {}
        for net, pins in data['nets'].items():
            self.nets[net] = [tuple(p.split('.')) for p in pins if p.split('.')[0] in self.comps]
        self.adj = {}
        for net, pins in self.nets.items():
            if is_power(net):
                continue
            refs = sorted({r for r, _ in pins})
            for r in refs:
                self.adj.setdefault(r, set()).update([x for x in refs if x != r])
        self.refnets = {}
        for net, pins in self.nets.items():
            for r, _ in pins:
                self.refnets.setdefault(r, set()).add(net)
        # 连接器/按键/排针不能当核心芯片（J1 的 Type-C 有 16 个焊盘，会抢走
        # 核心位置把整板放大三倍）。与 engine_v03.Board 的判定口径保持一致。
        chips = {r for r, c in self.comps.items()
                 if len(c['pads']) >= 6 and not r.startswith(EDGE_PREFIX)}
        self.chips = chips or {r for r, c in self.comps.items() if len(c['pads']) >= 6}

    def pad_world(self, ref, n, idx=0):
        """第 idx 个编号为 n 的焊盘的世界坐标。
        注意：同号多焊盘（如 Type-C 外壳 EH=7 有 4 个）必须用 idx 区分。"""
        c = self.comps[ref]
        rot = c.get('rot', 0)
        hits = [p for p in c['pads'] if p['n'] == n]
        if not hits:
            return None
        p = hits[min(max(idx, 0), len(hits) - 1)]
        px, py = rot_pt(p['dx'], p['dy'], rot)
        return (c['x'] + px, c['y'] + py)

    def pin_dir_out(self, ref, n, idx=0):
        c = self.comps[ref]
        rot = c.get('rot', 0)
        hits = [q for q in c['pads'] if q['n'] == n]
        if not hits:
            return (0, 1)
        p = hits[min(max(idx, 0), len(hits) - 1)]
        px, py = rot_pt(p['dx'], p['dy'], rot)
        cx = sum(rot_pt(q['dx'], q['dy'], rot)[0] for q in c['pads']) / len(c['pads'])
        cy = sum(rot_pt(q['dx'], q['dy'], rot)[1] for q in c['pads']) / len(c['pads'])
        return axis_dir(px - cx, py - cy)


def axis_dir(vx, vy):
    if abs(vx) >= abs(vy):
        return (1 if vx >= 0 else -1, 0)
    return (0, 1 if vy >= 0 else -1)


def rot_pt(x, y, rot):
    """实测 PCB 旋转映射（与原理图相反，SKILL 坑 #34/#71）:
       rot90:(x,y)->(-y,x); rot180:(-x,-y); rot270:(y,-x)"""
    r = int(round(rot / 90)) % 4
    if r == 0:
        return (x, y)
    if r == 1:
        return (-y, x)
    if r == 2:
        return (-x, -y)
    return (y, -x)


def choose_rot(model, ref, direction):
    """让 2 脚件的引脚轴沿 direction（按引脚编号 1→2 取向量，与导出顺序无关）"""
    c = model.comps[ref]
    pads = c['pads']
    if len(pads) < 2:
        return 0
    pd = {str(p['n']): p for p in pads}
    p1 = pd.get('1', pads[0])
    p2 = pd.get('2', pads[1])
    vx, vy = p2['dx'] - p1['dx'], p2['dy'] - p1['dy']
    dx, dy = direction
    for rot in (0, 90, 180, 270):
        rx, ry = rot_pt(vx, vy, rot)
        if dx != 0 and abs(rx) >= abs(ry) and rx * dx > 0:
            return rot
        if dy != 0 and abs(ry) > abs(rx) and ry * dy > 0:
            return rot
    return 0


class Placer:
    def __init__(self, model, region=None):
        self.m = model
        self.pos = {}
        self.occ = []
        self.region = region            # (x0,y0,x1,y1) 允许区域（含 KEEP 件后剩下的可用区）
        self.nogo = []                  # 禁放矩形列表（如排针-芯片之间的布线通道）

    def aabb(self, ref, x, y, rot):
        c = self.m.comps[ref]
        crt = c.get('crt')
        if crt:
            # courtyard = 本体 + 焊接/贴装余量，且是 DRC 判重叠的依据。
            # 有它就不再用"焊盘外扩 PAD_EXT + 按封装名猜本体"的近似——
            # 后者对官方库命名会猜错（SOIC-16 被当成 5.0x4.0mm），也会让 0603
            # 的占位虚胖到 3.7mm（courtyard 实际 3.0mm）。
            xs, ys = [], []
            for (lx, ly) in ((crt[0], crt[1]), (crt[2], crt[1]),
                             (crt[2], crt[3]), (crt[0], crt[3])):
                rx, ry = rot_pt(lx, ly, rot)
                xs.append(x + rx)
                ys.append(y + ry)
            return (min(xs), min(ys), max(xs), max(ys))
        extra = HDR_PAD if str(c.get('fp') or '').upper().startswith('HDR') else 0.0
        xs, ys = [], []
        for p in c['pads']:
            px, py = rot_pt(p['dx'], p['dy'], rot)
            xs += [x + px - PAD_EXT, x + px + PAD_EXT]
            ys += [y + py - PAD_EXT, y + py + PAD_EXT]
        dims = parse_body_dims(c['fp'])
        if dims:
            hx, hy = dims[0] / 2, dims[1] / 2
            for sx in (-1, 1):
                for sy in (-1, 1):
                    px, py = rot_pt(sx * hx, sy * hy, rot)
                    xs.append(x + px)
                    ys.append(y + py)
        if extra:
            xs = [v - extra if i % 2 == 0 else v + extra for i, v in enumerate(xs)]
            ys = [v - extra if i % 2 == 0 else v + extra for i, v in enumerate(ys)]
        return (min(xs), min(ys), max(xs), max(ys))

    def in_region(self, b):
        if self.nogo:
            for (nx0, ny0, nx1, ny1) in self.nogo:
                if min(b[2], nx1) - max(b[0], nx0) > 0 and min(b[3], ny1) - max(b[1], ny0) > 0:
                    return False
        if not self.region:
            return True
        x0, y0, x1, y1 = self.region
        return b[0] >= x0 and b[1] >= y0 and b[2] <= x1 and b[3] <= y1

    def clear(self, ref, x, y, rot, ignore=None):
        b = self.aabb(ref, x, y, rot)
        if not self.in_region(b):
            return False
        for (oref, ob, _) in self.occ:
            if oref == ref or oref == ignore:
                continue
            dx = max(b[0] - ob[2], ob[0] - b[2])
            dy = max(b[1] - ob[3], ob[1] - b[3])
            if max(dx, dy) < CLEARANCE:
                return False
        return True

    def put(self, ref, x, y, rot, tag=''):
        sx, sy = snap(x), snap(y)
        self.pos[ref] = (sx, sy, rot)
        self.occ.append((ref, self.aabb(ref, sx, sy, rot), tag))
        # 回写模型：后续锚点/方向按放置后的坐标计算
        self.m.comps[ref]['x'] = sx
        self.m.comps[ref]['y'] = sy
        self.m.comps[ref]['rot'] = rot
        return self.pos[ref]

    def find_near(self, ref, anchor, direction, rot, tag='', lateral_off=150.0):
        dx, dy = direction
        dims = parse_body_dims(self.m.comps[ref]['fp']) or (80, 40)
        # ① 就近网格搜索：以锚点为中心，按欧氏距离由近及远试（绕过障碍找"最近的空位"）。
        #    旧的"射线 + 横向偏移"在车道被占时只能穿到远端或横跳（实测去耦电容被甩 561mil、
        #    CC 电阻横跳 270mil）；网格化后自然贴脚绕行。
        for R in (1200.0, 2400.0):
            cands = []
            n = int(R / PIN_STEP)
            for i in range(-n, n + 1):
                for j in range(-n, n + 1):
                    px, py = i * PIN_STEP, j * PIN_STEP
                    dist = math.hypot(px, py)
                    if dist > R + 1e-9:
                        continue
                    cands.append((dist, -(px * dx + py * dy), i, j))  # 同距离优先出线方向
            cands.sort()
            for _d, _b, i, j in cands:
                x = anchor[0] + i * PIN_STEP
                y = anchor[1] + j * PIN_STEP
                if self.clear(ref, x, y, rot):
                    return self.put(ref, x, y, rot, tag)
        for k in range(1, 400):                    # 兜底：沿方向扫描到区域内
            d = 200 + k * 40
            x = anchor[0] + dx * d
            y = anchor[1] + dy * d
            if self.clear(ref, x, y, rot):
                return self.put(ref, x, y, rot, tag)
        return self.put(ref, anchor[0] + dx * 900, anchor[1] + dy * 900, rot, tag)


def bridge_split(model, comp, max_size, depth):
    """用"桥接网分裂"把大支路块拆成子组（返回子块列表）"""
    if len(comp) <= max_size or depth <= 0:
        return [sorted(comp)]
    compset = set(comp)
    candidates = []
    for net, pins in model.nets.items():
        if is_power(net):
            continue
        refs = sorted({r for r, _ in pins if r in compset})
        if 2 <= len(refs) <= max(3, len(comp) // 2 + 1) and len(refs) < len(comp):
            candidates.append((net, refs))
    best = None
    for net, seeds in candidates:
        parent = {r: r for r in comp}

        def find(x):
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        for net2, pins in model.nets.items():
            if is_power(net2) or net2 == net:
                continue
            refs = sorted({r for r, _ in pins if r in compset})
            for i in range(1, len(refs)):
                a, b = find(refs[0]), find(refs[i])
                if a != b:
                    parent[a] = b
        groups = {}
        for r in comp:
            groups.setdefault(find(r), []).append(r)
        if len(groups) < 2:
            continue
        sizes = sorted((len(v) for v in groups.values()), reverse=True)
        score = sizes[0]  # 最大块最小化
        if best is None or score < best[0]:
            best = (score, [sorted(v) for v in groups.values()])
    if best is None or len(best[1]) < 2:
        return [sorted(comp)]
    out = []
    for sub in best[1]:
        out.extend(bridge_split(model, sub, max_size, depth - 1))
    return out



def extract_chains(m, refs, chip=None):
    """串联链拓扑建模（L1 分组）
    模型：把网络当节点、2脚元件当边，串联链 = 无分叉的路径。
    返回 list: {'parts': [r1..rk]（从 head 端到 tail 端）, 'head_net', 'tail_net', 'head_anchor'}
    head = 靠芯片/锚点的一端；tail = 电源或死角端。
    """
    refs = set(refs)
    p2 = [r for r in sorted(refs) if len(m.comps[r]['pads']) == 2]

    def net_members(n):
        return [r for r, _ in m.nets.get(n, []) if r in refs]

    def has_anchor(n):
        # 全网成员里有芯片脚或多脚器件（按键/三极管等）→ 链在此终止
        return any(r in m.comps and len(m.comps[r]['pads']) != 2 for r, _ in m.nets.get(n, []))

    def is_stop(n):
        if not n or is_power(n):
            return True
        inc = net_members(n)
        if has_anchor(n):
            return True
        return len(inc) != 2

    def nets_of(r):
        return [p['net'] for p in m.comps[r]['pads'] if p['net']]

    used = set()
    chains = []
    for seed in p2:
        if seed in used:
            continue
        used.add(seed)
        chain = [seed]
        # 两端各自延伸
        for side in (0, 1):
            ns = nets_of(seed)
            cur = ns[side] if len(ns) > side else (ns[0] if ns else None)
            last = seed
            while True:
                if is_stop(cur):
                    break
                nxt = [r for r in net_members(cur) if r != last and r not in used and len(m.comps[r]['pads']) == 2]
                if len(nxt) != 1:
                    break
                nxt = nxt[0]
                used.add(nxt)
                if side == 1:
                    chain.append(nxt)
                else:
                    chain.insert(0, nxt)
                nn = nets_of(nxt)
                cur = nn[1] if nn[0] == cur else nn[0]
                last = nxt
        # 求两端网络
        def end_net(which):
            r = chain[0] if which == 0 else chain[-1]
            ns = nets_of(r)
            if len(chain) == 1:
                if not ns:
                    return []
                return [ns[0]] if which == 0 else [ns[-1]]
            nb = chain[1] if which == 0 else chain[-2]
            shared = set(ns) & set(nets_of(nb))
            return [n for n in ns if n not in shared]
        h0 = end_net(0)
        h1 = end_net(1)
        # head 端 = 非电源且（优先含芯片脚/多脚器件）
        def head_score(ns):
            best = 4
            for n in ns:
                if not n:
                    best = min(best, 3)
                    continue
                if is_power(n):
                    best = min(best, 2)      # 电源 = tail 端（优先级最低）
                    continue
                members = m.nets.get(n, [])
                if chip and any(rr == chip for rr, _ in members):
                    best = min(best, 0)      # 芯片脚 = 最优 head
                elif any(len(m.comps[r]['pads']) != 2 for r, _ in members):
                    best = min(best, 1)      # 其他锚点器件
                else:
                    best = min(best, 1)
            return best if ns else 4
        s0, s1 = head_score(h0), head_score(h1)
        if s1 < s0:
            chain.reverse()
            h0, h1 = h1, h0
            s0, s1 = s1, s0
        head_net = (h0[0] if h0 else None)
        tail_net = (h1[0] if h1 else None)
        chains.append({'parts': chain, 'head_net': head_net, 'tail_net': tail_net,
                       'head_anchor': has_anchor(head_net) if head_net else False})
    return chains


def place_chain_row(p, m, chain, anchor, direction, tag):
    """把一条串联链摆成直线（电气顺序：head→tail），锚点在链头"""
    parts = chain['parts']
    d = direction if direction != (0, 0) else (0, -1)
    cur_x, cur_y = anchor
    for i, r in enumerate(parts):
        rot = choose_rot(m, r, d)
        bb = p.aabb(r, 0, 0, rot)
        along = abs((bb[2] - bb[0]) * d[0]) + abs((bb[3] - bb[1]) * d[1])
        half = along / 2.0
        tx = cur_x + d[0] * (half + (60.0 if i == 0 else SMALL_GAP * 0.4))
        ty = cur_y + d[1] * (half + (60.0 if i == 0 else SMALL_GAP * 0.4))
        fit_shelf(p, m, r, tx, ty, 'S' if d[0] else 'N', rot, tag)
        cur_x, cur_y = p.pos[r][0], p.pos[r][1]
        cur_x += d[0] * half
        cur_y += d[1] * half


EDGE_FP_KEYS = ('SW', 'LED', 'HDR', 'CONN', 'USB', 'DIP', 'BUTTON')


def is_edge_part(m, r):
    fp = (m.comps[r]['fp'] or '')
    return any(k in fp for k in EDGE_FP_KEYS)


DEBUG_FIT = set(x for x in (__import__('os').environ.get('V04_DEBUG_FIT', '')).split(',') if x)


def fit_shelf(p, m, r, tx, ty, side, rot, tag, center=None):
    """货架放置：优先保持排线坐标(交叉轴)不变，只沿排方向错位；仍不行才纵深退让。
    center: 芯片中心；侧向错位优先朝中心收敛（避免侵入角部货架带）"""
    if p.clear(r, tx, ty, rot):
        return p.put(r, tx, ty, rot, tag)
    step = 150.0
    if side in ('S', 'N'):
        ks = [1, -1, 2, -2, 3, -3, 4, -4]
        if center is not None:
            ks.sort(key=lambda k: abs(tx + k * step - center[0]))
        cand = [(tx + k * step, ty) for k in ks]
    elif side in ('E', 'W'):
        ks = [1, -1, 2, -2, 3, -3, 4, -4]
        if center is not None:
            ks.sort(key=lambda k: abs(ty + k * step - center[1]))
        cand = [(tx, ty + k * step) for k in ks]
    else:
        cand = []
    for x, y in cand:
        if p.clear(r, x, y, rot):
            return p.put(r, x, y, rot, tag)
    d = (0, -1) if side == 'S' else (0, 1) if side == 'N' else (1, 0) if side == 'E' else (-1, 0)
    return p.find_near(r, (tx, ty), d, rot, tag)


def flush_row(p, refs, side, target=70.0):
    """货架压实：整排向内容靠拢，直到与最近内容的最小间隙≈target（查找空余位置并紧凑）"""
    if not refs:
        return 0.0
    moved = 0.0
    for _ in range(40):
        min_gap = 1e9
        for r in refs:
            b = p.aabb(r, *p.pos[r][:2], p.pos[r][2])
            for (oref, ob, otag) in p.occ:
                if oref in refs:
                    continue
                if ob[0] < b[2] and ob[2] > b[0]:
                    gap = (b[1] - ob[3]) if side == 'N' else (ob[1] - b[3])
                    if gap >= -1.0:
                        min_gap = min(min_gap, gap)
        if min_gap == 1e9 or min_gap <= target + 1:
            break
        step = min(25.0, min_gap - target)
        dy = -step if side == 'N' else step
        for r in refs:
            x, y, rot = p.pos[r]
            p.pos[r] = (x, y + dy, rot)
            for k, (oref, ob, otag) in enumerate(p.occ):
                if oref == r:
                    p.occ[k] = (oref, p.aabb(r, x, y + dy, rot), otag)
        moved += step
    return moved


def place_blocks_shelves(p, m, blk_info, chip, cx, cy, chip_minx, chip_maxx, chip_miny, chip_maxy, report):
    """翼区+货架模型：
       每个功能块拆成 inner 件（无源小件，贴芯片侧内排）与 outer 件（按键/LED 等人机件，外排对齐成行）
       同侧各块按引脚顺序分道（lane），内外排对齐到同一 lane 坐标
       网络型块（无芯片锚点）作为小组放到东南角落
    """
    out_chip_minx = chip_minx - (PAD_EXT + CLEARANCE)
    out_chip_maxx = chip_maxx + (PAD_EXT + CLEARANCE)
    out_chip_miny = chip_miny - (PAD_EXT + CLEARANCE)
    out_chip_maxy = chip_maxy + (PAD_EXT + CLEARANCE)

    # ---- 0) LED 与限流电阻配对（成对摆在 LED 行） ----
    led_partner = {}
    for b in blk_info:
        for led in [r for r in b['refs'] if 'LED' in (m.comps[r]['fp'] or '')]:
            for net in m.refnets.get(led, set()):
                if is_power(net):
                    continue
                for rr, _ in m.nets.get(net, []):
                    if rr != led and len(m.comps[rr]['pads']) == 2 and 'LED' not in (m.comps[rr]['fp'] or ''):
                        led_partner[led] = rr
    partner_refs = set(led_partner.values())

    # ---- 0.5) L1 串联链：多件链（不含 UI 件）作为刚性直线先摆，从链头锚点向外 ----
    report['l1_chains'] = []
    chain_placed_all = set()
    for b in blk_info:
        b['chains'] = extract_chains(m, b['refs'], chip=chip)
        for ch in b['chains']:
            report['l1_chains'].append({'block': b['id'], 'parts': ch['parts'],
                                        'head_net': ch['head_net'], 'tail_net': ch['tail_net']})
            parts = ch['parts']
            if len(parts) < 2 or any(is_edge_part(m, r) for r in parts):
                continue
            anchor, cdir = None, (0, -1)
            for (rr, n) in sorted(m.nets.get(ch['head_net'] or '', [])):
                if rr in p.pos:
                    anchor = m.pad_world(rr, n)
                    if rr == chip:
                        cdir = m.pin_dir_out(rr, n)
                    else:
                        cc = m.comps[rr]
                        cdir = axis_dir(anchor[0] - cc['x'], anchor[1] - cc['y'])
                    break
            if anchor is None:
                continue
            place_chain_row(p, m, ch, anchor, cdir, 'CHAIN:#%d' % b['id'])
            chain_placed_all.update(parts)

    # ---- 1) 分侧与分内外件 ----
    SIDE = {'S': [], 'N': [], 'E': [], 'W': []}
    NETB = []   # 网络型块（锚点不在芯片脚）
    for b in blk_info:
        inner = [r for r in b['refs'] if not is_edge_part(m, r) and r not in partner_refs and r not in chain_placed_all]
        outer = [r for r in b['refs'] if is_edge_part(m, r)]
        b['inner'], b['outer'] = inner, outer
        if b['on_chip']:
            SIDE[b['side']].append(b)
        else:
            NETB.append(b)

    # ---- 2) 各侧排道并放置（只放无源内排件；UI 件最后单独成排） ----
    for side in ('S', 'N', 'W', 'E'):
        bs = SIDE[side]
        if not bs:
            continue
        bs.sort(key=lambda b: b['lat'])
        # 组内沿侧向尺寸（按 110mil 边距的等距布局）
        def part_side_ext(r):
            bb = p.aabb(r, 0, 0, 0)
            return (bb[2] - bb[0]) if side in ('S', 'N') else (bb[3] - bb[1])
        lane_ws = []
        for b in bs:
            szs = [part_side_ext(r) for r in b['inner']]
            ext = sum(szs) + SMALL_GAP * max(len(szs) - 1, 0)
            lane_ws.append(max(ext, 220.0))
        total = sum(lane_ws) + GROUP_GAP * max(len(lane_ws) - 1, 0)
        center_lat = cx if side in ('S', 'N') else cy
        start = center_lat - total / 2.0
        inner_depth = 115.0
        for b, w in zip(bs, lane_ws):
            lane_c = start + w / 2.0
            inner = b['inner']
            cur = start
            for k, r in enumerate(inner):
                sz = part_side_ext(r)
                this_c = cur + sz / 2.0
                if side == 'S':
                    d = (0, -1); pos = (this_c, out_chip_miny - inner_depth)
                elif side == 'N':
                    d = (0, 1); pos = (this_c, out_chip_maxy + inner_depth)
                elif side == 'E':
                    d = (1, 0); pos = (out_chip_maxx + inner_depth, this_c)
                else:
                    d = (-1, 0); pos = (out_chip_minx - inner_depth, this_c)
                rot = choose_rot(m, r, d)
                fit_shelf(p, m, r, pos[0], pos[1], side, rot, 'SHELF-%s-in' % side, center=(cx, cy))
                cur += sz + SMALL_GAP
            start += w + GROUP_GAP
            report['blocks'].append({'id': b['id'], 'refs': b['refs'], 'side': side,
                                     'inner': inner, 'outer': b['outer'], 'lane': round(lane_c)})

    # ---- 3) 网络型块：东南角小型网格 ----
    gx, gy = chip_maxx + 300.0, chip_miny - 260.0
    net_refs = [r for b in NETB for r in sorted(b['refs'])]
    for col, r in enumerate(net_refs):
        pos = (gx + (col % 2) * 260.0, gy - (col // 2) * 230.0)
        rot = choose_rot(m, r, (0, -1))
        # 'S' 模式：保持行位不变，只沿 X 错位（避免把网格整体推南）
        fit_shelf(p, m, r, pos[0], pos[1], 'S', rot, 'NETGRP')
    for b in NETB:
        report['blocks'].append({'id': b['id'], 'refs': b['refs'], 'side': 'SE-grid',
                                 'inner': b['refs'], 'outer': []})

    # ---- 4) UI 元件最后布局：按键一排（南）、LED 一排（北），等距对齐 ----
    def num_of(ref):
        d = ''.join(ch for ch in ref if ch.isdigit())
        return int(d) if d else 999

    ui_sw = sorted([r for b in blk_info for r in b['outer'] if 'SW' in (m.comps[r]['fp'] or '')], key=num_of)
    ui_led = sorted([r for b in blk_info for r in b['outer'] if 'LED' in (m.comps[r]['fp'] or '')], key=num_of)

    if p.occ:
        # UI 排锚定"可动内容"包围盒：排除 KEEP（人因件/排针等角色件）——
        # 否则冻结件停在某侧时 UI 排会被拖到冻结件外侧；等冻结件被后续阶段
        # （排针外围化等）挪走后就会留下大空档（2026-10-17 KiCad 侧 D1/R3 实例）
        occ_ui = [bb for (_, bb, tag) in p.occ if tag != 'KEEP'] or [bb for (_, bb, _) in p.occ]
        cminx = min(bb[0] for bb in occ_ui)
        cmaxx = max(bb[2] for bb in occ_ui)
        cminy = min(bb[1] for bb in occ_ui)
        cmaxy = max(bb[3] for bb in occ_ui)
    else:
        cminx = cmaxx = cx; cminy = cmaxy = cy
    ccx = (cminx + cmaxx) / 2

    def ui_half(r):
        bb = p.aabb(r, 0, 0, 0)
        return (bb[3] - bb[1]) / 2, (bb[2] - bb[0]) / 2

    if ui_sw:
        pitch = 340.0
        # 通道按键成排；超过 4 个时把最后一个（复位类）竖放到侧面空位，避免外凸占板
        row_sw = ui_sw[:-1] if len(ui_sw) > 4 else list(ui_sw)
        extra_sw = ui_sw[-1] if len(ui_sw) > 4 else None
        n = len(row_sw)
        xs = [ccx + (i - (n - 1) / 2.0) * pitch for i in range(n)]
        y = cminy - 55.0 - max(ui_half(r)[0] for r in row_sw)
        y = math.floor(y / 25.0) * 25.0
        for i, r in enumerate(row_sw):
            fit_shelf(p, m, r, xs[i], y, 'S', 0, 'UI-SW-ROW')
        report['flush_sw'] = round(flush_row(p, row_sw, 'S'), 1)
        if extra_sw:
            placed = False
            for (ex, ey, er) in ((chip_maxx + 600, cy, 90), (chip_maxx + 600, cy + 260, 90),
                                 (chip_maxx + 600, cy - 260, 90), (chip_minx - 600, cy, 90),
                                 (chip_maxx + 600, cy + 520, 90), (chip_maxx + 600, cy - 520, 90)):
                if p.clear(extra_sw, ex, ey, er):
                    p.put(extra_sw, ex, ey, er, 'UI-SW-SIDE')
                    placed = True
                    break
            if not placed:
                fit_shelf(p, m, extra_sw, chip_maxx + 600, cy, 'E', 90, 'UI-SW-SIDE')
    if ui_led:
        pitch = 260.0
        n = len(ui_led)
        xs = [ccx + (i - (n - 1) / 2.0) * pitch for i in range(n)]
        r_half = max([ui_half(led_partner[r])[0] for r in ui_led if r in led_partner] + [60.0])
        l_half = max(ui_half(r)[0] for r in ui_led)
        y_r = math.ceil((cmaxy + 55.0 + r_half) / 25.0) * 25.0          # 电阻行
        y_l = math.ceil((y_r + r_half + 70.0 + l_half) / 25.0) * 25.0   # LED 行（在上）
        led_all = []
        for i, r in enumerate(ui_led):
            fit_shelf(p, m, r, xs[i], y_l, 'N', 0, 'UI-LED-ROW')
            led_all.append(r)
            rp = led_partner.get(r)
            if rp:
                RP = p.pos.get(r)
                rx = RP[0] if RP else xs[i]
                if p.clear(rp, rx, y_r, 0):
                    p.put(rp, rx, y_r, 0, 'UI-LED-R')
                else:
                    fit_shelf(p, m, rp, rx, y_r, 'N', 0, 'UI-LED-R')
                led_all.append(rp)
        report['flush_led'] = round(flush_row(p, led_all, 'N'), 1)
    report['ui'] = {'switches': ui_sw, 'leds': ui_led}


def main(in_path, out_path, apply_path=None, keep=()):
    data = json.load(open(in_path, encoding='utf-8'))
    m = Model(data)
    p = Placer(m)
    if os.environ.get('YOLOPCB_NOGO'):
        for box in os.environ['YOLOPCB_NOGO'].split(';'):
            box = box.strip()
            if box:
                p.nogo.append(tuple(float(v) for v in box.split(',')))
    region = None
    if os.environ.get('YOLOPCB_REGION'):
        region = tuple(float(v) for v in os.environ['YOLOPCB_REGION'].split(','))
        p.region = region
    KEEP = {r for r in keep if r in m.comps}
    for r in sorted(KEEP):                     # 冻结件：按 seed 原位预放置，参与避让、不被算法挪动
        c = m.comps[r]
        p.put(r, c['x'], c['y'], c['rot'], 'KEEP')
    report = {'blocks': [], 'keep': sorted(KEEP)}

    # ---------- 阶段1/2: 角色 ----------
    p0 = sorted(m.chips or m.comps)   # 无芯片时用全部器件当骨架
    if not p0:
        print('未找到核心芯片(pads>=6)')
        return
    chip = max(p0, key=lambda r: len(m.comps[r]['pads']))

    p1, p1_kind = [], {}
    for r in sorted(m.comps):
        c = m.comps[r]
        if r in m.chips or r in KEEP or len(c['pads']) != 2:
            continue
        nets = m.refnets.get(r, set())
        nonempty = {n for n in nets if n}
        if nonempty and all(is_power(n) for n in nonempty):
            p1.append(r)
            p1_kind[r] = 'decouple'
            continue
        for net in sorted(nets):
            if is_power(net):
                continue
            pins = m.nets.get(net, [])
            if len(pins) <= 3 and any(rr == chip for rr, _ in pins):
                # 网络上除芯片脚外只有"这一个"2脚无源件时才贴脚；
                # 若有 ≥2 个无源件（如 R7+C1、R10+D9），让它们组成支路块（从芯片脚向外生长）
                passives = sorted({rr for rr, _ in pins if rr != chip and len(m.comps[rr]['pads']) == 2})
                if len(passives) == 1 and passives[0] == r:
                    p1.append(r)
                    p1_kind[r] = 'pin'
                    break
    p1_refs = set(p1)

    # ---------- 阶段2.3: 晶振簇优先（晶振 + 负载电容，紧贴 OSC 引脚成一行） ----------
    def _is_crystal(r):
        fp = (m.comps[r]['fp'] or '').upper()
        return 'CRYSTAL' in fp or 'XTAL' in fp

    xtal_done = set()
    for xr in sorted(r for r in m.comps if _is_crystal(r) and r not in p.pos):
        osc = []      # [(net, chip_pin)] 芯片的 OSC 脚所属网络
        loads = []    # [(net, ref, pin)] 挂在这些网络上的 2 脚无源件（负载电容）
        for net in sorted(m.refnets.get(xr, set())):
            if is_power(net):
                continue
            pins = m.nets.get(net, [])
            chip_pins = [n for rr, n in pins if rr == chip]
            others = [(rr, n) for rr, n in pins
                      if rr != xr and rr != chip and rr not in p.pos and len(m.comps[rr]['pads']) == 2]
            if chip_pins:
                osc.append((net, chip_pins[0]))
            loads += [(net, rr, n) for rr, n in others]
        if len(osc) < 2:
            continue
        pin_xy = [m.pad_world(chip, n) for _net, n in osc]
        dirs = [m.pin_dir_out(chip, n) for _net, n in osc]
        d = dirs[0] if dirs[0] == dirs[1] else dirs[0]
        ax = sum(q[0] for q in pin_xy) / 2.0
        ay = sum(q[1] for q in pin_xy) / 2.0
        y_rot = 0 if abs(d[1]) == 1 else 90          # 出线竖直 -> 晶振横放（长轴沿 x）
        # 晶振落位
        spot = None
        for dist in (170, 210, 250, 300, 360, 430):
            x, y = ax + d[0] * dist, ay + d[1] * dist
            if p.clear(xr, x, y, y_rot):
                spot = p.put(xr, x, y, y_rot, 'XTAL')
                break
        if spot is None:
            spot = p.put(xr, ax + d[0] * 300, ay + d[1] * 300, y_rot, 'XTAL')
        xtal_done.add(xr)
        # 负载电容：按"该网对应的晶振脚在哪一侧"放到晶振同侧
        for net, cap_r, cap_n in loads:
            xp = []
            for pd in m.comps[xr]['pads']:
                if pd.get('net') == net:
                    px, py = rot_pt(pd['dx'], pd['dy'], spot[2])
                    xp.append((spot[0] + px, spot[1] + py))
            side = 0
            if xp:
                cxp = (xp[0][0] - spot[0]) if y_rot == 0 else (xp[0][1] - spot[1])
                side = 1 if cxp > 0 else -1
            cap_rot = 270 if abs(d[1]) == 1 else 0   # 竖直放：pin1 朝芯片侧
            if abs(d[0]) == 1:
                cap_rot = 180 if d[0] < 0 else 0
            ok = False
            for dist2 in (60, 90, 120, 150, 190, 240):
                if y_rot == 0:
                    cx2, cy2 = spot[0] + side * dist2, spot[1]
                else:
                    cx2, cy2 = spot[0], spot[1] + side * dist2
                if p.clear(cap_r, cx2, cy2, cap_rot):
                    p.put(cap_r, cx2, cy2, cap_rot, 'XTAL_CAP')
                    ok = True
                    break
            if not ok:
                p.put(cap_r, spot[0] + side * 120, spot[1], cap_rot, 'XTAL_CAP')
            xtal_done.add(cap_r)

    rest = [r for r in m.comps if r not in m.chips and r not in p1_refs and r not in KEEP
            and r not in xtal_done]
    seen, blocks = set(), []
    for r in sorted(rest):
        if r in seen:
            continue
        stack, comp = [r], []
        seen.add(r)
        while stack:
            cur = stack.pop()
            comp.append(cur)
            for nb in sorted(m.adj.get(cur, ())):
                if nb in rest and nb not in seen:
                    seen.add(nb)
                    stack.append(nb)
        blocks.extend(bridge_split(m, comp, SUBBLOCK_MAX, SPLIT_DEPTH))

    # ---------- 阶段3: 摆放 ----------
    cx, cy = m.comps[chip]['x'], m.comps[chip]['y']
    if chip not in p.pos:
        p.put(chip, cx, cy, m.comps[chip]['rot'], 'P0')

    # P1 贴脚（去耦电容一对一分配电源脚）
    decouple_taken = set()
    for r in sorted(p1):
        nets = m.refnets.get(r, set())
        kind = p1_kind.get(r)
        anchor_pin = None
        for net in sorted(nets):
            if is_power(net):
                continue
            pins = m.nets.get(net, [])
            if any(rr == chip for rr, _ in pins):
                for rr, n in pins:
                    if rr == chip:
                        anchor_pin = n
                break
        if kind == 'decouple' or anchor_pin is None:
            supply = None
            for net in sorted(nets):
                if is_power(net) and net.upper() not in ('GND', 'VSS', 'VEE'):
                    supply = net
            cur = m.comps[r]
            # 候选锚脚：电源网上的 芯片脚 / 已放置或冻结的供电件脚 / 其它件脚（用 seed 位置）
            # 候选锚：① 芯片在该电源网上的电源脚（首选）② 供电件（非 2 脚无源件）的脚 ③ 兜底 GND 芯片脚
            cands = []
            for rr, n in sorted(m.nets.get(supply, []) or []):
                if rr == r or rr not in m.comps:
                    continue
                if rr == chip:
                    cands.append((0, rr, n))
                elif len(m.comps[rr]['pads']) >= 3:
                    cands.append((1, rr, n))
            if not cands:
                for rr, n in sorted(m.nets.get('GND', [])):
                    if rr == chip:
                        cands.append((0, rr, n))

            def _score(c):
                tier, rr, n = c
                pin = m.pad_world(rr, n)
                dist = math.hypot(pin[0] - cur['x'], pin[1] - cur['y'])
                return (tier, 0 if (rr, n) not in decouple_taken else 1, dist)

            cands.sort(key=_score)
            _tier, rr, n = cands[0]
            decouple_taken.add((rr, n))
            pin = m.pad_world(rr, n)
            if rr == chip:
                d = m.pin_dir_out(rr, n)
            else:
                cc = m.comps[rr]
                d = axis_dir(pin[0] - cc['x'], pin[1] - cc['y'])
            p.find_near(r, pin, d, choose_rot(m, r, d), 'P1:' + kind, lateral_off=70.0)
        else:
            pin = m.pad_world(chip, anchor_pin)
            d = m.pin_dir_out(chip, anchor_pin)
            p.find_near(r, pin, d, choose_rot(m, r, d), 'P1:' + kind + ':' + anchor_pin)

    # 同类支路签名（供分组参考）
    def block_sig(comp):
        return tuple(sorted('SW' if len(m.comps[r]['pads']) >= 4 else 'P2' for r in comp))

    # 芯片包围盒与侧向判定
    chip_pads = m.comps[chip]['pads']
    chip_minx = min(q['dx'] for q in chip_pads) + cx
    chip_maxx = max(q['dx'] for q in chip_pads) + cx
    chip_miny = min(q['dy'] for q in chip_pads) + cy
    chip_maxy = max(q['dy'] for q in chip_pads) + cy

    def side_of(d):
        if d == (0, -1):
            return 'S'
        if d == (0, 1):
            return 'N'
        if d == (1, 0):
            return 'E'
        return 'W'

    # 支路子块：分侧 → 内排(无源件贴芯片) / 外排(按键/LED 人机件) → 货架对齐
    blk_info = []
    for bi, comp in enumerate(sorted(blocks, key=lambda c: (-len(c), c[0]))):
        anchor, adir, best_pri = None, (0, -1), 9
        for r in comp:
            for net in sorted(m.refnets.get(r, set())):
                if is_power(net):
                    continue
                for (rr, n) in sorted(m.nets.get(net, [])):
                    if rr == chip and rr in p.pos:
                        pin = m.pad_world(rr, n)
                        d = m.pin_dir_out(rr, n)
                        pri = 0
                    elif rr in p.pos:
                        pin = m.pad_world(rr, n)
                        cc = m.comps[rr]
                        d = axis_dir(pin[0] - cc['x'], pin[1] - cc['y'])
                        pri = 1
                    else:
                        continue
                    if pri < best_pri:
                        best_pri, anchor, adir = pri, pin, d
            if best_pri == 0:
                break
        on_chip = best_pri == 0 and anchor is not None
        if on_chip:
            side = side_of(adir)
            lat = anchor[0] if side in ('S', 'N') else anchor[1]
        else:
            side, lat = None, 0.0
        blk_info.append({'id': bi, 'refs': comp, 'anchor': anchor, 'dir': adir,
                         'on_chip': on_chip, 'side': side, 'lat': lat, 'sig': block_sig(comp)})

    place_blocks_shelves(p, m, blk_info, chip, cx, cy,
                         chip_minx, chip_maxx, chip_miny, chip_maxy, report)

    # 漏网检查
    for r in sorted(m.comps):
        if r not in p.pos:
            p.find_near(r, (cx, cy), (0, -1), 0, 'leftover')

    # ---------- 阶段3.5: 推回允许区域 ----------
    if p.region:
        rx0, ry0, rx1, ry1 = p.region
        for _ in range(40):
            moved_any = False
            for r, (x, y, rot) in list(p.pos.items()):
                if r in KEEP:
                    continue
                b = p.aabb(r, x, y, rot)
                nx, ny = x, y
                for (nx0, ny0, nx1, ny1) in p.nogo:
                    if min(b[2], nx1) - max(b[0], nx0) > 0 and min(b[3], ny1) - max(b[1], ny0) > 0:
                        # 朝最近的通道中心线外推
                        cx_n = (nx0 + nx1) / 2
                        push = (b[0] - nx1) if abs(b[2] - nx0) < abs(b[0] - nx1) else (b[2] - nx0) * -1
                        if abs(nx - cx_n) < 1e-9:
                            push = -(b[2] - nx0)
                        nx += push if (b[0] + b[2]) / 2 > cx_n else -(nx0 - b[2])
                        b = p.aabb(r, snap(nx), snap(ny), rot)
                if b[0] < rx0:
                    nx += rx0 - b[0]
                if b[2] > rx1:
                    nx -= b[2] - rx1
                if b[1] < ry0:
                    ny += ry0 - b[1]
                if b[3] > ry1:
                    ny -= b[3] - ry1
                if nx != x or ny != y:
                    p.pos[r] = (snap(nx), snap(ny), rot)
                    for k, (oref, ob, tag) in enumerate(p.occ):
                        if oref == r:
                            p.occ[k] = (oref, p.aabb(r, snap(nx), snap(ny), rot), tag)
                    moved_any = True
            if not moved_any:
                break

    # ---------- 阶段4: 合法化 ----------
    fixed = 0
    for _ in range(8):
        moved = False
        items = list(p.pos.items())
        for i in range(len(items)):
            r1, (x1, y1, rot1) = items[i]
            if r1 in KEEP:
                continue
            b1 = p.aabb(r1, x1, y1, rot1)
            for j in range(len(items)):
                if i == j:
                    continue
                r2, (x2, y2, rot2) = items[j]
                b2 = p.aabb(r2, x2, y2, rot2)
                dx = max(b1[0] - b2[2], b2[0] - b1[2])
                dy = max(b1[1] - b2[3], b2[1] - b1[3])
                sep = max(dx, dy)
                if sep < CLEARANCE:
                    need = CLEARANCE - sep
                    if abs(dx) >= abs(dy):
                        nx, ny = x1 + (need + 5) * (1 if x1 >= x2 else -1), y1
                    else:
                        nx, ny = x1, y1 + (need + 5) * (1 if y1 >= y2 else -1)
                    p.pos[r1] = (snap(nx), snap(ny), rot1)
                    for k, (oref, ob, tag) in enumerate(p.occ):
                        if oref == r1:
                            p.occ[k] = (oref, p.aabb(r1, snap(nx), snap(ny), rot1), tag)
                    b1 = p.aabb(r1, snap(nx), snap(ny), rot1)
                    moved = True
                    fixed += 1
        if not moved:
            break

    # ---------- 输出 ----------
    moves = {r: {'x': v[0], 'y': v[1], 'rot': v[2]} for r, v in p.pos.items()}
    xs = [v[0] for v in p.pos.values()]
    ys = [v[1] for v in p.pos.values()]
    report['trace'] = [[ref, tag, p.pos[ref][0], p.pos[ref][1]] for (ref, box, tag) in p.occ]
    report.update({
        'chip': chip,
        'P1': {r: p1_kind[r] for r in sorted(p1_refs)},
        'placements': moves,
        'legalized_moves': fixed,
        'bbox': [round(min(xs)), round(min(ys)), round(max(xs)), round(max(ys))],
        'counts': {'total': len(m.comps), 'placed': len(p.pos),
                   'P1': len(p1_refs), 'blocks': len(blocks)},
    })
    json.dump(report, open(out_path, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)

    print('=== engine_v04 ===')
    print(' 核心:', chip)
    print(' P1 贴脚:', [(r, p1_kind[r]) for r in sorted(p1_refs)])
    print(' 功能子块:')
    for b in report['blocks']:
        print('   #%d' % b['id'], b['refs'], b.get('side'), 'inner', b.get('inner'), 'outer', b.get('outer'))
    print(' L1 串联链（自底向上第一层分组）:')
    for c in report.get('l1_chains', []):
        flag = ' [含UI件→随UI行]' if any(('LED' in (m.comps[x]['fp'] or '')) or ('SW' in (m.comps[x]['fp'] or '')) for x in c['parts']) else ''
        arrow = ' → '.join(c['parts'])
        print('   块#%d: %s  (head=%s, tail=%s)%s' % (c['block'], arrow, c['head_net'], c['tail_net'], flag))
    print(' 合法化移动:', fixed, '放置:', len(p.pos), '/', len(m.comps), 'bbox', report['bbox'])

    if apply_path:
        js = ["const MOVES = %s;" % json.dumps(moves, ensure_ascii=False)]
        js.append("const log = [];")
        js.append("await eda.dmt_EditorControl.openDocument('33bad2084ddedd9a');")
        js.append("await new Promise(r => setTimeout(r, 1000));")
        js.append("const comps = await eda.pcb_PrimitiveComponent.getAll();")
        js.append("const byRef = {}; for (const c of comps) byRef[c.designator] = c;")
        js.append("let n = 0;")
        js.append("for (const ref in MOVES) { const c = byRef[ref]; if (!c) { log.push(ref + ' not found'); continue; }")
        js.append("  try { await eda.pcb_PrimitiveComponent.modify(c.primitiveId, { x: MOVES[ref].x, y: MOVES[ref].y, rotation: MOVES[ref].rot }); n++; } catch(e) { log.push(ref + ' ERR ' + e.message); } }")
        js.append("log.push('placed ' + n);")
        js.append("await eda.pcb_Document.save('33bad2084ddedd9a');")
        js.append("return log;")
        open(apply_path, 'w', encoding='utf-8').write('\n'.join(js))
        print(' apply js ->', apply_path)


if __name__ == '__main__':
    args = sys.argv[1:]
    _in = args[0]
    _out = args[1]
    _apply = None
    if '--apply' in args:
        _apply = args[args.index('--apply') + 1]
    _keep = ()
    if '--keep' in args:
        _keep = tuple(x.strip() for x in args[args.index('--keep') + 1].split(',') if x.strip())
    elif os.environ.get('YOLOPCB_KEEP'):
        _keep = tuple(x.strip() for x in os.environ['YOLOPCB_KEEP'].split(',') if x.strip())
    main(_in, _out, _apply, _keep)
