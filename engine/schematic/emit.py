# -*- coding: utf-8 -*-
"""Write a .kicad_sch from the netlist-driven plan.

Replaces the EasyEDA drawing layer (sch_draw.py): instead of calling an editor
API, this emits KiCad's own s-expression format. Connectivity is carried by
labels placed exactly on pin endpoints, which is how the reference board in
this repository does it as well — KiCad merges same-name labels into one net.

Coordinates: the layout engine works in 0.254 mm units (10 mil), the schematic
file in millimetres, so every position is multiplied by MM_PER_UNIT.
"""
import uuid as _uuid

MM_PER_UNIT = 0.254
VERSION = 20260306
GENERATOR_VERSION = '10.0'


def _u():
    return str(_uuid.uuid4())


def _indent(text, prefix='\t\t'):
    lines = text.splitlines()
    return '\n'.join((prefix + line if line.strip() else line) for line in lines)


def _number(value):
    text = ('%.4f' % float(value)).rstrip('0').rstrip('.')
    return text or '0'


def _property(name, value, x, y, hidden=False, justify=''):
    effects = '(effects (font (size 1.27 1.27))%s)' % ((' (justify %s)' % justify) if justify else '')
    return (
        '\t\t(property "%s" "%s"\n'
        '\t\t\t(at %s %s 0)\n'
        '\t\t\t%s(show_name no)\n'
        '\t\t\t(do_not_autoplace no)\n'
        '\t\t\t%s\n'
        '\t\t)'
    ) % (name, value, _number(x), _number(y), '(hide yes)\n\t\t\t' if hidden else '', effects)


def _symbol_instance(item, project, root_uuid):
    ref = item['ref']
    x, y = item['x'], item['y']
    pins = ''.join('\t\t(pin "%s"\n\t\t\t(uuid "%s")\n\t\t)\n' % (number, _u())
                   for number in item.get('pin_numbers') or [])
    return (
        '\t(symbol\n'
        '\t\t(lib_id "%s")\n'
        '\t\t(at %s %s %d)\n'
        '\t\t(unit 1)\n'
        '\t\t(body_style 1)\n'
        '\t\t(exclude_from_sim no)\n'
        '\t\t(in_bom yes)\n'
        '\t\t(on_board yes)\n'
        '\t\t(in_pos_files yes)\n'
        '\t\t(dnp no)\n'
        '\t\t(uuid "%s")\n'
        '%s\n'
        '%s\n'
        '%s\n'
        '\t\t%s'
        '\t\t(instances\n'
        '\t\t\t(project "%s"\n'
        '\t\t\t\t(path "/%s"\n'
        '\t\t\t\t\t(reference "%s")\n'
        '\t\t\t\t\t(unit 1)\n'
        '\t\t\t\t)\n'
        '\t\t\t)\n'
        '\t\t)\n'
        '\t)'
    ) % (
        item['lib_id'], _number(x), _number(y), int(item.get('rot') or 0), _u(),
        _property('Reference', ref, x + 2.5, y - 8.5),
        _property('Value', item.get('value') or '', x + 2.5, y - 6.0),
        _property('Footprint', item.get('footprint') or '', x, y, hidden=True),
        pins, project, root_uuid, ref,
    )


def _label(net, x, y, rot=0):
    text = net[1:] if net.startswith('/') else net
    justify = 'left bottom' if rot in (0, 90) else 'right bottom'
    return (
        '\t(label "%s"\n'
        '\t\t(at %s %s %d)\n'
        '\t\t(effects\n'
        '\t\t\t(font\n'
        '\t\t\t\t(size 1.27 1.27)\n'
        '\t\t\t)\n'
        '\t\t\t(justify %s)\n'
        '\t\t)\n'
        '\t\t(uuid "%s")\n'
        '\t)'
    ) % (text, _number(x), _number(y), int(rot), justify, _u())


def _wire(x1, y1, x2, y2):
    return (
        '\t(wire\n'
        '\t\t(pts\n'
        '\t\t\t(xy %s %s)\n'
        '\t\t\t(xy %s %s)\n'
        '\t\t)\n'
        '\t\t(stroke (width 0) (type default))\n'
        '\t\t(uuid "%s")\n'
        '\t)'
    ) % (_number(x1), _number(y1), _number(x2), _number(y2), _u())


def _no_connect(x, y):
    return '\t(no_connect\n\t\t(at %s %s)\n\t\t(uuid "%s")\n\t)' % (_number(x), _number(y), _u())


def write_schematic(path, *, project, symbols, items, labels, wires=(), no_connects=(), paper='A4'):
    """symbols: {lib_id: node text}; items: placed instances; labels: [(net, x, y, rot)]"""
    root_uuid = _u()
    library = []
    seen = set()
    for item in items:
        if item['lib_id'] in seen:
            continue
        seen.add(item['lib_id'])
        library.append(_indent(symbols[item['lib_id']]))
    body = [
        '(kicad_sch',
        '\t(version %d)' % VERSION,
        '\t(generator "eeschema")',
        '\t(generator_version "%s")' % GENERATOR_VERSION,
        '\t(uuid "%s")' % root_uuid,
        '\t(paper "%s")' % paper,
        '\t(lib_symbols',
        '\n'.join(library),
        '\t)',
    ]
    body += [(_label(*row) if len(row) == 4 else _label(row[0], row[1], row[2]))
             for row in labels]
    body += [_wire(*row) for row in wires]
    body += [_no_connect(x, y) for x, y in no_connects]
    body += [_symbol_instance(item, project, root_uuid) for item in items]
    body += [
        '\t(sheet_instances',
        '\t\t(path "/"',
        '\t\t\t(page "1")',
        '\t\t)',
        '\t)',
        '\t(embedded_fonts no)',
        ')',
    ]
    with open(path, 'w', encoding='utf-8', newline='\n') as handle:
        handle.write('\n'.join(body) + '\n')
    return root_uuid
