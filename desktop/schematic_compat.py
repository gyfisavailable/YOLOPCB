"""Emit KiCad 10 schematic records before the strict native round-trip check.

This runs inside the file-edit transaction, never on reads or unchanged files.
It supplies serializer defaults and canonical geometry, not a relaxed hash.
"""
import copy
import uuid
from pathlib import Path

import sexpdata
from sexpdata import Symbol as S


def children(node, name):
    return [item for item in node if isinstance(item, list) and item and str(item[0]) == name]


def child(node, name):
    return next(iter(children(node, name)), None)


def default(node, name, *values):
    if child(node, name) is None: node.append([S(name), *values])


def property_record(prop, custom=False):
    effects = child(prop, 'effects')
    if effects is not None:
        for item in list(effects[1:]):
            if isinstance(item, list) and item and str(item[0]) == 'hide':
                # An explicit new visibility supplied by a tool overrides the
                # old top-level visibility left in a native-saved property.
                prop[:] = [p for p in prop if not (isinstance(p, list) and p and str(p[0]) == 'hide')]
                if str(item[1]) == 'yes': prop.append([S('hide'), S('yes')])
                effects.remove(item)
            elif isinstance(item, S) and str(item) == 'hide':
                default(prop, 'hide', S('yes'))
                effects.remove(item)
    hide = child(prop, 'hide')
    if hide and str(hide[1]) == 'no': prop.remove(hide)
    if custom:
        default(prop, 'show_name', S('no'))
        default(prop, 'do_not_autoplace', S('no'))


def merge_wires(tree):
    """Remove degree-two collinear seams left after deleting a branch.

    Keep one existing UUID and both outer endpoints. Pin/junction vertices,
    distinct strokes and actual corners are preserved.
    """
    from commands.wire_manager import WireManager
    protected = {tuple(round(v, 6) for v in p) for p in WireManager._collect_pin_positions(tree)}
    protected.update(tuple(child(n, 'at')[1:3]) for n in children(tree, 'junction'))
    while True:
        edges = {}
        for wire in children(tree, 'wire'):
            pts = children(child(wire, 'pts') or [], 'xy')
            if len(pts) != 2: continue
            for i, pt in enumerate(pts): edges.setdefault(tuple(pt[1:3]), []).append((wire, pts, i))
        merged = False
        for point, pair in edges.items():
            if len(pair) != 2 or point in protected: continue
            (a, ap, ai), (b, bp, bi) = pair
            if a is b or child(a, 'stroke') != child(b, 'stroke'): continue
            if child(a, 'locked') != child(b, 'locked'): continue
            x, y = ap[1-ai][1:3], bp[1-bi][1:3]
            dx, dy = x[0]-point[0], x[1]-point[1]
            ex, ey = y[0]-point[0], y[1]-point[1]
            if abs(dx*ey-dy*ex) > 1e-8 or dx*ex+dy*ey >= 0: continue
            ap[ai][1:3] = y
            tree.remove(b)
            merged = True
            break
        if not merged: break


def normalize_tree(tree):
    def quote_uuids(node):
        for record in node:
            if not isinstance(record, list) or not record: continue
            if str(record[0]) == 'uuid' and len(record) == 2: record[1] = str(record[1])
            else: quote_uuids(record)
    quote_uuids(tree)
    libraries = {n[1]: n for n in children(child(tree, 'lib_symbols') or [], 'symbol')}
    for symbol in children(tree, 'symbol'):
        at, mirror = child(symbol, 'at'), child(symbol, 'mirror')
        if at and mirror and (at[3] == 180 or (str(mirror[1]) == 'y' and at[3] in (90, 270))):
            at[3] = (at[3] + 180) % 360
            mirror[1] = S('x' if str(mirror[1]) == 'y' else 'y')
        if at and mirror:
            # The parser applies transforms in file order. Upstream rotation
            # appends mirror after fields, which mirrors their positions again.
            symbol.remove(mirror)
            symbol.insert(symbol.index(at) + 1, mirror)
        lib_id = child(symbol, 'lib_id')
        library = libraries.get(lib_id[1]) if lib_id else None
        if library:
            # SCH_SYMBOL serializes every pin of the library, including units
            # not drawn by this instance; preserve all existing pin UUIDs.
            numbers = {p[1] for p in children(symbol, 'pin')}
            for unit in children(library, 'symbol'):
                for pin in children(unit, 'pin'):
                    number = child(pin, 'number')
                    if number and number[1] not in numbers:
                        symbol.append([S('pin'), number[1], [S('uuid'), str(uuid.uuid4())]])
                        numbers.add(number[1])
        for prop in children(symbol, 'property'):
            property_record(prop, prop[1] not in ('Reference', 'Value', 'Footprint', 'Datasheet', 'Description'))
    for kind, shape in [('global_label', 'bidirectional'), ('hierarchical_label', 'input')]:
        for label in children(tree, kind):
            default(label, 'shape', S(shape))
            if kind == 'global_label' and not any(p[1] == 'Intersheetrefs' for p in children(label, 'property')):
                at = child(label, 'at')
                label.append([S('property'), 'Intersheetrefs', '${INTERSHEET_REFS}',
                              [S('at'), at[1], at[2], 0], [S('hide'), S('yes')],
                              [S('effects'), [S('font'), [S('size'), 1.27, 1.27]]]])
            for prop in children(label, 'property'): property_record(prop, True)
    for text in children(tree, 'text'):
        justify = child(child(text, 'effects') or [], 'justify')
        if justify and S('center') in justify:
            justify.remove(S('center'))  # Center is implicit; the token is invalid.
    for sheet in children(tree, 'sheet'):
        default(sheet, 'in_bom', S('yes'))
        default(sheet, 'on_board', S('yes'))
        default(sheet, 'dnp', S('no'))
        stroke_type = child(child(sheet, 'stroke') or [], 'type')
        if stroke_type and str(stroke_type[1]) == 'default': stroke_type[1] = S('solid')
        for prop in children(sheet, 'property'):
            property_record(prop, True)
    merge_wires(tree)


def normalize_file(path):
    from utils.sexpr_format import dumps
    text = path.read_text(encoding='utf-8')
    tree = sexpdata.loads(text)
    before = copy.deepcopy(tree)
    normalize_tree(tree)
    if tree != before: path.write_text(dumps(tree), encoding='utf-8')


def set_property(self, block, name, spec, default_position):
    """Edit a complete field, including quoted values and native visibility."""
    from utils.sexpr_format import dumps
    tree = sexpdata.loads(block)
    prop = next((p for p in children(tree, 'property') if p[1] == name), None)
    added = prop is None
    if added:
        if spec.get('value') is None: raise ValueError(f'新增属性 {name} 必须提供 value。')
        prop = [S('property'), name, str(spec['value']), [S('at'), *default_position, 0],
                [S('effects'), [S('font'), [S('size'), 1.27, 1.27]]]]
        if spec.get('hide', True): prop.append([S('hide'), S('yes')])
        tree.append(prop)
    elif spec.get('value') is not None:
        prop[2] = str(spec['value'])
    default(prop, 'at', *default_position, 0)
    at = child(prop, 'at')
    for i, key in enumerate(('x', 'y', 'angle'), 1):
        if spec.get(key) is not None: at[i] = spec[key]
    default(prop, 'effects', [S('font'), [S('size'), 1.27, 1.27]])
    effects = child(prop, 'effects')
    if spec.get('hide') is not None:
        # Remove legacy visibility before applying the explicit new setting.
        effects[:] = [e for e in effects if not (isinstance(e, list) and e and str(e[0]) == 'hide')
                      and not (isinstance(e, S) and str(e) == 'hide')]
        prop[:] = [p for p in prop if not (isinstance(p, list) and p and str(p[0]) == 'hide')]
        if spec['hide']: prop.append([S('hide'), S('yes')])
    if spec.get('fontSize') is not None:
        default(effects, 'font', [S('size'), 1.27, 1.27])
        font = child(effects, 'font')
        default(font, 'size', 1.27, 1.27)
        child(font, 'size')[1:] = [spec['fontSize'], spec['fontSize']]
    if spec.get('justify') is not None:
        tokens = str(spec['justify']).split()
        if any(t not in ('left', 'right', 'top', 'bottom', 'center') for t in tokens):
            raise ValueError('无效的属性文字对齐方式。')
        effects[:] = [e for e in effects if not (isinstance(e, list) and e and str(e[0]) == 'justify')]
        tokens = [S(t) for t in tokens if t != 'center']
        if tokens: effects.append([S('justify'), *tokens])
    property_record(prop, name not in ('Reference', 'Value', 'Footprint', 'Datasheet', 'Description'))
    return dumps(tree), 'added' if added else 'updated'


def repair_sheet_instances(anchor):
    """Supply a page entry for each use of a nested, reusable sheet."""
    from utils.sheet_tree import instance_paths, project_name, sheet_tree
    from utils.sexpr_format import dumps
    root = instance_paths(Path(anchor))[0] or Path(anchor)
    project = project_name(root)
    documents = {Path(p): sexpdata.loads(Path(p).read_text(encoding='utf-8')) for p in sheet_tree(root)}
    pages = []
    for tree in documents.values():
        for sheet in children(tree, 'sheet'):
            for owner in children(child(sheet, 'instances') or [], 'project'):
                for path in children(owner, 'path'):
                    page = child(path, 'page')
                    if page and str(page[1]).isdigit(): pages.append(int(page[1]))
    next_page = max([1, *pages]) + 1
    for filename, tree in documents.items():
        paths = instance_paths(filename)[1]
        before = copy.deepcopy(tree)
        for sheet in children(tree, 'sheet'):
            default(sheet, 'instances')
            instances = child(sheet, 'instances')
            owner = next((p for p in children(instances, 'project') if p[1] == project), None)
            if owner is None:
                owner = [S('project'), project]
                instances.append(owner)
            owner[:] = [p for p in owner if not (isinstance(p, list) and p and str(p[0]) == 'path' and p[1] not in paths)]
            present = {p[1] for p in children(owner, 'path')}
            for path in paths:
                if path not in present:
                    owner.append([S('path'), path, [S('page'), str(next_page)]])
                    next_page += 1
        for symbol in children(tree, 'symbol'):
            for owner in children(child(symbol, 'instances') or [], 'project'):
                if owner[1] == project:
                    owner[:] = [p for p in owner if not (isinstance(p, list) and p and str(p[0]) == 'path' and p[1] not in paths)]
        if tree != before: filename.write_text(dumps(tree), encoding='utf-8')


def install_schematic_compat(interface_type, project):
    original = interface_type.handle_command
    if getattr(original, '_yolopcb_schematic', False): return
    project = Path(project).resolve()

    def files():
        return {p: p.read_bytes() for p in project.rglob('*.kicad_sch')
                if not any(part.startswith('.') or part == 'artifacts' or part.endswith('-backups')
                           for part in p.relative_to(project).parts)}

    def handle(self, command, params):
        if command not in self._SCHEMATIC_MUTATING_COMMANDS: return original(self, command, params)
        before = files()
        result = original(self, command, params)
        if result.get('success'):
            if command in ('add_hierarchical_sheet', 'create_hierarchical_subsheet', 'remove_hierarchical_sheet'):
                repair_sheet_instances(params.get('parentSchematicPath') or params['schematicPath'])
            for path, content in files().items():
                if content != before.get(path): normalize_file(path)
        return result

    handle._yolopcb_schematic = True
    interface_type._set_property_in_block = set_property
    interface_type.handle_command = handle
