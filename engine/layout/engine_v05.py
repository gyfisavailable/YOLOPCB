#!/usr/bin/env python3
# =============================================================================
# engine_v05.py —— 三层区域化布局引擎（2026-09，用户定稿架构）
# =============================================================================
# 用户定稿的 v05 布局思路：
#   L1 区内布局：每区独立布局（复用 v04 原子算法：Model/Placer/rot/choose_rot/
#      find_near/fit_shelf）。区内有锚件（pads>=3）时小件贴锚脚（锚点挖掘，
#      替代旧版 SE-grid 兜底）；无锚区顺排。排完打包成刚体（bbox + 局部坐标）。
#   L2 区域布局：非交互区按"与 CORE 的锚点方向"分侧（N/S/E/W）、同侧沿边成排、
#      区域级整体移动；交互区不参与。各侧先预留 L3 边带（先定边带再排中心，
#      解决旧版"L2/L3 互相卡位"）。
#   L3 交互区：LED/按键/TypeC/排针（zones.json 的 UI_ 前缀区）贴到 L2 结果边缘，
#      按 side（zones.json 属性 / ui_pos.json 位置提示 / 信号质心）选边并沿边排布。
#
# 用法:
#   python3 engine_v05.py <seed.json> <out.json> --apply <apply.js>
#       [--zones zones.json] [--ui ui_pos.json] [--keep REF,...]
# 输入:
#   zones.json: {"ZONE": ["R1",...], ..., "UI_XXX": ["J1",...]} 或
#               {"ZONE": {"refs": [...], "side": "n|s|w|e"}}；UI_ 前缀 = 交互区
#   ui_pos.json: {"J1": {"x":..,"y":..,"rot":..}, ...} 交互区位置/朝向提示
# 输出: out.json（报告 + placements）、apply.js（EDA 应用）
# =============================================================================
import json
import math
import os
import re
import sys
from itertools import permutations, product

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import engine_v04 as V4  # noqa: E402

# ---------------- 参数 ----------------
CLEARANCE = 45.0        # 器件/区域间最小间隙
SMALL_GAP = 110.0       # 区内小件间距
ZONE_GAP = 150.0        # 区域间间距
UI_EDGE_GAP = 60.0      # 交互件与内容边缘的间隙（紧凑）
UI_UI_GAP = 100.0       # 交互件之间沿边间距（紧凑）
GAP_PAD = 60.0          # 区内排布：焊盘边缘最小间距（紧凑）
GRID = 5.0
PAD_EXT = 28.0


# KiCad 封装名形如 "Button_Switch_SMD:SW_SPST_..."，库名在前，
# 原来的 ^SW_ 锚点永远不命中；改为"开头或冒号之后"匹配。
UI_FP_RE = re.compile(r'(?:^|:)(?:SW[-_]|HDR|LED)|USB[-_]?C|TYPE[-_]?C', re.I)


def is_interactive(m, ref):
    """识别交互件/连接件（按键、排针、LED、Type-C、安装孔等）。

    优先按位号前缀（与 place_headers、裁剪板框用的是同一套约定），再退回封装名。
    只看封装名在 KiCad 下会漏：官方库的排针叫 Connector_PinHeader_2.54mm:PinHeader_1x06…
    既不以 HDR 开头也不含 USB-C，于是排针被当成普通器件塞进功能区里。
    """
    if str(ref).upper().startswith(V4.EDGE_PREFIX):
        return True
    return bool(UI_FP_RE.search(str(m.comps[ref].get('fp') or '')))


def raw_bbox(m, ref, x=0.0, y=0.0, rot=0):
    """紧凑排布用的 bbox：courtyard 优先（封装自带的占位边界），无 courtyard 时按焊盘。"""
    c = m.comps[ref]
    xs, ys = [], []
    for p in c['pads']:
        px, py = V4.rot_pt(p['dx'], p['dy'], rot)
        hx, hy = float(p.get('hx') or 15.0), float(p.get('hy') or 15.0)
        if int(round(rot / 90.0)) % 2 == 1:
            hx, hy = hy, hx
        xs += [x + px - hx, x + px + hx]
        ys += [y + py - hy, y + py + hy]
    crt = c.get('crt')
    if crt:
        for (lx, ly) in ((crt[0], crt[1]), (crt[2], crt[1]), (crt[2], crt[3]), (crt[0], crt[3])):
            rx, ry = V4.rot_pt(lx, ly, rot)
            xs.append(x + rx); ys.append(y + ry)
    crt = c.get('crt')
    if crt:
        for (lx, ly) in ((crt[0], crt[1]), (crt[2], crt[1]), (crt[2], crt[3]), (crt[0], crt[3])):
            rx, ry = V4.rot_pt(lx, ly, rot)
            xs.append(x + rx); ys.append(y + ry)
    if not xs:
        return (0.0, 0.0, 0.0, 0.0)
    return (min(xs), min(ys), max(xs), max(ys))


BLOCK_GAP = 120.0   # 组块之间的间距（mil）


def layout_zone_blocks(m, reg, report, orig_xy=None):
    """组块布局：每个 group 先各自成簇，再按 row/grid 拼成一块。

    拼好的整块只保留一个 origin，之后 L2 决定它站哪边、L3 把它贴到边带、
    compact 拉它向中心——全部是对整块做刚体移动，按键之间的相对排布不会被打散。
    """
    subs = []
    for index, group in enumerate(reg.groups):
        if not group:
            continue
        sub = Region('%s#%d' % (reg.id, index + 1), group, ui=reg.ui, side=reg.side)
        layout_zone_l1(m, sub, report, orig_xy)
        if sub.pos:
            subs.append(sub)
    if not subs:
        reg.compute_bbox(m)
        return
    count = len(subs)
    layout = reg.layout if reg.layout in ('row', 'grid') else 'row'
    cols = int(reg.cols) if reg.cols else int(math.ceil(math.sqrt(count)))
    if layout == 'row':
        cols = count
    cols = max(1, min(cols, count))
    rows = int(math.ceil(count / float(cols)))

    # 对齐基准是"每组的主力件"（按键/LED 本身），不是整块的外框：
    # 外框会被每组配件的大小带偏，导致按键排出来参差不齐。
    # 主力件在各自子簇里恒在 (0,0)，所以它的世界坐标就是格心。
    left = max(-sub.bbox[0] for sub in subs)
    right = max(sub.bbox[2] for sub in subs)
    up = max(-sub.bbox[1] for sub in subs)
    down = max(sub.bbox[3] for sub in subs)
    # 取 10mil 的整数倍：偶数格时格心落在 (i-2.5)*pitch 上，只有 pitch 是 10 的倍数
    # 才能保证每个格心都落在 5mil 栅格上，否则间距会在 690/700 之间交替（肉眼可见）。
    def grid10(v):
        return math.ceil(v / 10.0) * 10.0

    pitch_x = grid10(max(reg.pitch or 0.0, left + right + BLOCK_GAP))
    pitch_y = grid10(max(reg.pitch or 0.0, up + down + BLOCK_GAP))

    for index, sub in enumerate(subs):
        row, col = divmod(index, cols)
        in_row = min(cols, count - row * cols)
        cx = (col - (in_row - 1) / 2.0) * pitch_x      # 每行按实际列数居中
        cy = (row - (rows - 1) / 2.0) * pitch_y
        for ref, (x, y, rot) in sub.pos.items():
            reg.pos[ref] = (x + cx, y + cy, rot)
    reg.compute_bbox(m)
    report.setdefault('blocks', []).append(
        {'zone': reg.id, 'layout': layout, 'cols': cols, 'rows': rows,
         'ids': [s.id for s in subs], 'pitch': [round(pitch_x), round(pitch_y)],
         'anchors': {sub.id: [round(v) for v in sub.pos.get(
             next((r for r, p in sub.pos.items() if abs(p[0]) < 1e-6 and abs(p[1]) < 1e-6),
                  sub.refs[0]), (0, 0, 0))[:2]] for sub in subs}})


def snap(v):
    return round(v / GRID) * GRID


def local_pad_axis(m, ref):
    """pin1→最远脚 的本地帧方向（frame 无关的朝向拟合用；EasyEDA 排针沿 +x，KiCad 官方库沿 +y）"""
    pads = m.comps[ref]['pads']
    if len(pads) < 2:
        return None
    p1 = next((q for q in pads if str(q.get('n')) == '1'), pads[0])
    pn = max(pads, key=lambda q: (q['dx'] - p1['dx']) ** 2 + (q['dy'] - p1['dy']) ** 2)
    vx, vy = pn['dx'] - p1['dx'], pn['dy'] - p1['dy']
    return (vx, vy) if (vx or vy) else None


def align_rot_to_dir(m, ref, d):
    """选 rot 使 器件 pin1→pinN 轴对齐方向 d（frame 无关）；无轴时退化 V4.choose_rot"""
    ax = local_pad_axis(m, ref)
    if not ax:
        return V4.choose_rot(m, ref, d)
    best, bestd = 0, None
    for r in (0, 90, 180, 270):
        wx, wy = V4.rot_pt(ax[0], ax[1], r)
        dd = wx * d[0] + wy * d[1]
        if bestd is None or dd > bestd + 1e-9:
            best, bestd = r, dd
    return best


def pad_world_of(m, ref, x, y, rot, n):
    """按给定器件位置/旋转，算焊盘世界坐标"""
    c = m.comps[ref]
    for p in c['pads']:
        if p['n'] == n:
            px, py = V4.rot_pt(p['dx'], p['dy'], rot)
            return (x + px, y + py)
    return None


def dir_of_pin(m, ref, x, y, rot, n):
    """引脚相对器件中心的方向（朝外）"""
    pin = pad_world_of(m, ref, x, y, rot, n)
    if pin is None:
        return (0, -1)
    return V4.axis_dir(pin[0] - x, pin[1] - y)


class Region:
    """区域：一组器件的集合 + 局部布局结果（刚体）"""

    def __init__(self, rid, refs, ui=False, side=None, order=None,
                 groups=None, layout=None, cols=None, pitch=None):
        self.id = rid
        self.refs = list(refs)
        self.ui = ui
        self.side = side          # 强制侧（zones.json）
        self.order = order        # 同一边上的排列次序（zones.json 的 groups 顺序）
        # 组块布局：groups 里每个 group 先各自成簇，再按 layout（row/grid）拼成一块，
        # 拼好的整块作为一个刚体参与 L2/L3。
        self.groups = [list(g) for g in (groups or [])]
        self.layout = (layout or 'row').lower()
        self.cols = cols
        self.pitch = pitch        # 组块中心距（mil，zones.json 可指定）
        self.pos = {}             # ref -> (x, y, rot) 局部坐标
        self.bbox = (0, 0, 0, 0)
        self.origin = [0.0, 0.0]
        self.anchor_side = None   # L2 分侧结果

    def add(self, ref, x, y, rot):
        self.pos[ref] = (x, y, rot)

    def compute_bbox(self, m):
        xs, ys = [], []
        pl = V4.Placer(m)
        for r, (x, y, rot) in self.pos.items():
            b = pl.aabb(r, x, y, rot)
            xs += [b[0], b[2]]
            ys += [b[1], b[3]]
        self.bbox = (min(xs), min(ys), max(xs), max(ys)) if xs else (0, 0, 0, 0)

    @property
    def width(self):
        return self.bbox[2] - self.bbox[0]

    @property
    def height(self):
        return self.bbox[3] - self.bbox[1]

    def world_pos(self, ref):
        x, y, rot = self.pos[ref]
        return (x + self.origin[0], y + self.origin[1], rot)

    def world_bbox(self):
        b = self.bbox
        ox, oy = self.origin
        return (b[0] + ox, b[1] + oy, b[2] + ox, b[3] + oy)


# ------------------------------------------------------------------ 分区
def load_zones(zones_path, m):
    """读 zones.json -> [Region]；UI_ 前缀 = 交互区。

    支持三层写法：
      {"MCU": ["U1", "C2"]}                                  普通区
      {"UI_USB": {"refs": ["J1", "R1", "R2"], "side": "S"}}  带强制侧
      {"UI_KEYS": {"groups": [["SW1","R5"], ["SW2","R6"]]}}  组内成对、组间成排

    groups 的语义是"先各自成小簇，再沿同一条边等距排开"：每个 group 会被拆成
    同边的兄弟区（id 形如 UI_KEYS#1），由 L1 各自把按键和它的 R/C 摆成一簇，
    再由 L3 按 order 依次贴边。这样按键、LED 既自身成组，又整体排得整齐。
    """
    if not zones_path or not os.path.exists(zones_path):
        return None
    raw = json.load(open(zones_path, encoding='utf-8'))
    regions = []
    used = set()
    for name in raw:
        v = raw[name]
        groups = []
        if isinstance(v, dict):
            refs = v.get('refs') or []
            side = (v.get('side') or '').lower() or None
            groups = v.get('groups') or []
        else:
            refs, side = list(v), None
        ui = name.upper().startswith('UI')
        if groups:
            blocks = []
            for group in groups:
                members = [r for r in group if r in m.comps and r not in used]
                if members:
                    used.update(members)
                    blocks.append(members)
            tail = [r for r in refs if r in m.comps and r not in used]
            if tail:
                used.update(tail)
                blocks.append(tail)
            if not blocks:
                continue
            entry = v if isinstance(v, dict) else {}
            cols = entry.get('cols')
            matrix = entry.get('matrix')
            if isinstance(matrix, (list, tuple)) and len(matrix) == 2:
                rows, cols = int(matrix[0]), int(matrix[1])
                entry = dict(entry, rows=rows)
            mode = entry.get('layout') or ('grid' if cols else 'row')
            regions.append(Region(name, [r for group in blocks for r in group],
                                  ui=ui, side=side, groups=blocks,
                                  layout=mode, cols=cols,
                                  pitch=(float(entry['pitch']) if entry.get('pitch') else None)))
            print('  [zones] %s：%d 组按 %s 拼成一块（整块参与 L2/L3）'
                  % (name, len(blocks), 'grid %s 列' % cols if mode == 'grid' else 'row'))
            continue
        refs = [r for r in refs if r in m.comps and r not in used]
        if not refs:
            continue
        used.update(refs)
        regions.append(Region(name, refs, ui=ui, side=side))
    # 兜底：zones.json 未覆盖的器件，按非电源连接就近并入已有区
    rest = [r for r in m.comps if r not in used]
    if rest:
        for r in rest:
            target = None
            for net in sorted(m.refnets.get(r, set())):
                if V4.is_power(net):
                    continue
                for (rr, _) in m.nets.get(net, []):
                    for reg in regions:
                        if rr in reg.refs:
                            target = reg
                            break
                    if target:
                        break
                if target:
                    break
            if target is None:
                target = Region('MISC', [], ui=False)
                regions.append(target)
            target.refs.append(r)
        print('  [zones] 兜底并入: %d 件' % len(rest))
    return regions


# ------------------------------------------------------------------ L1
def pick_main(m, reg):
    """区内主要器件（唯一骨架）：交互区优先交互件；否则焊盘数最多 > 焊盘面积 > ref 序"""
    refs = list(reg.refs)
    if not refs:
        return None
    if reg.ui:
        uis = [r for r in refs if is_interactive(m, r)]
        if uis:
            return sorted(uis, key=lambda r: (-len(m.comps[r]['pads']), r))[0]

    def key(r):
        b = raw_bbox(m, r)
        area = (b[2] - b[0]) * (b[3] - b[1])
        return (-len(m.comps[r]['pads']), -area, r)
    return sorted(refs, key=key)[0]


def place_group_near_pin(p, m, refs, pin, d, radial=False):
    """成对贴身：同锚点多件紧凑贴在引脚外侧。
    radial=False：组沿"与出线方向垂直"并排（贴边一排，适合连接器等非芯片锚）；
    radial=True（2026-10-19 用户方针·密脚 MCU 通用）：组沿出线方向**径向串列**——
    每件长轴与其引脚指向一致（垂直芯片边），只占自己那一列，不横跨整排引脚。"""
    if radial:
        rots = {r: V4.choose_rot(m, r, d) for r in refs}
        abbs = {r: p.aabb(r, 0, 0, rots[r]) for r in refs}
        refs = sorted(refs)
        for push in range(6):
            off = 60.0 + 45.0 * push
            targets = []
            for r in refs:
                b = abbs[r]
                ext = (b[2] - b[0]) if d[0] != 0 else (b[3] - b[1])   # 沿 d 的自身长度
                cx = pin[0] + d[0] * off
                cy = pin[1] + d[1] * off
                targets.append((r, snap(cx), snap(cy)))
                off += ext + CLEARANCE
            if all(p.clear(r, x, y, rots[r]) for (r, x, y) in targets):
                for (r, x, y) in targets:
                    p.put(r, x, y, rots[r], 'L1-radial')
                return True
        return False
    vx, vy = -d[1], d[0]          # 与出线方向垂直
    rots = {r: V4.choose_rot(m, r, d) for r in refs}
    abbs = {r: p.aabb(r, 0, 0, rots[r]) for r in refs}

    def ext_v(r):
        b = abbs[r]
        return (b[3] - b[1]) if vx != 0 else (b[2] - b[0])

    refs = sorted(refs)
    for push in range(5):
        total = sum(ext_v(r) for r in refs) + CLEARANCE * (len(refs) - 1)
        cur = -total / 2.0
        targets = []
        for r in refs:
            cv = cur + ext_v(r) / 2.0
            cur += ext_v(r) + CLEARANCE
            cx = pin[0] + d[0] * (90.0 + 30.0 * push) + vx * cv
            cy = pin[1] + d[1] * (90.0 + 30.0 * push) + vy * cv
            targets.append((r, snap(cx), snap(cy)))
        if all(p.clear(r, x, y, rots[r]) for (r, x, y) in targets):
            for (r, x, y) in targets:
                p.put(r, x, y, rots[r], 'L1-pair')
            return True
    return False


def layout_zone_l1(m, reg, report, orig_xy=None):
    """L1 区内布局：唯一主要器件（骨架）居中，其余围绕（贴脚优先、无连接环绕）
    orig_xy：器件原始绝对坐标（main 开头快照），用于电源件"就近锚定"的意向位置"""
    if reg.groups and len(reg.groups) > 1:
        return layout_zone_blocks(m, reg, report, orig_xy)
    refs = list(reg.refs)
    if not refs:
        reg.compute_bbox(m)
        return
    p = V4.Placer(m)
    main_ref = pick_main(m, reg)
    p.put(main_ref, 0, 0, 0, 'L1-MAIN')

    others = [r for r in refs if r != main_ref]

    def conn_pri(r):
        best = 9
        for net in sorted(m.refnets.get(r, set())):
            for (rr, pn) in sorted(m.nets.get(net, [])):
                if rr in p.pos and rr != r:
                    best = min(best, 0 if not V4.is_power(net) else 1)
        return best

    others.sort(key=lambda r: (conn_pri(r), r))

    # ---- 0) 晶振簇优先（对齐 v04 阶段 2.3，frame 无关）：
    #      晶振贴 OSC 引脚外侧（长轴沿"分列轴"、pin1 朝其网对应的 OSC 脚外推方向）；
    #      负载电容按所连 OSC 网分列晶振两侧（成 C1-Y1-C2 一行）
    cluster_done = set()
    xtal = next((r for r in others if re.search(r'CRYSTAL|XTAL', str(m.comps[r].get('fp') or ''), re.I)), None)
    if xtal:
        osc, loads = [], []
        for net in sorted(m.refnets.get(xtal, set())):
            if V4.is_power(net):
                continue
            pins = m.nets.get(net, [])
            chip_pins = [pn for rr, pn in pins if rr == main_ref]
            if chip_pins:
                osc.append((net, chip_pins[0]))
            for rr, pn in pins:
                if rr != xtal and rr != main_ref and rr in set(others) \
                        and len(m.comps[rr]['pads']) == 2:
                    loads.append((net, rr, pn))
        if len(osc) >= 2:
            mx, my, mrot = p.pos[main_ref]
            pin_xy = [pad_world_of(m, main_ref, mx, my, mrot, pn) for _n, pn in osc]
            dirs = [dir_of_pin(m, main_ref, mx, my, mrot, pn) for _n, pn in osc]
            d = dirs[0]
            ax0 = sum(q[0] for q in pin_xy) / 2.0
            ay0 = sum(q[1] for q in pin_xy) / 2.0
            flank = (-d[1], d[0])
            net1 = None
            for pd in m.comps[xtal]['pads']:
                if str(pd.get('n')) == '1':
                    net1 = pd.get('net')
            want = flank
            for net, pn in osc:
                if net == net1:
                    q = pad_world_of(m, main_ref, mx, my, mrot, pn)
                    if (q[0] - ax0) * flank[0] + (q[1] - ay0) * flank[1] < 0:
                        want = (-flank[0], -flank[1])
            x_rot = align_rot_to_dir(m, xtal, (-want[0], -want[1]))
            # 负载电容：放在"晶振脚 ↔ 芯片 OSC 脚"的连线上（用户偏好：不在晶振侧面），
            # 取向与连线垂直、GND 焊盘（pad2）朝簇外侧（用户偏好）；
            # 两电容各自的 t 用组合搜索（垂直取向的电容盒 y 向易叠，需沿连线错开 ≥~101mil）；
            # 全部按 CLEARANCE 严格满足（松弛会被全局 legalize 每轮推 → 与锚定摆动共振、settle 不收敛）
            cap_list, seen_caps = [], set()
            for net, cap_ref, _pn in loads:
                if cap_ref in cluster_done or cap_ref in seen_caps:
                    continue
                seen_caps.add(cap_ref)
                cap_list.append((cap_ref, net))

            def _sep(b, ob):
                return max(max(b[0] - ob[2], ob[0] - b[2]), max(b[1] - ob[3], ob[1] - b[3]))

            # ① 对称方案（用户偏好）：两个负载电容同 x、关于"两条连线中位线"镜像、GND 背向朝外。
            #    垂直取向电容对需 Δy≥166mil（盒高121+CLEARANCE45）→ SYM_HALF=85mil；
            #    x 带由 晶振盒/芯片盒 各留 (28+45) 夹出；通道不够宽则自动外推晶振（同距离档表）
            sym_done = False
            SYM_HALF = 85.0
            if abs(d[0]) == 1 and len(cap_list) == 2:
                for dist in (170, 230, 290, 350, 410, 470, 530, 590):
                    cx, cy = ax0 + d[0] * dist, ay0 + d[1] * dist
                    xb = p.aabb(xtal, cx, cy, x_rot)
                    if any(_sep(xb, ob) < CLEARANCE for (_r, ob, _t) in p.occ):
                        continue
                    mb = p.aabb(main_ref, mx, my, mrot)
                    if d[0] < 0:
                        lo, hi = xb[2] + CLEARANCE + 28.0, mb[0] - CLEARANCE - 28.0
                    else:
                        lo, hi = mb[2] + CLEARANCE + 28.0, xb[0] - CLEARANCE - 28.0
                    if hi - lo < 0:
                        continue
                    xs = snap((lo + hi) / 2.0)
                    seg_ys = []
                    for _net, _pn in osc:
                        _qq = None
                        for pd in m.comps[xtal]['pads']:
                            if pd.get('net') == _net:
                                px, py = V4.rot_pt(pd['dx'], pd['dy'], x_rot)
                                _qq = (cx + px, cy + py)
                        _pp = pad_world_of(m, main_ref, mx, my, mrot, _pn)
                        if _qq is not None and _pp is not None and abs(_pp[0] - _qq[0]) > 1e-9:
                            _f = (xs - _qq[0]) / (_pp[0] - _qq[0])
                            seg_ys.append(_qq[1] + (_pp[1] - _qq[1]) * _f)
                    if len(seg_ys) < 2:
                        continue
                    ym = sum(seg_ys) / len(seg_ys)
                    trials, ok = [], True
                    for cap_ref, net in cap_list:
                        q = None
                        for pd in m.comps[xtal]['pads']:
                            if pd.get('net') == net:
                                px, py = V4.rot_pt(pd['dx'], pd['dy'], x_rot)
                                q = (cx + px, cy + py)
                        if q is None:
                            ok = False
                            break
                        sgn = 1.0 if (q[0] - cx) * flank[0] + (q[1] - cy) * flank[1] >= 0 else -1.0
                        c_rot = align_rot_to_dir(m, cap_ref, (flank[0] * sgn, flank[1] * sgn))
                        tx, ty = snap(xs), snap(ym - sgn * SYM_HALF)
                        cb = p.aabb(cap_ref, tx, ty, c_rot)
                        if any(_sep(cb, ob) < CLEARANCE for (_r, ob, _t) in p.occ):
                            ok = False
                            break
                        if _sep(cb, xb) < CLEARANCE:
                            ok = False
                            break
                        if any(_sep(cb, tb) < CLEARANCE for (_rr, _x2, _y2, _rot2, tb) in trials):
                            ok = False
                            break
                        trials.append((cap_ref, tx, ty, c_rot, cb))
                    if not ok:
                        continue
                    p.put(xtal, cx, cy, x_rot, 'L1-XTAL')
                    cluster_done.add(xtal)
                    for cap_ref, tx, ty, c_rot, _cb in trials:
                        p.put(cap_ref, tx, ty, c_rot, 'L1-XTAL-CAP')
                        cluster_done.add(cap_ref)
                    sym_done = True
                    break

            T_LIST = (0.5, 0.44, 0.56, 0.38, 0.62, 0.42, 0.58, 0.35, 0.65, 0.4, 0.6, 0.32, 0.68, 0.3, 0.7)
            t_combos = sorted(product(T_LIST, repeat=max(1, len(cap_list))),
                              key=lambda ts: sum(abs(t - 0.5) for t in ts))
            for dist in (170, 230, 290, 350, 410, 470, 530, 590):
                if sym_done:
                    break
                cx, cy = ax0 + d[0] * dist, ay0 + d[1] * dist
                xb = p.aabb(xtal, cx, cy, x_rot)
                if any(_sep(xb, ob) < CLEARANCE for (_r, ob, _t) in p.occ):
                    continue
                committed = None
                for t_combo in t_combos:
                    trials, ok = [], True
                    for cap_i, (cap_ref, net) in enumerate(cap_list):
                        t = t_combo[cap_i]
                        q = None
                        for pd in m.comps[xtal]['pads']:
                            if pd.get('net') == net:
                                px, py = V4.rot_pt(pd['dx'], pd['dy'], x_rot)
                                q = (cx + px, cy + py)
                        cp_pin = next((pn for nn, pn in osc if nn == net), None)
                        if q is None or cp_pin is None:
                            ok = False
                            break
                        pp = pad_world_of(m, main_ref, mx, my, mrot, cp_pin)
                        ux, uy = pp[0] - q[0], pp[1] - q[1]
                        # 取向⊥连线、GND(pad2) 朝簇外侧（用户偏好）
                        sgn = 1.0 if (q[0] - cx) * flank[0] + (q[1] - cy) * flank[1] >= 0 else -1.0
                        c_rot = align_rot_to_dir(m, cap_ref, (flank[0] * sgn, flank[1] * sgn))
                        tx, ty = snap(q[0] + ux * t), snap(q[1] + uy * t)
                        cb = p.aabb(cap_ref, tx, ty, c_rot)
                        if any(_sep(cb, ob) < CLEARANCE for (_r, ob, _t) in p.occ):
                            ok = False
                            break
                        if _sep(cb, xb) < CLEARANCE:
                            ok = False
                            break
                        if any(_sep(cb, tb) < CLEARANCE for (_rr, _x, _y, _rot2, tb) in trials):
                            ok = False
                            break
                        trials.append((cap_ref, tx, ty, c_rot, cb))
                    if ok:
                        committed = trials
                        break
                if committed is None:
                    continue
                p.put(xtal, cx, cy, x_rot, 'L1-XTAL')
                cluster_done.add(xtal)
                for cap_ref, tx, ty, c_rot, _cb in committed:
                    p.put(cap_ref, tx, ty, c_rot, 'L1-XTAL-CAP')
                    cluster_done.add(cap_ref)
                break
            else:
                # 兜底（通道塞不下等）：晶振外推，电容退回贴晶振两侧（旧行为）
                sx, sy = ax0 + d[0] * 300, ay0 + d[1] * 300
                if not p.clear(xtal, sx, sy, x_rot):
                    sx, sy = ax0 + d[0] * 430, ay0 + d[1] * 430
                spot = p.put(xtal, sx, sy, x_rot, 'L1-XTAL')
                cluster_done.add(xtal)
                for cap_ref, net in cap_list:
                    side = 1
                    for pd in m.comps[xtal]['pads']:
                        if pd.get('net') == net:
                            px, py = V4.rot_pt(pd['dx'], pd['dy'], spot[2])
                            side = 1 if px * flank[0] + py * flank[1] > 0 else -1
                    c_rot = align_rot_to_dir(m, cap_ref, (flank[0] * side, flank[1] * side))
                    placed_ok = False
                    for dist2 in (60, 90, 120, 150, 190, 240):
                        cx2 = spot[0] + flank[0] * side * dist2
                        cy2 = spot[1] + flank[1] * side * dist2
                        if p.clear(cap_ref, cx2, cy2, c_rot):
                            p.put(cap_ref, cx2, cy2, c_rot, 'L1-XTAL-CAP')
                            placed_ok = True
                            break
                    if not placed_ok:
                        p.put(cap_ref, spot[0] + flank[0] * side * 120,
                              spot[1] + flank[1] * side * 120, c_rot, 'L1-XTAL-CAP')
                    cluster_done.add(cap_ref)
            # 晶振簇保护带（100mil 幽灵占位）：优先保证晶振区域，去耦电容等不得贴近挤占
            if cluster_done:
                _xs, _ys = [], []
                for (_oref, _ob, _t) in p.occ:
                    if _oref in cluster_done:
                        _xs += [_ob[0], _ob[2]]
                        _ys += [_ob[1], _ob[3]]
                if _xs:
                    # 注意：占位 ref 不能用 None——clear() 里 `oref == ignore`（ignore 默认 None）会把 None 跳过
                    # 2026-10-19：护带 100→50mil（原值把芯片西侧 4.5mm 环带全占死，去耦/复位件被迫外甩）
                    p.occ.append(('__XTAL_KEEPOUT__', (min(_xs) - 50.0, min(_ys) - 50.0,
                                                       max(_xs) + 50.0, max(_ys) + 50.0), 'XTAL-KEEPOUT'))
            others = [r for r in others if r not in cluster_done]

    # 每件找最佳锚点（区内已放置件的引脚；非电源网 pri0 > 电源网 pri1）
    # 同优先级内：未占用优先 → 就近（以器件相对主要器件的原始偏移为意向位置）——
    # 修复"多个去耦电容全部锚到排序第一的电源脚（如 U1.1）再排成一串"（对齐 v04 坑#75 的一对一就近）
    mpos = orig_xy.get(main_ref) if orig_xy else None
    taken = set()
    anchor_of = {}
    for r in others:
        hx = hy = 0.0
        if orig_xy and mpos and r in orig_xy:
            hx = orig_xy[r][0] - mpos[0]
            hy = orig_xy[r][1] - mpos[1]
        best = None
        for net in sorted(m.refnets.get(r, set())):
            for (rr, pn) in sorted(m.nets.get(net, [])):
                if rr not in p.pos or rr == r:
                    continue
                pri = 0 if not V4.is_power(net) else 1
                # 层级：主芯片脚(tier0) > 多脚件(tier1) > 小件焊盘(tier2)——去耦等电源件
                # 不能被"更近的小件 GND 焊盘"（如晶振负载电容脚）抢走锚点（实测 C7 锚到 C2.2）
                if rr == main_ref:
                    tier = 0
                elif len(m.comps[rr]['pads']) >= 3:
                    tier = 1
                else:
                    tier = 2
                ax, ay, arot = p.pos[rr]
                pin = pad_world_of(m, rr, ax, ay, arot, pn)
                if pin is None:
                    continue
                d = V4.axis_dir(pin[0] - ax, pin[1] - ay)
                # 距离按 100mil 分桶：拥挤通道里两脚距离差可能 <1mil，分桶后按枚举序
                # （+3V3 先于 GND、脚号序）稳定选定，避免锚点随 hints 抖动翻转
                # （实测 C3/C7 在"西通道"拥挤区 180° 极限环；分桶后 settle 收敛）
                key = (pri, tier, 1 if (rr, pn) in taken else 0,
                       round(math.hypot(pin[0] - hx, pin[1] - hy) / 100.0))
                if best is None or key < best[0]:
                    best = (key, pin, d, rr, pn)
        if best is not None:
            taken.add((best[3], best[4]))
            anchor_of[r] = (best[0][0], best[1], best[2], best[3], best[4])
        else:
            anchor_of[r] = None

    if os.environ.get('YOLOPCB_DEBUG_L1') == '1':
        # 诊断：谁锚到了哪个引脚（排查"外围件被排成一行"用）
        report.setdefault('l1_debug', []).append({
            'zone': reg.id, 'main': main_ref,
            'anchors': {r: (v[3], v[4], [round(c) for c in v[1]]) if v else None
                        for r, v in anchor_of.items()},
        })

    # 成对贴身：同锚点引脚的多件归为一组，并排紧凑贴在引脚外侧
    # 2026-10-19 用户方针：按"锚定脚绕芯片的扇区角"排序放置——各外围件先到先占会互相挤远
    # （实测 C8 先占北侧后把 C3/C4 顶到 5.5mm+）；扇区序让每件落在自己引脚方向的近处。
    _ux, _uy = p.pos[main_ref][0], p.pos[main_ref][1]

    def _anchor_sort_key(r):
        b = anchor_of.get(r)
        if b is None:
            # 无锚件：按原相对意向位置角度
            hx = hy = 0.0
            if orig_xy and mpos and r in orig_xy:
                hx = orig_xy[r][0] - mpos[0]
                hy = orig_xy[r][1] - mpos[1]
            return (9, 0.0, math.atan2(hy, hx) if (hx or hy) else 0.0, r)
        ang = math.atan2(b[1][1] - _uy, b[1][0] - _ux)
        return (b[0], 0.0, ang, r)

    ordered = sorted(others, key=_anchor_sort_key)

    groups = {}
    no_anchor = []
    for r in ordered:
        b = anchor_of[r]
        if b is None:
            no_anchor.append(r)
        else:
            groups.setdefault((b[3], b[4]), []).append(r)

    leftover = []
    for key, refs_in in groups.items():
        if len(refs_in) > 1:
            _, pin, d, rr, pn = anchor_of[refs_in[0]]
            # 芯片脚锚定的多件组：径向串列（垂直芯片边，不横跨引脚列）
            if place_group_near_pin(p, m, refs_in, pin, d, radial=(rr == main_ref)):
                continue
            # 组摆放失败 → 单件兜底
        for r in refs_in:
            pri, pin, d, rr, pn = anchor_of[r]
            rot = V4.choose_rot(m, r, d)
            pos = p.find_near(r, pin, d, rot, 'L1:%s' % reg.id, lateral_off=90.0)
            # 直连信号伙伴（非电源锚的两脚件）：双取向择优——平行/垂直连线各试一次，取离锚点近者。
            # 目的：相邻引脚（如 Type-C 的 A5/B5 只隔 40mil）上的无源件竖放会互相顶、被迫爬阶梯；
            # 横放（垂直连线）可并排贴脚。实测 R4/R5 从 (180/380mil 阶梯) 变为 (130/222mil 并排)
            # 2026-10-19 用户方针：**芯片脚锚定**的两脚小件只允许径向（垂直芯片边）放置——
            # 横躺会挡住一整排引脚扇出；非芯片锚（如 Type-C CC 电阻）保留双取向豁免。
            chip_anchor = (rr == main_ref)
            if pri == 0 and len(m.comps[r]['pads']) == 2 and not chip_anchor:
                best = pos
                bd = math.hypot(pos[0] - pin[0], pos[1] - pin[1])
                rot2 = V4.choose_rot(m, r, (-d[1], d[0]))
                if rot2 != rot:
                    p.pos.pop(r, None)
                    p.occ = [e for e in p.occ if e[0] != r]
                    pos2 = p.find_near(r, pin, d, rot2, 'L1:%s' % reg.id, lateral_off=90.0)
                    d2 = math.hypot(pos2[0] - pin[0], pos2[1] - pin[1])
                    if d2 < bd - 1e-9:
                        best = pos2
                    else:
                        p.pos.pop(r, None)
                        p.occ = [e for e in p.occ if e[0] != r]
                        p.put(r, best[0], best[1], best[2], 'L1:%s' % reg.id)

    # 无区内连接：环绕主要器件（四方向轮换找最近空位）
    ring_dirs = [(0, 1), (0, -1), (1, 0), (-1, 0)]
    ring_idx = 0
    for r in no_anchor:
        mx, my = p.pos[main_ref][0], p.pos[main_ref][1]
        d = ring_dirs[ring_idx % 4]
        ring_idx += 1
        rot = V4.choose_rot(m, r, d)
        p.find_near(r, (mx, my), d, rot, 'L1-ring:%s' % reg.id, lateral_off=150.0)
        if r not in p.pos:
            leftover.append(r)

    # 剩余件顺排到右侧
    if leftover:
        rx = max([p.aabb(a, *p.pos[a])[2] for a in p.pos], default=0.0) + ZONE_GAP
        for r in leftover:
            b = raw_bbox(m, r, 0, 0, 0)
            p.put(r, snap(rx - b[0]), 0, 0, 'L1-row')
            rx += (b[2] - b[0]) + GAP_PAD

    # 区内消叠（主要器件是骨架——与非骨架冲突时只推非骨架）
    for _ in range(6):
        moved = False
        items = list(p.pos.items())
        for i in range(len(items)):
            r1, (x1, y1, rot1) = items[i]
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
                    need = CLEARANCE - sep + 5
                    if r1 == main_ref and r2 != main_ref:
                        # 推 r2（非骨架）远离 r1
                        if dx >= dy:
                            tx = x2 + need * (1 if x2 >= x1 else -1)
                            ty = y2
                        else:
                            tx = x2
                            ty = y2 + need * (1 if y2 >= y1 else -1)
                        p.pos[r2] = (snap(tx), snap(ty), rot2)
                        for k, (oref, ob, tag) in enumerate(p.occ):
                            if oref == r2:
                                p.occ[k] = (oref, p.aabb(r2, snap(tx), snap(ty), rot2), tag)
                        moved = True
                        continue
                    if dx >= dy:  # 沿已有分离量更大的轴推（易分开的方向）
                        nx, ny = x1 + need * (1 if x1 >= x2 else -1), y1
                    else:
                        nx, ny = x1, y1 + need * (1 if y1 >= y2 else -1)
                    p.pos[r1] = (snap(nx), snap(ny), rot1)
                    b1 = p.aabb(r1, snap(nx), snap(ny), rot1)
                    moved = True
        if not moved:
            break

    # 居中归一化
    xs = [p.pos[r][0] for r in p.pos]
    if xs:
        cxm = (min(xs) + max(xs)) / 2.0
        for r in list(p.pos):
            x, y, rot = p.pos[r]
            p.pos[r] = (snap(x - cxm), y, rot)

    for r, (x, y, rot) in p.pos.items():
        reg.add(r, x, y, rot)
    reg.compute_bbox(m)
    report.setdefault('l1', []).append({
        'zone': reg.id, 'main': main_ref,
        'others': [r for r in others],
        'size': [round(reg.width), round(reg.height)]})


# ------------------------------------------------------------------ L2
def zone_anchor_to(m, reg, placed_pos, prefer_pos=None):
    """区域锚点：芯片脚(pri0) > 预置UI件(pri1) > 已放置件(pri2) > 电源脚(pri3)"""
    best = None
    pool = dict(placed_pos)
    if prefer_pos:
        pool.update(prefer_pos)
    for r in reg.refs:
        for net in sorted(m.refnets.get(r, set())):
            pw = V4.is_power(net)
            for (rr, pn) in sorted(m.nets.get(net, [])):
                if rr not in pool or rr in reg.refs:
                    continue
                px, py, prot = pool[rr]
                pin = pad_world_of(m, rr, px, py, prot, pn)
                if pin is None:
                    continue
                if pw:
                    pri = 3 if rr in m.chips else 4
                elif rr in m.chips:
                    pri = 0
                elif rr in (prefer_pos or {}):
                    pri = 1
                else:
                    pri = 2
                if best is None or pri < best[0]:
                    best = (pri, pin, (0, 0), rr, pn)
    return best


def side_of(d):
    if d == (0, -1):
        return 'S'
    if d == (0, 1):
        return 'N'
    if d == (1, 0):
        return 'E'
    return 'W'


def ui_side_from_pos(ui_pos, regions, m):
    """从 ui_pos.json 推断每个 UI 区所在边（相对整体质心）"""
    if not ui_pos:
        return {}
    pts = {r: (v['x'], v['y']) for r, v in ui_pos.items() if r in m.comps}
    if not pts:
        return {}
    cx = sum(p[0] for p in pts.values()) / len(pts)
    cy = sum(p[1] for p in pts.values()) / len(pts)
    out = {}
    for reg in regions:
        if not reg.ui or not reg.refs:
            continue
        r = reg.refs[0]
        if r not in pts:
            continue
        x, y = pts[r]
        dx, dy = x - cx, y - cy
        if abs(dx) >= abs(dy):
            out[reg.id] = 'E' if dx > 0 else 'W'
        else:
            out[reg.id] = 'N' if dy > 0 else 'S'
    return out


def place_zones_l2(m, core, zones, ui_regs, ui_pos, report):
    """L2：core 居中；非 UI 区按锚点分侧、同侧沿边成排（区域级整体移动）"""
    placed_pos = {}
    for r in core.refs:
        x, y, rot = core.world_pos(r)
        placed_pos[r] = (x, y, rot)

    # UI 预置锚（ui_pos.json 给的位置，L2 分侧参考）
    prefer = {}
    if ui_pos:
        for r, v in ui_pos.items():
            if r in m.comps:
                prefer[r] = (v['x'], v['y'], v.get('rot', 0))

    cb = core.world_bbox()
    # 边带深度（各侧 UI 区厚度 + 间隙）
    band = {'N': 0.0, 'S': 0.0, 'W': 0.0, 'E': 0.0}
    side_hint = ui_side_from_pos(ui_pos, ui_regs, m)
    for reg in ui_regs:
        s = reg.side or side_hint.get(reg.id) or 'N'
        reg.anchor_side = s.upper()
        if reg.bbox:
            depth = min(reg.bbox[2] - reg.bbox[0], reg.bbox[3] - reg.bbox[1])
        else:
            depth = 120.0
        need = depth + UI_EDGE_GAP
        if need > band[reg.anchor_side]:
            band[reg.anchor_side] = need

    # 非 UI 区分侧（锚点相对 core 中心的方向）
    SIDE = {'N': [], 'S': [], 'E': [], 'W': []}
    ccx, ccy = (cb[0] + cb[2]) / 2.0, (cb[1] + cb[3]) / 2.0
    for reg in zones:
        if reg.ui or reg.id == 'CORE':
            continue
        if reg.side:
            reg.anchor_side = reg.side.upper()
            SIDE[reg.anchor_side].append(reg)
            continue
        ba = zone_anchor_to(m, reg, placed_pos, prefer)
        if ba is None:
            reg.anchor_side = 'SE'
            continue
        _, pin, _, rr, pn = ba
        d = V4.axis_dir(pin[0] - ccx, pin[1] - ccy)
        reg.anchor_side = side_of(d)
        reg.anchor_lat = pin[0] if reg.anchor_side in ('S', 'N') else pin[1]
        reg.anchor_pin = pin
        SIDE[reg.anchor_side].append(reg)

    # 同侧贴边列队：深度紧贴 core 边缘，沿边按锚点排序 + 整体居中对齐（无链式推挤）
    for side in ('S', 'N', 'W', 'E'):
        rs = sorted(SIDE[side], key=lambda g: getattr(g, 'anchor_lat', 0.0))
        if not rs:
            continue
        if side in ('S', 'N'):
            total = sum(g.width for g in rs) + ZONE_GAP * (len(rs) - 1)
            cur = (cb[0] + cb[2]) / 2.0 - total / 2.0
            edge = cb[1] - ZONE_GAP if side == 'S' else cb[3] + ZONE_GAP
            for g in rs:
                x0 = cur
                cur += g.width + ZONE_GAP
                y0 = edge - g.bbox[3] if side == 'S' else edge - g.bbox[1]
                g.origin = [snap(x0 - g.bbox[0]), snap(y0)]
        else:
            total = sum(g.height for g in rs) + ZONE_GAP * (len(rs) - 1)
            cur = (cb[1] + cb[3]) / 2.0 - total / 2.0
            edge = cb[0] - ZONE_GAP if side == 'W' else cb[2] + ZONE_GAP
            for g in rs:
                y0 = cur
                cur += g.height + ZONE_GAP
                x0 = edge - g.bbox[2] if side == 'W' else edge - g.bbox[0]
                g.origin = [snap(x0), snap(y0 - g.bbox[1])]
        for g in rs:
            report.setdefault('l2', []).append({
                'zone': g.id, 'side': side, 'origin': [round(v) for v in g.origin]})

    # 无锚区：东南角顺排
    free = [g for g in zones if not g.ui and getattr(g, 'anchor_side', None) == 'SE']
    fx = cb[2] + band['E'] + (max([g.width for g in SIDE['E']], default=0) + ZONE_GAP)
    for g in free:
        g.origin = [snap(fx - g.bbox[0]), snap(cb[1] - band['S'] - g.bbox[3])]
        fx += g.width + ZONE_GAP
        report.setdefault('l2', []).append({'zone': g.id, 'side': 'SE',
                                            'origin': [round(v) for v in g.origin]})

    # 区域级合法化（刚体推挤：只在区域间重叠时推，方向取主分离轴）
    all_regs = [core] + [g for g in zones if not g.ui and g.id != 'CORE']
    cx0, cy0 = (cb[0] + cb[2]) / 2.0, (cb[1] + cb[3]) / 2.0
    for _ in range(12):
        moved = False
        for i in range(len(all_regs)):
            for j in range(i + 1, len(all_regs)):
                a, b = all_regs[i], all_regs[j]
                if not a.bbox or not b.bbox:
                    continue
                ba, bb2 = a.world_bbox(), b.world_bbox()
                dx = max(ba[0] - bb2[2], bb2[0] - ba[2])
                dy = max(ba[1] - bb2[3], bb2[1] - ba[3])
                sep = max(dx, dy)
                if sep < CLEARANCE:
                    need = CLEARANCE - sep + 5
                    if a.id == 'CORE':
                        tgt, other = b, a
                    elif b.id == 'CORE':
                        tgt, other = a, b
                    else:
                        da = abs(a.origin[0] - cx0) + abs(a.origin[1] - cy0)
                        db = abs(b.origin[0] - cx0) + abs(b.origin[1] - cy0)
                        tgt, other = (a, b) if da >= db else (b, a)
                    if abs(dx) >= abs(dy):
                        d = 1 if tgt.origin[0] >= other.origin[0] else -1
                        tgt.origin[0] = snap(tgt.origin[0] + d * need)
                    else:
                        d = 1 if tgt.origin[1] >= other.origin[1] else -1
                        tgt.origin[1] = snap(tgt.origin[1] + d * need)
                    moved = True
        if not moved:
            break

    report['band'] = {k: round(v) for k, v in band.items()}
    report['ui_side'] = side_hint


# ------------------------------------------------------------------ L3
def place_ui_l3(m, zones, ui_regs, core, report):
    """L3：交互区贴边（同边沿边排布，带内定位）"""
    all_placed = [core] + [g for g in zones if not g.ui and g.id != 'CORE']
    xs, ys = [], []
    for g in all_placed:
        b = g.world_bbox()
        xs += [b[0], b[2]]
        ys += [b[1], b[3]]
    if not xs:
        return {}
    bb = (min(xs), min(ys), max(xs), max(ys))
    placed = {}
    for g in all_placed:
        for r in g.refs:
            placed[r] = g.world_pos(r)

    # 分边
    per_side = {'N': [], 'S': [], 'E': [], 'W': []}
    for reg in ui_regs:
        s = reg.anchor_side or reg.side or 'N'
        per_side[s].append(reg)

    out = {}

    def pick_ui_rot(ref, side):
        fp = str(m.comps[ref].get('fp') or '')
        is_usb = re.search(r'USB-C|TYPE-C|USB_SMD|USB-SMD', fp, re.I)
        if is_usb:
            # 口朝外表按封装帧校准：EasyEDA CAD6P rot0 口朝 -y；
            # KiCad 官方库 GCT 6P rot0 口朝 +y（差 180°）→ KiCad runner 置 YOLOPCB_USB_FLIP=1
            _tbl = {'S': 0, 'E': 90, 'N': 180, 'W': 270}
            if os.environ.get('YOLOPCB_USB_FLIP') == '1':
                _tbl = {k: (v + 180) % 360 for k, v in _tbl.items()}
            return _tbl[side]
        # frame 无关：按实际焊盘 pin1→pinN 方向对齐边（EasyEDA 排针本地沿 +x，KiCad 官方库沿 +y）
        ax = local_pad_axis(m, ref)
        if ax:
            D = (0.0, 1.0) if side in ('E', 'W') else (1.0, 0.0)
            best, bestd = (0 if side in ('N', 'S') else 90), None
            for r in (0, 90, 180, 270):
                wx, wy = V4.rot_pt(ax[0], ax[1], r)
                dd = wx * D[0] + wy * D[1]
                if bestd is None or dd > bestd + 1e-9:
                    best, bestd = r, dd
            return best
        if side in ('N', 'S'):
            return 0
        return 270 if side == 'W' else 90

    for reg in ui_regs:
        for r in reg.refs:
            x, y, _ = reg.pos[r]
            # 只有功能件（排针/按键/USB/LED）按贴边方向重定向；
            # 无源件保留 L1 的"连接导向"朝向（否则横向化后会互顶、被顶成阶梯，实测 CC 电阻）
            if is_interactive(m, r):
                reg.pos[r] = (x, y, pick_ui_rot(r, reg.anchor_side or 'N'))
        reg.compute_bbox(m)

    # ---- 紧凑原始几何（raw 焊盘模型）：贴边适配一律用 raw 空间；aabb 只用于兜底消叠 ----
    def _zone_raw(g, world=True):
        xs, ys = [], []
        for r in g.refs:
            b = raw_bbox(m, r, *(g.world_pos(r) if world else g.pos[r]))
            xs += [b[0], b[2]]
            ys += [b[1], b[3]]
        return (min(xs), min(ys), max(xs), max(ys))

    cxs, cys = [], []
    for g in all_placed:
        b = _zone_raw(g)
        cxs += [b[0], b[2]]
        cys += [b[1], b[3]]
    crb = (min(cxs), min(cys), max(cxs), max(cys))     # 内容 raw 盒
    ccx = (crb[0] + crb[2]) / 2.0
    ccy = (crb[1] + crb[3]) / 2.0
    lraw = {id(g): _zone_raw(g, world=False) for g in ui_regs}

    # E/W 先定位（N/S 的绕行判断要引用它们）；同边外缘同线：raw 外缘 = 内容边 ± UI_EDGE_GAP ± ext
    for side in ('E', 'W'):
        regs = per_side[side]
        if not regs:
            continue
        # 有 order 的（zones.json groups 拆出来的）按声明次序，其余按高度从大到小
        regs = sorted(regs, key=lambda g: (g.order is None,
                                           g.order if g.order is not None else 0,
                                           -(lraw[id(g)][3] - lraw[id(g)][1])))
        total = sum((lraw[id(g)][3] - lraw[id(g)][1]) for g in regs) + UI_UI_GAP * (len(regs) - 1)
        cur = -total / 2.0
        ext = max((lraw[id(g)][2] - lraw[id(g)][0]) for g in regs)
        for g in regs:
            lb = lraw[id(g)]
            h = lb[3] - lb[1]
            lat = cur + h / 2.0
            cur += h + UI_UI_GAP
            if side == 'W':
                g.origin = [snap(crb[0] - UI_EDGE_GAP - ext - lb[0]),
                            snap(ccy + lat - (lb[1] + lb[3]) / 2.0)]
            else:
                g.origin = [snap(crb[2] + UI_EDGE_GAP + ext - lb[2]),
                            snap(ccy + lat - (lb[1] + lb[3]) / 2.0)]
            for r in g.refs:
                out[r] = g.world_pos(r)
            report.setdefault('l3', []).append(
                {'zone': g.id, 'side': side, 'origin': [round(v) for v in g.origin],
                 'mode': 'ew-raw'})

    col_raw = [_zone_raw(g) for g in per_side['E'] + per_side['W']]

    # N/S：逐区判断是否与列（脚）相撞——不相撞的区贴内容边（吃掉中部空带），
    # 相撞的区才让到列脚/列顶外；同边各区外缘仍同线（取"外缘 protrusion 最小"的可行线）。
    # 沿边队列顺序做全排列搜索（≤6 区）+ 间距候选，最小化板框外缘。
    for side in ('N', 'S'):
        regs0 = per_side[side]
        if not regs0:
            continue
        if all(g.order is not None for g in regs0):
            # 组声明了次序（按键/LED 成排）：只按声明次序排，仍搜索间距
            orders = [tuple(sorted(regs0, key=lambda g: g.order))]
        else:
            orders = list(permutations(regs0))
            if len(orders) > 720:
                orders = [tuple(sorted(regs0, key=lambda g: -(lraw[id(g)][2] - lraw[id(g)][0])))]
        best = None
        for gi, gap in enumerate((100.0, 90.0, 80.0, 75.0, 70.0, 60.0, 50.0, 45.0)):
            for oi, order in enumerate(orders):
                total = sum((lraw[id(g)][2] - lraw[id(g)][0]) for g in order) \
                    + gap * (len(order) - 1)
                cur = -total / 2.0
                ent = []
                for g in order:
                    lb = lraw[id(g)]
                    w = lb[2] - lb[0]
                    lat = cur + w / 2.0
                    cur += w + gap
                    ox = snap(ccx + lat - (lb[0] + lb[2]) / 2.0)
                    depth = lb[3] - lb[1]
                    gx0, gx1 = ox + lb[0], ox + lb[2]
                    if side == 'N':
                        mo = crb[3] + UI_EDGE_GAP + depth          # 贴内容下边的可行外缘
                        for c in col_raw:
                            if gx0 < c[2] + CLEARANCE and c[0] - CLEARANCE < gx1:
                                mo = max(mo, c[3] + UI_EDGE_GAP + depth)   # 碰列 → 让到列脚外
                    else:
                        mo = crb[1] - UI_EDGE_GAP - depth
                        for c in col_raw:
                            if gx0 < c[2] + CLEARANCE and c[0] - CLEARANCE < gx1:
                                mo = min(mo, c[1] - UI_EDGE_GAP - depth)
                    ent.append((g, ox, mo, depth))
                line = max(e[2] for e in ent) if side == 'N' else min(e[2] for e in ent)
                protr = (line - crb[3]) if side == 'N' else (crb[1] - line)
                off = sum(abs(line - e[2]) for e in ent)
                key = (round(protr, 1), round(off, 1), -gap, gi * 1000 + oi)
                if best is None or key < best[0]:
                    best = (key, side, line, gap, ent)
        key, side, line, gap, ent = best
        order_ids = []
        for g, ox, mo, depth in ent:
            lb = lraw[id(g)]
            oy = snap(line - lb[3]) if side == 'N' else snap(line - lb[1])
            g.origin = [ox, oy]
            order_ids.append(g.id)
            for r in g.refs:
                out[r] = g.world_pos(r)
            report.setdefault('l3', []).append(
                {'zone': g.id, 'side': side, 'origin': [round(v) for v in g.origin],
                 'mode': 'ns-raw'})
        report.setdefault('l3_line', []).append(
            {'side': side, 'line': round(line, 1), 'gap': gap, 'order': order_ids,
             'protrusion': round(key[0], 1)})

    # USB 座朝向：口朝外（TYPE-C 封装 rot0 口朝 -y → 贴 S 边天然朝外）
    return out


# ------------------------------------------------------------------ 消叠 & 输出
def legalize_all(m, moves, keep=(), skip_pairs=None):
    pl = V4.Placer(m)
    for r, mv in moves.items():
        pl.put(r, mv['x'], mv['y'], mv['rot'], 'V05')
    fixed = 0
    for _ in range(12):
        moved = False
        items = list(pl.pos.items())
        for i in range(len(items)):
            r1, (x1, y1, rot1) = items[i]
            if r1 in keep:
                continue
            b1 = pl.aabb(r1, x1, y1, rot1)
            for j in range(len(items)):
                if i == j:
                    continue
                r2, (x2, y2, rot2) = items[j]
                # UI 区（含其成员）间距已由 raw 焊盘模型保证，aabb 盒（焊盘中心±28）
                # 的保守估计会误判 → 跳过含 UI 件的对
                if skip_pairs and (r1 in skip_pairs or r2 in skip_pairs):
                    continue
                b2 = pl.aabb(r2, x2, y2, rot2)
                dx = max(b1[0] - b2[2], b2[0] - b1[2])
                dy = max(b1[1] - b2[3], b2[1] - b1[3])
                sep = max(dx, dy)
                if sep < CLEARANCE:
                    need = CLEARANCE - sep + 5
                    if dx >= dy:  # 沿已有分离量更大的轴推（易分开的方向）
                        nx, ny = x1 + need * (1 if x1 >= x2 else -1), y1
                    else:
                        nx, ny = x1, y1 + need * (1 if y1 >= y2 else -1)
                    pl.pos[r1] = (snap(nx), snap(ny), rot1)
                    for k, (oref, ob, tag) in enumerate(pl.occ):
                        if oref == r1:
                            pl.occ[k] = (oref, pl.aabb(r1, snap(nx), snap(ny), rot1), tag)
                    b1 = pl.aabb(r1, snap(nx), snap(ny), rot1)
                    moved = True
                    fixed += 1
        if not moved:
            break
    return {r: {'x': v[0], 'y': v[1], 'rot': v[2]} for r, v in pl.pos.items()}, fixed


# ------------------------------------------------------------------ 面积压缩
def compact_zones(m, zones, keep=(), step=5.0, max_sweeps=200, report=None):
    """B：面积压缩——UI 区整体向内容中心小步收敛（raw 两轴任一向间隙 ≥ CLEARANCE，
    且总包围盒面积必须严格下降才接受）。确定性贪心：只动会改变外框的方向。"""
    ui = [g for g in zones if g.ui and not any(r in keep for r in g.refs)]
    if not ui:
        return 0

    def raw_of_ref(r, g):
        return raw_bbox(m, r, *g.world_pos(r))

    stat = []          # 非 UI 件的 raw 盒
    for g in zones:
        if g.ui:
            continue
        for r in g.refs:
            stat.append(raw_of_ref(r, g))
    if not stat:
        return 0
    ubox = {g.id: {r: raw_of_ref(r, g) for r in g.refs} for g in ui}

    def shifted(bs, dx, dy):
        return [(b[0] + dx, b[1] + dy, b[2] + dx, b[3] + dy) for b in bs]

    def bbox_area(boxes):
        x0 = min(b[0] for b in boxes)
        y0 = min(b[1] for b in boxes)
        x1 = max(b[2] for b in boxes)
        y1 = max(b[3] for b in boxes)
        return (x1 - x0) * (y1 - y0)

    def legal(g, dx, dy):
        obst = list(stat)
        for gm in ui:
            if gm.id != g.id:
                obst.extend(ubox[gm.id].values())
        for b in shifted(ubox[g.id].values(), dx, dy):
            for b2 in obst:
                sep = max(b[0] - b2[2], b2[0] - b[2], b[1] - b2[3], b2[1] - b[3])
                if sep < CLEARANCE:
                    return False
        return True

    moved_n = 0
    for _ in range(max_sweeps):
        any_moved = False
        for g in ui:
            side = g.anchor_side or g.side or 'N'
            prim = {'E': (-step, 0.0), 'W': (step, 0.0),
                    'N': (0.0, -step), 'S': (0.0, step)}.get(side, (0.0, -step))
            lats = [(step, 0.0), (-step, 0.0)] if side in ('N', 'S') \
                else [(0.0, step), (0.0, -step)]
            for (dx, dy) in [prim] + lats:
                if not legal(g, dx, dy):
                    continue
                boxes = list(stat)
                for gm in ui:
                    bs = ubox[gm.id].values()
                    boxes.extend(shifted(bs, dx, dy) if gm.id == g.id else bs)
                if bbox_area(boxes) < bbox_area(list(stat) + [b for gm in ui for b in ubox[gm.id].values()]) - 1e-6:
                    ubox[g.id] = {r: (b[0] + dx, b[1] + dy, b[2] + dx, b[3] + dy)
                                  for r, b in ubox[g.id].items()}
                    g.origin = [g.origin[0] + dx, g.origin[1] + dy]
                    moved_n += 1
                    any_moved = True
                    break
        if not any_moved:
            break
    if report is not None:
        report['compacted_moves'] = moved_n
    return moved_n


# ------------------------------------------------------------------ main
def main(in_path, out_path, apply_path=None, zones_path=None, ui_path=None, keep=(),
         l1_shelf=False, shelf_gap=300.0, compact=True):
    data = json.load(open(in_path, encoding='utf-8'))
    m = V4.Model(data)
    orig_xy = {r: (c['x'], c['y'], c['rot']) for r, c in m.comps.items()}  # L1 前快照
    KEEP = {r for r in keep if r in m.comps}
    report = {}
    print('=== engine_v05 （三层区域化） ===')

    # 分区
    regions = load_zones(zones_path, m)
    if regions is None:
        print('  [zones] 未提供 zones.json，按连通性自动分区')
        regions = []
        # 没有芯片的板子（纯阻容、纯按键）也要能跑：退化为焊盘最多的器件
        chip = max(m.chips or m.comps, key=lambda r: len(m.comps[r]['pads']))
        regions.append(Region('CORE', [chip]))
        rest = [r for r in m.comps if r != chip]
        for r in rest:
            regions.append(Region('SINGLE_' + r, [r]))
    core = next((g for g in regions if g.id.upper() == 'CORE'), None)
    if core is None:
        # 分区文件没写 CORE 时，以"主芯片所在的那个区"整体作核心。
        # 不能只把芯片抽出来：那样它的去耦/晶振会留在原区、围绕区里剩下的某颗电容
        # 排成一行，芯片自己孤零零待着（实测 C2 被当成 MCU 区主力件，外围件全挤在
        # 距芯片 13~26mm 的一排）。也不能让芯片同时属于两个区（包围盒互跨、整板翻倍）。
        # 没有"芯片"（全是按键/阻容的键盘板）时退化为焊盘最多的器件
        pool = m.chips or m.comps
        chip_ref = max(pool, key=lambda r: len(m.comps[r]['pads']))
        host = next((g for g in regions if chip_ref in g.refs), None)
        if host is not None:
            core = host
            print('  [zones] 未写 CORE，以 %s 区为核（含主芯片 %s）' % (host.id, chip_ref))
        else:
            core = Region('CORE', [chip_ref])
            regions.insert(0, core)
    # 交互区识别（UI_ 前缀）并在 L1 也布局其内部
    ui_regs = [g for g in regions if g.ui]
    zones = [g for g in regions if not g.ui and g is not core]
    report['zones'] = [{'id': g.id, 'ui': g.ui, 'refs': g.refs, 'side': g.side}
                       for g in regions]

    # L1 区内布局
    for g in regions:
        layout_zone_l1(m, g, report, orig_xy)

    if l1_shelf:
        # ---- L1 调试模式：每区一列排到货架（不跑 L2/L3）----
        col_x = 0.0
        for g in regions:
            if not g.refs or not g.pos:
                continue
            g.origin = [col_x - g.bbox[0], 0.0 - g.bbox[3]]
            print('  %-10s %2d 件  bbox %5.0f x %5.0f mil'
                  % (g.id, len(g.refs), g.width, g.height))
            col_x += g.width + shelf_gap
        moves = {}
        for g in regions:
            for r in g.refs:
                x, y, rot = g.world_pos(r)
                moves[r] = {'x': round(x, 1), 'y': round(y, 1), 'rot': rot}
        for r in KEEP:
            x, y, rot = orig_xy[r]
            moves[r] = {'x': x, 'y': y, 'rot': rot}
        xs = [v['x'] for v in moves.values()]
        ys = [v['y'] for v in moves.values()]
        report['placements'] = moves
        report['mode'] = 'l1-shelf'
        report['bbox'] = [round(min(xs)), round(min(ys)), round(max(xs)), round(max(ys))]
        json.dump(report, open(out_path, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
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
        return

    # CORE 区原点 = U1 原位（坐标系锚定到 PCB 绝对坐标，ui_pos.json 即绝对坐标）
    if core.refs:
        c0 = core.refs[0]
        core.origin = [orig_xy[c0][0] - core.pos[c0][0],
                       orig_xy[c0][1] - core.pos[c0][1]]

    # UI 预置
    ui_pos = None
    if ui_path and os.path.exists(ui_path):
        ui_pos = json.load(open(ui_path, encoding='utf-8'))
        print('  [ui] ui_pos.json 提示: %d 件' % len(ui_pos))

    # L2 区域布局（不含 UI）
    place_zones_l2(m, core, zones, ui_regs, ui_pos, report)

    # L3 交互区贴边
    place_ui_l3(m, zones, ui_regs, core, report)

    # B：面积压缩（UI 区向内容中心小步收敛；--no-compact 关闭）
    if compact:
        n_cmp = compact_zones(m, zones + ui_regs, keep=KEEP, report=report)
        print(' 面积压缩移动:', n_cmp, ' | l3 线:', report.get('l3_line'))

    # 汇总（压缩后一律从各区 origin 重新取坐标）
    moves = {}
    for g in zones + ui_regs + [core]:
        for r in g.refs:
            x, y, rot = g.world_pos(r)
            moves[r] = {'x': round(x, 1), 'y': round(y, 1), 'rot': rot}

    # 冻结件保留原位
    for r in KEEP:
        x, y, rot = orig_xy[r]
        moves[r] = {'x': x, 'y': y, 'rot': rot}

    # 全局消叠：按 courtyard 盒判重叠，任何一对都不跳过——L3 会给交互件重新定向，
    # 旋转后的 courtyard 可能与邻近件相撞，这类压叠必须在这一步解决。
    moves, fixed = legalize_all(m, moves, keep=KEEP, skip_pairs=())

    xs = [v['x'] for v in moves.values()]
    ys = [v['y'] for v in moves.values()]
    report['placements'] = moves
    report['legalized_moves'] = fixed
    report['bbox'] = [round(min(xs)), round(min(ys)), round(max(xs)), round(max(ys))]
    json.dump(report, open(out_path, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)

    print(' 区域 (%d):' % len(zones))
    for g in zones:
        print('  %-10s %-4s %s' % (g.id, getattr(g, 'anchor_side', '-') or '-', g.refs))
    print(' 交互区 (%d):' % len(ui_regs))
    for g in ui_regs:
        print('  %-10s %-4s %s' % (g.id, getattr(g, 'anchor_side', '-') or '-', g.refs))
    print(' 边带:', report.get('band'))
    print(' 消叠移动:', fixed, 'bbox', report['bbox'])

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
    _apply = args[args.index('--apply') + 1] if '--apply' in args else None
    _zones = args[args.index('--zones') + 1] if '--zones' in args else None
    _ui = args[args.index('--ui') + 1] if '--ui' in args else None
    _keep = ()
    if '--keep' in args:
        _keep = tuple(x.strip() for x in args[args.index('--keep') + 1].split(',') if x.strip())
    elif os.environ.get('YOLOPCB_KEEP'):
        _keep = tuple(x.strip() for x in os.environ['YOLOPCB_KEEP'].split(',') if x.strip())
    _l1shelf = '--l1-shelf' in args
    _sgap = float(args[args.index('--shelf-gap') + 1]) if '--shelf-gap' in args else 300.0
    _compact = '--no-compact' not in args
    main(_in, _out, _apply, _zones, _ui, _keep, l1_shelf=_l1shelf, shelf_gap=_sgap,
         compact=_compact)
