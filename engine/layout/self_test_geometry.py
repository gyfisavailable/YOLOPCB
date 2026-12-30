#!/usr/bin/env python3
# =============================================================================
# 几何模型回归测试（layout 层）
# 覆盖两类历史 bug：
#   1) 焊盘按脚号去重（Type-C 外壳 EH=7 ×4 被吞）→ engine bbox/HPWL/refit 全错
#   2) gen_dsn 的 wiring 段写层数字而非层名 → Freerouting 静默丢弃预布线
# 用法: python3 self_test_geometry.py
# =============================================================================
import json
import os
import re
import subprocess
import sys
import tempfile

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
WS = os.path.dirname(os.path.dirname(BASE))

import engine_v03 as E3  # noqa: E402
import engine_v04 as E4  # noqa: E402

FAILS = []


def check(name, cond, detail=''):
    if cond:
        print('  [OK]   %s' % name)
    else:
        print('  [FAIL] %s %s' % (name, detail))
        FAILS.append(name)


# ---- 合成 seed：一个"假 Type-C"（4 个同号壳脚）+ 一个 0603 ----
def pad(n, x, y, net, hx=15.0, hy=22.5, layer=1):
    return {'n': n, 'x': x, 'y': y, 'net': net, 'layer': layer,
            'pw': hx * 2, 'ph': hy * 2, 'hx': hx, 'hy': hy}


SEED = {
    'components': [
        {'ref': 'J4', 'x': 1000.0, 'y': 0.0, 'rot': 0,
         'fp': 'TYPE-C-SMD_TYPE-C-6P_1',
         'pads': [
             pad('A12', 900, -30, 'GND'), pad('A9', 900, -20, 'VBUS'),
             pad('B12', 900, 30, 'GND'), pad('B9', 900, 20, 'VBUS'),
             pad('A5', 900, 0, 'CC1'), pad('B5', 900, 10, 'CC2'),
             pad('7', 830, -40, 'GND', 22, 37), pad('7', 830, 40, 'GND', 22, 37),
             pad('7', 1170, -40, 'GND', 22, 37), pad('7', 1170, 40, 'GND', 22, 37),
         ]},
        {'ref': 'C1', 'x': 1100.0, 'y': -100.0, 'rot': 90, 'fp': 'C0603',
         'pads': [pad('1', 1100, -127.6, 'OSC_IN'), pad('2', 1100, -72.4, 'GND')]},
    ],
    'nets': {
        'GND': ['J4.A12', 'J4.B12', 'J4.7', 'J4.7', 'J4.7', 'J4.7', 'C1.2'],
        'OSC_IN': ['C1.1', 'J4.A5'],
        'VBUS': ['J4.A9', 'J4.B9'],
        'CC1': ['J4.A5'],
        'CC2': ['J4.B5'],
    },
    'outline': {'left': 700, 'top': -200, 'right': 1300, 'bottom': 200},
    'holes': [],
    'tracks': [
        {'net': 'OSC_IN', 'layer': 1, 'a': [1100, -127.6], 'b': [1000, -100], 'w': 8},
        {'net': 'GND', 'layer': 2, 'a': [1000, -40], 'b': [1100, -72.4], 'w': 10},
    ],
    'copperVias': [],
}

print('== 1) engine_v03：重复脚号 / bbox / HPWL ==')
b = E3.Board(SEED)
check('J4 焊盘数 = 10（4 个同号壳脚不丢）', len(b.pads['J4']) == 10, 'got %d' % len(b.pads['J4']))
check('旧 dict 接口 offs 仍可用（同号留第一个）', '7' in b.offs['J4'])

bb = b.bbox('J4', 1000.0, 0.0, 0)
exp_minx = min(p['x'] for p in SEED['components'][0]['pads']) - E3.PAD_EXT
exp_maxx = max(p['x'] for p in SEED['components'][0]['pads']) + E3.PAD_EXT
exp_miny = min(p['y'] for p in SEED['components'][0]['pads']) - E3.PAD_EXT
exp_maxy = max(p['y'] for p in SEED['components'][0]['pads']) + E3.PAD_EXT
check('J4 bbox 覆盖全部壳脚（x）', abs(bb[0] - exp_minx) < 0.01 and abs(bb[2] - exp_maxx) < 0.01,
      'bbox=%s' % (bb,))
check('J4 bbox 覆盖全部壳脚（y）', abs(bb[1] - exp_miny) < 0.01 and abs(bb[3] - exp_maxy) < 0.01,
      'bbox=%s' % (bb,))

# HPWL：GND 网应包含 7 个焊盘（4 个壳脚全算）
j4_pads = SEED['components'][0]['pads']
positions = []
occ = {}
for pin in SEED['nets']['GND']:
    ref, num = pin.split('.', 1)
    if ref == 'J4':
        key = num
        occ[key] = occ.get(key, 0) + 1
        plist = [p for p in j4_pads if str(p['n']) == num]
        positions.append(plist[occ[key] - 1])
    elif ref == 'C1':
        positions.append(SEED['components'][1]['pads'][1])
expected_w = max(p['x'] for p in positions) - min(p['x'] for p in positions)
expected_h = max(p['y'] for p in positions) - min(p['y'] for p in positions)
check('GND HPWL 用全部 4 个壳脚', abs(b.calc_net('GND') - (expected_w + expected_h)) < 1e-6,
      'calc=%s expect=%s' % (b.calc_net('GND'), expected_w + expected_h))

print('== 2) engine_v04：pad_world 同号索引 ==')
m = E4.Model(SEED)
check('v04 J4 焊盘数 = 10', len(m.comps['J4']['pads']) == 10, 'got %d' % len(m.comps['J4']['pads']))
p0 = m.pad_world('J4', '7', 0)
p3 = m.pad_world('J4', '7', 3)
check('pad_world(idx=0) 与 idx=3 不同', p0 != p3, '%s vs %s' % (p0, p3))

print('== 3) gen_dsn：wiring 层名 / 重复脚号 ==')
tmp = tempfile.mkdtemp(prefix='geomtest_')
seed_path = os.path.join(tmp, 'seed.json')
dsn_path = os.path.join(tmp, 'board.dsn')
json.dump(SEED, open(seed_path, 'w', encoding='utf-8'))
gen = os.environ.get('YOLOPCB_GEN_DSN') or os.path.join(WS, 'scripts', 'routing', 'gen_dsn.py')
if not os.path.exists(gen):
    print('  [SKIP] gen_dsn.py 未随 KiCad 侧引擎移植（KiCad 用原生 ExportSpecctraDSN）')
else:
    r = subprocess.run([sys.executable, gen, seed_path, dsn_path], capture_output=True)
    if r.returncode != 0:
        check('gen_dsn 运行', False, r.stderr.decode('utf-8', 'replace')[:300])
    else:
        txt = open(dsn_path, encoding='utf-8').read()
        check('L1 wire 使用层名 TopLayer', '(wire (path TopLayer' in txt)
        check('L2 wire 使用层名 BottomLayer', '(wire (path BottomLayer' in txt)
        check('不再出现数字层名', not re.search(r'\(wire \(path [12]\b', txt))
        # J4 image 应有 10 个 pin；GND 网节点 6 个（A12/B12/7x4）
        img = re.search(r'\(image j4\n(.*?)\n    \)', txt, re.S)
        check('J4 image pin 数 = 10', bool(img) and img.group(1).count('(pin ') == 10,
              'got %d' % (img.group(1).count('(pin ') if img else -1))
        net = re.search(r'\(net GND\s+\(pins ([^)]*)\)', txt)
        n_j4 = len([x for x in (net.group(1).split() if net else []) if x.startswith('j4-')])
        check('GND 网含 J4 的 6 个节点（含 4 个壳脚）', n_j4 == 6, 'got %d' % n_j4)

print('== 4) 真实工程 seed：J4 bbox 回归（旧 bug 会漏前壳脚）==')
real = os.environ.get('YOLOPCB_SEED') or os.path.join(
    WS, 'projects', 'stm32f103c8t6_TYPEC', 'seed_final.json')
if os.path.exists(real):
    d = json.load(open(real, encoding='utf-8'))
    rb = E3.Board(d)
    j4 = [c for c in d['components'] if c['ref'] == 'J4'][0]
    bb = rb.bbox('J4', j4['x'], j4['y'], j4['rot'])
    max_pad_y = max(p['y'] for p in j4['pads'])
    check('真实 J4 bbox 覆盖前壳脚（maxy ≥ 最大焊盘y - 30）',
          bb[3] >= max_pad_y - 30, 'bbox maxy=%.1f pad maxy=%.1f' % (bb[3], max_pad_y))
else:
    print('  [SKIP] seed_final.json 不存在')

print('== 5) 被修改模块语法检查 ==')
mods = ['engine_v03.py', 'engine_v04.py', 'engine_v05.py', 'refit_outline2.py',
        'place_headers.py', 'optimize_headers.py',
        os.path.join('..', 'adapter', 'kicad_io.py'),
        os.path.join('..', 'route', 'route_v05.py')]
for mod in mods:
    p = os.path.join(BASE, mod)
    if not os.path.exists(p):
        print('  [SKIP] %s 不存在' % mod)
        continue
    r = subprocess.run([sys.executable, '-m', 'py_compile', p], capture_output=True)
    check('py_compile %s' % os.path.basename(mod), r.returncode == 0,
          r.stderr.decode('utf-8', 'replace')[:200])

print()
if FAILS:
    print('结果: FAIL (%d 项)' % len(FAILS))
    sys.exit(1)
print('结果: PASS（全部通过）')
