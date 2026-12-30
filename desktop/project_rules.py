"""Persistence corrections for upstream rule tools on KiCad 10 projects."""
import json
import math
from pathlib import Path

MINIMUMS = {
    'clearance': 'min_clearance', 'minTrackWidth': 'min_track_width',
    'minViaDiameter': 'min_via_diameter', 'minViaDrill': 'min_through_hole_diameter',
    'minHoleDiameter': 'min_through_hole_diameter',
    'minMicroViaDiameter': 'min_microvia_diameter', 'minMicroViaDrill': 'min_microvia_drill',
}
DEFAULTS = {'trackWidth': 'track_width', 'viaDiameter': 'via_diameter', 'viaDrill': 'via_drill',
            'microViaDiameter': 'microvia_diameter', 'microViaDrill': 'microvia_drill'}


def write_project(path, data):
    temporary = path.with_suffix('.rules-tmp')
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    temporary.replace(path)


def set_design_rules(board_path, params):
    path = Path(board_path).with_suffix('.kicad_pro')
    data = json.loads(path.read_text(encoding='utf-8'))
    supported = set(MINIMUMS) | set(DEFAULTS) | {'requireCourtyard', 'courtyardClearance'}
    if params.keys() - supported:raise ValueError('不支持的规则参数：' + ', '.join(params.keys() - supported))
    for key, value in params.items():
        if key == 'requireCourtyard':
            if not isinstance(value, bool):raise ValueError('requireCourtyard 必须为布尔值。')
        elif isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
            raise ValueError('规则尺寸必须为非负有限数值：' + key)
    if 'minViaDrill' in params and 'minHoleDiameter' in params and params['minViaDrill'] != params['minHoleDiameter']:
        raise ValueError('KiCad 使用同一个最小通孔直径，minViaDrill 和 minHoleDiameter 不能冲突。')
    settings = data.setdefault('board', {}).setdefault('design_settings', {})
    rules = settings.setdefault('rules', {})
    for key, target in MINIMUMS.items():
        if key in params:rules[target] = params[key]
    if any(k in params for k in DEFAULTS):
        classes = data.setdefault('net_settings', {}).setdefault('classes', [])
        default = next((c for c in classes if c['name'] == 'Default'), None)
        if default is None:raise ValueError('工程缺少 Default 网络类；请先在 KiCad 保存工程。')
        for key, target in DEFAULTS.items():
            if key in params:default[target] = params[key]
    if 'requireCourtyard' in params:
        settings.setdefault('rule_severities', {})['missing_courtyard'] = 'error' if params['requireCourtyard'] else 'ignore'
    if 'courtyardClearance' in params:
        from utils.kicad_dru import persist_layer_constraint_rule
        name = 'yolopcb_courtyard_clearance'
        rule = f'(rule "{name}" (constraint courtyard_clearance (min {params["courtyardClearance"]}mm)))'
        result = persist_layer_constraint_rule(str(path.with_suffix('.kicad_dru')), name, rule)
        if not result.get('persisted'):raise RuntimeError(result.get('warning', '自定义规则保存失败。'))
    write_project(path, data)
    return {'success': True, 'persisted': True, 'projectFile': str(path),
            'message': '工程规则已写入，等待原生同步确认。', 'rules': get_design_rules(board_path)['rules']}


def get_design_rules(board_path):
    data = json.loads(Path(board_path).with_suffix('.kicad_pro').read_text(encoding='utf-8'))
    settings = data.get('board', {}).get('design_settings', {})
    minimums = settings.get('rules', {})
    default = next((c for c in data.get('net_settings', {}).get('classes', []) if c['name'] == 'Default'), {})
    rules = {key: minimums[target] for key, target in MINIMUMS.items() if target in minimums}
    rules.update({key: default[target] for key, target in DEFAULTS.items() if target in default})
    extra = {'minThroughDrill': 'min_through_hole_diameter', 'viasMinAnnularWidth': 'min_via_annular_width',
             'holeClearance': 'min_hole_clearance', 'holeToHoleMin': 'min_hole_to_hole',
             'copperEdgeClearance': 'min_copper_edge_clearance', 'silkClearance': 'min_silk_clearance'}
    rules.update({key: minimums[target] for key, target in extra.items() if target in minimums})
    rules['requireCourtyard'] = settings.get('rule_severities', {}).get('missing_courtyard', 'ignore') != 'ignore'
    dru = Path(board_path).with_suffix('.kicad_dru')
    if dru.exists():
        import sexpdata
        for entry in sexpdata.loads('(' + dru.read_text(encoding='utf-8') + ')'):
            if isinstance(entry, list) and len(entry) > 2 and str(entry[0]) == 'rule' and entry[1] == 'yolopcb_courtyard_clearance':
                for constraint in entry[2:]:
                    if (isinstance(constraint, list) and len(constraint) == 3 and str(constraint[1]) == 'courtyard_clearance'
                            and isinstance(constraint[2], list) and len(constraint[2]) == 2 and str(constraint[2][0]) == 'min'):
                        text = str(constraint[2][1])
                        if text.endswith('mm'):
                            try:rules['courtyardClearance'] = float(text[:-2])
                            except ValueError:rules['courtyardClearanceExpression'] = text
    return {'success': True, 'rules': rules, 'source': 'saved-project'}


def assign_net_classes(board_path, assignments):
    """Use KiCad's native pattern assignments, which Board Setup can import.

    The upstream tool writes its computed netclass_assignments cache. That
    cache is rebuilt from the schematic and must not be used as user rules.
    """
    path = Path(board_path).with_suffix('.kicad_pro')
    data = json.loads(path.read_text(encoding='utf-8'))
    settings = data.setdefault('net_settings', {})
    classes = {c['name'] for c in settings.get('classes', [])}
    patterns = settings.setdefault('netclass_patterns', [])
    for net, name in assignments.items():
        if name not in classes:raise ValueError('网络类不存在：' + name)
        if any(c in net for c in '*?[]\\'):raise ValueError('该网络名包含匹配符，请在原生网络类设置中配置：' + net)
        patterns[:] = [p for p in patterns if p.get('pattern') != net]
        patterns.insert(0, {'netclass': name, 'pattern': net})
    write_project(path, data)
    return {'success': True, 'persisted': True, 'assignments': assignments}
