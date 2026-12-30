"""Save and reload owned KiCad frames without closing their windows."""
import ctypes
import hashlib
import json
import re
import sys
import time
from decimal import Decimal
from pathlib import Path
from win32_host import WNDENUM, user32, read_menu, window_title, is_window, classify_window, menu_command

ROOT = Path(__file__).resolve().parents[1]
sys.path.append(str(ROOT / 'runtime/kicad-mcp-deps'))
import sexpdata

user32.EnableWindow.argtypes = [ctypes.c_void_p, ctypes.c_bool]
user32.EnumChildWindows.argtypes = [ctypes.c_void_p, WNDENUM, ctypes.c_ssize_t]
user32.GetDlgCtrlID.argtypes = [ctypes.c_void_p]


def children(hwnd):
    result = []
    @WNDENUM
    def visit(child, _):
        result.append(child)
        return True
    user32.EnumChildWindows(hwnd, visit, 0)
    return result


def signature(text):
    """Compare complete document trees, ignoring serializer metadata/order.

    Coordinates and polygon vertex order remain significant. Native save can
    reorder named properties and change number/whitespace formatting.
    """
    def normalize(value):
        if isinstance(value, sexpdata.Symbol):
            return ('symbol', value.value())
        if isinstance(value, (int, float)):
            return ('number', str(Decimal(str(round(value, 6))).normalize()))
        if isinstance(value, list):
            head = str(value[0]) if value else ''
            atoms, records = [], []
            for item in value:
                if isinstance(item, list):
                    if item and str(item[0]) in ('generator', 'generator_version', 'version'):
                        continue
                    if len(item) == 2 and str(item[0]) == 'exclude_from_sim' and str(item[1]) == 'no':
                        continue  # KiCad materializes this default on save.
                    records.append(normalize(item))
                else:
                    atoms.append(normalize(item))
            if head not in ('pts',):
                records.sort(key=repr)
            return (tuple(atoms), tuple(records))
        return ('string', value)
    return hashlib.sha256(repr(normalize(sexpdata.loads(text))).encode()).hexdigest()


def _number(value):
    return str(Decimal(str(round(float(value), 3))).normalize())


def _child(node, head):
    for item in node[1:]:
        if isinstance(item, list) and item and str(item[0]) == head:
            return item
    return None


def _at(node):
    at = _child(node, 'at')
    if at is None:
        return ()
    return tuple(_number(value) for value in at[1:] if not isinstance(value, list))


def _pts(node):
    pts = _child(node, 'pts')
    if pts is None:
        return ()
    return tuple(tuple(_number(value) for value in item[1:])
                 for item in pts[1:] if isinstance(item, list))


def _property(node, name):
    for item in node[1:]:
        if isinstance(item, list) and item and str(item[0]) == 'property' and len(item) > 2:
            if str(item[1]) == name:
                return str(item[2])
    return ''


def _symbol_item(node):
    """Only what makes the part real: identity, pose, unit, pins."""
    pins = sorted(str(item[1]) for item in node[1:]
                  if isinstance(item, list) and item and str(item[0]) == 'pin' and len(item) > 1)
    return ('symbol', _property(node, 'Reference'), _property(node, 'Value'),
            _property(node, 'Footprint'),
            str(_child(node, 'lib_id')[1]) if _child(node, 'lib_id') else '',
            _at(node), _number(_child(node, 'unit')[1]) if _child(node, 'unit') else '1',
            tuple(pins))


def schematic_stats(text):
    """Cheap counts used to explain a failed reload instead of just refusing."""
    tree = sexpdata.loads(text)
    stats = {'symbols': 0, 'labels': 0, 'no_connect': 0, 'wires': 0}
    for node in tree[1:]:
        if not isinstance(node, list) or not node:
            continue
        head = str(node[0])
        if head == 'symbol':
            stats['symbols'] += 1
        elif head in ('label', 'global_label', 'hierarchical_label'):
            stats['labels'] += 1
        elif head == 'no_connect':
            stats['no_connect'] += 1
        elif head in ('wire', 'bus'):
            stats['wires'] += 1
    return stats


def schematic_design(text):
    """Hash the design content of a schematic, not its serialization.

    KiCad always rewrites a schematic it did not author: it re-autoplaces
    symbol fields, re-emits the embedded lib_symbols block in the current
    dialect, and normalises label justification. Comparing whole trees (see
    signature()) therefore rejects every externally generated sheet even when
    nothing was lost. What must survive a reload are the parts and where they
    sit, the net labels and their anchors, the NC marks, and wire geometry.
    """
    tree = sexpdata.loads(text)
    items = []
    for node in tree[1:]:
        if not isinstance(node, list) or not node:
            continue
        head = str(node[0])
        if head == 'paper':
            items.append(('paper', tuple(str(x) for x in node[1:])))
        elif head == 'symbol':
            items.append(_symbol_item(node))
        elif head in ('label', 'global_label', 'hierarchical_label'):
            items.append((head, str(node[1]) if len(node) > 1 else '', _at(node)))
        elif head == 'no_connect':
            items.append((head, _at(node)))
        elif head in ('wire', 'bus'):
            items.append((head, _pts(node)))
        elif head == 'junction':
            items.append((head, _at(node)))
        elif head == 'sheet':
            # 层次页也要算进设计内容：多页工程里少一页同样是改坏了
            items.append((head, _property(node, 'Sheetname'), _property(node, 'Sheetfile'),
                          _at(node)))
    items.sort(key=repr)
    return hashlib.sha256(repr(items).encode()).hexdigest()


def leaves(entries):
    for entry in entries:
        if entry['children']:
            yield from leaves(entry['children'])
        else:
            yield entry


def open_project_editor(manager, role):
    entries = leaves(read_menu(manager['hwnd'], manager['attachment'].menu, True))
    matches = [e for e in entries if e['enabled'] and
               (classify_window(e['text'].replace('&', '')) or (None,))[0] == role]
    if len(matches) != 1:
        raise RuntimeError('未找到工程管理器中的编辑器入口：' + role)
    menu_command(manager['hwnd'], matches[0]['id'])


class NativeDocumentIO:
    def __init__(self, editor):
        self.editor = editor
        self.disabled = set()
        self.commands = {}
        self.rules_touched = False
        self.viewport = None

    def views(self):
        return {v['role']: v for v in self.editor.views.values() if is_window(v['hwnd'])}

    def lock(self):
        # The host container blocks input to every native descendant without
        # marking KiCad's own wxFrame disabled (which would reject IPC).
        for view in self.views().values():
            if view['role'] == 'schematic':
                for action in ('save', 'revert'):self.menu_id('schematic', action)
            parent = view['attachment'].parent
            if user32.IsWindowEnabled(parent):
                user32.EnableWindow(parent, False)
                self.disabled.add(parent)

    def unlock(self):
        for hwnd in self.disabled:
            if is_window(hwnd):user32.EnableWindow(hwnd, True)
        self.disabled.clear()

    def menu_id(self, role, action):
        view = self.views()[role]
        key = (view['hwnd'], action)
        if key in self.commands:return self.commands[key]
        entries = list(leaves(read_menu(view['hwnd'], view['attachment'].menu, True)))
        current_menu = user32.GetMenu(view['hwnd'])
        if current_menu and current_menu != view['attachment'].menu and user32.GetMenuItemCount(current_menu) > 0:
            entries = list(leaves(read_menu(view['hwnd'], current_menu, True)))
        if action == 'save':
            matches = [e for e in entries if re.search(r'\tCtrl\+S$', e['text'], re.I)]
        else:
            matches = [e for e in entries if e['text'].replace('&', '').split('\t')[0] in ('放弃变更', 'Revert')]
        if len(matches) != 1:
            raise RuntimeError('未找到唯一的原生保存/重新载入命令，已停止同步。')
        self.commands[key] = matches[0]['id']
        return self.commands[key]

    def save_schematic(self):
        view = self.views()['schematic']
        result = ctypes.c_size_t()
        if not user32.SendMessageTimeoutW(view['hwnd'], 0x111, self.menu_id('schematic', 'save'), 0,
                                         2, 15000, ctypes.byref(result)):
            raise RuntimeError('原理图保存未确认，请检查原生对话框。')
        if window_title(view['hwnd']).startswith('*'):
            raise RuntimeError('原理图仍有未保存修改，已停止文件编辑。')

    def save_all(self):
        views = self.views()
        if 'schematic' in views:self.save_schematic()
        if 'pcb' in views:
            from native_viewport import NativeViewport
            self.viewport = NativeViewport(views['pcb'])
            self.viewport.capture()
            self.viewport.persist(self.editor)
            self.editor.connect().save()

    def reload_pcb(self):
        from native_viewport import covered
        view = self.views()['pcb']
        with covered(self.editor, view):
            self.editor.connect().revert()
            self.editor.last_change = None
            if self.viewport and self.viewport.view['hwnd'] == view['hwnd']:
                self.viewport.restore()

    def save_gui(self, previous):
        board_path = Path(self.editor.project['board'])
        if 'pcb' in self.views():
            relative = Path(board_path.name)
            # An external plugin may author the file instead of the live model.
            # Do not silently overwrite that candidate with stale native data.
            if board_path.read_bytes() != (previous or {}).get(relative):
                if signature(board_path.read_text(encoding='utf-8')) != signature(self.editor.connect().get_as_string()):
                    raise RuntimeError('插件同时修改了磁盘 PCB，文件与画布不一致；请检查后手动同步，未覆盖任一版本。')
        self.save_all()
        if 'pcb' in self.views():
            if signature(board_path.read_text(encoding='utf-8')) != signature(self.editor.connect().get_as_string()):
                raise RuntimeError('界面操作后的 PCB 保存核对失败。')

    def reload_schematic(self):
        view = self.views()['schematic']
        target = Path(self.editor.project['board']).with_suffix('.kicad_sch')
        before = set()
        @WNDENUM
        def inventory(hwnd, _):
            before.add(hwnd)
            return True
        user32.EnumWindows(inventory, 0)
        user32.PostMessageW(view['hwnd'], 0x111, self.menu_id('schematic', 'revert'), 0)
        deadline = time.monotonic() + 20
        confirmed = None
        while time.monotonic() < deadline:
            candidates = []
            @WNDENUM
            def inspect(hwnd, _):
                if hwnd in before or not user32.IsWindowVisible(hwnd):return True
                pid = ctypes.c_ulong()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if pid.value == view['pid']:
                    nodes = children(hwnd)
                    texts = [window_title(hwnd), *[window_title(x) for x in nodes]]
                    content = '\n'.join(texts)
                    if target.name in content and re.search(r'Revert|上次.*保存|最后.*保存|保存.*版本|还原', content, re.I):
                        candidates.append((hwnd, nodes, content))
                return True
            user32.EnumWindows(inspect, 0)
            if len(candidates) == 1 and confirmed is None:
                hwnd, nodes, content = candidates[0]
                buttons = [x for x in nodes if user32.GetDlgCtrlID(x) in (1, 5100, 5103)
                           and re.search(r'^(OK|Yes|确定|是|还原|恢复)', window_title(x).replace('&', ''), re.I)]
                if len(buttons) != 1:
                    raise RuntimeError('无法确认本次重新载入提示：' + content)
                user32.PostMessageW(buttons[0], 0xF5, 0, 0)
                confirmed = hwnd
            if confirmed is not None and not is_window(confirmed) and user32.IsWindowEnabled(view['hwnd']):
                time.sleep(.25)
                return
            time.sleep(.05)
        raise RuntimeError('原理图重新载入未确认，未解锁编辑。')

    def reload_and_verify(self, changed, previous=None, restoring=False):
        views = self.views()
        board_path = Path(self.editor.project['board'])
        if 'pcb' in views and board_path in changed:
            board = self.editor.connect()
            expected = signature(board_path.read_text(encoding='utf-8'))
            self.reload_pcb()
            if signature(self.editor.connect().get_as_string()) != expected:
                raise RuntimeError('PCB 画布与文件内容不一致，未解锁编辑。')
        from native_rules import apply_saved_rules
        apply_saved_rules(self, changed, previous or {}, restoring)
        schematic = board_path.with_suffix('.kicad_sch')
        if 'schematic' in views and any(p.suffix == '.kicad_sch' for p in changed):
            if not schematic.is_file():
                raise RuntimeError('工程根原理图不存在，无法确认同步。')
            # Rolling back a newly created child removes that file. Its absence
            # is part of the checkpoint, not a failed attempt to read a file.
            # 比较设计内容而不是序列化结果：外部生成的原理图被 KiCad 重写字段位置、
            # 重排放嵌入符号库是正常行为，整树比对会把它误判成回读失败。
            expected = {p: schematic_design(p.read_text(encoding='utf-8')) if p.exists() else None
                        for p in changed if p.suffix == '.kicad_sch'}
            self.reload_schematic()
            # KiCad 10 lacks schematic SaveCopyOfDocument. A native save reads
            # the loaded model back to disk; the coordinator retains candidate
            # and pre-batch copies before invoking this check.
            self.save_schematic()
            drift = []
            for path, digest in expected.items():
                if not path.exists():
                    if digest is not None:
                        drift.append('%s 消失' % path.name)
                    continue
                text = path.read_text(encoding='utf-8')
                if schematic_design(text) != digest:
                    stats = schematic_stats(text)
                    drift.append('%s 内容变化（当前 %s）'
                                 % (path.name, ', '.join('%s=%s' % pair for pair in stats.items())))
            if drift:
                raise RuntimeError('原理图画布回读与修改结果不一致，未解锁编辑：' + '；'.join(drift))
