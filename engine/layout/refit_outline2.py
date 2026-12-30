import json
import math
import os
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
import engine_v03 as E
import legalize as LZ

MM = 39.3701
EDGE_MARGIN = 3 * MM
ATTACH_TOL = 3 * MM    # 连接器包围盒离旧板框 3mm 以内才算"贴着这条边"
STALE_SLACK = 8 * MM   # 旧框任一方向比内容大出 8mm 以上，就认为它是过期框
HOLE_INSET = 4 * MM
HOLE_KEEPOUT = 2.5 * MM
KEEP_MIN = HOLE_KEEPOUT + 25
ZONE = HOLE_INSET + HOLE_KEEPOUT
snap = lambda v: round(v / 5) * 5


def plan(cur, moves):
    """纯算法：给定 seed 与各件新位置，返回 {outline, holes, moves}（mil）。

    KiCad 侧直接拿返回值用 pcbnew 落盘，不再生成 EasyEDA 的 apply JS。
    """
    cur = json.loads(json.dumps(cur))
    old_outline = cur.get('outline')
    moves = dict(moves)
    # 焊盘在 seed 里是按"导出姿态"记的绝对坐标：必须先按原姿态归一化偏移，
    # 再按目标位置/旋转重新合成绝对坐标。直接改器件 x/y 会让每个焊盘偏移变成
    # 两位数的毫米级垃圾，包围盒跟着失真（实测 48x31mm 的内容算出 78x96mm 的框）。
    offsets = LZ._pose_offsets(cur)
    b = LZ._board_at(cur, moves, offsets)

    def content_bbox():
        minx = min(b.bbox(r, *b.pos[r])[0] for r in b.comps)
        miny = min(b.bbox(r, *b.pos[r])[1] for r in b.comps)
        maxx = max(b.bbox(r, *b.pos[r])[2] for r in b.comps)
        maxy = max(b.bbox(r, *b.pos[r])[3] for r in b.comps)
        return minx, miny, maxx, maxy

    if old_outline:
        # 旧板框只有在"基本上是现在这块内容的框"时才可信。从网表新建的板带着一块
        # 初始摆放用的默认框，内容被重排后两者能差几十毫米；此时若还按贴边继承，
        # 会把整条边钉在旧框上（实测内容 48x31mm 的板出 78x96mm 的框）。
        box = content_bbox()
        # 任一方向的旧框边离内容边超过 8mm 就认为它过期——无论偏大还是偏小。
        # 正常的板框只是比内容外扩 3mm 边距；初始摆放用的默认框能大出几十毫米。
        stale = (abs(box[0] - old_outline['left']) > STALE_SLACK
                 or abs(box[2] - old_outline['right']) > STALE_SLACK
                 or abs(box[1] - old_outline['top']) > STALE_SLACK
                 or abs(box[3] - old_outline['bottom']) > STALE_SLACK)
        if stale:
            print('  [outline] 旧板框与内容相差过大，忽略旧框')
            old_outline = None

    attached = set()
    for r in b.comps:
        if not r.startswith(E.EDGE_PREFIX):
            continue
        bx = b.bbox(r, *b.pos[r])
        cx, cy = (bx[0] + bx[2]) / 2, (bx[1] + bx[3]) / 2
        if old_outline:
            # 用封装包围盒的边到板框边的距离判断"是否真的贴边"，而不是中心点。
            # 从网表新建的板带的是一块大默认框，若按"最近边"判断，会把整块板的
            # 某条边钉在几十毫米外的旧框上，板子面积直接翻倍。
            dl, dr = bx[0] - old_outline['left'], old_outline['right'] - bx[2]
            dt, db = bx[1] - old_outline['top'], old_outline['bottom'] - bx[3]
            gaps = ((max(dl, 0.0), 'l'), (max(dr, 0.0), 'r'),
                    (max(dt, 0.0), 't'), (max(db, 0.0), 'b'))
            gap, side = min(gaps)
            if gap <= ATTACH_TOL:
                attached.add(side)
        else:
            attached.add('l')

    def provisional():
        minx, miny, maxx, maxy = content_bbox()
        left = minx - EDGE_MARGIN
        right = maxx + EDGE_MARGIN
        top = miny - EDGE_MARGIN
        bottom = maxy + EDGE_MARGIN
        if old_outline:
            if 'l' in attached:
                left = min(old_outline['left'], left)
            if 'r' in attached:
                right = max(old_outline['right'], right)
            if 't' in attached:
                top = min(old_outline['top'], top)
            if 'b' in attached:
                bottom = max(old_outline['bottom'], bottom)
        return left, top, right, bottom

    evacuated = []
    for _round in range(8):
        left, top, right, bottom = provisional()
        zones = [
            (left, top, 'tl'), (right - ZONE, top, 'tr'),
            (left, bottom - ZONE, 'bl'), (right - ZONE, bottom - ZONE, 'br'),
        ]
        viol = {}
        for r in list(b.movable):
            for pd in b.pads[r]:
                q = E.pad_pos_p(pd, b.pos[r][2], b.pos[r][0], b.pos[r][1])
                for zx, zy, zname in zones:
                    if zx - 10 <= q[0] <= zx + ZONE + 10 and zy - 10 <= q[1] <= zy + ZONE + 10:
                        viol[r] = zname
        if not viol:
            break
        for r, zname in viol.items():
            x, y, rot_ = b.pos[r]
            bx = b.bbox(r, x, y, rot_)
            bcx = (bx[0] + bx[2]) / 2
            bcy = (bx[1] + bx[3]) / 2
            cands = []
            for zx, zy, zn in zones:
                if zn != zname:
                    continue
                if zx <= bcx <= zx + ZONE:
                    cands.append((x + ((zx + ZONE + 30) - bx[0]), y))
                    cands.append((x - (bx[2] - (zx - 30)), y))
                if zy <= bcy <= zy + ZONE:
                    cands.append((x, y + ((zy + ZONE + 30) - bx[1])))
                    cands.append((x, y - (bx[3] - (zy - 30))))
            best = None
            for nx, ny in cands:
                d, _ = b.try_move(r, snap(nx), snap(ny), rot_)
                if best is None or d < best[0]:
                    best = (d, snap(nx), snap(ny))
            if best:
                b.commit(r, best[1], best[2], rot_, b.try_move(r, best[1], best[2], rot_)[1])
                moves[r] = {'x': best[1], 'y': best[2], 'rot': rot_}
                evacuated.append((r, zname, round(best[0], 1)))

    left, top, right, bottom = provisional()
    for _ in range(8):
        changed = False
        for hx, hy, e1, e2 in (
            (left + HOLE_INSET, top + HOLE_INSET, 'l', 't'),
            (right - HOLE_INSET, top + HOLE_INSET, 'r', 't'),
            (left + HOLE_INSET, bottom - HOLE_INSET, 'l', 'b'),
            (right - HOLE_INSET, bottom - HOLE_INSET, 'r', 'b'),
        ):
            # 只沿 y 向外扩（x 方向内容通常已顶到板边，扩 x 会把板子撑宽且无效）
            need_y = 0.0
            for r in b.comps:
                for pd in b.pads[r]:
                    q = E.pad_pos_p(pd, b.pos[r][2], b.pos[r][0], b.pos[r][1])
                    dx, dy = hx - q[0], hy - q[1]
                    d = math.hypot(dx, dy)
                    if d < KEEP_MIN and abs(dx) < KEEP_MIN:
                        need_y = max(need_y, math.sqrt(KEEP_MIN ** 2 - dx * dx) - abs(dy))
            if need_y > 0.5:
                if e2 == 't':
                    top -= need_y
                else:
                    bottom += need_y
                changed = True
        if not changed:
            break

    left, right, top, bottom = snap(left), snap(right), snap(top), snap(bottom)
    holes = [
        {'x': snap(left + HOLE_INSET), 'y': snap(top + HOLE_INSET), 'diameter': 118.11},
        {'x': snap(right - HOLE_INSET), 'y': snap(top + HOLE_INSET), 'diameter': 118.11},
        {'x': snap(left + HOLE_INSET), 'y': snap(bottom - HOLE_INSET), 'diameter': 118.11},
        {'x': snap(right - HOLE_INSET), 'y': snap(bottom - HOLE_INSET), 'diameter': 118.11},
    ]
    print('evacuated:', evacuated)
    if old_outline:
        print(f"old outline: {old_outline['right'] - old_outline['left']:.0f} x {old_outline['bottom'] - old_outline['top']:.0f}")
    print(f"new outline: {right - left:.0f} x {bottom - top:.0f}  ({left},{top})-({right},{bottom})")
    print('holes:', [(h['x'], h['y']) for h in holes])

    out = {'outline': {'left': left, 'top': top, 'right': right, 'bottom': bottom}, 'holes': holes, 'moves': moves}
    return out


def main(in_path, opt_path, apply_path=None):
    """CLI：保留原 EasyEDA 用法（生成 apply JS），KiCad 侧只用 plan()。"""
    cur = json.load(open(in_path, encoding='utf-8'))
    opt = json.load(open(opt_path, encoding='utf-8'))
    moves = opt.get('moves') or opt.get('placements') or {}
    out = plan(cur, moves)
    moves, holes = out['moves'], out['holes']
    base = os.path.dirname(os.path.abspath(in_path))
    json.dump(out, open(os.path.join(base, 'refit.json'), 'w', encoding='utf-8'),
              ensure_ascii=False, indent=1)
    if not apply_path:
        print('refit plan ->', os.path.join(base, 'refit.json'))
        return out
    js = f"""const MOVES = {json.dumps(moves, ensure_ascii=False)};
const OUTLINE = {json.dumps(out['outline'], ensure_ascii=False)};
const HOLES = {json.dumps(holes, ensure_ascii=False)};
const log = [];
await eda.dmt_EditorControl.openDocument('33bad2084ddedd9a');
await new Promise(r => setTimeout(r, 1000));
const comps = await eda.pcb_PrimitiveComponent.getAll();
const byRef = {{}};
for (const c of comps) byRef[c.designator] = c;
let moved = 0;
for (const ref in MOVES) {{
  const c = byRef[ref];
  if (!c) {{ log.push(ref + ' not found'); continue; }}
  try {{ await eda.pcb_PrimitiveComponent.modify(c.primitiveId, {{ x: MOVES[ref].x, y: MOVES[ref].y, rotation: MOVES[ref].rot }}); moved++; }}
  catch (e) {{ log.push(ref + ' ERR ' + e.message); }}
}}
log.push('moves applied: ' + moved);
const oldLines = await eda.pcb_PrimitiveLine.getAll(undefined, 11);
if (oldLines && oldLines.length) {{ await eda.pcb_PrimitiveLine.delete(oldLines.map(l => l.primitiveId)); }}
const allPads = await eda.pcb_PrimitivePad.getAll();
const mhPads = (allPads || []).filter(p => p.padNumber === 'MH');
if (mhPads.length) {{ await eda.pcb_PrimitivePad.delete(mhPads.map(p => p.primitiveId)); }}
const o = OUTLINE;
const segs = [[o.left, o.top, o.right, o.top], [o.right, o.top, o.right, o.bottom], [o.right, o.bottom, o.left, o.bottom], [o.left, o.bottom, o.left, o.top]];
for (const s of segs) {{ await eda.pcb_PrimitiveLine.create('', 11, s[0], s[1], s[2], s[3], 10, false); }}
log.push('outline drawn');
for (const h of HOLES) {{
  await eda.pcb_PrimitivePad.create(12, 'MH', h.x, h.y, 0, ['ELLIPSE', h.diameter, h.diameter], '', ['ROUND', h.diameter], 0, 0, 0, false, 0);
}}
log.push('holes: ' + HOLES.length);
await eda.pcb_Document.save('33bad2084ddedd9a');
return log;
"""
    open(apply_path, 'w', encoding='utf-8').write(js)
    print('apply js ->', apply_path)


if __name__ == '__main__':
    main(sys.argv[1], sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else None)
