# =============================================================================
# 网表输入层：KiCad / Protel2(EasyEDA导出) 网表 -> 统一模型（原 2.0.0 同款）
# =============================================================================
import json
import re
import sys


def _norm(ref, pin):
    return '%s.%s' % (ref, str(pin).strip())


def extract_lcsc(text):
    r"""从任意字段值里提取立创编号 C\d+"""
    if not text:
        return None
    m = re.search(r'\b(C\d{4,})\b', str(text))
    return m.group(1) if m else None


# --------------------------------------------------------------- Protel2 格式
def _read_proto_block(lines, i):
    """读一个 [ ... ] 组件段，兼容两种导出：
    - 紧凑格式（字段行 + 值行紧邻，EasyEDA 旧版）
    - 空行分隔格式（字段行 + 空行 + 值行 + 空行 ...，新版/运行时导出）
    返回 (block, 结束后的行号)。"""
    block = {}
    n = len(lines)
    j = i + 1
    while j < n:
        k = lines[j].strip()
        if k in ('*', ']'):
            j += 1
            break
        if k == '':
            j += 1
            continue
        q = j + 1
        if q < n and lines[q].strip() == '':
            q += 1                 # 字段后的分隔空行（新格式；旧格式无此行）
        v = ''
        if q < n and lines[q].strip() not in ('*', ']', '['):
            v = lines[q].strip()
            j = q + 1
        else:
            j = q
        block[k] = '' if v in ('*', ']', '[') else v
    return block, j


def parse_protel2(text):
    lines = text.splitlines()
    comps, nets, warns = {}, {}, []
    i, n = 0, len(lines)
    while i < n:
        s = lines[i].strip()
        if s == '[':
            block, j2 = _read_proto_block(lines, i)
            ref = block.get('DESIGNATOR', '').strip()
            if ref:
                lcsc = None
                for key in ('Supplier Part', 'LCSC Part Name', 'JLCPCB Part Class'):
                    lcsc = lcsc or extract_lcsc(block.get(key))
                comps[ref] = {
                    'value': block.get('Name') or block.get('PARTTYPE', ''),
                    'parttype': block.get('PARTTYPE', ''),
                    'footprint': block.get('FOOTPRINT', ''),
                    'lcsc': lcsc,
                }
            i = j2
        elif s == '(':
            j = i + 1
            while j < n and not lines[j].strip():    # '(' 后的分隔空行
                j += 1
            name = lines[j].strip() if j < n else ''
            members, j = [], j + 1
            while j < n and lines[j].strip() != ')':
                tok = lines[j].strip().split()
                if tok and '-' in tok[0]:
                    ref, pin = tok[0].rsplit('-', 1)
                    members.append(_norm(ref, pin))
                j += 1
            if name in nets:
                warns.append('重复网络名: %s' % name)
                nets[name] += members
            else:
                nets[name] = members
            i = j + 1
        else:
            i += 1
    return {'source': 'protel2', 'components': comps, 'nets': nets, 'warnings': warns}


# --------------------------------------------------------------- KiCad sexpr
def _tokenize(s):
    tokens, i, n = [], 0, len(s)
    while i < n:
        c = s[i]
        if c in ' \t\r\n':
            i += 1
        elif c in '()':
            tokens.append(c)
            i += 1
        elif c == '"':
            j, buf = i + 1, []
            while j < n:
                if s[j] == '\\' and j + 1 < n:
                    buf.append(s[j + 1])
                    j += 2
                elif s[j] == '"':
                    break
                else:
                    buf.append(s[j])
                    j += 1
            tokens.append(('str', ''.join(buf)))
            i = j + 1
        else:
            j = i
            while j < n and s[j] not in ' \t\r\n()"':
                j += 1
            tokens.append(('atom', s[i:j]))
            i = j
    return tokens


def _sexpr(tokens):
    """返回嵌套 list；原子为 ('atom'|'str', text)"""
    def parse(idx):
        assert tokens[idx] == '('
        out, idx = [], idx + 1
        while idx < len(tokens):
            t = tokens[idx]
            if t == '(':
                sub, idx = parse(idx)
                out.append(sub)
            elif t == ')':
                return out, idx + 1
            else:
                out.append(t)
                idx += 1
        return out, idx
    tree, _ = parse(0)
    return tree


def _children(node, name):
    return [c for c in node if isinstance(c, list) and c and c[0] == ('atom', name)]


def _val(node):
    """取 (kw "val") 的 val（字符串）"""
    if len(node) >= 2 and isinstance(node[1], tuple):
        return node[1][1]
    return ''


def parse_kicad(text):
    tokens = _tokenize(text)
    tree = _sexpr(tokens)
    comps, nets, warns = {}, {}, []
    comp_sec = _children(tree, 'components')
    net_sec = _children(tree, 'nets')
    for sec in comp_sec:
        for comp in _children(sec, 'comp'):
            ref = value = footprint = lcsc = None
            lib_id = ''
            unit = 1
            for item in comp:
                if not isinstance(item, list) or not item:
                    continue
                kw = item[0]
                if kw == ('atom', 'ref'):
                    ref = _val(item)
                elif kw == ('atom', 'value'):
                    value = _val(item)
                elif kw == ('atom', 'footprint'):
                    footprint = _val(item)
                elif kw == ('atom', 'libsource'):
                    # KiCad 网表带 (libsource (lib "Device") (part "C"))：
                    # 原理图要按它还原 lib_id，"器件=封装"是不够的。
                    lib = part = ''
                    for sub in item:
                        if isinstance(sub, list) and sub:
                            if sub[0] == ('atom', 'lib'):
                                lib = _val(sub)
                            elif sub[0] == ('atom', 'part'):
                                part = _val(sub)
                    if lib and part:
                        lib_id = lib + ':' + part
                    elif part:
                        lib_id = part
                elif kw == ('atom', 'unit'):
                    try:
                        unit = int(_val(item) or 1)
                    except ValueError:
                        unit = 1
                elif kw == ('atom', 'property'):
                    pname = pvalue = ''
                    for sub in item:
                        if isinstance(sub, list) and sub:
                            if sub[0] == ('atom', 'name'):
                                pname = _val(sub)
                            elif sub[0] == ('atom', 'value'):
                                pvalue = _val(sub)
                    if pname.upper() in ('LCSC', 'LCSC PART', 'JLCPCB PART #', 'SUPPLIER PART'):
                        lcsc = extract_lcsc(pvalue) or lcsc
            if not ref or ref.startswith('#'):
                continue
            if unit > 1:
                warns.append('%s: 多单元符号(unit=%d)不支持，按 unit1 处理' % (ref, unit))
            comps[ref] = {
                'value': value or '',
                'parttype': value or '',
                'footprint': footprint or '',
                'lcsc': lcsc,
                'lib_id': lib_id,
            }
    for sec in net_sec:
        for net in _children(sec, 'net'):
            name = ''
            members = []
            for item in net:
                if not isinstance(item, list) or not item:
                    continue
                if item[0] == ('atom', 'name'):
                    name = _val(item)
                elif item[0] == ('atom', 'node'):
                    ref = pin = None
                    for sub in item:
                        if isinstance(sub, list) and sub:
                            if sub[0] == ('atom', 'ref'):
                                ref = _val(sub)
                            elif sub[0] == ('atom', 'pin'):
                                pin = _val(sub)
                    if ref and not ref.startswith('#') and pin:
                        members.append(_norm(ref, pin))
            if name:
                nets.setdefault(name, []).extend(members)
    return {'source': 'kicad', 'components': comps, 'nets': nets, 'warnings': warns}


# ------------------------------------------------------------------ 统一入口
def parse_text(text):
    t = text.lstrip()
    if t.startswith('(export') or t.startswith('(EXPORT') or '(' in t[:20]:
        return parse_kicad(text)
    return parse_protel2(text)


def parse_file(path):
    with open(path, encoding='utf-8-sig') as f:
        return parse_text(f.read())


def prune(model, drop_single=True):
    """去掉不存在的器件引用；净化网名（$ 前缀是 EDA 自动命名空间，端口会被清名）。
    drop_single=True 时丢弃单脚网络——EDA 原理图→PCB 同步不传单脚网，
    布局阶段的网表一致性校验因此要求两侧一致（单脚项在原理图里已是 NC）。"""
    comps = model['components']
    warns = model.setdefault('warnings', [])
    nets = {}
    for name, pins in model['nets'].items():
        keep = []
        for p in pins:
            ref = p.split('.', 1)[0]
            if ref in comps:
                keep.append(p)
            else:
                warns.append('网络 %s 引用了不存在的器件 %s' % (name, p))
        if not keep:
            continue
        if drop_single and len(keep) < 2:
            warns.append('网 %s 仅剩单脚 %s -> 丢弃（EDA 转PCB不含单脚网，单脚项已在原理图 NC）' % (name, keep[0]))
            continue
        safe = str(name).strip()
        if safe.startswith('$'):
            safe = 'N' + safe[1:]
        if safe != name:
            warns.append('网名 %s -> %s（$ 前缀会与 EDA 自动命名冲突）' % (name, safe))
        base, i = safe, 1
        while safe in nets:
            i += 1
            safe = '%s_%d' % (base, i)
        nets[safe] = keep
    model['nets'] = nets
    return model


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        return
    path = sys.argv[1]
    model = prune(parse_file(path))
    n_nets = len(model['nets'])
    n_pins = sum(len(v) for v in model['nets'].values())
    print('格式: %s | 器件 %d | 网络 %d | 网络引脚 %d' % (
        model['source'], len(model['components']), n_nets, n_pins))
    for w in model['warnings'][:20]:
        print('  warning:', w)
    single = [n for n, v in model['nets'].items() if len(v) < 2]
    if single:
        print('  单脚网络(将被标记NC): %d 个' % len(single))
    if len(sys.argv) > 3 and sys.argv[2] == '-o':
        json.dump(model, open(sys.argv[3], 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
        print('model ->', sys.argv[3])


if __name__ == '__main__':
    main()
