"""Regression check for schematic_design(): tolerant to KiCad re-serialization,
strict about real design changes.

Self-contained: builds a tiny schematic in memory instead of depending on a
generated project file.

    python runtime/kicad/bin/python.exe engine/docs/test_schematic_signature.py
"""
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'desktop'))
from native_sync import schematic_design, signature  # noqa: E402

SHEET = '''(kicad_sch
\t(version 20260306)
\t(generator "eeschema")
\t(uuid "root-uuid")
\t(paper "A4")
\t(lib_symbols
\t\t(symbol "Device:R" (property "Reference" "R" (at 2 0 0)))
\t)
\t(label "VCC"
\t\t(at 100 50 0)
\t\t(effects (font (size 1.27 1.27)) (justify left bottom))
\t\t(uuid "l1")
\t)
\t(label "GND"
\t\t(at 100 80 0)
\t\t(effects (font (size 1.27 1.27)) (justify left bottom))
\t\t(uuid "l2")
\t)
\t(no_connect
\t\t(at 120 60)
\t\t(uuid "n1")
\t)
\t(wire
\t\t(pts (xy 100 50) (xy 110 50))
\t\t(stroke (width 0) (type default))
\t\t(uuid "w1")
\t)
\t(symbol
\t\t(lib_id "Device:R")
\t\t(at 100 60 0)
\t\t(unit 1)
\t\t(uuid "s1")
\t\t(property "Reference" "R1" (at 102 58 0) (effects (font (size 1.27 1.27))))
\t\t(property "Value" "10k" (at 102 62 0) (effects (font (size 1.27 1.27))))
\t\t(property "Footprint" "" (at 100 60 0) (hide yes))
\t\t(pin "1" (uuid "p1"))
\t\t(pin "2" (uuid "p2"))
\t)
)
'''

base = schematic_design(SHEET)
print('设计签名可计算:', base[:12])

# KiCad 重存时会发生的变化：字段位置自动重排、justify 归一、数字格式、新增默认节点
reserialized = SHEET
reserialized = re.sub(r'(\(property "[^"]*" "[^"]*" \(at )(\d+) (\d+) 0\)',
                      lambda m: '%s%s.50 %s.25 0)' % (m.group(1), m.group(2), m.group(3)),
                      reserialized)
reserialized = reserialized.replace('(justify left bottom)', '(justify right bottom)')
reserialized = reserialized.replace('(size 1.27 1.27)', '(size 1.2700 1.2700)')
reserialized = reserialized.replace('(unit 1)', '(unit 1)\n\t\t(exclude_from_sim no)\n\t\t(fields_autoplaced yes)')
print('重排字段/改 justify/加默认节点后仍相等:', schematic_design(reserialized) == base)

# 真实设计改动必须被抓到
moved_symbol = SHEET.replace('(at 100 60 0)', '(at 101 60 0)')
print('器件移动 1mm 后不再相等:', schematic_design(moved_symbol) != base)

moved_label = SHEET.replace('(at 100 50 0)', '(at 100 51 0)')
print('标签移动 1mm 后不再相等:', schematic_design(moved_label) != base)

renamed = SHEET.replace('(property "Reference" "R1"', '(property "Reference" "R2"')
print('位号改变后不再相等:', schematic_design(renamed) != base)

dropped = re.sub(r'\t\(label "GND"[\s\S]*?\n\t\)\n', '', SHEET, count=1)
print('删掉一个标签后不再相等:', schematic_design(dropped) != base)

# 对照：旧的整树签名会把上面那次"重存"判成不一致（这��之前回滚的原因）
print('旧整树签名对重存文件误判（应为 True）:', signature(reserialized) != signature(SHEET))
