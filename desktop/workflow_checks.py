"""Check saved KiCad artifacts at whole-board workflow boundaries."""
import json
import xml.etree.ElementTree as ET
from pathlib import Path
import pcbnew


def check_zones(board, board_path):
    """zones.json 在方案阶段写定，这里只核对它和当前板子是否还对得上。

    出现的位号必须存在于板上；分区里重复的位号直接算错。未被分区覆盖的器件
    引擎会就近并入已有区，所以只作为提示记录，不阻断交接。
    """
    path = Path(board_path).parent / 'zones.json'
    if not path.is_file():
        return None
    data = json.loads(path.read_text(encoding='utf-8'))

    def _refs(entry):
        """支持三种写法：列表 / {refs, side} / {groups: [[...], ...]}"""
        if isinstance(entry, dict):
            out = [str(ref) for ref in (entry.get('refs') or [])]
            for group in entry.get('groups') or []:
                out += [str(ref) for ref in group]
            return out
        return [str(ref) for ref in entry]

    refs = [ref for entry in data.values() for ref in _refs(entry)]
    duplicates = sorted({ref for ref in refs if refs.count(ref) > 1})
    on_board = {fp.GetReference() for fp in board.GetFootprints()}
    unknown = sorted(set(refs) - on_board)
    if unknown or duplicates:
        raise ValueError(f'zones.json 与板子不一致：未知位号 {unknown[:8]}，重复位号 {duplicates[:8]}')
    return {'zones': len(data), 'covered': len(set(refs)),
            'uncovered': sorted(on_board - set(refs))[:10]}


def check_saved_pours(board, copper):
    expected = {(p['net'], p['layer']) for p in copper.get('pours', [])}
    if not expected and not (copper.get('noPourReason') or '').strip():
        raise ValueError('缺少铺铜要求或不铺铜的设计理由。')
    filled = []
    for zone in board.Zones():
        if zone.GetIsRuleArea(): continue
        for layer in zone.GetLayerSet().Seq():
            if not pcbnew.IsCopperLayer(layer): continue
            name = board.GetLayerName(layer)
            if (not zone.IsFilled() or zone.NeedRefill() or not zone.HasFilledPolysForLayer(layer)
                    or not zone.GetFilledPolysList(layer).OutlineCount()):
                raise ValueError(f'铜区 {zone.GetNetname()} / {name} 尚无有效填充，请重新铺铜并保存。')
            filled.append((zone.GetNetname(), name))
    missing = expected.difference(filled)
    if missing:
        raise ValueError(f'已保存的板缺少预期铺铜 {sorted(missing)}，请创建铜区、填充并保存。')
    return [{'net': net, 'layer': layer} for net, layer in filled]


def check_stage(cli, args, cancelled):
    stage = args['stage']
    if stage == 'schematic':
        erc = cli.run('run_erc', {}, cancelled)
        exported = cli.run('export_artifacts', {'kind': 'netlist'}, cancelled, extra_options=('--format', 'kicadxml'))
        netlist = ET.parse(exported['files'][0])
        parts = [part for part in netlist.findall('./components/comp')
                 if part.find("property[@name='exclude_from_board']") is None]
        missing = [part.get('ref') for part in parts if not part.findtext('footprint')]
        if not parts or missing or not erc['passed'] or exported['sourceChangedDuringRun']:
            raise ValueError(f"原理图未通过交接：板上元件 {len(parts)}，缺封装 {missing}，ERC {erc['violationCount']} 项。报告 {erc['files']}")
        return {'components': len(parts), 'erc': erc['files'][0], 'netlist': exported['files'][0]}

    if stage not in ('placement', 'routing', 'verification'):
        raise ValueError('未知的交接阶段。')
    board = pcbnew.LoadBoard(str(cli.board))
    outline = pcbnew.SHAPE_POLY_SET()
    if not list(board.GetFootprints()) or not board.GetBoardPolygonOutlines(outline, False) or not outline.OutlineCount():
        raise ValueError('缺少板上封装或闭合板框。')
    zones = check_zones(board, cli.board)
    final = stage == 'verification'
    fills = check_saved_pours(board, args.get('copper', {})) if final else []
    outcome = cli.run('run_drc', {}, cancelled, extra_options=('--schematic-parity',), refill_zones=not final)
    report = json.loads(Path(outcome['files'][0]).read_text(encoding='utf8'))
    blockers = [v for v in report['violations'] if v.get('severity') == 'error'] + report['schematic_parity']
    if stage != 'placement':
        blockers += report['unconnected_items']
    if blockers or outcome['sourceChangedDuringRun']:
        raise ValueError(f"交接有 {len(blockers)} 个阻断项：{[v.get('description') for v in blockers[:5]]}。详见 {outcome['files'][0]}")
    evidence = {'drc': outcome['files'][0], 'opens': outcome['unconnectedCount'],
                'warnings': [v['description'] for v in report['violations'] if v.get('severity') == 'warning']}
    if final: evidence['filledZones'] = fills
    if zones: evidence['zones'] = zones
    if args.get('recheckErc'):
        erc = cli.run('run_erc', {}, cancelled)
        if not erc['passed']:
            raise ValueError(f"当前工程规则下的 ERC 未通过：{erc['files'][0]}")
        evidence['erc'] = erc['files'][0]
    return evidence
