"""zones.json 解析回归：三种写法、groups 拆分、去重与兜底。

    python runtime/kicad/bin/python.exe engine/docs/test_zones_groups.py
"""
import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'layout'))
import engine_v05  # noqa: E402

def model_for(payload):
    """按本用例提到的位号造一个最小模型，避免"未覆盖器件兜底"干扰断言。"""
    universe = {'U1', 'U2', 'R1', 'R2', 'R3', 'C1', 'SW1', 'SW2', 'SW3', 'SW4', 'D1', 'J1'}
    mentioned = set()
    for value in payload.values():
        if isinstance(value, dict):
            mentioned.update(value.get('refs') or [])
            for group in value.get('groups') or []:
                mentioned.update(group)
        else:
            mentioned.update(value)
    refs = mentioned & universe          # 只保留真实存在的位号，NOPE 之类留给过滤器
    return SimpleNamespace(comps={r: {'pads': [], 'x': 0, 'y': 0, 'rot': 0} for r in refs},
                           refnets={}, nets={})

CASES = [
    ('列表写法', {'POWER': ['U1', 'C1']},
     [('POWER', ['U1', 'C1'], None, None)]),
    ('refs+side', {'POWER': {'refs': ['U1'], 'side': 'W'}},
     [('POWER', ['U1'], 'w', None)]),
    ('groups 保留为一块', {'UI_KEYS': {'side': 'S', 'groups': [['SW1', 'R1'], ['SW2', 'R2']]}},
     [('UI_KEYS', ['SW1', 'R1', 'SW2', 'R2'], 's', None)]),
    ('组外的 refs 收尾成一组', {'UI_KEYS': {'groups': [['SW1']], 'refs': ['SW1', 'R3']}},
     [('UI_KEYS', ['SW1', 'R3'], None, None)]),
    ('未知位号被过滤', {'POWER': ['U1', 'NOPE']},
     [('POWER', ['U1'], None, None)]),
    ('跨区重复只归先声明的', {'A': ['U1'], 'B': ['U1', 'U2']},
     [('A', ['U1'], None, None), ('B', ['U2'], None, None)]),
]

failures = 0
for label, payload, expected in CASES:
    with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False, encoding='utf-8') as handle:
        json.dump(payload, handle, ensure_ascii=False)
        path = handle.name
    regions = engine_v05.load_zones(path, model_for(payload))
    got = [(g.id, sorted(g.refs), g.side, g.order) for g in regions]
    want = [(rid, sorted(refs), side, order) for rid, refs, side, order in expected]
    if got != want:
        failures += 1
        print('FAIL %s\n  期望 %s\n  实际 %s' % (label, want, got))
    else:
        print('OK   %s' % label)
    Path(path).unlink()

# 组块参数：layout / cols / matrix 必须原样保留，交给 layout_zone_blocks 拼装
shape_cases = [
    ({'K': {'groups': [['SW1'], ['SW2'], ['SW3'], ['SW4']]}}, 'row', None),
    ({'K': {'groups': [['SW1'], ['SW2'], ['SW3']], 'layout': 'grid', 'cols': 3}}, 'grid', 3),
    ({'K': {'groups': [['SW1'], ['SW2'], ['SW3'], ['SW4']], 'matrix': [2, 2]}}, 'grid', 2),
]
for payload, want_layout, want_cols in shape_cases:
    with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False, encoding='utf-8') as handle:
        json.dump(payload, handle, ensure_ascii=False)
        path = handle.name
    region = engine_v05.load_zones(path, model_for({'K': ['SW1', 'SW2', 'SW3', 'SW4']}))[0]
    got = (region.layout, region.cols, len(region.groups))
    want = (want_layout, want_cols, len(payload['K']['groups']))
    if got != want:
        failures += 1
        print('FAIL 组块参数 %s: 期望 %s，实际 %s' % (payload['K'], want, got))
    else:
        print('OK   组块参数 %s -> %s' % (payload['K'].get('layout', 'row'), got))
    Path(path).unlink()

print('结果: ' + ('PASS' if not failures else 'FAIL (%d 项)' % failures))
sys.exit(1 if failures else 0)
