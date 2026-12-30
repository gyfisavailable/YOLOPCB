# -*- coding: utf-8 -*-
"""YOLOPCB × KiCad 平台适配层（M1 spike 内核）

职责：.kicad_pcb <-> seed 交换格式（与 EasyEDA 侧 export_with_holes.js 同构）。
原则：本文件只做"平台方言翻译"；布局/布线算法一律不在这里（那些属于共享核心）。

单位：seed = mil（浮点），KiCad 内部 = nm（pcbnew.FromMils / ToMils）。

旋转约定（2026-10-17 实测标定，勿凭记忆改）：
  - KiCad SetOrientationDegrees(a) 的焊盘几何映射 M_kicad(a)，实测 M_kicad(90):(x,y)->(y,-x)
  - engine_v04.rot_pt(s) 为 rot_pt(90):(x,y)->(-y,x) = M_kicad(-90)
  - 即 rot_pt(s) == M_kicad(-s)  =>  seed_rot = (-kicad_deg) % 360（自逆，双向同式）
  - 该结论由 run_spike 的 pad 级回环验收背书（每个焊盘位置差 < 0.01mil）
"""
import json
import math
from pathlib import Path

import pcbnew as P

MM = 1 / 25.4  # mil -> mm


def load_cfg():
    """Runtime paths come from the bundled package (engine/paths.py).

    The original build read ~/.yolopcb/kicad.json + runtime.json; a portable
    copy must not depend on the host machine, so the config is derived from
    this file's location unless YOLOPCB_KICAD_ROOT / YOLOPCB_FREEROUTING say
    otherwise.
    """
    import sys
    from pathlib import Path as _P
    engine = _P(__file__).resolve().parents[1]
    if str(engine) not in sys.path:
        sys.path.insert(0, str(engine))
    import paths
    cfg = paths.runtime_config()
    cfg['runtime'] = dict(cfg['freerouting'], **cfg)
    return cfg


# ---------------------------------------------------------------- 单位 / 旋转
def mil(nm_v):
    return float(P.ToMils(int(nm_v)))


def nm(mil_v):
    return int(P.FromMils(float(mil_v)))


def k2s_rot(deg):
    """KiCad 角度 -> seed 角度"""
    return int(round(-float(deg))) % 360


def s2k_rot(deg):
    """seed 角度 -> KiCad 角度（与 k2s_rot 同一式，自逆）"""
    return int(round(-float(deg))) % 360


def snap5(v):
    return round(float(v) / 5.0) * 5.0


# ---------------------------------------------------------------- 查询
def find_fp(board, ref):
    for fp in board.GetFootprints():
        if fp.GetReference() == ref:
            return fp
    return None


def fp_edaname(fp):
    try:
        if fp.HasField('YOLOPCB_FP'):
            return fp.GetFieldText('YOLOPCB_FP')
    except Exception:
        pass
    return str(fp.GetFPID().GetLibItemName())


def courtyard_local(fp):
    """封装 courtyard 的本地盒 (x0,y0,x1,y1)，单位 mil，Y 向下（与 seed 一致）。

    courtyard 是 KiCad 自带的"占位+焊接余量"边界，也是 DRC 判定 courtyard 重叠的依据，
    比"焊盘外扩 + 按封装名猜本体尺寸"可靠得多：后者遇到官方库命名就会猜错
    （SOIC-16 曾被当成 5.0x4.0mm，实际 3.9x9.9mm）。
    """
    boxes = []
    try:
        fp.BuildCourtyardCaches()
    except Exception:
        return None
    for layer in (P.F_CrtYd, P.B_CrtYd):
        try:
            poly = fp.GetCourtyard(layer)
        except Exception:
            continue
        if poly is None or not poly.OutlineCount():
            continue
        bb = poly.BBox()
        boxes.append(bb)
    if not boxes:
        return None
    left = min(box.GetLeft() for box in boxes)
    top = min(box.GetTop() for box in boxes)
    right = max(box.GetRight() for box in boxes)
    bottom = max(box.GetBottom() for box in boxes)
    pos = fp.GetPosition()
    kdeg = fp.GetOrientationDegrees()
    xs, ys = [], []
    for corner in ((left, top), (right, top), (right, bottom), (left, bottom)):
        lx, ly = rot_pt(corner[0] - pos.x, corner[1] - pos.y, -kdeg)
        xs.append(mil(lx)); ys.append(mil(ly))
    return [round(min(xs), 1), round(min(ys), 1), round(max(xs), 1), round(max(ys), 1)]


def rot_pt(x, y, deg):
    """与 layout 引擎一致的旋转（90°: (x,y)->(y,-x)）"""
    r = deg % 360
    if r == 0:
        return (x, y)
    if r == 90:
        return (y, -x)
    if r == 180:
        return (-x, -y)
    if r == 270:
        return (-y, x)
    t = math.radians(r)
    c, s = math.cos(t), math.sin(t)
    return (x * c + y * s, -x * s + y * c)


# ---------------------------------------------------------------- 导出 seed
def export_seed(board):
    """板 -> seed（与 EasyEDA export_with_holes.js 输出同构）"""
    out = {'components': [], 'nets': {}, 'holes': [], 'outline': None,
           'tracks': [], 'copperVias': []}
    for fp in board.GetFootprints():
        ref = fp.GetReference()
        if not ref or ref.startswith('#'):
            continue
        pos = fp.GetPosition()
        kdeg = fp.GetOrientationDegrees()
        item = {'ref': ref, 'x': mil(pos.x), 'y': mil(pos.y),
                'rot': k2s_rot(kdeg), 'pads': [], 'fp': fp_edaname(fp),
                'crt': courtyard_local(fp)}
        if item['crt'] is None:
            item.pop('crt')
        for pad in fp.Pads():
            pp = pad.GetPosition()
            if pad.GetAttribute() == P.PAD_ATTRIB_NPTH:
                out['holes'].append({'x': mil(pp.x), 'y': mil(pp.y)})
                continue
            sz = pad.GetSize()
            w, h = mil(sz.x), mil(sz.y)
            try:
                pdeg = float(pad.GetOrientationDegrees())
            except Exception:
                pdeg = 0.0
            t = math.radians(float(kdeg) + pdeg)
            c, s = abs(math.cos(t)), abs(math.sin(t))
            hx = (c * w + s * h) / 2.0
            hy = (s * w + c * h) / 2.0
            on_f = pad.IsOnLayer(P.F_Cu)
            on_b = pad.IsOnLayer(P.B_Cu)
            layer = 12 if (on_f and on_b) else (1 if on_f else (2 if on_b else None))
            pnet = pad.GetNetname()
            item['pads'].append({'n': pad.GetNumber(), 'x': mil(pp.x), 'y': mil(pp.y),
                                 'net': pnet, 'layer': layer,
                                 'pw': w, 'ph': h, 'hx': hx, 'hy': hy})
            if pnet:
                key = ref + '.' + pad.GetNumber()
                lst = out['nets'].setdefault(pnet, [])
                if key not in lst:
                    lst.append(key)
        out['components'].append(item)

    for it in board.GetTracks():
        net = it.GetNetname()
        if not net:
            continue
        if isinstance(it, P.PCB_VIA):
            p = it.GetPosition()
            out['copperVias'].append({'net': net, 'x': mil(p.x), 'y': mil(p.y)})
        elif it.GetLayer() in (P.F_Cu, P.B_Cu):
            a, b = it.GetStart(), it.GetEnd()
            out['tracks'].append({'net': net,
                                  'layer': 1 if it.GetLayer() == P.F_Cu else 2,
                                  'a': [mil(a.x), mil(a.y)], 'b': [mil(b.x), mil(b.y)],
                                  'w': mil(it.GetWidth())})

    xs, ys, cnt = [], [], 0
    for d in board.GetDrawings():
        if isinstance(d, P.PCB_SHAPE) and d.GetLayer() == P.Edge_Cuts:
            bb = d.GetBoundingBox()
            xs += [mil(bb.GetLeft()), mil(bb.GetRight())]
            ys += [mil(bb.GetTop()), mil(bb.GetBottom())]
            cnt += 1
    if xs:
        out['outline'] = {'left': min(xs), 'top': min(ys),
                          'right': max(xs), 'bottom': max(ys), 'count': cnt}
    return out


# ---------------------------------------------------------------- 回写
def apply_placements(board, placements):
    """placements {ref: {x,y,rot}}（mil，seed 约定）-> 板"""
    n = 0
    missing = []
    for ref, mv in placements.items():
        fp = find_fp(board, ref)
        if fp is None:
            missing.append(ref)
            continue
        fp.SetPosition(P.VECTOR2I(nm(mv['x']), nm(mv['y'])))
        fp.SetOrientationDegrees(s2k_rot(mv.get('rot', 0)))
        n += 1
    return {'applied': n, 'missing': missing}


def set_outline(board, left, top, right, bottom, width_mm=0.1):
    """替换 Edge_Cuts 为单个矩形（mil 入参）"""
    for d in list(board.GetDrawings()):
        if isinstance(d, P.PCB_SHAPE) and d.GetLayer() == P.Edge_Cuts:
            board.Remove(d)
    sh = P.PCB_SHAPE(board)
    sh.SetShape(P.SHAPE_T_RECT)
    sh.SetStart(P.VECTOR2I(nm(left), nm(top)))
    sh.SetEnd(P.VECTOR2I(nm(right), nm(bottom)))
    sh.SetLayer(P.Edge_Cuts)
    sh.SetWidth(P.FromMM(width_mm))
    board.Add(sh)


def place_diffs(a, b, tol=0.51):
    """比较两个 placements 字典 {ref:{x,y,rot}}，返回差异列表（位置 mil / 角度°）"""
    diffs = []
    for ref, mv in a.items():
        mv2 = b.get(ref)
        if not mv2:
            diffs.append({'ref': ref, 'err': 'missing'})
            continue
        dx = abs(mv['x'] - mv2['x'])
        dy = abs(mv['y'] - mv2['y'])
        dr = (mv['rot'] - mv2['rot']) % 360
        dr = min(dr, 360 - dr)
        if dx > tol or dy > tol or dr > tol:
            diffs.append({'ref': ref, 'dx': round(dx, 2), 'dy': round(dy, 2), 'drot': round(dr, 1)})
    return diffs


def content_bbox(seed, margin_mil=118.11):
    """内容包围盒（含焊盘半尺寸）+ 3mm 边距，5mil 外扩取整"""
    xs, ys = [], []
    for c in seed['components']:
        for p in c['pads']:
            hx = p.get('hx') or 0.0
            hy = p.get('hy') or 0.0
            xs += [p['x'] - hx, p['x'] + hx]
            ys += [p['y'] - hy, p['y'] + hy]
    if not xs:
        return None
    l = math.floor((min(xs) - margin_mil) / 5.0) * 5.0
    t = math.floor((min(ys) - margin_mil) / 5.0) * 5.0
    r = math.ceil((max(xs) + margin_mil) / 5.0) * 5.0
    b = math.ceil((max(ys) + margin_mil) / 5.0) * 5.0
    return (l, t, r, b)


def fix_ref_silk(board, pad_margin_mil=8.0, max_try=6):
    """位号丝印自动避让（确定性；返回被移动的位号列表）：
    1) 全部位号水平化（KeepUpright）；
    2) 压焊盘（含 8mil 边距）或与其他位号叠压的，移到器件外围空位
       （上/下/左/右 × 10mil 起逐档外推 25mil，取第一个无碰撞位）。
    背景：视觉评审实测 J1 压 SW2 焊盘、Y1+C1 / C3+U1 / J2+C8 叠字——默认位号位置
    是按单封装调的，全板拼起来后才会互撞，故在应用阶段统一过一遍。"""
    pad_m = nm(pad_margin_mil)
    pads = []
    for fp in board.GetFootprints():
        for pad in fp.Pads():
            b = pad.GetBoundingBox()
            pads.append((b.GetLeft() - pad_m, b.GetTop() - pad_m,
                         b.GetRight() + pad_m, b.GetBottom() + pad_m))
    placed = []
    moved = []
    eb = board.GetBoardEdgesBoundingBox()
    em = nm(6.0)
    inb = (eb.GetLeft() + em, eb.GetTop() + em, eb.GetRight() - em, eb.GetBottom() - em)

    def inside(bx):
        return bx[0] >= inb[0] and bx[1] >= inb[1] and bx[2] <= inb[2] and bx[3] <= inb[3]

    def hit(bx):
        l, t, r, b = bx
        for (pl, pt, pr, pb) in pads:
            if l < pr and pl < r and t < pb and pt < b:
                return True
        for (pl, pt, pr, pb) in placed:
            if l < pr and pl < r and t < pb and pt < b:
                return True
        return False

    def bb(txt):
        b = txt.GetBoundingBox()
        return (b.GetLeft(), b.GetTop(), b.GetRight(), b.GetBottom())

    for fp in sorted(board.GetFootprints(), key=lambda f: str(f.GetReference())):
        txt = fp.Reference()
        try:
            if not txt.IsVisible():
                continue
        except Exception:
            pass
        try:
            txt.SetTextAngle(P.EDA_ANGLE(0, P.DEGREES_T))
        except Exception:
            try:
                txt.SetTextAngleDegrees(0)
            except Exception:
                pass
        try:
            txt.SetKeepUpright(True)
        except Exception:
            pass
        try:
            fb = fp.GetBoundingBox(False, False)
        except TypeError:
            fb = fp.GetBoundingBox()
        cur = bb(txt)
        if not hit(cur) and inside(cur):
            placed.append(cur)
            continue
        tw = cur[2] - cur[0]
        th = cur[3] - cur[1]
        cx = (fb.GetLeft() + fb.GetRight()) // 2
        cy = (fb.GetTop() + fb.GetBottom()) // 2
        done = False
        fallback = None
        for k in range(max_try):
            off = nm(10.0) + k * nm(25.0)
            for (px, py) in ((cx, fb.GetTop() - off - th // 2),
                             (cx, fb.GetBottom() + off + th // 2),
                             (fb.GetLeft() - off - tw // 2, cy),
                             (fb.GetRight() + off + tw // 2, cy)):
                txt.SetPosition(P.VECTOR2I(int(px), int(py)))
                nb = bb(txt)
                if not inside(nb):
                    continue
                if fallback is None:
                    fallback = nb
                if not hit(nb):
                    placed.append(nb)
                    moved.append(str(fp.GetReference()))
                    done = True
                    break
            if done:
                break
        if not done:
            # 兜底：首个板内候选（允许压焊盘）；都没有则原位
            if fallback is None:
                txt.SetPosition(P.VECTOR2I(cur[0] + tw // 2, cur[1] + th // 2))
                placed.append(cur)
            else:
                placed.append(fallback)
                moved.append(str(fp.GetReference()))
    return moved
