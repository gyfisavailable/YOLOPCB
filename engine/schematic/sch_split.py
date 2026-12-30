#!/usr/bin/env python3
# =============================================================================
# 原理图自动分页：把大网表按"功能模块连通性"拆成多页（按需分页）
# =============================================================================
# 解决两个痛点：
#   1) sch_build 原来是单页流水线：整板大网表挤一张 A4 -> 布局密集拥挤、可读性差。
#   2) --new-page 每跑一轮就新建一页，失败/重试的页从没人删 -> 工程里堆满空白页
#      （清理见 sch_pages.py）。
#
# 拆页原则（按需）：
#   - 器件数 <= 单页容量 -> 不拆（小板行为完全不变）
#   - 超出 -> 按共连接紧密度（信号网权重 3、电源网权重 1）贪心聚成 N 页，
#     每页独立 hub（连接度最高者），页内仍用 sch_layout 引脚贴合布局
#   - 跨页网络（cross）：成员分散在 >=2 页的网络。连线计划时按"页内子网"处理，
#     由 plan() 的"每组一个带网名 stub/旗标"规则 + EDA 网名全局并网打通，
#     校验时全工程网表按网名合并，逐网比对不受分页影响。
#
# 用法（sch_build 内部调用；CLI 用于预览拆页方案）：
#   python3 sch_split.py <netlist> [--page-size 1170x825] [--max-parts N]
# =============================================================================
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)

try:
    from sch_layout import is_power  # noqa: E402
except Exception:                                     # 离线兜底（仅供 CLI 预览）
    POWER_SET = ('GND', 'VCC', 'VDD', 'VSS', 'VEE', 'AGND', 'DGND', 'PGND',
                 '+3V3', '+5V', '+12V', '+1V8', '+2V8', '+3V8', 'VBAT', 'VIN',
                 '3.3V', '5V', '12V', '1.8V', '2.8V', '-5V', '-12V')

    def is_power(name):
        if not name:
            return False
        u = name.upper().lstrip('/')
        for p in POWER_SET:
            if u == p:
                return True
            tail = p.lstrip('+-')
            if u.lstrip('+-') == tail:
                return True
            if u.startswith(p) and len(u) <= len(p) + 2:
                return True
        return False

# 默认单页器件容量（hybrid 风格实测 A4 可读密度约 30 件）
DEFAULT_MAX_PARTS = 30
DEFAULT_PAGE = (1170, 825)


def co_adjacency(comps, nets):
    """共连接紧邻度（只用非电源网）：{ref: {ref: 权重，信号网 3}}
    电源网不参与聚簇——否则退耦电容靠 GND/+3V3 全粘到主芯片页，
    把页容量吃光，USB/电源等模块被挤成孤页。"""
    import collections
    adj = collections.defaultdict(dict)
    for r in comps:
        _ = adj[r]
    for net, pins in nets.items():
        if is_power(net):
            continue
        members = sorted({p.split('.', 1)[0] for p in pins if p.split('.', 1)[0] in comps})
        if len(members) < 2:
            continue
        w = 3
        for a in members:
            for b in members:
                if a != b:
                    adj[a][b] = adj[a].get(b, 0) + w
    return adj


def power_nets_of(comps, nets):
    """每个器件参与的电源网集合（纯电源件分派用）"""
    out = {r: set() for r in comps}
    for net, pins in nets.items():
        if not is_power(net):
            continue
        for p in pins:
            r = p.split('.', 1)[0]
            if r in out:
                out[r].add(net)
    return out


def pick_hub(comps, nets):
    """页内 hub：非电源连接度最高的器件"""
    deg = {r: 0 for r in comps}
    for net, pins in nets.items():
        if is_power(net):
            continue
        for p in pins:
            r = p.split('.', 1)[0]
            if r in deg:
                deg[r] += 1
    if not deg or max(deg.values()) == 0:
        deg = {r: 0 for r in comps}
        for net, pins in nets.items():
            for p in pins:
                r = p.split('.', 1)[0]
                if r in deg:
                    deg[r] += 1
    if not deg:
        return next(iter(comps), None)
    return max(sorted(deg), key=lambda r: deg[r])


def _cluster_one(unplaced, adj, cap):
    """从未分配集合里贪心拉出一个紧耦合簇（<= cap 件）。确定性：同分按位号。"""
    def deg(r):
        return sum(adj[r].values())

    seed = max(sorted(unplaced), key=lambda r: (deg(r), r))
    cluster = [seed]
    cl = {seed}
    while len(cluster) < cap:
        cand = None
        for r in sorted(unplaced - cl):
            s = sum(adj[r].get(c, 0) for c in cluster)
            if s <= 0:
                continue
            if cand is None or s > cand[0]:
                cand = (s, r)
        if cand is None:
            break
        cluster.append(cand[1])
        cl.add(cand[1])
    return cluster


def schedule(components, nets, page=DEFAULT_PAGE, style='hybrid', max_parts=None, verbose=True):
    """拆页调度。返回:
    {
      'pages': [{'refs': [...], 'nets': {...页内子网（含跨页网络的页内脚）}, 'hub': 'U1'}, ...],
      'cross_nets': {'SIG_A': [0, 2], ...},        # net -> 涉及页序号
      'page_size': (W, H),
      'warnings': [...]
    }
    nets 的页内子网已按页内器件过滤并保留跨页单脚项（配合 plan(keep_single_nets)）。
    """
    W, H = page
    cap = int(max_parts) if max_parts else DEFAULT_MAX_PARTS
    if not max_parts:
        # 图幅越大，单页容量按面积等比放大（A3≈A4×2 -> 约 60 件；设上限防单页过挤）
        area_ratio = (float(W) * float(H)) / (1170.0 * 825.0)
        cap = int(round(DEFAULT_MAX_PARTS * max(1.0, area_ratio ** 0.75)))
        cap = max(8, min(80, cap))
    if style == 'labels' and not max_parts:
        cap = max(20, int(cap * 0.8))          # 每脚一个端口更占地
    refs = sorted(components)
    warnings = []

    # ---- 1) 非电源网聚簇（孤件/纯电源件排除，稍后分派）----
    adj = co_adjacency(components, nets)
    if len(refs) <= cap:
        pages_assign = [list(refs)]
        why = '单页（%d 件 <= 容量 %d）' % (len(refs), cap)
        loose = []
    else:
        connected = {r for r in refs if adj.get(r) and any(v > 0 for v in adj[r].values())}
        loose = [r for r in refs if r not in connected]
        unplaced = set(connected)
        pages_assign = []
        while unplaced:
            cluster = _cluster_one(unplaced, adj, cap)
            pages_assign.append(cluster)
            unplaced -= set(cluster)
        if not pages_assign:
            pages_assign = [[]]

    # ---- 2) 孤件（无任何非电源连接，多为退耦帽/电源件）就近分派：
    #        优先与"电源网共现最多"的未满页；同分给最不满的页（均衡）；
    #        所有页都满 -> 开新页承接 ----
    if loose:
        pnets = power_nets_of(components, nets)
        for r in sorted(loose):
            best, best_key = None, None
            for pi, pg in enumerate(pages_assign):
                if len(pg) >= cap:
                    continue                      # 页满不接收（防溢）
                shared = pnets[r] & set().union(*(pnets[m] for m in pg)) if pg else set()
                key = (len(shared), -len(pg))
                if best_key is None or key > best_key:
                    best, best_key = pi, key
            if best is None:
                pages_assign.append([r])          # 开新页承载
            else:
                pages_assign[best].append(r)

    # ---- 3) 统一重建页数据 ----
    why = ('单页（%d 件 <= 容量 %d）' % (len(refs), cap)) if len(refs) <= cap else \
          ('自动分页：%d 件 -> %d 页（容量 %d 件/页，孤件/纯电源件就近分派）' % (len(refs), len(pages_assign), cap))
    pages = []
    cross = {}
    for idx, page_refs in enumerate(pages_assign):
        page_refs = sorted(page_refs)
        pset = set(page_refs)
        page_nets = {}
        for net, pins in nets.items():
            lo = [p for p in pins if p.split('.', 1)[0] in pset]
            if not lo:
                continue
            if len(lo) < len(pins):
                cross.setdefault(net, []).append(idx)
            page_nets[net] = lo
        hub = pick_hub({r: components[r] for r in page_refs},
                       {n: [p for p in v] for n, v in page_nets.items()})
        pages.append({'refs': page_refs, 'nets': page_nets, 'hub': hub})

    # 只在一页出现过的"跨页"登记其实是完整的（len(lo)==len(pins)），剔除
    cross = {n: sorted(v) for n, v in cross.items() if len(v) > 1}

    if verbose:
        print('—— 分页调度 ——')
        print('  %s' % why)
        for i, pg in enumerate(pages):
            print('  页%d: %d 件, hub=%s, refs=%s' % (i + 1, len(pg['refs']), pg['hub'], ','.join(pg['refs'][:12]) + ('...' if len(pg['refs']) > 12 else '')))
        if cross:
            print('  跨页网络 %d 个（同名自动并网）: %s' % (len(cross), ' '.join(sorted(cross)[:10]) + ('...' if len(cross) > 10 else '')))
    return {'pages': pages, 'cross_nets': cross, 'page_size': page, 'warnings': warnings}


def page_of(schedule_result, ref):
    """器件所在页序号（不在任何页返回 -1）"""
    for i, pg in enumerate(schedule_result['pages']):
        if ref in pg['refs']:
            return i
    return -1


def nets_for_page(schedule_result, idx):
    return schedule_result['pages'][idx]['nets']


def refs_for_page(schedule_result, idx):
    return schedule_result['pages'][idx]['refs']


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    sys.path.insert(0, here)
    import argparse
    import netlist_in
    import sch_layout
    global is_power
    is_power = sch_layout.is_power

    ap = argparse.ArgumentParser(description='网表分页方案预览（不碰 EDA）')
    ap.add_argument('netlist')
    ap.add_argument('--page-size', help='图页尺寸 WxH（默认 A4 1170x825）')
    ap.add_argument('--max-parts', type=int, default=None, help='单页器件容量（默认 %d）' % DEFAULT_MAX_PARTS)
    ap.add_argument('--style', choices=('hybrid', 'labels'), default='hybrid')
    args = ap.parse_args()

    model = netlist_in.prune(netlist_in.parse_file(args.netlist))
    if args.page_size:
        W, H = (int(v) for v in args.page_size.split('x'))
        page = (W, H)
    else:
        page = DEFAULT_PAGE
    sch = schedule(model['components'], model['nets'], page=page, style=args.style,
                   max_parts=args.max_parts)
    total_cross = sum(1 for n in sch['cross_nets'])
    print('器件 %d | 网络 %d -> %d 页 | 跨页网络 %d' % (
        len(model['components']), len(model['nets']), len(sch['pages']), total_cross))


if __name__ == '__main__':
    main()
