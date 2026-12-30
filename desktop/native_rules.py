"""Apply saved rule settings through KiCad's native Board Setup transaction.

KiCad 10 caches PROJECT_FILE; RevertDocument alone does not reload it. The
native importer reads an isolated project, then OK invalidates netclass/DRC/
router caches and notifies the other editors in the same Kiway process.
"""
import ctypes
import json
import re
import time
import uuid
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from native_sync import children, open_project_editor
from win32_host import WNDENUM, user32, window_title, is_window

RULE_SECTIONS = [('board', 'design_settings', key) for key in
                 ('rules', 'rule_severities', 'track_widths', 'via_dimensions', 'diff_pair_dimensions')]
RULE_SECTIONS += [('net_settings', key) for key in ('classes', 'netclass_patterns')]
RULE_COMMANDS = {'set_design_rules', 'create_netclass', 'assign_net_to_class',
                 'set_layer_constraints', 'set_voltage_clearance_rules'}


def ensure_pcb(native):
    if not native.views() or 'pcb' in native.views():return
    manager = native.views().get('manager')
    if not manager:raise RuntimeError('当前工程管理器不可用，不能加载规则。')
    open_project_editor(manager, 'pcb')
    wait_until(lambda: 'pcb' in native.views(), 'PCB 编辑器未就绪，规则尚未应用。', 30)
    native.lock()


def value_at(data, path):
    for key in path:
        if not isinstance(data, dict):return None
        data = data.get(key)
    return data


def without_rules(data):
    data = json.loads(json.dumps(data))
    for path in RULE_SECTIONS:
        node = data
        for key in path[:-1]:node = node.setdefault(key, {})
        node.pop(path[-1], None)
    return data


def check_project_changes(before, after):
    if without_rules(before) != without_rules(after):
        raise RuntimeError('本批包含尚无热更新适配的工程设置；仅支持 PCB 约束、网络类及分配、预设尺寸、DRC 严重级别和自定义规则。')


def rule_values(data):
    result = {'.'.join(p): value_at(data, p) for p in RULE_SECTIONS}
    classes = result.get('net_settings.classes')
    if classes is not None:
        default = next((c for c in classes if c['name'] == 'Default'), {})
        result['net_settings.classes'] = sorted([
            {'diff_pair_via_gap': default.get('diff_pair_via_gap'), **c} for c in classes
        ], key=lambda c: c['name'])
    # KiCad's native panels materialize the first "use netclass" entry.
    for key in ('track_widths', 'via_dimensions', 'diff_pair_dimensions'):
        name = 'board.design_settings.' + key
        values = result.get(name)
        if values is not None:
            result[name] = [v for v in values if (any(v.values()) if isinstance(v, dict) else v != 0)]
    return result


def apply_saved_rules(native, changed, previous, restoring=False):
    if restoring and not native.rules_touched:return
    board = Path(native.editor.project['board'])
    pro, dru = board.with_suffix('.kicad_pro'), board.with_suffix('.kicad_dru')
    rules_changed = {p for p in changed if p.suffix in ('.kicad_pro', '.kicad_dru')}
    if not rules_changed or not native.views():return
    if rules_changed - {pro, dru}:raise RuntimeError('不能把其他工程的规则加载到当前编辑器。')
    expected = json.loads(pro.read_text(encoding='utf-8'))
    before = json.loads(previous.get(Path(pro.name), b'{}'))
    if not restoring:check_project_changes(before, expected)
    rules_existed = dru.exists()
    rules_text = dru.read_text(encoding='utf-8') if rules_existed else '(version 1)\n'
    stage = pro.parent / '.yolopcb' / 'sync' / ('rules-' + uuid.uuid4().hex)
    stage.mkdir(parents=True)
    source = stage / board.name
    source.write_bytes(board.read_bytes())
    source.with_suffix('.kicad_pro').write_text(json.dumps(expected), encoding='utf-8')
    source.with_suffix('.kicad_dru').write_text(rules_text, encoding='utf-8')
    # KiCad can return exit 0 after a rule parse error and silently fall back
    # to implicit rules. Its engine discards ALL custom rules on parse/compile
    # failure (DRC_ENGINE::InitEngine). Prove the whole ruleset compiled by
    # appending a named rule and a tiny track ONLY in this disposable copy.
    validation = stage / 'validation'
    validation.mkdir()
    probe = validation / board.name
    board_text = source.read_text(encoding='utf-8')
    end = board_text.rfind(')')
    segment = f'(segment (start -1000 -1000) (end -999 -1000) (width 0.123) (layer "F.Cu") (net 0) (uuid "{uuid.uuid4()}"))\n'
    probe.write_text(board_text[:end] + segment + board_text[end:], encoding='utf-8')
    validation_project = json.loads(json.dumps(expected))
    validation_project.setdefault('board', {}).setdefault('design_settings', {}).setdefault('rule_severities', {})['track_width'] = 'error'
    probe.with_suffix('.kicad_pro').write_text(json.dumps(validation_project), encoding='utf-8')
    proof_name = '__yolopcb_rule_compile_' + uuid.uuid4().hex
    probe.with_suffix('.kicad_dru').write_text(rules_text +
        f'\n(rule "{proof_name}" (condition "A.Type == \'Track\'") (constraint track_width (min 10mm)))\n', encoding='utf-8')
    checked = subprocess.run([str(native.editor.runtime / 'bin/kicad-cli.exe'), 'pcb', 'drc',
                              '--format', 'json', '--output', str(stage / 'drc.json'), str(probe)],
                             capture_output=True, text=True, encoding='utf-8', timeout=45,
                             creationflags=subprocess.CREATE_NO_WINDOW)
    (stage / 'drc.log').write_text(checked.stdout + checked.stderr, encoding='utf-8')
    if checked.returncode or not (stage / 'drc.json').exists():
        raise RuntimeError('规则预检失败：' + (checked.stderr or checked.stdout)[-1200:])
    report = json.loads((stage / 'drc.json').read_text(encoding='utf-8'))
    if not any(proof_name in v.get('description', '') for v in report.get('violations', [])):
        raise RuntimeError('KiCad 未能完整编译自定义规则，已拒绝应用；请检查规则语法和条件表达式。')
    ensure_pcb(native)
    native.rules_touched = True
    import_rules(native, source)
    native.editor.connect().save()
    actual = json.loads(pro.read_text(encoding='utf-8'))
    (stage / 'native-readback.json').write_text(json.dumps(actual, indent=2), encoding='utf-8')
    if rule_values(actual) != rule_values(expected):
        mismatched = [k for k, v in rule_values(expected).items() if rule_values(actual).get(k) != v]
        raise RuntimeError('原生规则回读不一致：' + ', '.join(mismatched))
    import sexpdata
    actual_text = dru.read_text(encoding='utf-8') if dru.exists() else '(version 1)\n'
    if sexpdata.loads('(' + actual_text + ')') != sexpdata.loads('(' + rules_text + ')'):
        raise RuntimeError('原生自定义规则回读不一致。')
    if not rules_existed:dru.unlink(missing_ok=True)
    # Importing an unchanged editor text does not call InitEngine. Native
    # Revert always rebuilds the DRC/clearance caches using the now-live project.
    from native_sync import signature
    expected_board = signature(board.read_text(encoding='utf-8'))
    native.reload_pcb()
    if signature(native.editor.connect().get_as_string()) != expected_board:
        raise RuntimeError('规则加载后的 PCB 画布回读不一致。')

user32.GetClassNameW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
user32.SendMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t]
user32.SendMessageW.restype = ctypes.c_ssize_t


def class_name(hwnd):
    value = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, value, len(value))
    return value.value


def owned_dialogs(pid, include_hidden=False):
    result = []
    @WNDENUM
    def visit(hwnd, _):
        owner = ctypes.c_ulong()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid and (include_hidden or user32.IsWindowVisible(hwnd)) and class_name(hwnd) == '#32770':
            result.append(hwnd)
        return True
    user32.EnumWindows(visit, 0)
    return result


def wait_until(predicate, message, seconds=20):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = predicate()
        if value:return value
        time.sleep(.05)
    raise RuntimeError(message)


def click(hwnd):
    if not user32.IsWindowEnabled(hwnd):raise RuntimeError('原生规则对话框控件尚不可用。')
    user32.PostMessageW(hwnd, 0xF5, 0, 0)


def control(dialog, pattern=None, control_id=None, kind=None):
    matches = [h for h in children(dialog)
               if (pattern is None or re.search(pattern, window_title(h).replace('&', ''), re.I))
               and (control_id is None or user32.GetDlgCtrlID(h) == control_id)
               and (kind is None or class_name(h) == kind)]
    if len(matches) != 1:raise RuntimeError('未找到唯一的原生规则控件：' + str(pattern or control_id or kind))
    return matches[0]


def import_rules(native, source):
    view = native.views()['pcb']
    if owned_dialogs(view['pid']):raise RuntimeError('请先处理当前工程的原生对话框。')
    initial = set(owned_dialogs(view['pid'], include_hidden=True))
    native.editor.connect()  # validates the project-bound IPC endpoint
    from kipy import KiCad
    api = KiCad(socket_path=native.editor.api._client._socket_path,
                client_name='YOLOPCB-rules', timeout_ms=60000)
    pool = ThreadPoolExecutor(max_workers=1)
    action = pool.submit(api.run_action, 'pcbnew.EditorControl.boardSetup')
    try:
        setup = wait_until(lambda: next((h for h in owned_dialogs(view['pid'])
                          if re.search(r'Board Setup|电路板配置|电路板设置', window_title(h), re.I)), None),
                          '未打开原生电路板设置。')
        # These are implementation-owned dialogs. Keep them out of the input
        # path while the host's embedded KiCad container is locked.
        user32.ShowWindow(setup, 0)
        click(control(setup, r'Import Settings|导入设置', kind='Button'))
        importer = wait_until(lambda: next((h for h in owned_dialogs(view['pid']) if h != setup), None),
                             '未打开原生规则导入。')
        user32.ShowWindow(importer, 0)
        time.sleep(.25)  # HWND creation precedes wx InitDialog/TransferDataToWindow.
        patterns = [r'^Design rule constraints$|^设计规则约束$', r'^Net classes$|^网络类$',
                    r'^Predefined track|^预设的走线和过孔尺寸$', r'^Custom rules$|^自定义规则$',
                    r'^Violation severities$|^违规.*严重|^违反.*严重']
        for pattern in patterns:
            checkbox = control(importer, pattern, kind='Button')
            if not user32.SendMessageW(checkbox, 0xF0, 0, 0):
                # wx 3.3 caches checkbox state. BM_SETCHECK changes only the
                # pixels; a genuine BN_CLICKED updates wx state and validation.
                user32.PostMessageW(importer, 0x111, user32.GetDlgCtrlID(checkbox) & 0xffff, checkbox)
                wait_until(lambda: user32.SendMessageW(checkbox, 0xF0, 0, 0) == 1, '规则选项未确认。', 3)
        path_control = control(importer, kind='Edit')
        path_text = ctypes.create_unicode_buffer(str(source))
        user32.SendMessageW(path_control, 0xC, 0, ctypes.addressof(path_text))
        wait_until(lambda: user32.IsWindowEnabled(control(importer, control_id=5100)), '规则导入选项未就绪。', 5)
        click(control(importer, control_id=5100))
        wait_until(lambda: not is_window(importer) and user32.IsWindowEnabled(setup), '原生规则导入未完成。')
        click(control(setup, control_id=5100))
        wait_until(lambda: not is_window(setup) and user32.IsWindowEnabled(view['hwnd']), '原生规则未确认生效。')
        action.result(timeout=5)
    finally:
        # Cancel only dialogs opened by this operation, never someone else's.
        for _ in range(3):
            for hwnd in owned_dialogs(view['pid'], include_hidden=True):
                if hwnd not in initial and user32.IsWindowEnabled(hwnd):
                    try:
                        click(control(hwnd, control_id=5101))
                        wait_until(lambda: not is_window(hwnd), '规则对话框未能取消。', 2)
                    except RuntimeError:pass
        pool.shutdown(wait=False)
