# -*- coding: utf-8 -*-
"""Read symbol geometry out of KiCad's own .kicad_sym libraries.

The EasyEDA side kept a hand-maintained table (sch_parts.json) because its API
had to be asked for pin positions after placement. KiCad libraries carry the
geometry already, so the schematic engine can compute pin positions itself.

The symbol text is sliced out of the library file instead of being parsed and
re-serialised: KiCad's own formatting is preserved verbatim, which avoids
subtle incompatibilities in the embedded lib_symbols block.
"""
import re
from pathlib import Path


class SymbolError(RuntimeError):
    pass


def _slice_node(text, start):
    """Return the end index (exclusive) of the s-expression starting at `start`."""
    depth = 0
    quote = False
    index = start
    while index < len(text):
        char = text[index]
        if quote:
            if char == '\\':
                index += 2
                continue
            if char == '"':
                quote = False
        elif char == '"':
            quote = True
        elif char == '(':
            depth += 1
        elif char == ')':
            depth -= 1
            if depth == 0:
                return index + 1
        index += 1
    raise SymbolError('符号定义括号不匹配')


def _find_symbol(text, name):
    for match in re.finditer(r'\(symbol\s+"' + re.escape(name) + r'"', text):
        start = match.start()
        return start, _slice_node(text, start)
    return None


def _extends(text):
    match = re.search(r'\(extends\s+"([^"]+)"\)', text)
    return match.group(1) if match else None


def _rename_root(node, lib_id):
    return re.sub(r'^\(symbol\s+"[^"]+"', '(symbol "%s"' % lib_id, node, count=1)


def _strip_extends(node):
    return re.sub(r'\s*\(extends\s+"[^"]+"\)', '', node, count=1)


def _child_symbols(node, short):
    """Sub-symbol nodes (<name>_<unit>_<style>) with their spans."""
    result = []
    for match in re.finditer(r'\(symbol\s+"' + re.escape(short) + r'_\d+_\d+"', node):
        start = match.start()
        result.append((start, _slice_node(node, start)))
    return result


def _pins_of(node, short):
    """{pin number: (x_mm, y_mm)} in library coordinates (Y up), unit 1 + common."""
    pins, kinds = {}, {}
    for start, end in _child_symbols(node, short):
        sub = node[start:end]
        head = re.match(r'\(symbol\s+"([^"]+)"', sub)
        if not head:
            continue
        unit, style = head.group(1).rsplit('_', 2)[-2:]
        if unit not in ('0', '1'):
            continue
        for match in re.finditer(r'\(pin\s', sub):
            pin_start = match.start()
            pin_end = _slice_node(sub, pin_start)
            pin = sub[pin_start:pin_end]
            number = re.search(r'\(number\s+"([^"]*)"', pin)
            at = re.search(r'\(at\s+(-?[\d.]+)\s+(-?[\d.]+)', pin)
            if not number or not at:
                continue
            kind = re.match(r'\(pin\s+(\w+)', pin)
            pins[number.group(1)] = (float(at.group(1)), float(at.group(2)))
            kinds[number.group(1)] = kind.group(1) if kind else 'passive'
    return pins, kinds


def _is_power(node):
    return bool(re.search(r'\(power\)', node))


class Symbols:
    def __init__(self, root):
        self.directory = Path(root) / 'runtime' / 'kicad' / 'share' / 'kicad' / 'symbols'
        self._cache = {}
        self._resolved = {}

    def _library_text(self, lib):
        if lib not in self._cache:
            path = self.directory / (lib + '.kicad_sym')
            if not path.is_file():
                raise SymbolError('符号库不存在：%s（%s）' % (lib, path))
            self._cache[lib] = path.read_text(encoding='utf-8')
        return self._cache[lib]

    def resolve(self, lib_id, depth=0):
        """lib_id ('Device:C') -> {'name','text','pins','power'}"""
        if lib_id in self._resolved:
            return self._resolved[lib_id]
        if depth > 4:
            raise SymbolError('符号继承层级过深：%s' % lib_id)
        if ':' not in lib_id:
            raise SymbolError('缺少库名（需要 Lib:Name 形式）：%s' % lib_id)
        lib, name = lib_id.split(':', 1)
        text = self._library_text(lib)
        found = _find_symbol(text, name)
        if not found:
            raise SymbolError('符号库 %s 中没有 %s' % (lib, name))
        start, end = found
        node = text[start:end]
        parent = _extends(node)
        if parent:
            base = self.resolve('%s:%s' % (lib, parent), depth + 1)
            node = _inherit(node, base['text'], parent, name)
        pins, kinds = _pins_of(node, name)
        if not pins:
            raise SymbolError('符号 %s 没有可用的引脚定义' % lib_id)
        result = {'name': lib_id, 'text': _rename_root(node, lib_id), 'pins': pins,
                  'kinds': kinds, 'power': _is_power(node)}
        self._resolved[lib_id] = result
        return result


def _inherit(child_node, parent_text, parent_short, child_short):
    """Merge a derived symbol with its parent.

    Only the parent's graphics/pin sub-symbols are inherited; the child keeps
    its own properties (Reference prefix, Value, Footprint defaults).
    """
    merged = _strip_extends(child_node).rstrip()
    if not merged.endswith(')'):
        raise SymbolError('派生符号结构异常：%s' % child_short)
    body = merged[:-1]                      # drop the child's closing paren
    blocks = []
    for match in re.finditer(r'\(symbol\s+"' + re.escape(parent_short) + r'_\d+_\d+"', parent_text):
        start = match.start()
        blocks.append(parent_text[start:_slice_node(parent_text, start)])
    if not blocks:
        raise SymbolError('父符号 %s 没有图形定义' % parent_short)
    renamed = [re.sub(r'\(symbol\s+"' + re.escape(parent_short) + r'_',
                      '(symbol "%s_' % child_short, block, count=1) for block in blocks]
    return body + '\n' + '\n'.join(renamed) + '\n)'
