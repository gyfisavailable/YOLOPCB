"""Preserve the PCB camera using KiCad's own named viewport control."""
import ctypes
import json
import re
import threading
from contextlib import contextmanager
from concurrent.futures import Future
from pathlib import Path

from native_rules import class_name, click, control, owned_dialogs, wait_until
from native_sync import children
from win32_host import user32, window_title, is_window

user32.GetParent.argtypes = [ctypes.c_void_p]
user32.GetParent.restype = ctypes.c_void_p
user32.PrintWindow.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint]

VIEWPORT_NAME = 'YOLOPCB · 工作视角'


def items(combo):
    count = user32.SendMessageW(combo, 0x146, 0, 0)  # CB_GETCOUNT
    if not 0 <= count <= 1000:raise RuntimeError('无法读取 PCB 视口列表。')
    result = []
    for index in range(count):
        length = user32.SendMessageW(combo, 0x149, index, 0)
        if not 0 <= length <= 4096:raise RuntimeError('PCB 视口名称无效。')
        value = ctypes.create_unicode_buffer(length + 1)
        user32.SendMessageW(combo, 0x148, index, ctypes.addressof(value))
        result.append(value.value)
    return result


def viewport_combo(view):
    matches = [h for h in children(view['hwnd']) if class_name(h) == 'ComboBox'
               and any(re.fullmatch(r'Save viewport\.\.\.|保存视[角口]\.\.\.', s, re.I) for s in items(h))]
    if len(matches) != 1:raise RuntimeError('未找到唯一的 PCB 视口控件。')
    return matches[0]


def select(combo, index, modal=False):
    if user32.SendMessageW(combo, 0x14E, index, 0) != index:
        raise RuntimeError('无法选择 PCB 视口。')
    command = (9 << 16) | (user32.GetDlgCtrlID(combo) & 0xffff)  # CBN_SELENDOK (wxWidgets)
    if modal:
        if not user32.PostMessageW(user32.GetParent(combo), 0x111, command, combo):
            raise RuntimeError('无法打开 PCB 视口设置。')
    else:
        result = ctypes.c_size_t()
        if not user32.SendMessageTimeoutW(user32.GetParent(combo), 0x111, command, combo,
                                         2, 5000, ctypes.byref(result)):
            raise RuntimeError('PCB 视口恢复未确认。')


class NativeViewport:
    def __init__(self, view):
        self.view = view
        # One reserved native preset, overwritten before each file handoff.
        # Keep users' other presets intact; never accumulate per-batch entries.
        self.name = VIEWPORT_NAME

    def capture(self):
        combo = viewport_combo(self.view)
        before = set(owned_dialogs(self.view['pid'], True))
        select(combo, len(items(combo)) - 2, modal=True)
        dialog = wait_until(lambda: next((h for h in owned_dialogs(self.view['pid'], True)
            if h not in before and re.search(r'Save Viewport|保存视[角口]', window_title(h), re.I)), None),
            '保存 PCB 视口对话框未就绪。', 5)
        try:
            user32.ShowWindow(dialog, 0)
            edit = control(dialog, kind='Edit')
            value = ctypes.create_unicode_buffer(self.name)
            user32.SendMessageW(edit, 0xC, 0, ctypes.addressof(value))
            click(control(dialog, control_id=5100))
            wait_until(lambda: not is_window(dialog), '保存 PCB 视口未完成。', 5)
            wait_until(lambda: self.name in items(combo), 'PCB 视口未保存。', 5)
        except Exception:
            if is_window(dialog):user32.PostMessageW(dialog, 0x10, 0, 0)
            raise

    def restore(self):
        combo = viewport_combo(self.view)
        names = items(combo)
        if self.name not in names:raise RuntimeError('刷新后 PCB 视口记录丢失。')
        select(combo, names.index(self.name))

    def persist(self, editor):
        # SaveDocument does not copy appearance-panel viewports into PROJECT_FILE
        # in KiCad 10. SaveCopyOfDocument does, without switching the live document.
        # This MUST run before handing files to MCP: it also saves project settings.
        scratch = editor.work / 'viewport.kicad_pcb'
        try:
            editor.connect().save_as(str(scratch), overwrite=True, include_project=False)
        finally:
            scratch.unlink(missing_ok=True)
        project = Path(editor.project['board']).with_suffix('.kicad_pro')
        saved = json.loads(project.read_text(encoding='utf-8'))
        if not any(v['name'] == self.name for v in saved.get('board', {}).get('viewports', [])):
            raise RuntimeError('PCB 工作视角未写入工程，未开始修改。')


def on_ui(callback):
    import wx
    if wx.IsMainThread():return callback()
    result = Future()
    def invoke():
        if not result.set_running_or_notify_cancel():return
        try:result.set_result(callback())
        except Exception as error:result.set_exception(error)
    wx.CallAfter(invoke)
    try:return result.result(timeout=15)
    except TimeoutError:
        result.cancel()
        raise RuntimeError('PCB 刷新画面未就绪。')


@contextmanager
def covered(editor, view):
    """Keep a native-rendered snapshot visible while the hidden frame reloads."""
    import wx
    overlay = None
    hidden = False

    def freeze():
        nonlocal overlay, hidden
        if not user32.IsWindowVisible(view['hwnd']):return
        def descendants(window):
            yield window
            for child in window.GetChildren():yield from descendants(child)
        parent = next((w for top in wx.GetTopLevelWindows() for w in descendants(top)
                       if w.GetHandle() == view['attachment'].parent), None)
        if parent is None:raise RuntimeError('PCB 刷新容器不可用。')
        bitmap = wx.Bitmap(*parent.GetClientSize())
        dc = wx.MemoryDC(bitmap)
        try:
            if not user32.PrintWindow(view['hwnd'], dc.GetHandle(), 2):
                raise RuntimeError('无法保留 PCB 刷新画面。')
        finally:dc.SelectObject(wx.NullBitmap)
        overlay = wx.StaticBitmap(parent, bitmap=bitmap, pos=(0, 0), size=parent.GetClientSize())
        overlay.Raise()
        overlay.Update()
        user32.ShowWindow(view['hwnd'], 0)
        hidden = True

    def thaw():
        if hidden and is_window(view['hwnd']) and editor.visible and editor.selected == view['hwnd']:
            view['attachment'].show(True)
        if overlay:overlay.Destroy()

    try:
        on_ui(freeze)
        yield
    finally:on_ui(thaw)
