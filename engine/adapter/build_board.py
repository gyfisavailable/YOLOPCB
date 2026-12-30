# -*- coding: utf-8 -*-
"""网表 -> .kicad_pcb（KiCad 官方库封装 + 网络绑定 + 初始摆放）

M1 spike：立创封装名 -> KiCad 库封装映射表 fp_map.json。
器件来源暂用 KiCad 官方库（后续可接 easyeda2kicad 的立创库）。

用法（kicad-mcp venv）: python build_board.py <netlist> <out.kicad_pcb> [--report r.json]
"""
import json
import os
import sys
from pathlib import Path

import pcbnew as P

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import netlist_in  # noqa: E402

import kicad_io as K  # noqa: E402


def _move_fields_to_fab(fp, names):
    """自定义数据字段移到 F.Fab 并隐藏。
    否则 SetField 默认落在 F.SilkS 且可见 → 丝印层叠一堆长文本（YOLOPCB_FP/LCSC），
    与 EasyEDA 侧成品"丝印只有位号"的约定不符（数据仍可被导出器读取）。"""
    moved = 0
    for f in fp.GetFields():
        if f.GetName() in names:
            f.SetLayer(P.F_Fab)
            f.SetVisible(False)
            moved += 1
    return moved


def build(netlist_path, out_path, fpmap_path, libdir, report_path=None):
    model = netlist_in.parse_file(str(netlist_path))
    model = netlist_in.prune(model, drop_single=True)
    comps = model['components']
    nets = model['nets']
    fpmap = json.loads(Path(fpmap_path).read_text(encoding='utf-8'))

    # libdir 支持用 os.pathsep 分隔的多个搜索根（工程私有 .pretty 在前，官方库在后）
    lib_roots = [Path(p) for p in str(libdir).split(os.pathsep) if p]

    def _entry(footprint):
        """立创封装名查映射表；已经是 KiCad 库名（Lib:Name）的直接透传。

        网表里若写的就是官方/工程库封装（原理图直接导出的网表就是这样），
        不该再要求工程里有一份 EasyEDA->KiCad 的映射。
        """
        ent = fpmap.get(footprint)
        if ent:
            return ent
        if ':' in footprint:
            lib, part = footprint.split(':', 1)
            if any((root / (lib + '.pretty') / (part + '.kicad_mod')).is_file()
                   for root in lib_roots):
                return {'lib': lib, 'fp': part}
        return None

    missing_map = sorted({c['footprint'] for c in comps.values()
                          if _entry(c['footprint']) is None})
    if missing_map:
        raise SystemExit('封装映射缺失: %s' % missing_map)

    board = P.BOARD()
    loaded = []
    for ref in sorted(comps):
        c = comps[ref]
        ent = _entry(c['footprint'])
        libdir_p = next((d / (ent['lib'] + '.pretty') for d in lib_roots
                         if (d / (ent['lib'] + '.pretty')).exists()), None)
        if libdir_p is None:
            raise SystemExit('封装库不存在: %s (搜索 %s)' % (ent['lib'], lib_roots))
        fp = P.FootprintLoad(str(libdir_p), ent['fp'])
        if fp is None:
            raise SystemExit('封装加载失败: %s / %s' % (ent['lib'], ent['fp']))
        fp.SetReference(ref)
        try:
            fp.SetValue(c['value'] or '')
        except Exception:
            fp.SetField('Value', c['value'] or '')
        fp.SetField('YOLOPCB_FP', c['footprint'])   # 引擎按立创封装名解析本体尺寸/HDR 类
        if c.get('lcsc'):
            fp.SetField('LCSC', c['lcsc'])
        _move_fields_to_fab(fp, ('YOLOPCB_FP', 'LCSC', 'KiLib_Generator'))
        board.Add(fp)
        loaded.append((ref, fp))

    # ---------------- 初始摆放（mil；engine 之后重摆非芯片件） ----------------
    pads_of = {ref: sum(1 for _ in fp.Pads()) for ref, fp in loaded}
    byref = {ref: fp for ref, fp in loaded}
    placements = {}
    chips = sorted((r for r, n in pads_of.items() if n >= 6 and r.startswith('U')),
                   key=lambda r: -pads_of[r])
    if chips:
        placements[chips[0]] = {'x': 2000.0, 'y': 2000.0, 'rot': 0}
    hdrs = sorted(r for r in pads_of if r.startswith('J'))
    side_pos = [(700.0, 700.0), (3300.0, 700.0)]
    bottom = [(1400.0 + i * 400.0, 3700.0) for i in range(4)]
    for i, r in enumerate(hdrs):
        if i < len(side_pos):
            placements[r] = {'x': side_pos[i][0], 'y': side_pos[i][1], 'rot': 0}
        else:
            placements[r] = {'x': bottom[(i - len(side_pos)) % 4][0],
                             'y': bottom[(i - len(side_pos)) % 4][1], 'rot': 0}
    items = [ref for ref, fp in loaded if ref not in placements]
    # 非排针件初始网格：围绕芯片分上下两带、每行 x 居中（中性种子）——
    # engine 会全部重摆，但"去耦就近锚定"等评分依赖种子位置：
    # ① 全排在芯片南侧一条列会把电容锚定偏南；
    # ② 多脚件（供电件 U2 等）会作为 tier1 锚点被去耦电容引用，
    #    其"幻影种子位置"必须靠近芯片（否则电容被牵到种子所在的远处）
    if items:
        per = 5
        cx0, cy0 = 2000.0, 2000.0
        items.sort(key=lambda r: (-pads_of[r], r))
        ys = [cy0 - 1000.0, cy0 - 700.0, cy0 + 700.0, cy0 + 1000.0]
        for idx, ref in enumerate(items):
            row = idx // per
            col = idx % per
            n_in_row = min(per, len(items) - row * per)
            x = cx0 + (col - (n_in_row - 1) / 2.0) * 300.0
            y = ys[row] if row < len(ys) else ys[-1]
            placements[ref] = {'x': x, 'y': y, 'rot': 0}
    ap = K.apply_placements(board, placements)
    K.set_outline(board, 0, 0, 4000, 5000)

    # ---------------- 网络绑定 ----------------
    netmap = {}
    for name in nets:
        ni = P.NETINFO_ITEM(board, name)
        board.Add(ni)
        netmap[name] = ni
    byref = {fp.GetReference(): fp for fp in board.GetFootprints()}
    rep = {'comps': len(comps), 'nets': len(nets), 'pins_total': 0, 'pins_bound': 0,
           'missing_pins': [], 'alias_hits': [], 'place_initial': len(placements),
           'applied': ap['applied'], 'apply_missing': ap['missing'],
           'warnings': model.get('warnings', [])}
    for name, pins in nets.items():
        for p in pins:
            ref, pin = p.split('.', 1)
            fp = byref.get(ref)
            ent = _entry(comps[ref]['footprint']) or {}
            alias = (ent.get('pad_alias') or {}).get(pin)
            targets = alias if isinstance(alias, list) else ([alias] if alias else [pin])
            matched = [pd for pd in fp.Pads() if pd.GetNumber() in targets]
            rep['pins_total'] += 1
            if matched:
                for pd in matched:
                    pd.SetNet(netmap[name])
                rep['pins_bound'] += 1
                if alias:
                    rep['alias_hits'].append(p + ' -> ' + ','.join(str(t) for t in targets))
            else:
                rep['missing_pins'].append(name + ':' + p)

    board.Save(str(out_path))
    if report_path:
        Path(report_path).write_text(json.dumps(rep, ensure_ascii=False, indent=1), encoding='utf-8')
    return rep


if __name__ == '__main__':
    args = sys.argv[1:]
    report = None
    if '--report' in args:
        i = args.index('--report')
        report = args[i + 1]
        del args[i:i + 2]
    cfg = K.load_cfg()
    rep = build(args[0], args[1], str(HERE / 'fp_map.json'), cfg['footprintLibDir'], report)
    print(json.dumps(rep, ensure_ascii=False, indent=1))
