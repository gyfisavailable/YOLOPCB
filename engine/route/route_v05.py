# -*- coding: utf-8 -*-
"""v05 布线流程（KiCad 侧，单命令可重放）：
  清板重置 -> 关键网预布(PA12/+3V3->U1.9) -> 规则注入(DSN) -> Freerouting v2.4.1
  -> SES 剥 GND -> 回导 -> 补预布 -> 悬空孔清理 -> GND 双面铺铜+缝合 -> DRC -> 报告/渲染
用法（kicad-mcp venv）:
  python route_v05.py [--mp 30] [--skip-fr] [--drc-only]
产物（projects/kicad/stm32f103c8t6_spike/v05_route/）:
  board.dsn / board_patched.dsn / board.ses / drc.json / route_report.json
  routed_preview.png / routed_zoom_*.png

约定（2026-10-18 与用户确认）：
  间距 8mil(0.2mm) / 信号线 10mil(0.254mm) / 电源线(+3V3,+5V) 20mil(0.508mm) / 过孔 0.6-0.3mm
  GND 不进 Freerouting（SES 剥离），由双面铺铜 + 热焊盘 + 缝合孔承担
  实测坑：
  - FR 是确定性算法（同输入同输出）；对 PA12 存在确定性"漏布"（SES 无 PA12）→ 关键网预布
  - FR 对 +3V3->U1.9 也会留 1 处 unrouted → 一并预布（via 入焊盘 9 + B.Cu 绕行至 C7.1）
  - DSN 原生导出默认类 width=200um，需把**所有** (width 200) 替换为 254（结构+类）
  - FR 会在 QFP 密集处把线压到 150um（工艺可接受）→ 板规则 min_track_width 定 0.15
"""
import json
import math
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ENGINE = HERE.parent
WS = ENGINE.parent
sys.path[:0] = [str(HERE), str(ENGINE / 'adapter')]
try:
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
except Exception:
    pass
import kicad_io as K          # noqa: E402
import pcbnew as P            # noqa: E402

cfg = K.load_cfg()
FR = {'executable': cfg['freerouting']['executable']}


def _default_project():
    """工程目录默认取 YOLOPCB_PROJECT 或当前目录（不绑定任何样例板）。"""
    folder = Path(os.environ.get('YOLOPCB_PROJECT') or Path.cwd()).resolve()
    boards = sorted(folder.glob('*.kicad_pcb'))
    board = boards[0] if len(boards) == 1 else folder / 'board.kicad_pcb'
    return folder, board


PROJ, BOARD = _default_project()
PRO = BOARD.with_suffix('.kicad_pro')
WORK = PROJ / 'v05_route'


def _apply_cli_paths():
    """--proj / --board 让同一套脚本能跑别的板（默认取当前工程目录）。"""
    global PROJ, BOARD, PRO, WORK
    a = sys.argv[1:]
    if '--proj' in a:
        PROJ = Path(a[a.index('--proj') + 1])
        if not PROJ.is_absolute():
            PROJ = WS / PROJ
        if '--board' in a:
            BOARD = PROJ / a[a.index('--board') + 1]
        else:
            boards = sorted(PROJ.glob('*.kicad_pcb'))
            if len(boards) == 1:
                BOARD = boards[0]
            elif (PROJ / BOARD.name).exists():
                BOARD = PROJ / BOARD.name
            else:
                BOARD = PROJ / 'board.kicad_pcb'
        PRO = BOARD.with_suffix('.kicad_pro')
        WORK = PROJ / 'v05_route'


def _load_route_cfg():
    """工程目录下的 route_cfg.json 覆盖板级预布表（坐标无关的写法）。"""
    f = PROJ / 'route_cfg.json'
    if not f.exists():
        return
    c = json.loads(f.read_text(encoding='utf-8'))
    global POWER_STAR_NET, POWER_STAR_HUB, POWER_STAR_SPOKES, GND_PRELINKS
    global GND_STUB_PADS, SOLID_PADS, FIX_TRACKS, PRE_ROUTES, POST_FIX_TARGETS
    ps = c.get('power_star') or {}
    if ps.get('net'):
        POWER_STAR_NET = ps['net']
    if ps.get('hub'):
        POWER_STAR_HUB = ps['hub']
    if ps.get('spokes'):
        POWER_STAR_SPOKES = [tuple(s) for s in ps['spokes']]
    if 'gnd_prelinks' in c:
        GND_PRELINKS = [(tuple(a), tuple(b)) for a, b in c['gnd_prelinks']]
    if 'gnd_stub_pads' in c:
        GND_STUB_PADS = [tuple(s) for s in c['gnd_stub_pads']]
    if 'solid_pads' in c:
        SOLID_PADS = [tuple(s) for s in c['solid_pads']]
    if 'fix_tracks' in c:
        FIX_TRACKS = [tuple(t) for t in c['fix_tracks']]
    if 'pre_routes' in c:
        PRE_ROUTES = [tuple(t) for t in c['pre_routes']]
    if 'post_fix_targets' in c:
        POST_FIX_TARGETS = [tuple(t) for t in c['post_fix_targets']]


_apply_cli_paths()

GND = 'GND'
PWR_NETS = ('+3V3', '+5V')
KEEP_GND = True          # 保留 FR 的 GND 走线（铺铜穿不过密集 QFP 网格，VSS 焊盘靠它接地；
#                          2026-10 定稿：与 EasyEDA 侧"剥 GND"相反，原因见 README 流程节）
# 2026-10-18 用户定向：GND 不进 FR——DSN 阶段剥掉 GND 网络（铺铜+缝合+孤岛桥接承担 GND）。
# 实测：FR 残留从 6-8 连降到 3 连、违规 6→0、score 930→958；GND 墙封死信号脚口的问题随之消失。
GND_IN_FR = False
W_DEFAULT_UM = 254
W_PWR_UM = 508
ZONE_INSET_MM = 0.65    # 0.55→0.65：桥接目标点/铺铜角离板边 ≥0.5 规则线留余量
FIX_W = 0.254            # 预布线宽（mm）
PWR_W = 0.508

# 关键网预布（mm 坐标；终点/顶点在焊盘中心或焊盘内）
# 这是板级数据：默认留空，由 <项目>/route_cfg.json 的 fix_tracks 提供。
# 原 STM32F103 Type-C 板（PA5 逃生段等）的取值见 engine/route/profiles/stm32f103_typec.json。
FIX_TRACKS = []
FIX_VIAS = []

# +3V3 星形电源网（用户偏好 2026-10-18）：芯片下方 B.Cu 汇聚，
# 各电源脚/就近去耦短逃逸→过孔→星形主干，表面引脚行列不再被电源线占用。
# +3V3 星形电源网同样是板级数据：默认关闭（spokes 为空即跳过），
# 由 route_cfg.json 的 power_star 提供 net / hub / spokes。
POWER_STAR_NET = None
POWER_STAR_HUB = None
POWER_STAR_SPOKES = []
# 星形热焊盘修复（SMD GND 焊盘改全连接）
SOLID_PADS = []
# GND 短桩（2026-10-18）：FULL 连接的 VSS 焊盘会在密集引脚列内形成"私人铺铜泡"，
# 四周被 FR 走线夹死 → 从焊盘沿列中缝向芯片内侧打一条短桩，接入主管铺铜。
# （U1.23/C5.2/C6.2 的口袋太死、桩不够——改为 0.5 阶段"GND 预连"处理，见下）
GND_STUB_PADS = []

# GND 预连（2026-10-18）：口袋风险焊盘在 0.5 空板阶段就直连到最近的真实 GND 焊盘
# （真实连接 → FR 会保留；后续 FR 怎么布都封不死它们的地）。
GND_PRELINKS = []


def same_net(a, b):
    """网络名等价比对：KiCad 会用 '/GND'、'/usb/GND' 这种带层级的名字。"""
    if not a or not b:
        return False
    ba, bb = a.lstrip('/'), b.lstrip('/')
    return ba == bb or ba.endswith('/' + bb) or bb.endswith('/' + ba)


def find_net(board, name):
    """按裸名解析网络：KiCad 常把网络存成 '/GND'、'/VBUS_IN' 这种带斜杠的名字。"""
    if not name:
        return None
    net = board.FindNet(name)
    if net is not None:
        return net
    bare = name.lstrip('/')
    for candidate in (bare, '/' + bare):
        net = board.FindNet(candidate)
        if net is not None:
            return net
    for netcode, info in board.GetNetInfo().NetsByNetcode().items():
        netname = info.GetNetname().lstrip('/')
        if netname == bare or netname.endswith('/' + bare):
            return info
    return None


def _pt(x_mm, y_mm):
    return P.VECTOR2I(P.FromMM(x_mm), P.FromMM(y_mm))


def _seg_dist_mm(p, a, b):
    ax, ay, bx, by, px, py = a.x, a.y, b.x, b.y, p.x, p.y
    dx, dy = bx - ax, by - ay
    L2 = dx * dx + dy * dy
    if L2 == 0:
        return ((px - ax) ** 2 + (py - ay) ** 2) ** 0.5 / 1e6
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / L2))
    qx, qy = ax + t * dx, ay + t * dy
    return ((px - qx) ** 2 + (py - qy) ** 2) ** 0.5 / 1e6


def _dist_mm(p, q):
    return ((p.x - q.x) ** 2 + (p.y - q.y) ** 2) ** 0.5 / 1e6


# ---------------------------------------------------------------- 板重置 / 预布
BASELINE = PROJ / 'v05_layout_baseline.kicad_pcb'


def reset_board():
    """工作板恢复为纯布局：从"布局基线板"整文件拷贝
    （pcbnew 的批量 board.Remove 会触发 SWIG 崩溃，一律避免在 python 里删除对象；
      基线缺失时先跑 run_v05_test.py 生成）"""
    if not BASELINE.exists():
        raise SystemExit('缺少布局基线 %s —— 先运行 platform/kicad/run_v05_test.py 生成'
                         '并复制为 v05_layout_baseline.kicad_pcb' % BASELINE.name)
    shutil.copyfile(str(BASELINE), str(BOARD))
    return True


def ensure_fixes(board):
    """确保关键网预布铜存在（幂等：已有等效铜则跳过）"""
    added = 0
    tracks = [t for t in board.GetTracks() if not isinstance(t, P.PCB_VIA)]
    vias = [t for t in board.GetTracks() if isinstance(t, P.PCB_VIA)]
    for net, lay, (x1, y1), (x2, y2), w in FIX_TRACKS:
        layer = P.F_Cu if lay == 'F' else P.B_Cu
        na, nb = _pt(x1, y1), _pt(x2, y2)
        hit = False
        for t in tracks:
            if (same_net(t.GetNetname(), net) and t.GetLayer() == layer
                    and abs(P.ToMM(t.GetWidth()) - w) < 0.01
                    and ((_dist_mm(t.GetStart(), na) < 0.02 and _dist_mm(t.GetEnd(), nb) < 0.02)
                         or (_dist_mm(t.GetStart(), nb) < 0.02 and _dist_mm(t.GetEnd(), na) < 0.02))):
                hit = True
                break
        if hit:
            continue
        t = P.PCB_TRACK(board)
        t.SetNet(find_net(board, net))
        t.SetLayer(layer)
        t.SetStart(na)
        t.SetEnd(nb)
        t.SetWidth(P.FromMM(w))
        board.Add(t)
        tracks.append(t)
        added += 1
    for net, (x, y) in FIX_VIAS:
        p = _pt(x, y)
        hit = any(same_net(v.GetNetname(), net) and _dist_mm(v.GetPosition(), p) < 0.02 for v in vias)
        if hit:
            continue
        v = P.PCB_VIA(board)
        v.SetNet(find_net(board, net))
        v.SetPosition(p)
        v.SetWidth(P.FromMM(0.6))
        v.SetDrill(P.FromMM(0.3))
        try:
            v.SetViaType(P.VIATYPE_THROUGH)
            v.SetLayerPair(P.F_Cu, P.B_Cu)
        except Exception:
            pass
        board.Add(v)
        vias.append(v)
        added += 1
    return added


# FR 确定性漏布的网络：空板阶段先行预布（同 PA12/PA5 模式）。
# 用户决策（2026-10-18）：不预布 PB8/PB9——留白让 FR 先布，仍未通者交给步骤 5.7
# 的"大网格优先"兜底迷宫。
PRE_ROUTES = []


def apply_pre_routes(board):
    """关键漏布网预布（幂等：已连通则跳过；层组合外循环、相位内循环）"""
    out = []
    for (net, a, b2) in PRE_ROUTES:
        if _same_net_connected(board, net, a, b2):
            out.append({'net': net, 'status': 'already-connected'})
            continue
        combos = [(a[2], b2[2])]
        alt = (a[2], 'B' if b2[2] == 'F' else 'F')
        if alt not in combos:
            combos.append(alt)
        res = None
        tries = 0
        for grid in (0.1, 0.05):
            for (la, lb) in combos:
                for sh in ((0.0, 0.0), (0.5, 0.5), (0.5, 0.0), (0.0, 0.5)):
                    res = maze_route(board, net, (a[0], a[1], la), (b2[0], b2[1], lb),
                                     clr_mm=0.2, grid_mm=grid,
                                     grid_shift=(sh[0] * grid, sh[1] * grid),
                                     via_free_start_mm=0.55)
                    tries += 1
                    if res is not None or tries >= 16:
                        break
                if res is not None or tries >= 16:
                    break
            if res is not None or tries >= 16:
                break
        if res is None:
            out.append({'net': net, 'status': 'no-path'})
            continue
        segs, vias = res
        n = 0
        for lay, pl in segs:
            for p1, p2 in zip(pl[:-1], pl[1:]):
                if abs(p1[0] - p2[0]) < 0.02 and abs(p1[1] - p2[1]) < 0.02:
                    continue
                t = P.PCB_TRACK(board)
                t.SetNet(find_net(board, net))
                t.SetLayer(P.F_Cu if lay == 'F' else P.B_Cu)
                t.SetStart(_pt(*p1))
                t.SetEnd(_pt(*p2))
                t.SetWidth(P.FromMM(0.254))
                board.Add(t)
                n += 1
        for (vx, vy) in vias:
            v = P.PCB_VIA(board)
            v.SetNet(find_net(board, net))
            v.SetPosition(_pt(vx, vy))
            v.SetWidth(P.FromMM(0.6))
            v.SetDrill(P.FromMM(0.3))
            try:
                v.SetViaType(P.VIATYPE_THROUGH)
                v.SetLayerPair(P.F_Cu, P.B_Cu)
            except Exception:
                pass
            board.Add(v)
        out.append({'net': net, 'status': 'routed', 'tracks': n, 'vias': len(vias)})
    return out


# ---------------------------------------------------------------- +3V3 星形预布
def _resolve_hub(board):
    """POWER_STAR_HUB = 'auto' 时：取主芯片正下方（+y 侧）作为 B.Cu 汇点。"""
    if not (isinstance(POWER_STAR_HUB, str)
            and POWER_STAR_HUB.lower() == 'auto'):
        return POWER_STAR_HUB
    fp = board.FindFootprintByReference('U1')
    if fp is None:
        return (51.0, 51.0, 'B')
    p = fp.GetPosition()
    return (P.ToMM(p.x), P.ToMM(p.y) + 5.0, 'B')


def apply_power_star(board):
    """+3V3 星形预布：各电源脚/去耦 -> 迷宫短逃逸+过孔+B.Cu 星形主干 -> 芯片下方汇点。
    在 FR 之前执行（板上只有布局铜，路径最干净），FR 随后只需接远端节点。"""
    if not POWER_STAR_SPOKES or not POWER_STAR_NET:
        return []
    net = POWER_STAR_NET
    hub = _resolve_hub(board)
    out = []
    for (ref, pin) in POWER_STAR_SPOKES:
        fp = board.FindFootprintByReference(ref)
        if fp is None:
            out.append({'spoke': '%s.%s' % (ref, pin), 'status': 'no-footprint'})
            continue
        pad = fp.FindPadByNumber(pin)
        if pad is None:
            out.append({'spoke': '%s.%s' % (ref, pin), 'status': 'no-pad'})
            continue
        p = pad.GetPosition()
        start = (P.ToMM(p.x), P.ToMM(p.y), 'F')
        if _same_net_connected(board, net, start, hub):
            out.append({'spoke': '%s.%s' % (ref, pin), 'status': 'already-connected'})
            continue
        # 链式合流（v3）：终点固定 hub；只允许并到"已与 hub 连通的同网铜"上
        # （否则各臂互相就近并接 → 森林断开)；0.1 网格优先（快），0.05 兜底
        cells, _vc = _net_cell_layers(board, net, 0.1)
        hub_cells = _reach_cells(cells, _vc, hub, 0.1)
        fin = {0: {c for c in hub_cells if 'F' in cells.get(c, ())},
               1: {c for c in hub_cells if 'B' in cells.get(c, ())}}
        fin = fin if (fin[0] or fin[1]) else None
        res = None
        for grid in (0.1, 0.05):
            for sh in ((0.0, 0.0), (0.5, 0.5), (0.5, 0.0), (0.0, 0.5),
                       (0.25, 0.25), (0.75, 0.25), (0.25, 0.75)):
                res = maze_route(board, net, start, hub, clr_mm=0.2, grid_mm=grid,
                                 grid_shift=(sh[0] * grid, sh[1] * grid),
                                 finish_cells=fin, finish_min_mm=1.0)
                if res is not None:
                    break
            if res is not None:
                break
        if res is None:
            out.append({'spoke': '%s.%s' % (ref, pin), 'status': 'no-path'})
            continue
        segs, vias = res
        n = 0
        for lay, pl in segs:
            for a, b2 in zip(pl[:-1], pl[1:]):
                if abs(a[0] - b2[0]) < 0.02 and abs(a[1] - b2[1]) < 0.02:
                    continue
                t = P.PCB_TRACK(board)
                t.SetNet(find_net(board, net))
                t.SetLayer(P.F_Cu if lay == 'F' else P.B_Cu)
                t.SetStart(_pt(*a))
                t.SetEnd(_pt(*b2))
                t.SetWidth(P.FromMM(0.254))
                board.Add(t)
                n += 1
        for (vx, vy) in vias:
            v = P.PCB_VIA(board)
            v.SetNet(find_net(board, net))
            v.SetPosition(_pt(vx, vy))
            v.SetWidth(P.FromMM(0.6))
            v.SetDrill(P.FromMM(0.3))
            try:
                v.SetViaType(P.VIATYPE_THROUGH)
                v.SetLayerPair(P.F_Cu, P.B_Cu)
            except Exception:
                pass
            board.Add(v)
        out.append({'spoke': '%s.%s' % (ref, pin), 'status': 'routed',
                    'tracks': n, 'vias': len(vias)})
    # 星形内部全对全连通自检（把"看着连上"钉死在报告里）
    pts = []
    for (ref, pin) in POWER_STAR_SPOKES:
        fp = board.FindFootprintByReference(ref)
        pad = fp.FindPadByNumber(pin) if fp is not None else None
        if pad is not None:
            q = pad.GetPosition()
            pts.append((P.ToMM(q.x), P.ToMM(q.y), '%s.%s' % (ref, pin)))
    bad = []
    for i in range(len(pts)):
        for j in range(i + 1, len(pts)):
            if not _same_net_connected(board, net, pts[i], pts[j]):
                bad.append('%s~%s' % (pts[i][2], pts[j][2]))
    out.append({'internal_check': 'PASS' if not bad else bad})
    return out


def _net_cell_layers(board, net, step=0.1):
    """同网铜栅格：{(i,j): set('F'/'B')}，另返回"含换层孔（via/THT）"的格子（换层点）"""
    cells = {}
    via_cells = set()

    def add_box(x0, y0, x1, y1, lays):
        for i in range(int(x0 / step), int(x1 / step) + 1):
            for j in range(int(y0 / step), int(y1 / step) + 1):
                cells.setdefault((i, j), set()).update(lays)

    for fp in board.GetFootprints():
        for pad in fp.Pads():
            if not same_net(pad.GetNetname(), net):
                continue
            b = pad.GetBoundingBox()
            try:
                pth = pad.GetAttribute() == P.PAD_ATTRIB_PTH
            except Exception:
                pth = True
            if pth:
                box = (P.ToMM(b.GetLeft()) - 0.05, P.ToMM(b.GetTop()) - 0.05,
                       P.ToMM(b.GetRight()) + 0.05, P.ToMM(b.GetBottom()) + 0.05)
                add_box(*box, ('F', 'B'))
                for i in range(int(box[0] / step), int(box[2] / step) + 1):
                    for j in range(int(box[1] / step), int(box[3] / step) + 1):
                        via_cells.add((i, j))
            else:
                lays = tuple(s for s, pl in (('F', P.F_Cu), ('B', P.B_Cu))
                             if pad.IsOnLayer(pl)) or ('F', 'B')
                add_box(P.ToMM(b.GetLeft()) - 0.05, P.ToMM(b.GetTop()) - 0.05,
                        P.ToMM(b.GetRight()) + 0.05, P.ToMM(b.GetBottom()) + 0.05, lays)
    for t in board.GetTracks():
        if not same_net(t.GetNetname(), net):
            continue
        if isinstance(t, P.PCB_VIA):
            p = t.GetPosition()
            x, y = P.ToMM(p.x), P.ToMM(p.y)
            for i in range(int((x - 0.3) / step), int((x + 0.3) / step) + 1):
                for j in range(int((y - 0.3) / step), int((y + 0.3) / step) + 1):
                    cells.setdefault((i, j), set()).update(('F', 'B'))
                    via_cells.add((i, j))
        else:
            s, e = t.GetStart(), t.GetEnd()
            x1, y1 = P.ToMM(s.x), P.ToMM(s.y)
            x2, y2 = P.ToMM(e.x), P.ToMM(e.y)
            lay = 'F' if t.GetLayer() == P.F_Cu else 'B'
            L = max(1, int(((x1 - x2) ** 2 + (y1 - y2) ** 2) ** 0.5 / (step * 0.5)))
            for k in range(L + 1):
                x = x1 + (x2 - x1) * k / L
                y = y1 + (y2 - y1) * k / L
                add_box(x - step * 0.6, y - step * 0.6, x + step * 0.6, y + step * 0.6,
                        (lay,))
    return cells, via_cells


def _reach_cells(cells, via_cells, pt, step=0.1):
    """从 pt 出发可达的同网格集合（8 邻域 + 仅 via/THT 格可换层）"""
    if not cells:
        return set()
    ci, cj = int(pt[0] / step), int(pt[1] / step)
    starts = []
    for di in (-1, 0, 1):
        for dj in (-1, 0, 1):
            c = (ci + di, cj + dj)
            if c in cells:
                for l in cells[c]:
                    starts.append((c, l))
    if not starts:
        return set()
    seen = set(starts)
    stack = list(starts)
    out = set(c for (c, _l) in starts)
    while stack:
        (c, l) = stack.pop()
        for di in (-1, 0, 1):
            for dj in (-1, 0, 1):
                n = (c[0] + di, c[1] + dj)
                if l in cells.get(n, ()):
                    key = (n, l)
                    if key not in seen:
                        seen.add(key)
                        out.add(n)
                        stack.append(key)
        if c in via_cells:
            l2 = 'B' if l == 'F' else 'F'
            if l2 in cells.get(c, ()):
                key = (c, l2)
                if key not in seen:
                    seen.add(key)
                    stack.append(key)
    return out


def _same_net_connected(board, net, ptA, ptB, step=0.1):
    """分层栅格连通判定（同网铜：焊盘/走线/过孔；换层仅允许在 via/THT 格）"""
    cells, via_cells = _net_cell_layers(board, net, step)
    reached = _reach_cells(cells, via_cells, ptA, step)
    if not reached:
        return False
    cb = (int(ptB[0] / step), int(ptB[1] / step))
    for c in reached:
        if abs(c[0] - cb[0]) <= 1 and abs(c[1] - cb[1]) <= 1:
            return True
    return False


# ---------------------------------------------------------------- 规则
def set_project_rules():
    pro = json.loads(PRO.read_text(encoding='utf-8'))
    ds = pro.setdefault('board', {}).setdefault('design_settings', {})
    rules = ds.setdefault('rules', {})
    rules['min_track_width'] = 0.127         # FR 在 QFP 处挤出 5mil（JLCPCB 标准下限）
    sev = ds.setdefault('rule_severities', {})
    sev['courtyards_overlap'] = 'warning'    # 3 处"庭院毛边"（实际间距 >=0.7mm），见报告
    PRO.write_text(json.dumps(pro, ensure_ascii=False, indent=2), encoding='utf-8')
    return {'min_track_width': 0.127, 'courtyards_overlap': 'warning'}


def export_dsn():
    board = P.LoadBoard(str(BOARD))
    dsn = WORK / 'board.dsn'
    P.ExportSpecctraDSN(board, str(dsn))
    return dsn


def patch_dsn(src, dst):
    """DSN 规则注入：所有 (width 200)->254；+3V3/+5V 拆出 PWR 类（508um）；
    GND_IN_FR=False 时剥掉 GND 网络（FR 不布 GND，铺铜承担）。"""
    t = src.read_text(encoding='utf-8', errors='replace')
    # 结构与默认类的线宽取决于工程规则（0.2 / 0.25 / 0.127 都有可能），
    # 统一归一化到 W_DEFAULT_UM；已有 PWR 类的 508 保持不动。
    t2, n = re.subn(r'\(width (\d+)\)',
                    lambda m: m.group(0) if int(m.group(1)) == W_PWR_UM
                    else '(width %d)' % W_DEFAULT_UM, t)
    assert n >= 2, 'DSN 中未找到至少 2 处 (width ...)（结构 + 默认类）'
    gnd_out = False
    gnd_token = (re.search(r'(?<![\w/])/?' + re.escape(GND) + r'(?![\w/])', t2) or [None])
    gnd_name = gnd_token.group(0) if hasattr(gnd_token, 'group') else GND
    if not GND_IN_FR:
        # 2026-10：GND 必须 network + wiring + class 一起删；只删声明会留下
        # netless GND 线，FR 报 net not found（实测 11 连/70 违规 vs 6 连/2 违规）。
        t2, gnd_out = strip_net(t2, gnd_name)
        t2 = strip_wiring_net(t2, gnd_name)
        t2 = strip_class_net(t2, gnd_name)
    # 板子若已有 PWR 类（KiCad 工程里自建），保留它；否则从 kicad_default
    # 拆出 +3V3/+5V 新建 PWR 类。两种都要保证 GND 已不在 PWR 类里。
    has_pwr = bool(re.search(r'(?m)^\s*\(class\s+PWR\b', t2))
    moved_nets = []
    if has_pwr:
        pm = re.search(r'(?m)^\s*\(class\s+PWR[^\r\n]*', t2)
        assert pm, 'DSN 的 PWR 类解析失败'
        t3 = t2
    else:
        m = re.search(r'^[ \t]*\(class kicad_default ', t2, re.M)
        assert m, 'DSN 中未找到 kicad_default 类'
        i0 = m.start()
        j = t2.index('(circuit', i0)
        head = t2[i0:j]
        # KiCad 导出的网络名可能带 '/'（如 /+3V3）；按实际 token 迁移进 PWR 类。
        for name in PWR_NETS:
            token = re.search(r'(?<![\w/])/?' + re.escape(name) + r'(?![\w/])', head)
            if token:
                moved_nets.append(token.group(0))
        if not moved_nets:
            t3 = t2          # 板上没有这些电源网：不建 PWR 类，直接放行
        else:
            for token in moved_nets:
                head = head.replace(' ' + token, '', 1)
            pwr_block = ('  (class PWR %s\n'
                         '    (circuit\n'
                         '      (use_via "Via[0-1]_600:300_um")\n'
                         '    )\n'
                         '    (rule\n'
                         '      (width %d)\n'
                         '      (clearance 200)\n'
                         '    )\n'
                         '  )\n') % (' '.join(moved_nets), W_PWR_UM)
            t3 = t2[:i0] + pwr_block + head + t2[j:]
    dst.write_text(t3, encoding='utf-8')
    chk = dst.read_text(encoding='utf-8', errors='replace')
    for token in moved_nets:
        assert re.search(r'(?m)^\s*\(class\s+PWR[^\r\n]*' + re.escape(token), chk), \
            'PWR 类缺 %s' % token
    assert not re.search(r'(?m)^\s*\(class\s+PWR[^\r\n]*\bGND\b', chk), 'PWR 类仍含 GND'
    return {'width_default_um': W_DEFAULT_UM, 'width_pwr_um': W_PWR_UM,
            'pwr_nets': list(PWR_NETS), 'pwr_source': 'existing' if has_pwr else 'new',
            'width_replaced': n, 'gnd_out_of_fr': gnd_out}


# ---------------------------------------------------------------- Freerouting
# Freerouting 运行参数：线程数（0=自动）与优化改进阈值（0.0 最彻底但最慢）
FR_THREADS = 0
FR_OIT = 0.05


def run_fr(dsn, ses, mp=30):
    """Run the bundled native Freerouting CLI (no Java, isolated user data)."""
    ses.unlink(missing_ok=True)
    data = WORK / 'freerouting'
    data.mkdir(parents=True, exist_ok=True)
    args = [FR['executable'], '-de', str(dsn), '-do', str(ses),
            '--gui.enabled=false', '-da', '-l', 'en', '-mt', str(FR_THREADS),
            '--router.autorouter.max_passes=' + str(mp),
            '--router.optimizer.improvement_threshold=' + str(FR_OIT),
            '--router.copper_to_edge_clearance_um=500',
            '--router.scoring.via_costs=300',
            '--user_data_path=' + str(data)]
    print('  freerouting: -de %s -do %s max_passes=%d' % (Path(dsn).name, Path(ses).name, mp))
    r = subprocess.run(args, capture_output=True, text=True, encoding='utf-8',
                       errors='replace', cwd=str(WORK), timeout=7200)
    # The native CLI reports the whole routing log; keep the tail for the record.
    (WORK / 'freerouting.log').write_text((r.stdout or '') + '\n' + (r.stderr or ''),
                                          encoding='utf-8', errors='replace')
    print((r.stdout or '')[-1200:])
    if r.returncode != 0 or not ses.exists():
        print('FR stderr tail:', (r.stderr or '')[-1200:])
        raise SystemExit('Freerouting 失败 (rc=%s)' % r.returncode)
    return ses.stat().st_size


def _block_end(text, start):
    """返回从 start 处 '(' 开始的括号块结束下标（含右括号之后）。"""
    depth = 0
    i = start
    while i < len(text):
        c = text[i]
        if c == '(':
            depth += 1
        elif c == ')':
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return len(text)


def strip_net(text, name):
    m = re.search(r'\(net "?' + re.escape(name) + r'"?\b', text)
    if not m:
        return text, False
    start = m.start()
    end = _block_end(text, start)
    return text[:start] + text[end:], True


def strip_wiring_net(text, name):
    """删掉 (wiring ...) 里属于该网络的 wire/via 块。
    2026-10 实测：只删 network 声明、留下 wiring 的 GND 线，FR 会报
    net not found，且 60 器件板从 6 连劣化到 11 连 / 70 违规。"""
    pos = text.find('(wiring')
    if pos < 0:
        return text
    out = text
    pat = re.compile(r'\((wire|via)\b')
    pos = out.find('(wiring')
    while True:
        m = pat.search(out, pos)
        if not m:
            break
        end = _block_end(out, m.start())
        block = out[m.start():end]
        if re.search(r'\(net\s+"?' + re.escape(name) + r'"?\)', block):
            out = out[:m.start()] + out[end:]
            pos = m.start()
        else:
            pos = end
    return out


def strip_class_net(text, name):
    """从所有 (class ...) 行里删掉该网络 token（PWR 类里常带 GND）。"""
    def repl(m):
        return re.sub(r'\s+' + re.escape(name) + r'(?=\s|$)', '', m.group(0))
    return re.sub(r'(?m)^\s*\(class [^\r\n]*$', repl, text)


def strip_class_block(text, name):
    """删掉已有的 (class NAME ...) 整块，避免 patch_dsn 再插一个同名类。"""
    out = text
    while True:
        m = re.search(r'(?m)^\s*\(class\s+' + re.escape(name) + r'\b', out)
        if not m:
            break
        start = out.index('(', m.start())
        end = _block_end(out, start)
        out = out[:start] + out[end:]
    return out


def import_ses(ses):
    reset_board()   # 基线拷贝（不在 python 里删除对象）
    board = P.LoadBoard(str(BOARD))
    # KiCad 10 的 ImportSpecctraSES 对带 (placement ...) 的 SES 会整体返回 False
    # （60 器件/自定义封装板实测：placement-only 必失败，routes-only 成功）。
    # 板子已经正确摆放，回导只需要 routes，先剥掉 placement。
    txt = Path(ses).read_text(encoding='utf-8', errors='replace')
    i = txt.find('(placement')
    if i >= 0:
        txt = txt[:i] + txt[_block_end(txt, i):]
        ses = Path(ses).with_suffix('.routes.ses')
        ses.write_text(txt, encoding='utf-8')
    ok = P.ImportSpecctraSES(board, str(ses))
    if not ok:
        raise SystemExit('SES 回导失败（已剥 placement）: %s' % ses)
    n_fix = ensure_fixes(board)     # SES 若未回放预布铜则补回
    board.Save(str(BOARD))
    return n_fix


def strip_dangling_vias(text, protect_nets=('GND', 'PA12', '+3V3')):
    """SES 文本层剥离悬空过孔：via 必须在 F/B 两侧都有 wire 顶点接触
    （FR 优化残渣：两侧 wire 都在同层、via 白放）。
    保护预布网的 via（PA12/+3V3 的换层孔一端接焊盘，SES 里天生单侧）。"""
    TOL = 100  # 0.1um 单位（0.01mm）：wire 顶点须落在 via 上（含微偏差）
    removed = []
    edits = []
    for m in re.finditer(r'\(net\s+"?([^"\s()]+)"?\s*\(', text):
        name = m.group(1)
        s = m.start()
        depth = 0
        i = s
        while i < len(text):
            c = text[i]
            if c == '(':
                depth += 1
            elif c == ')':
                depth -= 1
                if depth == 0:
                    break
            i += 1
        blk = text[s:i + 1]
        pts = {'F.Cu': [], 'B.Cu': []}
        for wm in re.finditer(r'\(path\s+([FB]\.[A-Za-z.]+)\s+\d+((?:\s+-?\d+)+)\s*\)', blk):
            lay = wm.group(1)
            if lay not in pts:
                continue
            nums = [int(x) for x in wm.group(2).split()]
            pts[lay].extend(zip(nums[0::2], nums[1::2]))
        for vm in re.finditer(r'\(via\s+"?[^"\s()]+"?\s+(-?\d+)\s+(-?\d+)\s*\)', blk):
            vx, vy = int(vm.group(1)), int(vm.group(2))
            if name.lstrip('/') in {n.lstrip('/') for n in protect_nets}:
                continue

            def has(lay):
                return any((px - vx) ** 2 + (py - vy) ** 2 <= TOL * TOL
                           for (px, py) in pts[lay])
            if not has('F.Cu') or not has('B.Cu'):
                edits.append((s + vm.start(), s + vm.end()))
                removed.append((name, round(vx / 10000.0, 2), round(vy / 10000.0, 2)))
    for st, en in sorted(edits, reverse=True):
        text = text[:st] + text[en:]
    return text, removed


# ---------------------------------------------------------------- 收尾补线（迷宫 A*）
POST_FIX_TARGETS = [
    # +3V3 口袋（FR 多轮无法到达）：U1.9 / U1.48 各接回 U1.1 旁的干线段
    # （U1.9 用 0.05mm 细网格——西通道被 OSC/PC14 走线切得极窄）
    ('+3V3', (46.638, 52.050, 'F'), (46.638, 48.050, 'F'), 0.05),
    ('+3V3', (48.050, 46.6375, 'F'), (46.638, 48.050, 'F')),
    # PA5：预布逃生段末端 -> J2.14（FR 的过孔农场锁死 pad15，补线从逃生段末端接续）
    ('PA5', (49.050, 57.300, 'F'), (35.687, 62.865, 'F')),
    # PB6：U1.42 -> J2.2（FR 两遍均未完成；0.05 细网格）
    ('PB6', (51.050, 46.6375, 'F'), (35.687, 32.385, 'F'), 0.05),
    # PB11：U1.22 -> J1.15（FR 本轮漏网；0.05 细网格）
    ('PB11', (52.550, 54.9625, 'F'), (62.357, 65.405, 'F'), 0.05),
    # +3V3 南部（U2 区 <-> C7 区，FR 两段差一口气；0.05 细网格）
    ('+3V3', (54.585, 65.659, 'F'), (50.432, 63.512, 'F'), 0.05),
]


def _seg_pt_dist(px, py, x1, y1, x2, y2):
    dx, dy = x2 - x1, y2 - y1
    L2 = dx * dx + dy * dy
    if L2 <= 1e-12:
        return ((px - x1) ** 2 + (py - y1) ** 2) ** 0.5
    t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / L2))
    return ((px - (x1 + t * dx)) ** 2 + (py - (y1 + t * dy)) ** 2) ** 0.5


def _bbox_pt_dist(px, py, x0, y0, x1, y1):
    dx = max(x0 - px, 0.0, px - x1)
    dy = max(y0 - py, 0.0, py - y1)
    return (dx * dx + dy * dy) ** 0.5


def _nearest_copper_point(board, net, x, y, lay, max_d=0.6):
    """找 (x,y) 附近 lay 层上同网铜的最近点（渡越吸附用）"""
    best, bd = None, max_d
    layr = P.F_Cu if lay == 'F' else P.B_Cu
    for fp in board.GetFootprints():
        for pad in fp.Pads():
            if not same_net(pad.GetNetname(), net):
                continue
            try:
                pth = pad.GetAttribute() == P.PAD_ATTRIB_PTH
            except Exception:
                pth = True
            if not pth and not pad.IsOnLayer(layr):
                continue
            b = pad.GetBoundingBox()
            px = min(max(x, P.ToMM(b.GetLeft())), P.ToMM(b.GetRight()))
            py = min(max(y, P.ToMM(b.GetTop())), P.ToMM(b.GetBottom()))
            d = ((px - x) ** 2 + (py - y) ** 2) ** 0.5
            if d <= bd:
                best, bd = (px, py), d
    for t in board.GetTracks():
        if not same_net(t.GetNetname(), net):
            continue
        if isinstance(t, P.PCB_VIA):
            p = t.GetPosition()
            qx, qy = P.ToMM(p.x), P.ToMM(p.y)
        elif t.GetLayer() == layr:
            s, e = t.GetStart(), t.GetEnd()
            ax, ay = P.ToMM(s.x), P.ToMM(s.y)
            bx, by = P.ToMM(e.x), P.ToMM(e.y)
            dx, dy = bx - ax, by - ay
            L2 = dx * dx + dy * dy
            tpar = 0.0 if L2 == 0 else max(0.0, min(1.0, ((x - ax) * dx + (y - ay) * dy) / L2))
            qx, qy = ax + tpar * dx, ay + tpar * dy
        else:
            continue
        d = ((qx - x) ** 2 + (qy - y) ** 2) ** 0.5
        if d <= bd:
            best, bd = (qx, qy), d
    return best


def maze_route(board, net, start, end, width_mm=0.254, clr_mm=0.22, grid_mm=0.1,
               debug_pts=None, grid_shift=(0.0, 0.0), finish_cells=None,
               finish_min_mm=1.0, finish_step=0.1, via_free_start_mm=1.0,
               via_free_end_mm=1.0):
    """2 层 A* 迷宫布线（收尾专用）：start/end = (x_mm, y_mm, 'F'/'B')。
    障碍 = 非同网焊盘 bbox / 走线 / 过孔（按层）；铜到铜净空 >= clr_mm。
    障碍做 1mm 空间分桶加速；网格居中于 start。
    finish_cells={'F':{(i,j)},'B':{(i,j)}}：**碰到既有同网铜即成**（链式合流，省过孔；
    终点会吸附到实际铜上保证电气接触），< finish_min_mm 半径内的格子不算（起点自身）。
    返回 ([(layer,[pts])],[via_xy]) 或 None。"""
    import heapq
    W = width_mm / 2.0
    req_tr = clr_mm + W
    req_via = clr_mm + 0.3
    obst = []      # (kind:int, 数据..., 层集)  kind 0=pad 1=trk 2=via
    hole_obst = []  # 换层孔须避开的孔：同网过孔(洞)/同网 THT 焊盘(洞)：(x, y, 需要中心距)
    for fp in board.GetFootprints():
        for pad in fp.Pads():
            is_same = same_net(pad.GetNetname(), net)
            try:
                pth = pad.GetAttribute() == P.PAD_ATTRIB_PTH
            except Exception:
                pth = True
            if is_same:
                if pth:
                    p = pad.GetPosition()
                    drill_r = P.ToMM(pad.GetDrillSize().x) / 2.0
                    hole_obst.append((P.ToMM(p.x), P.ToMM(p.y), 0.15 + 0.25 + drill_r))
                continue
            b = pad.GetBoundingBox()
            lays = ('F', 'B') if pth else tuple(
                s for s, pl in (('F', P.F_Cu), ('B', P.B_Cu)) if pad.IsOnLayer(pl)) or ('F', 'B')
            obst.append((0, (P.ToMM(b.GetLeft()), P.ToMM(b.GetTop()),
                             P.ToMM(b.GetRight()), P.ToMM(b.GetBottom())), lays))
    for t in board.GetTracks():
        is_same = same_net(t.GetNetname(), net)
        if isinstance(t, P.PCB_VIA):
            vp = t.GetPosition()
            if is_same:
                hole_obst.append((P.ToMM(vp.x), P.ToMM(vp.y), 0.15 + 0.25 + 0.15))
            else:
                obst.append((2, (P.ToMM(vp.x), P.ToMM(vp.y)), ('F', 'B')))
        else:
            if is_same:
                continue
            s, e = t.GetStart(), t.GetEnd()
            obst.append((1, (P.ToMM(s.x), P.ToMM(s.y), P.ToMM(e.x), P.ToMM(e.y),
                             P.ToMM(t.GetWidth()) / 2.0),
                         ('F' if t.GetLayer() == P.F_Cu else 'B',)))
    # 空间分桶（1mm）
    BK = 1.0
    buckets = {}

    def bkey(x, y):
        return (int(math.floor(x / BK)), int(math.floor(y / BK)))

    obb = {}
    for idx, (kind, dat, lays) in enumerate(obst):
        if kind == 0:
            x0, y0, x1, y1 = dat
        elif kind == 1:
            x0, y0, x1, y1 = min(dat[0], dat[2]), min(dat[1], dat[3]), \
                max(dat[0], dat[2]), max(dat[1], dat[3])
        else:
            x0 = x1 = dat[0]
            y0 = y1 = dat[1]
        for bx in range(int(math.floor(x0 / BK)), int(math.floor(x1 / BK)) + 1):
            for by in range(int(math.floor(y0 / BK)), int(math.floor(y1 / BK)) + 1):
                buckets.setdefault((bx, by), set()).add(idx)
        obb[idx] = (kind, dat, lays)

    def legal(x, y, lay='F', via=False):
        r = req_via if via else req_tr
        check = ('F', 'B') if via else (lay,)
        bx, by = bkey(x, y)
        seen = set()
        for ddx in (-1, 0, 1):
            for ddy in (-1, 0, 1):
                for idx in buckets.get((bx + ddx, by + ddy), ()):
                    if idx in seen:
                        continue
                    seen.add(idx)
                    kind, dat, lays = obb[idx]
                    if not any(s in lays for s in check):
                        continue
                    if kind == 0:
                        if _bbox_pt_dist(x, y, *dat) < r:
                            return False
                    elif kind == 1:
                        if _seg_pt_dist(x, y, *dat[:4]) < r + dat[4]:
                            return False
                    else:
                        if ((x - dat[0]) ** 2 + (y - dat[1]) ** 2) ** 0.5 < r + 0.3:
                            return False
        return True

    x0 = min(start[0], end[0]) - 3.5 + grid_shift[0]
    y0 = min(start[1], end[1]) - 3.5 + grid_shift[1]
    nx = int((max(start[0], end[0]) - x0) / grid_mm) + 71
    ny = int((max(start[1], end[1]) - y0) / grid_mm) + 71
    gx = lambda i: x0 + i * grid_mm
    gy = lambda j: y0 + j * grid_mm
    if debug_pts:
        for (dx, dy, dl) in debug_pts:
            okd = legal(dx, dy, dl)
            extra = ''
            if not okd:
                for kind, dat, lays in obst:
                    if dl not in lays:
                        continue
                    if kind == 0:
                        dd = _bbox_pt_dist(dx, dy, *dat)
                        need = req_tr
                        label = ('pad', tuple(round(v, 2) for v in dat))
                    elif kind == 1:
                        dd = _seg_pt_dist(dx, dy, *dat[:4]) - dat[4]
                        need = req_tr
                        label = ('trk', tuple(round(v, 2) for v in dat[:4]))
                    else:
                        dd = ((dx - dat[0]) ** 2 + (dy - dat[1]) ** 2) ** 0.5 - 0.3
                        need = req_tr
                        label = ('via', tuple(round(v, 2) for v in dat))
                    if dd < need:
                        extra += ' | %s d=%.3f need=%.3f' % (label, dd, need)
            print('  DBG (%.3f, %.3f, %s) legal=%s%s' % (dx, dy, dl, okd, extra))
    si = int(round((start[0] - x0) / grid_mm))
    sj = int(round((start[1] - y0) / grid_mm))
    ei = int(round((end[0] - x0) / grid_mm))
    ej = int(round((end[1] - y0) / grid_mm))
    slay = 0 if start[2] == 'F' else 1
    elay = 0 if end[2] == 'F' else 1
    ok = {}
    via_ok = {}

    def ok_node(i, j, l):
        key = (i, j, l)
        v = ok.get(key)
        if v is None:
            v = legal(gx(i), gy(j), 'F' if l == 0 else 'B')
            ok[key] = v
        return v

    def ok_via(i, j):
        key = (i, j)
        v = via_ok.get(key)
        if v is None:
            v = legal(gx(i), gy(j), via=True)
            via_ok[key] = v
        return v

    # 节点状态含"距上次换层的步数"（k，封顶 K）：两次换层间距须 >= 0.6mm
    #（孔-孔 >= 0.25mm 的余量；同网既有孔/THT 孔由 hole_obst 另行把关）
    K = max(1, int(round(0.6 / grid_mm)))

    def moves_gen(i, j, l, k):
        out = []
        for di in (-1, 0, 1):
            for dj in (-1, 0, 1):
                if di == 0 and dj == 0:
                    continue
                ni, nj = i + di, j + dj
                if not (0 <= ni < nx and 0 <= nj < ny):
                    continue
                if (ni, nj, l) not in ((si, sj, slay), (ei, ej, elay)) \
                        and not ok_node(ni, nj, l):
                    continue
                if di and dj:
                    # 对角：须两个正交邻格也合法（防切角）
                    if not (ok_node(i + di, j, l) or (i + di, j, l) in ((si, sj, slay), (ei, ej, elay))):
                        continue
                    if not (ok_node(i, j + dj, l) or (i, j + dj, l) in ((si, sj, slay), (ei, ej, elay))):
                        continue
                # 中点复查（抓窄缝擦边）
                if not legal(gx(i) + di * grid_mm / 2.0, gy(j) + dj * grid_mm / 2.0,
                             'F' if l == 0 else 'B'):
                    continue
                out.append(((ni, nj, l, min(k + 1, K)), 1.41421356 if (di and dj) else 1.0))
        if k >= K and ok_via(i, j) and ok_node(i, j, 1 - l):
            # 起点/终点 1.0mm 内禁止换层（避免在 PTH 目的焊盘旁扎孔）；
            # 兜底补线可放宽起点半径（SMD 起点尽早下 B 层）
            px, py = gx(i), gy(j)
            if ((px - start[0]) ** 2 + (py - start[1]) ** 2) ** 0.5 > via_free_start_mm and \
               ((px - end[0]) ** 2 + (py - end[1]) ** 2) ** 0.5 > via_free_end_mm and \
               all(((px - hx) ** 2 + (py - hy) ** 2) ** 0.5 >= nd
                   for (hx, hy, nd) in hole_obst):
                out.append(((i, j, 1 - l, 0), 7.0))
        return out

    # 起步节点修正：就近格可能落在紧贴邻脚的缝里（起点豁免会放过它，
    # 导致起步微段切角违规）。若就近格非法，改选附近离起点最近且合法的格。
    if not ok_node(si, sj, slay):
        _best = None
        for _di in (-2, -1, 0, 1, 2):
            for _dj in (-2, -1, 0, 1, 2):
                _ni, _nj = si + _di, sj + _dj
                if not (0 <= _ni < nx and 0 <= _nj < ny):
                    continue
                if not ok_node(_ni, _nj, slay):
                    continue
                _d = ((gx(_ni) - start[0]) ** 2 + (gy(_nj) - start[1]) ** 2) ** 0.5
                if _best is None or _d < _best[0]:
                    _best = (_d, _ni, _nj)
        if _best is not None:
            si, sj = _best[1], _best[2]

    start_node = (si, sj, slay, K)
    dist = {start_node: 0.0}
    prev = {}
    counter = 0
    pq = [(0.0, 0.0, 0, start_node)]
    end_node = None
    shortcut = False
    snap_pt = None
    fin = None
    fin_pt = None
    if finish_cells:
        fF = finish_cells.get('F', finish_cells.get(0, set()))
        fB = finish_cells.get('B', finish_cells.get(1, set()))
        fin = {0: fF, 1: fB}
        # 最近完成点（估价偏向）：引导搜索先遇到既有同网铜（栅格为全局索引）
        for _l in (0, 1):
            for (ci, cj) in fin[_l]:
                x, y = (ci + 0.5) * finish_step, (cj + 0.5) * finish_step
                d = ((x - start[0]) ** 2 + (y - start[1]) ** 2) ** 0.5
                if d >= finish_min_mm and (fin_pt is None or d < fin_pt[0]):
                    fin_pt = (d, x, y)
    while pq:
        f, g0, _, cur = heapq.heappop(pq)
        if g0 > dist.get(cur, 1e18) + 1e-9:
            continue
        i, j, l, k = cur
        if l == elay and abs(i - ei) <= 1 and abs(j - ej) <= 1:
            end_node = cur
            break
        if fin is not None and \
                (int(gx(i) / finish_step), int(gy(j) / finish_step)) in fin[l]:
            _dx, _dy = gx(i) - start[0], gy(j) - start[1]
            if _dx * _dx + _dy * _dy >= finish_min_mm ** 2:
                # 必须能落到"实际铜点"上才算完成（栅格仅用于加速搜索）；
                # 且收尾段采样校验合法性（防收尾微段切角撞邻脚）
                hit = _nearest_copper_point(board, net, gx(i), gy(j),
                                            'F' if l == 0 else 'B', max_d=0.35)
                if hit is not None and \
                        ((hit[0] - start[0]) ** 2 + (hit[1] - start[1]) ** 2) \
                        >= finish_min_mm ** 2:
                    lay = 'F' if l == 0 else 'B'
                    okseg = True
                    lx, ly = gx(i), gy(j)          # 当前节点 -> 实际铜点的收尾段
                    for tt in (0.2, 0.4, 0.6, 0.8):
                        if not legal(lx + (hit[0] - lx) * tt, ly + (hit[1] - ly) * tt, lay):
                            okseg = False
                            break
                    if okseg:
                        end_node = cur
                        shortcut = True
                        snap_pt = hit
                        break
        for nxt, c in moves_gen(i, j, l, k):
            ng = g0 + c
            if ng < dist.get(nxt, 1e18) - 1e-9:
                dist[nxt] = ng
                prev[nxt] = cur
                counter += 1
                h_end = (((gx(nxt[0]) - end[0]) ** 2 + (gy(nxt[1]) - end[1]) ** 2) ** 0.5
                         + (0.0 if nxt[2] == elay else 1.5))
                if fin_pt is not None:
                    h_fin = (((gx(nxt[0]) - fin_pt[1]) ** 2
                              + (gy(nxt[1]) - fin_pt[2]) ** 2) ** 0.5) + 0.5
                    if h_fin < h_end:
                        h_end = h_fin
                heapq.heappush(pq, (ng + h_end, ng, counter, nxt))
    if end_node is None:
        return None
    # 回溯
    chain = [end_node]
    while chain[-1] != start_node:
        chain.append(prev[chain[-1]])
    chain.reverse()
    # 轨迹点（世界 mm；首末精确接到 start/end；渡越完成时精确落到实际铜点保证接触）
    pts = [(start[0], start[1], start[2])]
    pts += [(gx(i), gy(j), 'F' if l == 0 else 'B') for (i, j, l, _k) in chain]
    if shortcut and snap_pt is not None:
        pts.append((snap_pt[0], snap_pt[1], pts[-1][2]))
    else:
        pts.append((end[0], end[1], end[2]))
    # 共线合并（同层同方向的连续步压成一段）
    simp = []
    for p in pts:
        if len(simp) >= 2:
            a, b = simp[-2], simp[-1]
            if a[2] == b[2] == p[2]:
                v1 = (b[0] - a[0], b[1] - a[1])
                v2 = (p[0] - b[0], p[1] - b[1])
                if abs(v1[0] * v2[1] - v1[1] * v2[0]) < 1e-9 \
                        and (v1[0] * v2[0] + v1[1] * v2[1]) > 0:
                    simp[-1] = p
                    continue
        simp.append(p)
    pts = simp
    # 合并为 逐层折线 + via 列表
    segs = []
    vias = []
    cur_layer = pts[0][2]
    cur_pts = [(pts[0][0], pts[0][1])]
    for k in range(1, len(pts)):
        x, y, lay = pts[k]
        if lay == cur_layer:
            cur_pts.append((x, y))
        else:
            segs.append((cur_layer, cur_pts))
            vias.append((cur_pts[-1][0], cur_pts[-1][1]))
            cur_layer = lay
            cur_pts = [(cur_pts[-1][0], cur_pts[-1][1]), (x, y)]
    segs.append((cur_layer, cur_pts))
    # 去掉重复点
    segs = [(lay, [p for idx, p in enumerate(pp) if idx == 0 or p != pp[idx - 1]])
            for lay, pp in segs]
    return segs, vias


def dfs_route(board, net, start, end, width_mm=0.254, clr_mm=0.2, grid_mm=0.1,
              grid_shift=(0.0, 0.0), via_free_start_mm=0.55, budget=60000):
    """方向优先深度优先迷宫（收尾专用）：从 start 沿"指向 end"的方向持续下潜，
    撞阻回溯（DFS）；相对于 A* 全空间展开，长距离拥堵场景快一个量级。
    返回 ([(layer,[pts])],[via_xy]) 或 None。"""
    W = width_mm / 2.0
    req_tr = clr_mm + W
    req_via = clr_mm + 0.3
    obst = []
    hole_obst = []
    for fp in board.GetFootprints():
        for pad in fp.Pads():
            is_same = same_net(pad.GetNetname(), net)
            try:
                pth = pad.GetAttribute() == P.PAD_ATTRIB_PTH
            except Exception:
                pth = True
            if is_same:
                if pth:
                    p = pad.GetPosition()
                    drill_r = P.ToMM(pad.GetDrillSize().x) / 2.0
                    hole_obst.append((P.ToMM(p.x), P.ToMM(p.y), 0.15 + 0.25 + drill_r))
                continue
            b = pad.GetBoundingBox()
            lays = ('F', 'B') if pth else tuple(
                s for s, pl in (('F', P.F_Cu), ('B', P.B_Cu)) if pad.IsOnLayer(pl)) or ('F', 'B')
            obst.append((0, (P.ToMM(b.GetLeft()), P.ToMM(b.GetTop()),
                             P.ToMM(b.GetRight()), P.ToMM(b.GetBottom())), lays))
    for t in board.GetTracks():
        is_same = same_net(t.GetNetname(), net)
        if isinstance(t, P.PCB_VIA):
            vp = t.GetPosition()
            if is_same:
                hole_obst.append((P.ToMM(vp.x), P.ToMM(vp.y), 0.15 + 0.25 + 0.15))
            else:
                obst.append((2, (P.ToMM(vp.x), P.ToMM(vp.y)), ('F', 'B')))
        else:
            if is_same:
                continue
            s, e = t.GetStart(), t.GetEnd()
            obst.append((1, (P.ToMM(s.x), P.ToMM(s.y), P.ToMM(e.x), P.ToMM(e.y),
                             P.ToMM(t.GetWidth()) / 2.0),
                         ('F' if t.GetLayer() == P.F_Cu else 'B',)))
    BK = 1.0
    buckets = {}
    obb = {}

    def bkey(x, y):
        return (int(math.floor(x / BK)), int(math.floor(y / BK)))

    for idx, (kind, dat, lays) in enumerate(obst):
        if kind == 0:
            bx0, by0, bx1, by1 = dat
        elif kind == 1:
            bx0, by0, bx1, by1 = (min(dat[0], dat[2]), min(dat[1], dat[3]),
                                  max(dat[0], dat[2]), max(dat[1], dat[3]))
        else:
            bx0 = bx1 = dat[0]
            by0 = by1 = dat[1]
        for bx in range(int(math.floor(bx0 / BK)), int(math.floor(bx1 / BK)) + 1):
            for by in range(int(math.floor(by0 / BK)), int(math.floor(by1 / BK)) + 1):
                buckets.setdefault((bx, by), set()).add(idx)
        obb[idx] = (kind, dat, lays)

    def legal(x, y, lay='F', via=False):
        r = req_via if via else req_tr
        check = ('F', 'B') if via else (lay,)
        bx, by = bkey(x, y)
        seen = set()
        for ddx in (-1, 0, 1):
            for ddy in (-1, 0, 1):
                for idx in buckets.get((bx + ddx, by + ddy), ()):
                    if idx in seen:
                        continue
                    seen.add(idx)
                    kind, dat, lays = obb[idx]
                    if not any(s in lays for s in check):
                        continue
                    if kind == 0:
                        if _bbox_pt_dist(x, y, *dat) < r:
                            return False
                    elif kind == 1:
                        if _seg_pt_dist(x, y, *dat[:4]) < r + dat[4]:
                            return False
                    else:
                        if ((x - dat[0]) ** 2 + (y - dat[1]) ** 2) ** 0.5 < r + 0.3:
                            return False
        return True

    x0 = min(start[0], end[0]) - 3.5 + grid_shift[0]
    y0 = min(start[1], end[1]) - 3.5 + grid_shift[1]
    nx = int((max(start[0], end[0]) - x0) / grid_mm) + 71
    ny = int((max(start[1], end[1]) - y0) / grid_mm) + 71
    gxi = lambda i: x0 + i * grid_mm
    gyj = lambda j: y0 + j * grid_mm
    si = int(round((start[0] - x0) / grid_mm))
    sj = int(round((start[1] - y0) / grid_mm))
    ei = int(round((end[0] - x0) / grid_mm))
    ej = int(round((end[1] - y0) / grid_mm))
    slay = 0 if start[2] == 'F' else 1
    elay = 0 if end[2] == 'F' else 1
    ok = {}
    via_ok = {}

    def ok_node(i, j, l):
        key = (i, j, l)
        v = ok.get(key)
        if v is None:
            v = legal(gxi(i), gyj(j), 'F' if l == 0 else 'B')
            ok[key] = v
        return v

    def ok_via(i, j):
        key = (i, j)
        v = via_ok.get(key)
        if v is None:
            v = legal(gxi(i), gyj(j), via=True)
            via_ok[key] = v
        return v

    K = max(1, int(round(0.6 / grid_mm)))
    if not ok_node(si, sj, slay):
        bst = None
        for di in (-2, -1, 0, 1, 2):
            for dj in (-2, -1, 0, 1, 2):
                ni, nj = si + di, sj + dj
                if not (0 <= ni < nx and 0 <= nj < ny):
                    continue
                if not ok_node(ni, nj, slay):
                    continue
                d = ((gxi(ni) - start[0]) ** 2 + (gyj(nj) - start[1]) ** 2) ** 0.5
                if bst is None or d < bst[0]:
                    bst = (d, ni, nj)
        if bst is not None:
            si, sj = bst[1], bst[2]
    start_node = (si, sj, slay, K)

    def heading(i, j):
        dx = end[0] - gxi(i)
        dy = end[1] - gyj(j)
        d = (dx * dx + dy * dy) ** 0.5
        return (dx / d, dy / d) if d > 1e-9 else (0.0, 0.0)

    def succ(i, j, l, k, pd):
        out = []
        ux, uy = heading(i, j)
        for di in (-1, 0, 1):
            for dj in (-1, 0, 1):
                if di == 0 and dj == 0:
                    continue
                ni, nj = i + di, j + dj
                if not (0 <= ni < nx and 0 <= nj < ny):
                    continue
                if (ni, nj, l) not in ((si, sj, slay), (ei, ej, elay)) \
                        and not ok_node(ni, nj, l):
                    continue
                if di and dj:
                    if not (ok_node(i + di, j, l)
                            or (i + di, j, l) in ((si, sj, slay), (ei, ej, elay))):
                        continue
                    if not (ok_node(i, j + dj, l)
                            or (i, j + dj, l) in ((si, sj, slay), (ei, ej, elay))):
                        continue
                if not legal(gxi(i) + di * grid_mm / 2.0, gyj(j) + dj * grid_mm / 2.0,
                             'F' if l == 0 else 'B'):
                    continue
                nrm = (di * di + dj * dj) ** 0.5
                dl = (di / nrm, dj / nrm)
                sc = dl[0] * ux + dl[1] * uy          # 越贴近目标方向越优先
                if pd is not None:
                    if di == -pd[0] and dj == -pd[1]:
                        sc -= 2.0                     # 回撤方向重罚
                    else:
                        sc += 0.35 * (dl[0] * pd[0] + dl[1] * pd[1])   # 直行奖励
                out.append(((ni, nj, l, min(k + 1, K)), sc))
        if k >= K and ok_via(i, j) and ok_node(i, j, 1 - l):
            px, py = gxi(i), gyj(j)
            if ((px - start[0]) ** 2 + (py - start[1]) ** 2) ** 0.5 > via_free_start_mm and \
               ((px - end[0]) ** 2 + (py - end[1]) ** 2) ** 0.5 > 1.0 and \
               all(((px - hx2) ** 2 + (py - hy2) ** 2) ** 0.5 >= nd
                   for (hx2, hy2, nd) in hole_obst):
                out.append(((i, j, 1 - l, 0), 0.05))   # 换层：次于直行、优于回撤
        out.sort(key=lambda x: -x[1])
        return out

    visited = set([start_node])
    came = {start_node: None}
    came_dir = {start_node: None}
    stack = [start_node]
    succ_cache = {}
    end_node = None
    used = 0
    while stack and used < budget:
        cur = stack[-1]
        i, j, l, k = cur
        if l == elay and abs(i - ei) <= 1 and abs(j - ej) <= 1:
            end_node = cur
            break
        lst = succ_cache.get(cur)
        if lst is None:
            lst = succ(i, j, l, k, came_dir.get(cur))
            succ_cache[cur] = lst
        pushed = False
        for (nxt, _sc) in lst:
            if nxt in visited:
                continue
            dd = (nxt[0] - i, nxt[1] - j) if (nxt[0], nxt[1]) != (i, j) \
                else came_dir.get(cur)
            visited.add(nxt)
            came[nxt] = cur
            came_dir[nxt] = dd
            stack.append(nxt)
            pushed = True
            break
        if not pushed:
            stack.pop()
        used += 1
    if end_node is None:
        try:
            top = stack[-1] if stack else None
            globals()['LAST_DFS_STATS'] = {
                'used': used, 'budget': budget, 'stack': len(stack),
                'visited': len(visited),
                'front': (round(gxi(top[0]), 2), round(gyj(top[1]), 2), top[2]) if top else None,
            }
        except Exception:
            globals()['LAST_DFS_STATS'] = {'used': used}
        return None
    chain = []
    nd = end_node
    while nd is not None:
        chain.append(nd)
        nd = came[nd]
    chain.reverse()
    pts = [(start[0], start[1], 'F' if slay == 0 else 'B')]
    pts += [(gxi(q[0]), gyj(q[1]), 'F' if q[2] == 0 else 'B') for q in chain]
    pts.append((end[0], end[1], 'F' if elay == 0 else 'B'))
    simp = []
    for p in pts:
        if len(simp) >= 2:
            a, b = simp[-2], simp[-1]
            if a[2] == b[2] == p[2]:
                v1 = (b[0] - a[0], b[1] - a[1])
                v2 = (p[0] - b[0], p[1] - b[1])
                if abs(v1[0] * v2[1] - v1[1] * v2[0]) < 1e-9 \
                        and (v1[0] * v2[0] + v1[1] * v2[1]) > 0:
                    simp[-1] = p
                    continue
        simp.append(p)
    pts = simp
    segs = []
    vias = []
    cur_layer = pts[0][2]
    cur_pts = [(pts[0][0], pts[0][1])]
    for kk in range(1, len(pts)):
        x, y, lay = pts[kk]
        if lay == cur_layer:
            cur_pts.append((x, y))
        else:
            segs.append((cur_layer, cur_pts))
            vias.append((cur_pts[-1][0], cur_pts[-1][1]))
            cur_layer = lay
            cur_pts = [(cur_pts[-1][0], cur_pts[-1][1]), (x, y)]
    segs.append((cur_layer, cur_pts))
    segs = [(lay, [p for idx2, p in enumerate(pp) if idx2 == 0 or p != pp[idx2 - 1]])
            for lay, pp in segs]
    return segs, vias


def apply_post_fixes(board):
    """对 POST_FIX_TARGETS 逐条迷宫布线（可选第 4 项 = 网格 mm）。
    网格多相位重试；已连通的目标直接跳过（防冗余并行线/贴孔）。"""
    out = []
    for spec in POST_FIX_TARGETS:
        net, start, end = spec[0], spec[1], spec[2]
        grid = spec[3] if len(spec) > 3 else 0.1
        if _same_net_connected(board, net, (start[0], start[1]), (end[0], end[1])):
            out.append({'net': net, 'status': 'already-connected'})
            continue
        res = None
        for sh in ((0.0, 0.0), (0.5, 0.5), (0.5, 0.0), (0.0, 0.5),
                   (0.25, 0.25), (0.75, 0.25), (0.25, 0.75)):
            res = maze_route(board, net, start, end, clr_mm=0.2, grid_mm=grid,
                             grid_shift=(sh[0] * grid, sh[1] * grid))
            if res is not None:
                break
        if res is None:
            out.append({'net': net, 'status': 'no-path'})
            continue
        segs, vias = res
        n_tr = 0
        for lay, pl in segs:
            for a, b in zip(pl[:-1], pl[1:]):
                if abs(a[0] - b[0]) < 0.02 and abs(a[1] - b[1]) < 0.02:
                    continue
                t = P.PCB_TRACK(board)
                t.SetNet(find_net(board, net))
                t.SetLayer(P.F_Cu if lay == 'F' else P.B_Cu)
                t.SetStart(_pt(*a))
                t.SetEnd(_pt(*b))
                t.SetWidth(P.FromMM(0.254))
                board.Add(t)
                n_tr += 1
        for (x, y) in vias:
            v = P.PCB_VIA(board)
            v.SetNet(find_net(board, net))
            v.SetPosition(_pt(x, y))
            v.SetWidth(P.FromMM(0.6))
            v.SetDrill(P.FromMM(0.3))
            try:
                v.SetViaType(P.VIATYPE_THROUGH)
                v.SetLayerPair(P.F_Cu, P.B_Cu)
            except Exception:
                pass
            board.Add(v)
        out.append({'net': net, 'status': 'routed', 'tracks': n_tr,
                    'vias': len(vias)})
    return out


# 出口疏通（历史方案：挪 PA4 换层孔——实测会撞 FR 的"过孔农场"（PA7 等），已停用；
# 改用 FIX_TRACKS 预布 PA5 逃生段，让 FR 从第一遍就绕开）
PRE_EDITS_REMOVE = []
PRE_EDITS_ADD = []


def add_gnd_prelinks(board):
    """GND 预连：口袋风险 GND 焊盘 → 最近真实 GND 焊盘（0.5 空板阶段直连；
    真实连接会被 FR 保留，此后任何 FR 解都封不死它们的地）。幂等。"""
    out = []
    for (src, dst) in GND_PRELINKS:
        fps = board.FindFootprintByReference(src[0])
        fpd = board.FindFootprintByReference(dst[0])
        pad_s = fps.FindPadByNumber(src[1]) if fps is not None else None
        pad_d = fpd.FindPadByNumber(dst[1]) if fpd is not None else None
        if pad_s is None or pad_d is None:
            out.append({'link': '%s.%s->%s.%s' % (src + dst), 'status': 'no-pad'})
            continue
        p1, p2 = pad_s.GetPosition(), pad_d.GetPosition()
        a = (P.ToMM(p1.x), P.ToMM(p1.y))
        b2 = (P.ToMM(p2.x), P.ToMM(p2.y))
        if _same_net_connected(board, GND, a, b2):
            out.append({'link': '%s.%s->%s.%s' % (src + dst), 'status': 'already-connected'})
            continue
        res = None
        tries = 0
        for _w in (0.254, 0.127):
            for grid in (0.1, 0.05):
                for sh in ((0.0, 0.0), (0.5, 0.5), (0.5, 0.0), (0.0, 0.5),
                           (0.25, 0.25), (0.75, 0.25), (0.25, 0.75)):
                    res = maze_route(board, GND, (a[0], a[1], 'F'), (b2[0], b2[1], 'F'),
                                     width_mm=_w, clr_mm=0.2, grid_mm=grid,
                                     grid_shift=(sh[0] * grid, sh[1] * grid))
                    tries += 1
                    if res is not None or tries >= 24:
                        break
                if res is not None or tries >= 24:
                    break
            if res is not None or tries >= 24:
                break
        if res is None:
            out.append({'link': '%s.%s->%s.%s' % (src + dst), 'status': 'no-path'})
            continue
        segs, vias = res
        n = 0
        for lay, pl in segs:
            for q1, q2 in zip(pl[:-1], pl[1:]):
                if abs(q1[0] - q2[0]) < 0.02 and abs(q1[1] - q2[1]) < 0.02:
                    continue
                t = P.PCB_TRACK(board)
                t.SetNet(find_net(board, GND))
                t.SetLayer(P.F_Cu if lay == 'F' else P.B_Cu)
                t.SetStart(_pt(*q1))
                t.SetEnd(_pt(*q2))
                t.SetWidth(P.FromMM(_w))
                board.Add(t)
                n += 1
        for (vx, vy) in vias:
            v = P.PCB_VIA(board)
            v.SetNet(find_net(board, GND))
            v.SetPosition(_pt(vx, vy))
            v.SetWidth(P.FromMM(0.6))
            v.SetDrill(P.FromMM(0.3))
            try:
                v.SetViaType(P.VIATYPE_THROUGH)
                v.SetLayerPair(P.F_Cu, P.B_Cu)
            except Exception:
                pass
            board.Add(v)
        out.append({'link': '%s.%s->%s.%s' % (src + dst), 'status': 'routed',
                    'tracks': n, 'vias': len(vias)})
    return out


def add_gnd_stubs(board):
    """GND 短桩：VSS 焊盘 → 芯片内侧主管铺铜（防"私人铺铜泡"孤岛；幂等）。"""
    out = []
    fpu = board.FindFootprintByReference('U1')
    if fpu is None:
        return out
    fpp = fpu.GetPosition()
    cx, cy = P.ToMM(fpp.x), P.ToMM(fpp.y)
    for (ref, pin) in GND_STUB_PADS:
        fp2 = board.FindFootprintByReference(ref)
        pad = fp2.FindPadByNumber(pin) if fp2 is not None else None
        if pad is None:
            out.append({'pad': '%s.%s' % (ref, pin), 'status': 'no-pad'})
            continue
        p = pad.GetPosition()
        px, py = P.ToMM(p.x), P.ToMM(p.y)
        hit = False
        for t in board.GetTracks():
            if isinstance(t, P.PCB_VIA) or not same_net(t.GetNetname(), GND):
                continue
            s, e = t.GetStart(), t.GetEnd()
            if min(_dist_mm(s, p), _dist_mm(e, p)) < 0.06:
                hit = True
                break
        if hit:
            out.append({'pad': '%s.%s' % (ref, pin), 'status': 'already'})
            continue
        if abs(px - cx) < abs(py - cy):
            ex, ey = px, py + (1.35 if cy > py else -1.35)     # 上下排：纵向内钻（朝芯片中心）
        else:
            ex, ey = px + (1.35 if cx > px else -1.35), py     # 左右排：横向内钻（朝芯片中心）
        res = None
        got_w = 0.254
        _PH7 = ((0.0, 0.0), (0.5, 0.5), (0.5, 0.0), (0.0, 0.5),
                (0.25, 0.25), (0.75, 0.25), (0.25, 0.75))
        for _w in (0.254, 0.127):
            for grid in (0.05, 0.1):
                for sh in _PH7:
                    res = maze_route(board, GND, (px, py, 'F'), (ex, ey, 'F'),
                                     width_mm=_w, clr_mm=0.2, grid_mm=grid,
                                     grid_shift=(sh[0] * grid, sh[1] * grid))
                    if res is not None:
                        got_w = _w
                        break
                if res is not None:
                    break
            if res is not None:
                break
        if res is None:
            out.append({'pad': '%s.%s' % (ref, pin), 'status': 'no-path'})
            continue
        segs, _vias = res
        n = 0
        for lay, pl in segs:
            for a, bb in zip(pl[:-1], pl[1:]):
                if abs(a[0] - bb[0]) < 0.02 and abs(a[1] - bb[1]) < 0.02:
                    continue
                t = P.PCB_TRACK(board)
                t.SetNet(find_net(board, GND))
                t.SetLayer(P.F_Cu if lay == 'F' else P.B_Cu)
                t.SetStart(_pt(*a))
                t.SetEnd(_pt(*bb))
                t.SetWidth(P.FromMM(got_w))
                board.Add(t)
                n += 1
        out.append({'pad': '%s.%s' % (ref, pin), 'status': 'routed', 'tracks': n})
    return out


def run_pre_edits():
    """逐件删除（子进程，每次 1 删 + 保存；规避 pcbnew 批量删除的 SWIG 崩溃）"""
    out = []
    for spec in PRE_EDITS_REMOVE:
        if spec[0] == 'remove-track':
            args = [spec[0], spec[1], spec[2],
                    '%s' % spec[3][0], '%s' % spec[3][1],
                    '%s' % spec[4][0], '%s' % spec[4][1]]
        else:
            args = [spec[0], spec[1], '%s' % spec[2][0], '%s' % spec[2][1]]
        r = subprocess.run([sys.executable, str(HERE / 'route_edit.py')] + args,
                           capture_output=True, text=True, encoding='utf-8',
                           errors='replace')
        out.append({'op': args[:2], 'result': (r.stdout or '').strip()})
    return out


def apply_pre_additions(board):
    """按 PRE_EDITS_ADD 重连 PA4 换层（需与 run_pre_edits 成对）"""
    n = 0
    for spec in PRE_EDITS_ADD:
        net, kind, a, b2, w = spec
        if kind == 'VIA':
            v = P.PCB_VIA(board)
            v.SetNet(find_net(board, net))
            v.SetPosition(_pt(*a))
            v.SetWidth(P.FromMM(0.6))
            v.SetDrill(P.FromMM(0.3))
            try:
                v.SetViaType(P.VIATYPE_THROUGH)
                v.SetLayerPair(P.F_Cu, P.B_Cu)
            except Exception:
                pass
            board.Add(v)
        else:
            t = P.PCB_TRACK(board)
            t.SetNet(find_net(board, net))
            t.SetLayer(P.F_Cu if kind == 'F' else P.B_Cu)
            t.SetStart(_pt(*a))
            t.SetEnd(_pt(*b2))
            t.SetWidth(P.FromMM(w))
            board.Add(t)
        n += 1
    return n


def stage_post_import():
    """导入后统一收尾：出口疏通 -> 预置件重连 -> 迷宫补线 -> 保存。返回报告。"""
    rep = {'pre_edits': run_pre_edits()}
    b = P.LoadBoard(str(BOARD))
    ok_all = all(x['result'] == 'ok' for x in rep['pre_edits'])
    rep['pre_additions'] = apply_pre_additions(b) if ok_all else 0
    rep['fixes_reapplied'] = ensure_fixes(b)
    rep['gnd_prelinks'] = add_gnd_prelinks(b)
    rep['pre_routes_reapply'] = apply_pre_routes(b)
    rep['power_star_reapply'] = apply_power_star(b)
    rep['post_fixes'] = apply_post_fixes(b)
    rep['gnd_stubs'] = add_gnd_stubs(b)
    b.Save(str(BOARD))
    return rep


# ------------------------------------------------ DRC 未连接兜底（迷宫补线）
def _try_via_nudge(board, net, dirs, retry):
    """外科挪孔：把口袋壁上的外来过孔沿其连接走线微移（SetPosition 可逆），
    为 net 让出通道；每次移动后调 retry() 试布。成功返回 (res, w, move_info)。
    先决：新位置须与'旧位置触及过的全部同网件'保持接触（连接不破坏）+ 全净空。"""
    (pa0, pb0) = dirs[0]
    ax, ay = pa0[0], pa0[1]
    bx, by = pb0[0], pb0[1]
    via_cur = None

    def item_key(t):
        if isinstance(t, P.PCB_VIA):
            p = t.GetPosition()
            return ('V', t.GetNetname(), round(P.ToMM(p.x), 3), round(P.ToMM(p.y), 3))
        s, e = t.GetStart(), t.GetEnd()
        return ('T', t.GetNetname(), 'F' if t.GetLayer() == P.F_Cu else 'B',
                round(P.ToMM(s.x), 3), round(P.ToMM(s.y), 3),
                round(P.ToMM(e.x), 3), round(P.ToMM(e.y), 3))

    def touches(x, y, t):
        if t is via_cur:
            return False
        if isinstance(t, P.PCB_VIA):
            p = t.GetPosition()
            return ((P.ToMM(p.x) - x) ** 2 + (P.ToMM(p.y) - y) ** 2) ** 0.5 <= 0.40
        s, e = t.GetStart(), t.GetEnd()
        return _seg_pt_dist(x, y, P.ToMM(s.x), P.ToMM(s.y),
                            P.ToMM(e.x), P.ToMM(e.y)) <= 0.40

    def clear_ok(x, y, vnet):
        for fp in board.GetFootprints():
            for pad in fp.Pads():
                if same_net(pad.GetNetname(), vnet):
                    continue
                bbx = pad.GetBoundingBox()
                if _bbox_pt_dist(x, y, P.ToMM(bbx.GetLeft()), P.ToMM(bbx.GetTop()),
                                 P.ToMM(bbx.GetRight()), P.ToMM(bbx.GetBottom())) < 0.52:
                    return False
        for t2 in board.GetTracks():
            if same_net(t2.GetNetname(), vnet):
                continue
            if isinstance(t2, P.PCB_VIA):
                p2 = t2.GetPosition()
                if ((P.ToMM(p2.x) - x) ** 2 + (P.ToMM(p2.y) - y) ** 2) ** 0.5 < 0.82:
                    return False
            else:
                s2, e2 = t2.GetStart(), t2.GetEnd()
                if _seg_pt_dist(x, y, P.ToMM(s2.x), P.ToMM(s2.y),
                                P.ToMM(e2.x), P.ToMM(e2.y)) < 0.64:
                    return False
        return True

    cands = []
    for t in board.GetTracks():
        if not isinstance(t, P.PCB_VIA):
            continue
        if (same_net(t.GetNetname(), net) or same_net(t.GetNetname(), GND)):
            continue
        p = t.GetPosition()
        vx, vy = P.ToMM(p.x), P.ToMM(p.y)
        d = _seg_pt_dist(vx, vy, ax, ay, bx, by)
        if d < 1.2:
            cands.append((d, vx, vy, t))
    cands.sort(key=lambda z: z[0])
    for (_d0, vx, vy, via_cur) in cands[:4]:
        vnet = via_cur.GetNetname()
        old_touch = set()
        for t2 in board.GetTracks():
            if touches(vx, vy, t2):
                old_touch.add(item_key(t2))
        if len(old_touch) < 2:
            continue
        pos_list = []
        for t2 in board.GetTracks():
            if not touches(vx, vy, t2) or isinstance(t2, P.PCB_VIA):
                continue
            s2, e2 = t2.GetStart(), t2.GetEnd()
            for q in (s2, e2):
                qx, qy = P.ToMM(q.x), P.ToMM(q.y)
                for rr in (0.0, 0.2, 0.35, 0.5):
                    for ang in range(0, 360, 45):
                        if rr == 0.0 and ang > 0:
                            continue
                        rad = math.radians(ang)
                        px2 = qx + rr * math.cos(rad)
                        py2 = qy + rr * math.sin(rad)
                        if ((px2 - vx) ** 2 + (py2 - vy) ** 2) ** 0.5 > 0.85:
                            continue
                        pos_list.append((round(px2, 3), round(py2, 3)))
        seen = set()
        uniq = []
        for pp in pos_list:
            if pp not in seen:
                seen.add(pp)
                uniq.append(pp)
        for (nx2, ny2) in uniq[:24]:
            if ((nx2 - vx) ** 2 + (ny2 - vy) ** 2) ** 0.5 < 0.05:
                continue
            if not clear_ok(nx2, ny2, vnet):
                continue
            new_touch = set()
            for t2 in board.GetTracks():
                if touches(nx2, ny2, t2):
                    new_touch.add(item_key(t2))
            if not old_touch.issubset(new_touch):
                continue
            via_cur.SetPosition(_pt(nx2, ny2))
            r, w2 = retry()
            if r is not None:
                return r, w2, {'via_net': vnet, 'from': (vx, vy), 'to': (nx2, ny2)}
            via_cur.SetPosition(_pt(vx, vy))
    return None


def _drc_pairs(board):
    """保存当前板 → DRC → 解析未连接对：[(net, a, b)]，a/b=(x,y,层,是否PTH)。GND 跳过（铺铜负责）。"""
    P.SaveBoard(str(BOARD), board)
    out = WORK / 'drc_gap.json'
    subprocess.run([cfg['cli'], 'pcb', 'drc', '--format', 'json', '-o', str(out),
                    '--severity-all', str(BOARD)],
                   capture_output=True, text=True, encoding='utf-8', errors='replace')
    rep = json.loads(out.read_text(encoding='utf-8'))
    pairs = []
    for u in rep.get('unconnected_items') or []:
        its = u.get('items') or []
        if len(its) != 2:
            continue
        net = None
        for it in its:
            mm = re.search(r'\[([^\]]+)\]', it.get('description') or '')
            if mm:
                net = mm.group(1)
                break
        if not net or net == GND:
            continue
        aa = []
        for it in its:
            pos = it.get('pos') or {}
            if 'x' not in pos or 'y' not in pos:
                aa = []
                break
            d = it.get('description') or ''
            lay = 'B' if ('B.Cu' in d and 'F.Cu' not in d) else 'F'
            aa.append((pos['x'], pos['y'], lay, 'PTH' in d, d))
        if len(aa) == 2:
            pairs.append((net, aa[0], aa[1]))
    return pairs


def close_drc_gaps(board):
    """DRC 未连接兜底：按 DRC 清单逐对迷宫补线（≤2 轮，每对 ≤16 次尝试）。"""
    log = []
    for rnd in range(2):
        pairs = _drc_pairs(board)
        if not pairs:
            log.append({'round': rnd + 1, 'pairs': 0})
            break
        done = 0
        for (net, a, b2) in pairs:
            if _same_net_connected(board, net, (a[0], a[1]), (b2[0], b2[1])):
                log.append({'round': rnd + 1, 'net': net, 'status': 'already-connected'})
                continue
            # 方向：优先"芯片脚 → 排针脚"（用户指定的下潜方向）
            pa0, pb0 = a, b2
            if 'U1' in b2[4] and 'U1' not in a[4]:
                pa0, pb0 = b2, a
            dirs = [(pa0, pb0), (pb0, pa0)]

            def combos_for(pa, pb):
                la = [pa[2]] + ([('B' if pa[2] == 'F' else 'F')] if pa[3] else [])
                lb = [pb[2]] + ([('B' if pb[2] == 'F' else 'F')] if pb[3] else [])
                out = []
                for x1 in la:
                    for y1 in lb:
                        if (x1, y1) not in out:
                            out.append((x1, y1))
                return out

            PH7 = ((0.0, 0.0), (0.5, 0.5), (0.5, 0.0), (0.0, 0.5),
                   (0.25, 0.25), (0.75, 0.25), (0.25, 0.75))
            PH5 = ((0.0, 0.0), (0.5, 0.5), (0.5, 0.0), (0.0, 0.5), (0.25, 0.25))
            dfs_seq = []
            for (pa, pb) in dirs:
                for (la, lb) in combos_for(pa, pb):
                    for w in (0.254, 0.127):
                        for grid, phases in ((0.1, PH7), (0.05, PH5)):
                            for sh in phases:
                                dfs_seq.append((w, pa, pb, la, lb, grid, sh))
            res = None
            got_w = 0.254

            def try_dfs_all(limit):
                for (w, pa, pb, la, lb, grid, sh) in dfs_seq[:limit]:
                    rr = dfs_route(board, net, (pa[0], pa[1], la), (pb[0], pb[1], lb),
                                   width_mm=w, clr_mm=0.2, grid_mm=grid,
                                   grid_shift=(sh[0] * grid, sh[1] * grid))
                    if rr is not None:
                        return rr, w
                return None, None

            # 1) 方向优先 DFS 下潜（快）：宽->细线（0.127 穿收费站窄缝）、粗->细网格、多相位
            res, got_w = try_dfs_all(24)
            # 2) A* 兜底（历史成功组合优先，慢但完备）
            if res is None:
                plan = (
                    (0.254, 0.1, PH7),
                    (0.127, 0.1, PH7),
                    (0.127, 0.05, ((0.0, 0.0), (0.5, 0.5))),
                    (0.254, 0.2, ((0.0, 0.0), (0.5, 0.5))),
                )
                atries = 0
                for w, grid, shs in plan:
                    for (pa, pb) in dirs:
                        for (la, lb) in combos_for(pa, pb):
                            for sh in shs:
                                res = maze_route(board, net, (pa[0], pa[1], la),
                                                 (pb[0], pb[1], lb), width_mm=w, clr_mm=0.2,
                                                 grid_mm=grid,
                                                 grid_shift=(sh[0] * grid, sh[1] * grid),
                                                 via_free_start_mm=0.55)
                                atries += 1
                                if res is not None or atries >= 12:
                                    break
                            if res is not None or atries >= 12:
                                break
                        if res is not None or atries >= 12:
                            break
                    if res is not None or atries >= 12:
                        break
                if res is not None:
                    got_w = w
            # 3) 外科挪孔：口袋壁上的外来过孔微移让路，再试布（SetPosition 可逆）
            nudge_info = None
            if res is None:
                cnt = [40]

                def retry_after_nudge():
                    if cnt[0] <= 0:
                        return None, None
                    cnt[0] -= 1
                    return try_dfs_all(24)

                hit = _try_via_nudge(board, net, dirs, retry_after_nudge)
                if hit is not None:
                    res, got_w, nudge_info = hit
            # 5) 信号线冗余拆除：拆一条挡路信号轨——若该网仍有替代通路（栅格检查）
            #    则拆之无害，随即试布本对；试不成或无替代通路 → 回滚重加。
            sig_rip = None
            if res is None and net != GND:
                _pa, _pb = dirs[0]
                cands3 = []
                for t in board.GetTracks():
                    if isinstance(t, P.PCB_VIA):
                        continue
                    nm3 = t.GetNetname()
                    if nm3 in (net, GND):
                        continue
                    s2, e2 = t.GetStart(), t.GetEnd()
                    x1, y1, x2, y2 = (P.ToMM(s2.x), P.ToMM(s2.y),
                                      P.ToMM(e2.x), P.ToMM(e2.y))
                    d2 = min(_seg_pt_dist(x1, y1, _pa[0], _pa[1], _pb[0], _pb[1]),
                             _seg_pt_dist(x2, y2, _pa[0], _pa[1], _pb[0], _pb[1]),
                             _seg_pt_dist((x1 + x2) / 2, (y1 + y2) / 2,
                                          _pa[0], _pa[1], _pb[0], _pb[1]))
                    l2 = ((x1 - x2) ** 2 + (y1 - y2) ** 2) ** 0.5
                    if d2 < 1.1 and l2 < 8.0:
                        cands3.append((d2, (x1, y1, x2, y2), t.GetLayer(),
                                       P.ToMM(t.GetWidth()), nm3, t))
                cands3.sort(key=lambda z: z[0])
                for (_d3, seg3, lay3, w3, nm3, t3) in cands3[:5]:
                    board.Remove(t3)
                    keep = _same_net_connected(board, nm3, (seg3[0], seg3[1]),
                                               (seg3[2], seg3[3]))
                    if keep:
                        rr, ww3 = try_dfs_all(16)
                        if rr is not None:
                            res, got_w = rr, ww3
                            sig_rip = {'net': nm3, 'seg': seg3}
                            break
                    tr = P.PCB_TRACK(board)
                    tr.SetNet(find_net(board, nm3))
                    tr.SetLayer(lay3)
                    tr.SetStart(_pt(seg3[0], seg3[1]))
                    tr.SetEnd(_pt(seg3[2], seg3[3]))
                    tr.SetWidth(P.FromMM(w3))
                    board.Add(tr)
            # 4) GND 拆墙：GND 由铺铜兜底自愈；拆一小段挡路 GND 让出通道（失败即回滚重加）
            gnd_rip = None
            if res is None and net != GND:
                _pa, _pb = dirs[0]
                cands2 = []
                for t in board.GetTracks():
                    if isinstance(t, P.PCB_VIA) or not same_net(t.GetNetname(), GND):
                        continue
                    s2, e2 = t.GetStart(), t.GetEnd()
                    x1, y1, x2, y2 = (P.ToMM(s2.x), P.ToMM(s2.y),
                                      P.ToMM(e2.x), P.ToMM(e2.y))
                    d2 = _seg_pt_dist((x1 + x2) / 2, (y1 + y2) / 2,
                                      _pa[0], _pa[1], _pb[0], _pb[1])
                    l2 = ((x1 - x2) ** 2 + (y1 - y2) ** 2) ** 0.5
                    if d2 < 0.9 and l2 < 6.0:
                        cands2.append((d2, (x1, y1, x2, y2), t.GetLayer(),
                                       P.ToMM(t.GetWidth()), t))
                cands2.sort(key=lambda z: z[0])
                for (_d2, seg2, lay2, w2, t2) in cands2[:4]:
                    board.Remove(t2)
                    rr, ww2 = try_dfs_all(16)
                    if rr is not None:
                        res, got_w = rr, ww2
                        gnd_rip = {'seg': seg2}
                        break
                    tr = P.PCB_TRACK(board)
                    tr.SetNet(find_net(board, GND))
                    tr.SetLayer(lay2)
                    tr.SetStart(_pt(seg2[0], seg2[1]))
                    tr.SetEnd(_pt(seg2[2], seg2[3]))
                    tr.SetWidth(P.FromMM(w2))
                    board.Add(tr)
            # 病态结果封顶（防止大丛林里出现"过孔雨"）
            if res is not None:
                _np = sum(len(_pl) for (_lay, _pl) in res[0])
                if len(res[1]) > 10 or _np > 220:
                    log.append({'round': rnd + 1, 'net': net, 'status': 'rejected-massive',
                                'vias': len(res[1]), 'pts': _np})
                    res = None
                    continue
            if res is None:
                log.append({'round': rnd + 1, 'net': net, 'status': 'no-path',
                            'a': (round(a[0], 2), round(a[1], 2)),
                            'b': (round(b2[0], 2), round(b2[1], 2))})
                continue
            segs, vias = res
            for lay, pl in segs:
                for p1, p2 in zip(pl[:-1], pl[1:]):
                    if abs(p1[0] - p2[0]) < 0.02 and abs(p1[1] - p2[1]) < 0.02:
                        continue
                    t = P.PCB_TRACK(board)
                    t.SetNet(find_net(board, net))
                    t.SetLayer(P.F_Cu if lay == 'F' else P.B_Cu)
                    t.SetStart(_pt(*p1))
                    t.SetEnd(_pt(*p2))
                    t.SetWidth(P.FromMM(got_w))
                    board.Add(t)
            for (vx, vy) in vias:
                v = P.PCB_VIA(board)
                v.SetNet(find_net(board, net))
                v.SetPosition(_pt(vx, vy))
                v.SetWidth(P.FromMM(0.6))
                v.SetDrill(P.FromMM(0.3))
                try:
                    v.SetViaType(P.VIATYPE_THROUGH)
                    v.SetLayerPair(P.F_Cu, P.B_Cu)
                except Exception:
                    pass
                board.Add(v)
            done += 1
            entry = {'round': rnd + 1, 'net': net, 'status': 'routed',
                     'width_mm': got_w, 'vias': len(vias)}
            if nudge_info is not None:
                entry['status'] = 'routed+nudge'
                entry['nudge'] = nudge_info
            if gnd_rip is not None:
                entry['status'] = 'routed+gnd-rip'
                entry['gnd_rip'] = gnd_rip
            if sig_rip is not None:
                entry['status'] = 'routed+sig-rip'
                entry['sig_rip'] = sig_rip
            log.append(entry)
        if done == 0:
            break
    return log


# ---------------------------------------------------------------- 铺铜 & DRC
def add_gnd_pours():
    board = P.LoadBoard(str(BOARD))
    gnd = find_net(board, GND)
    assert gnd is not None, '找不到 GND 网络'
    # 热焊盘参数：引线更细 + 间隙更小（密集区能长出 >=2 根）
    bb = board.GetBoardEdgesBoundingBox()
    ins = P.FromMM(ZONE_INSET_MM)
    x0, y0 = bb.GetLeft() + ins, bb.GetTop() + ins
    x1, y1 = bb.GetRight() - ins, bb.GetBottom() - ins
    for layer in (P.F_Cu, P.B_Cu):
        z = P.ZONE(board)
        z.SetLayer(layer)
        z.SetNetCode(gnd.GetNetCode())
        z.SetLocalClearance(K.nm(8.0))
        z.SetMinThickness(P.FromMM(0.25))
        # 全连接：F/B 铺铜靠缝合孔+器件 GND 自联；花焊盘在密集区连环
        # starved_thermal（实测 4+ 处打地鼠）、且会导致两铺铜不互连。代价：GND 焊盘手焊稍难。
        z.SetPadConnection(P.ZONE_CONNECTION_FULL)
        try:
            # 删除不与任何焊盘/过孔相连的"死铜岛"（否则 DRC 报"铺铜自我未连接"）
            z.SetIslandRemovalMode(P.ISLAND_REMOVAL_MODE_ALWAYS)
        except Exception:
            pass
        z.SetIsFilled(False)
        z.Outline().NewOutline()
        for (x, y) in ((x0, y0), (x1, y0), (x1, y1), (x0, y1)):
            z.Outline().Append(int(x), int(y))
        board.Add(z)
    # 所有 SMD GND 焊盘在 FULL 模式下天然全连接；THT 同理。缝合过孔：
    n_stitch = add_stitching_vias(board, target=8, min_sep_mm=9.0)
    try:
        board.BuildConnectivity()
    except Exception:
        pass
    filler = P.ZONE_FILLER(board)
    filler.Fill(board.Zones())
    # 铺铜孤岛桥接（双轮：桥接→重填→再桥接，治"重填后新生孤岛"）
    n_bridge = 0
    unresolved = []
    rounds = 0
    for rnd in range(3):
        rounds = rnd + 1
        added, unresolved = bridge_pour_islands(board)
        n_bridge += added
        if added:
            try:
                board.BuildConnectivity()
            except Exception:
                pass
            filler.Fill(board.Zones())
        if added == 0:
            break
    # 兜底：重载-重填-再清死铜。规避"同会话多次 Fill"的陈旧连通性（2026-10-19 实测：
    # 会话内末次 fill 后 OSC_OUT via 避让孔仅 0.19mm 压铜，重载重填 = 0.50mm 正确）
    board.Save(str(BOARD))
    board2 = P.LoadBoard(str(BOARD))
    P.ZONE_FILLER(board2).Fill(board2.Zones())
    n_pruned = prune_dead_islands(board2)
    board2.Save(str(BOARD))
    return {'zones': 2, 'stitching_vias': n_stitch, 'pad_connection': 'FULL',
            'island_bridges': n_bridge, 'bridge_rounds': rounds,
            'island_unresolved': unresolved, 'dead_islands_pruned': n_pruned}


def prune_dead_islands(board):
    """删除"不含任何 GND 过孔/焊盘端点/走线端点"的填充孤岛（死铜）"""
    gnd = find_net(board, GND)
    vpads = []
    for fp in board.GetFootprints():
        for pad in fp.Pads():
            if same_net(pad.GetNetname(), GND):
                vpads.append(pad.GetPosition())
    vtracks = []
    for t in board.GetTracks():
        if not same_net(t.GetNetname(), GND):
            continue
        if isinstance(t, P.PCB_VIA):
            vpads.append(t.GetPosition())
        else:
            vtracks.append((t.GetStart(), t.GetEnd()))
    pruned = 0
    for z in board.Zones():
        lay = z.GetLayer()
        pf = z.GetFilledPolysList(lay)
        for i in reversed(range(pf.OutlineCount())):
            isl = pf.Outline(i)
            alive = any(isl.PointInside(p, -1) for p in vpads)
            if not alive:
                for (a, b2) in vtracks:
                    if isl.PointInside(a, -1) or isl.PointInside(b2, -1):
                        alive = True
                        break
            if not alive:
                pf.RemoveOutline(i)
                pruned += 1
    return pruned


def _via_spot_ok(board, p, zones, clr=0.55):
    """过孔候选点校验：两层铺铜均在 + 与所有非同网铜的净空 >= clr"""
    for z in zones:
        if not z.GetFilledPolysList(z.GetLayer()).Contains(p):
            return False
    px, py = P.ToMM(p.x), P.ToMM(p.y)
    for fp in board.GetFootprints():
        for pad in fp.Pads():
            if same_net(pad.GetNetname(), GND):
                continue
            b = pad.GetBoundingBox()
            if _bbox_pt_dist(px, py, P.ToMM(b.GetLeft()), P.ToMM(b.GetTop()),
                             P.ToMM(b.GetRight()), P.ToMM(b.GetBottom())) < clr:
                return False
    for t in board.GetTracks():
        if same_net(t.GetNetname(), GND):
            continue
        if isinstance(t, P.PCB_VIA):
            vp = t.GetPosition()
            if (((px - P.ToMM(vp.x)) ** 2 + (py - P.ToMM(vp.y)) ** 2) ** 0.5
                    < 0.3 + clr):
                return False
        else:
            s, e = t.GetStart(), t.GetEnd()
            if _seg_pt_dist(px, py, P.ToMM(s.x), P.ToMM(s.y),
                            P.ToMM(e.x), P.ToMM(e.y)) < P.ToMM(t.GetWidth()) / 2 + clr:
                return False
    return True


def _via_clear_ok(board, p, clr=0.51):
    """过孔候选点与所有非同网铜的净空（几何检查，不查铺铜包含关系）"""
    px, py = P.ToMM(p.x), P.ToMM(p.y)
    for fp in board.GetFootprints():
        for pad in fp.Pads():
            if same_net(pad.GetNetname(), GND):
                continue
            b = pad.GetBoundingBox()
            if _bbox_pt_dist(px, py, P.ToMM(b.GetLeft()), P.ToMM(b.GetTop()),
                             P.ToMM(b.GetRight()), P.ToMM(b.GetBottom())) < clr:
                return False
    for t in board.GetTracks():
        if same_net(t.GetNetname(), GND):
            continue
        if isinstance(t, P.PCB_VIA):
            vp = t.GetPosition()
            if (((px - P.ToMM(vp.x)) ** 2 + (py - P.ToMM(vp.y)) ** 2) ** 0.5
                    < 0.3 + clr):
                return False
        else:
            s, e = t.GetStart(), t.GetEnd()
            if _seg_pt_dist(px, py, P.ToMM(s.x), P.ToMM(s.y),
                            P.ToMM(e.x), P.ToMM(e.y)) < P.ToMM(t.GetWidth()) / 2 + clr:
                return False
    return True


def _find_via_in(board, isl, polys, other_layer, other_idx, clr, step_mm):
    """在岛 isl 内找一点：位于 other_layer 的目标岛（None=任意岛）内且净空合格"""
    bb = isl.BBox()
    step = P.FromMM(step_mm)
    m = P.FromMM(0.2)
    pf2 = polys[other_layer]

    def in_other(p):
        if other_idx is None:
            return pf2.Contains(p)
        return pf2.Outline(other_idx).PointInside(p, -1)

    y = bb.GetTop() + m
    while y < bb.GetBottom() - m:
        x = bb.GetLeft() + m
        while x < bb.GetRight() - m:
            p = P.VECTOR2I(int(x), int(y))
            if isl.PointInside(p, -1) and in_other(p) and _via_clear_ok(board, p, clr):
                return p
            x += step
        y += step
    return None


def bridge_pour_islands(board):
    """铺铜桥接：非主岛逐层处理——① 岛内放孔接对层主岛；② 放孔接对层任意岛；
    ③ 用 GND 走线（迷宫）桥到最近岛。返回新增对象数。"""
    gnd = find_net(board, GND)
    zones = list(board.Zones())
    polys, main = {}, {}
    for z in zones:
        lay = z.GetLayer()
        pf = z.GetFilledPolysList(lay)
        polys[lay] = pf
        best, ba = None, -1.0
        for i in range(pf.OutlineCount()):
            bb = pf.Outline(i).BBox()
            a = (bb.GetRight() - bb.GetLeft()) * (bb.GetBottom() - bb.GetTop())
            if a > ba:
                best, ba = i, a
        main[lay] = best
    other = {P.F_Cu: P.B_Cu, P.B_Cu: P.F_Cu}
    vias = [t for t in board.GetTracks() if isinstance(t, P.PCB_VIA)]
    added = 0
    unresolved = []
    for z in zones:
        lay = z.GetLayer()
        pf = polys[lay]
        for i in range(pf.OutlineCount()):
            isl = pf.Outline(i)
            if i == main[lay]:
                continue
            if any(same_net(t.GetNetname(), GND) and isl.PointInside(t.GetPosition(), -1)
                   for t in vias):
                continue
            pt = _find_via_in(board, isl, polys, other[lay], main[other[lay]], 0.51, 0.2)
            if pt is None:
                pt = _find_via_in(board, isl, polys, other[lay], None, 0.51, 0.25)
            if pt is None:
                pt = _find_via_in(board, isl, polys, other[lay], None, 0.501, 0.1)
            # 注：clr 语义 = 目标铜边距 + 自身过孔半径 0.3 → 0.501 已是合法下限（0.201 边距），
            # 不可再放宽（0.21 档会允许铜重叠——2026-10-19 勘误后删除）
            ok = False
            if pt is not None:
                v = P.PCB_VIA(board)
                v.SetNet(gnd)
                v.SetPosition(pt)
                v.SetWidth(P.FromMM(0.6))
                v.SetDrill(P.FromMM(0.3))
                try:
                    v.SetViaType(P.VIATYPE_THROUGH)
                    v.SetLayerPair(P.F_Cu, P.B_Cu)
                except Exception:
                    pass
                board.Add(v)
                vias.append(v)
                added += 1
                ok = True
            else:
                k = _gnd_track_bridge(board, lay, i, pf, main[lay])
                added += k
                ok = k > 0
            if not ok:
                bb = isl.BBox()
                unresolved.append('%s#%d(%.1f,%.1f)-(%.1f,%.1f)' % (
                    'F' if lay == P.F_Cu else 'B', i,
                    P.ToMM(bb.GetLeft()), P.ToMM(bb.GetTop()),
                    P.ToMM(bb.GetRight()), P.ToMM(bb.GetBottom())))
    return added, unresolved


def _gnd_track_bridge(board, lay, idx, poly, main_idx=None):
    """把第 idx 个填充岛用一段 GND 走线（迷宫）桥到主管岛；返回新增轨数。
    目标点：从岛内沿 8 个方向的射线，取"第一个落在主管多边形内"的点（避免旧逻辑
    误取主管左上角扫描点 → 迷宫横穿全板必败）。每条射线跑宽度/网格/相位梯子。"""
    isl = poly.Outline(idx)
    bb = isl.BBox()
    step = P.FromMM(0.3)

    def scan_point(chain, bbx):
        y = bbx.GetTop()
        while y < bbx.GetBottom():
            x = bbx.GetLeft()
            while x < bbx.GetRight():
                p = P.VECTOR2I(int(x), int(y))
                if chain.PointInside(p, -1):
                    return (P.ToMM(x), P.ToMM(y))
                x += step
            y += step
        return None

    start = scan_point(isl, bb)
    if start is None:
        return 0
    # 射线方向：优先朝主管 bbox 中心
    dirs2 = []
    if main_idx is not None and main_idx != idx:
        mbb = poly.Outline(main_idx).BBox()
        cx = (P.ToMM(mbb.GetLeft()) + P.ToMM(mbb.GetRight())) / 2.0
        cy = (P.ToMM(mbb.GetTop()) + P.ToMM(mbb.GetBottom())) / 2.0
        base = math.atan2(cy - start[1], cx - start[0])
    else:
        base = 0.0
    for k2 in range(8):
        ang = base + k2 * math.pi / 4.0
        dirs2.append((math.cos(ang), math.sin(ang)))
    targets = []
    if main_idx is not None and main_idx != idx:
        mchain = poly.Outline(main_idx)
        for (ux, uy) in dirs2:
            for k2 in range(1, 601):          # 最多 30mm
                px2 = start[0] + ux * 0.05 * k2
                py2 = start[1] + uy * 0.05 * k2
                vt = P.VECTOR2I(int(P.FromMM(px2)), int(P.FromMM(py2)))
                if mchain.PointInside(vt, -1):
                    targets.append((px2, py2))
                    break
            if len(targets) >= 4:
                break
    if not targets:
        bd = None
        for j in range(poly.OutlineCount()):
            if j == idx:
                continue
            bb2 = poly.Outline(j).BBox()
            p = scan_point(poly.Outline(j), bb2)
            if p is None:
                continue
            dd = _bbox_pt_dist(start[0], start[1], P.ToMM(bb2.GetLeft()),
                               P.ToMM(bb2.GetTop()), P.ToMM(bb2.GetRight()),
                               P.ToMM(bb2.GetBottom()))
            if bd is None or dd < bd:
                bd, best = dd, p
        if bd is not None:
            targets.append(best)
    # 近处 GND 铜兜底目标：走线最近点（含穿岛走线，可借道）/过孔/焊盘。
    # 焊盘与过孔若落在岛内 = 退化解（连了就等同没连），剔除；走线点保留。
    coop = []
    for t in board.GetTracks():
        if not same_net(t.GetNetname(), GND):
            continue
        if isinstance(t, P.PCB_VIA):
            vp = t.GetPosition()
            coop.append((P.ToMM(vp.x), P.ToMM(vp.y), False))
        else:
            s4, e4 = t.GetStart(), t.GetEnd()
            sx, sy, ex, ey = P.ToMM(s4.x), P.ToMM(s4.y), P.ToMM(e4.x), P.ToMM(e4.y)
            dx, dy = ex - sx, ey - sy
            l2 = dx * dx + dy * dy
            if l2 == 0.0:
                qx, qy = sx, sy
            else:
                tt2 = max(0.0, min(1.0, ((start[0] - sx) * dx + (start[1] - sy) * dy) / l2))
                qx, qy = sx + tt2 * dx, sy + tt2 * dy
            coop.append((qx, qy, True))
    for fp in board.GetFootprints():
        for pad in fp.Pads():
            if same_net(pad.GetNetname(), GND):
                pp = pad.GetPosition()
                coop.append((P.ToMM(pp.x), P.ToMM(pp.y), False))
    coop.sort(key=lambda q: (q[0] - start[0]) ** 2 + (q[1] - start[1]) ** 2)
    n_add = 0
    for (qx, qy, is_trk) in coop:
        vt = P.VECTOR2I(int(P.FromMM(qx)), int(P.FromMM(qy)))
        if not is_trk and isl.PointInside(vt, -1):
            continue                          # 岛内焊盘/过孔 = 退化目标
        targets.append((qx, qy))
        n_add += 1
        if n_add >= 4:
            break
    if not targets:
        return 0
    lname = 'F' if lay == P.F_Cu else 'B'
    PH7 = ((0.0, 0.0), (0.5, 0.5), (0.5, 0.0), (0.0, 0.5),
           (0.25, 0.25), (0.75, 0.25), (0.25, 0.75))
    res = None
    got_w = 0.254
    tries = 0
    for (tx, ty) in targets[:8]:
        for w in (0.254, 0.127):
            for grid in (0.05, 0.1):
                for sh in PH7:
                    res = maze_route(board, GND, (start[0], start[1], lname),
                                     (tx, ty, lname), width_mm=w, clr_mm=0.2,
                                     grid_mm=grid,
                                     grid_shift=(sh[0] * grid, sh[1] * grid))
                    got_w = w
                    tries += 1
                    if res is not None:
                        break
                    if tries >= 64:
                        break
                if res is not None or tries >= 64:
                    break
            if res is not None or tries >= 64:
                break
        if res is not None or tries >= 64:
            break
    if res is None:
        return 0
    segs, vias = res
    n = 0
    for l2, pl in segs:
        for a, b in zip(pl[:-1], pl[1:]):
            if a == b:
                continue
            t = P.PCB_TRACK(board)
            t.SetNet(find_net(board, GND))
            t.SetLayer(P.F_Cu if l2 == 'F' else P.B_Cu)
            t.SetStart(_pt(*a))
            t.SetEnd(_pt(*b))
            t.SetWidth(P.FromMM(got_w))
            board.Add(t)
            n += 1
    for (vx, vy) in vias:
        v = P.PCB_VIA(board)
        v.SetNet(find_net(board, GND))
        v.SetPosition(_pt(vx, vy))
        v.SetWidth(P.FromMM(0.6))
        v.SetDrill(P.FromMM(0.3))
        board.Add(v)
        n += 1
    return n


def add_stitching_vias(board, target=8, min_sep_mm=9.0):
    obst_pads = []
    for fp in board.GetFootprints():
        for pad in fp.Pads():
            obst_pads.append(pad.GetBoundingBox())
    obst_tr = [t for t in board.GetTracks() if not isinstance(t, P.PCB_VIA)]
    obst_via = [t for t in board.GetTracks() if isinstance(t, P.PCB_VIA)]
    bb = board.GetBoardEdgesBoundingBox()
    m = P.FromMM(1.2)
    cands = []
    step = P.FromMM(1.0)
    y = bb.GetTop() + m
    while y < bb.GetBottom() - m:
        x = bb.GetLeft() + m
        while x < bb.GetRight() - m:
            p = P.VECTOR2I(int(x), int(y))
            ok = True
            for b in obst_pads:
                if b.Contains(p):
                    ok = False
                    break
                # 点到 bbox 距离 >= 0.55mm
                dx = max(b.GetLeft() - p.x, 0, p.x - b.GetRight())
                dy = max(b.GetTop() - p.y, 0, p.y - b.GetBottom())
                if (dx * dx + dy * dy) ** 0.5 < P.FromMM(0.55):
                    ok = False
                    break
            if ok:
                for t in obst_tr:
                    if _seg_dist_mm(p, t.GetStart(), t.GetEnd()) < P.ToMM(t.GetWidth()) / 2 + 0.55:
                        ok = False
                        break
            if ok:
                for v in obst_via:
                    if _dist_mm(p, v.GetPosition()) < 0.3 + 0.3 + 0.3:
                        ok = False
                        break
            if ok:
                cands.append(p)
            x += step
        y += step
    picked = []
    if cands:
        picked.append(cands[0])
        while len(picked) < target:
            best, bestd = None, -1
            for c in cands:
                d = min(_dist_mm(c, q) for q in picked)
                if d > bestd + 1e-9:
                    best, bestd = c, d
            if best is None or bestd < P.ToMM(min_sep_mm):
                break
            picked.append(best)
    gnd = find_net(board, GND)
    for p in picked:
        v = P.PCB_VIA(board)
        v.SetNet(gnd)
        v.SetPosition(p)
        v.SetWidth(P.FromMM(0.6))
        v.SetDrill(P.FromMM(0.3))
        try:
            v.SetViaType(P.VIATYPE_THROUGH)
            v.SetLayerPair(P.F_Cu, P.B_Cu)
        except Exception:
            pass
        board.Add(v)
    return len(picked)


def run_drc():
    out = WORK / 'drc.json'
    r = subprocess.run([cfg['cli'], 'pcb', 'drc', '--format', 'json', '-o', str(out),
                        '--severity-all', '--exit-code-violations', str(BOARD)],
                       capture_output=True, text=True, encoding='utf-8', errors='replace')
    rep = json.loads(out.read_text(encoding='utf-8'))
    viol = rep.get('violations') or []
    unconn = rep.get('unconnected_items') or []
    by_rule = {}
    for v in viol:
        k = '%s/%s' % (v.get('severity'), v.get('type'))
        by_rule[k] = by_rule.get(k, 0) + 1
    return {'violations': len(viol), 'unconnected': len(unconn),
            'parity': len(rep.get('schematic_parity') or []),
            'by_rule': by_rule, 'exit': r.returncode,
            'unconnected_list': [{'a': (u.get('description') or '')[:120]} for u in unconn[:20]]}


# ---------------------------------------------------------------- 报告 & 渲染
def report_and_render(rules, fixes_report):
    board = P.LoadBoard(str(BOARD))
    tracks = [t for t in board.GetTracks() if not isinstance(t, P.PCB_VIA)]
    vias = [t for t in board.GetTracks() if isinstance(t, P.PCB_VIA)]
    total_len_mil = sum(P.ToMils(t.GetLength()) for t in tracks)
    per_net = {}
    w_hist = {}
    for t in tracks:
        nm = t.GetNetname()
        per_net[nm] = per_net.get(nm, 0.0) + P.ToMils(t.GetLength())
        w = round(P.ToMM(t.GetWidth()), 3)
        w_hist[w] = w_hist.get(w, 0) + 1
    rep = {
        'rules': rules,
        'fixes': fixes_report,
        'tracks': len(tracks),
        'vias': len(vias),
        'track_len_mil_total': round(total_len_mil, 1),
        'track_width_mm_hist': dict(sorted(w_hist.items())),
        'track_len_mil_by_net_top': dict(sorted(per_net.items(),
                                                key=lambda kv: -kv[1])[:10]),
        'zones': len(list(board.Zones())),
    }
    rep['drc'] = run_drc()
    # 报告先落盘：渲染是可选的，缺 pymupdf 不能让整轮布线被记成失败。
    (WORK / 'route_report.json').write_text(
        json.dumps(rep, ensure_ascii=False, indent=1), encoding='utf-8')
    try:
        _render_preview(rep)
    except Exception as error:                      # noqa: BLE001 - best effort only
        rep['render'] = 'skipped: %s' % error
        (WORK / 'route_report.json').write_text(
            json.dumps(rep, ensure_ascii=False, indent=1), encoding='utf-8')
    return rep


def _render_preview(rep):
    pdf = WORK / 'routed_preview.pdf'
    subprocess.run([cfg['cli'], 'pcb', 'export', 'pdf', '-o', str(pdf), '--mode-single',
                    '-l', 'F.Cu,B.Cu,F.Silkscreen,Edge.Cuts', str(BOARD)],
                   check=True, capture_output=True)
    import pymupdf
    doc = pymupdf.open(str(pdf))
    page = doc[0]
    x0 = y0 = 1e18
    x1 = y1 = -1e18
    for dr in page.get_drawings():
        rr = dr['rect']
        x0 = min(x0, rr.x0); y0 = min(y0, rr.y0)
        x1 = max(x1, rr.x1); y1 = max(y1, rr.y1)
    clip = pymupdf.Rect(x0 - 6.0, y0 - 6.0, x1 + 6.0, y1 + 6.0)
    sx = max(2.0, 1800.0 / max(clip.width, clip.height))
    page.get_pixmap(matrix=pymupdf.Matrix(sx, sx), clip=clip).save(str(WORK / 'routed_preview.png'))
    for name, f0, f1 in (('routed_zoom_top.png', 0.00, 0.30),
                         ('routed_zoom_mid.png', 0.28, 0.74),
                         ('routed_zoom_bottom.png', 0.68, 1.00)):
        c = pymupdf.Rect(clip.x0, clip.y0 + clip.height * f0,
                         clip.x1, clip.y0 + clip.height * f1)
        sc = max(2.0, 1500.0 / max(c.width, c.height))
        page.get_pixmap(matrix=pymupdf.Matrix(sc, sc), clip=c).save(str(WORK / name))
    rep['render'] = 'ok'


def main():
    global FR_THREADS, FR_OIT
    args = sys.argv[1:]
    _load_route_cfg()
    if '--threads' in args:
        FR_THREADS = max(0, int(args[args.index('--threads') + 1]))
    if '--thorough' in args:
        FR_OIT = 0.0
    mp = int(args[args.index('--mp') + 1]) if '--mp' in args else 30
    skip_fr = '--skip-fr' in args
    drc_only = '--drc-only' in args
    no_gap = '--no-gap' in args          # 跳过 5.7 DRC 未连接兜底（看 FR 裸效果时用）
    WORK.mkdir(parents=True, exist_ok=True)

    if drc_only:
        rep = report_and_render({}, {})
        print(json.dumps(rep['drc'], ensure_ascii=False, indent=1))
        return

    fixes_report = {}

    print('== 0) 清板重置（回到纯布局）==')
    print('   重置:', reset_board())
    if FIX_TRACKS or FIX_VIAS or POWER_STAR_SPOKES or PRE_ROUTES or GND_STUB_PADS:
        print('== 0.5) 关键网预布 + +3V3 星形 ==')
        b = P.LoadBoard(str(BOARD))
        fixes_report['preroute_added'] = ensure_fixes(b)
        fixes_report['gnd_prelinks'] = add_gnd_prelinks(b)
        fixes_report['gnd_stubs'] = add_gnd_stubs(b)
        fixes_report['pre_routes'] = apply_pre_routes(b)
        fixes_report['power_star'] = apply_power_star(b)
        b.Save(str(BOARD))
    fixes_report['project_rules'] = set_project_rules()

    print('== 1) 导出 DSN v1 ==')
    dsn = export_dsn()
    print('   board.dsn %d bytes' % dsn.stat().st_size)
    fixes_report['dsn_patch_v1'] = patch_dsn(dsn, WORK / 'board_patched.dsn')
    print('   ', fixes_report['dsn_patch_v1'])

    if not skip_fr:
        print('== 2) Freerouting 第一遍（mp=%d）==' % mp)
        size = run_fr(WORK / 'board_patched.dsn', WORK / 'board.ses', mp)
        print('   board.ses %d bytes' % size)

        print('== 3) 剥悬空孔 -> 导入 v1 -> 导出 DSN v2 ==')
        txt = (WORK / 'board.ses').read_text(encoding='utf-8', errors='replace')
        if KEEP_GND:
            ok = 'keep'
        else:
            txt, ok = strip_net(txt, GND)
            assert ok, 'SES 中未找到 GND 块'
        txt, dang = strip_dangling_vias(txt)
        fixes_report['pass1_vias_stripped'] = dang
        (WORK / 'board_nognd.ses').write_text(txt, encoding='utf-8')
        reset_board()
        b = P.LoadBoard(str(BOARD))
        P.ImportSpecctraSES(b, str(WORK / 'board_nognd.ses'))
        fixes_report['pass1_fixes'] = ensure_fixes(b)
        fixes_report['pass1_gnd_prelinks'] = add_gnd_prelinks(b)
        fixes_report['pass1_gnd_stubs'] = add_gnd_stubs(b)
        fixes_report['pass1_pre_routes'] = apply_pre_routes(b)
        fixes_report['pass1_star'] = apply_power_star(b)
        b.Save(str(BOARD))
        w1 = sum(1 for _ in b.GetTracks() if not isinstance(_, P.PCB_VIA))
        dsn2 = export_dsn()
        (WORK / 'board_v2.dsn').write_text(
            (WORK / 'board.dsn').read_text(encoding='utf-8', errors='replace'),
            encoding='utf-8')
        fixes_report['dsn_patch_v2'] = patch_dsn(WORK / 'board_v2.dsn',
                                                 WORK / 'board_patched2.dsn')

        print('== 4) Freerouting 第二遍（补漏：PA12 / +3V3 等）==')
        size2 = run_fr(WORK / 'board_patched2.dsn', WORK / 'board2.ses', mp)
        print('   board2.ses %d bytes（v1 已导入轨 %d 条）' % (size2, w1))

    print('== 5) 最终导入 v2（基线 + SES2）==')
    src_ses = WORK / ('board2.ses' if not skip_fr else 'board.ses')
    txt = src_ses.read_text(encoding='utf-8', errors='replace')
    if KEEP_GND:
        ok = 'keep'
    else:
        txt, ok = strip_net(txt, GND)
    txt, dang2 = strip_dangling_vias(txt)
    fixes_report['final_vias_stripped'] = dang2
    (WORK / 'board_nognd2.ses').write_text(txt, encoding='utf-8')
    reset_board()
    b = P.LoadBoard(str(BOARD))
    P.ImportSpecctraSES(b, str(WORK / 'board_nognd2.ses'))
    b.Save(str(BOARD))
    print('   剥 GND: %s；剥悬空孔 %d %s' % (ok, len(dang2), dang2))

    print('== 5.5) 出口疏通 + 收尾补线（迷宫 A*）==')
    fixes_report['post_stage'] = stage_post_import()
    print('   ', fixes_report['post_stage'])

    print('== 5.7) DRC 未连接兜底（迷宫补线）==')
    if no_gap:
        print('   --no-gap：跳过（看 FR 裸效果）')
        fixes_report['gap_closure'] = 'skipped(--no-gap)'
    else:
        b = P.LoadBoard(str(BOARD))
        fixes_report['gap_closure'] = close_drc_gaps(b)
        b.Save(str(BOARD))
        print('   ', fixes_report['gap_closure'])

    print('== 6) GND 双面铺铜 + 缝合孔 ==')
    fixes_report['pours'] = add_gnd_pours()
    print('   ', fixes_report['pours'])

    print('== 7) DRC + 报告 + 渲染 ==')
    rep = report_and_render({}, fixes_report)
    print('   tracks=%d vias=%d' % (rep['tracks'], rep['vias']))
    print('   宽度直方图(mm):', rep['track_width_mm_hist'])
    print('   DRC:', json.dumps(rep['drc'], ensure_ascii=False))
    print('done.')


if __name__ == '__main__':
    main()
