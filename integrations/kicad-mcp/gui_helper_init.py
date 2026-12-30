"""Bootstrap the unmodified upstream helper inside this project's KiCad."""
import json
import os
import sys
from pathlib import Path


def route_selected_pad(request):
    import pcbnew
    import wx
    from . import driver

    board = pcbnew.GetBoard()
    if not board or Path(board.GetFileName()).resolve() != Path(request['board']).resolve():
        raise RuntimeError('当前 PCB 与布线工程不一致。')
    cancel = request['cmd'] == 'cancel_pad_route'
    if not cancel:
        selected = list(pcbnew.GetCurrentSelection())
        if len(selected) != 1 or str(selected[0].m_Uuid.AsString()) != request['pad']:
            raise RuntimeError('当前选区与布线起点不一致。')
        # KiCad's named IPC action loses the PNS mode argument in 10.0.8.
        # Dispatch the editor's own Attempt Finish Selected shortcut on its GAL panel.
        hotkeys = Path(str(pcbnew.SETTINGS_MANAGER.GetUserSettingsPath())) / 'user.hotkeys'
        if hotkeys.is_file():
            for row in hotkeys.read_text(encoding='utf-8-sig').splitlines():
                action, *bindings = row.split('\t')
                if not action.startswith(('pcbnew.', 'common.')):
                    continue
                assigned = any(k.strip().lower() == 'shift+f' for k in bindings)
                if assigned != (action == 'pcbnew.InteractiveRouter.Autoroute'):
                    raise RuntimeError('当前 PCB 快捷键配置无法用 Shift+F 调用原生布线。')
    frame = driver.find_frame('PcbFrame')
    def find_canvas(win):
        if win.GetName() == 'GLCanvas':return win
        for child in win.GetChildren():
            canvas = find_canvas(child)
            if canvas:return canvas
    canvas = find_canvas(frame) if frame else None
    if canvas is None:raise RuntimeError('未找到当前 PCB 的 OpenGL 画布。')
    panel = canvas.GetParent()
    event = wx.KeyEvent(wx.wxEVT_CHAR)
    event.SetKeyCode(wx.WXK_ESCAPE if cancel else ord('F'))
    event.SetShiftDown(not cancel)
    event.SetEventObject(panel)
    event.SetId(panel.GetId())
    if not panel.GetEventHandler().ProcessEvent(event):
        raise RuntimeError('KiCad 画布未接收布线命令。')
    return {'triggered': True}


def activate(item_id=None, name=None, kind='menu', frame_match=None, async_trigger=False):
    """Use native Windows command delivery; synthetic wx events bypass KiCad."""
    import wx
    from . import driver
    if kind == 'button':
        return driver.click_button(frame_match, name)
    frame = driver.find_frame(frame_match)
    if frame is None:raise RuntimeError('no matching KiCad frame')
    item = item_id
    if item is None:
        resolver = driver.resolve_tool_id if kind == 'tool' else driver.resolve_menu_id
        item = resolver(frame, name or '')
        if item is None and kind == 'menu':
            item = driver.resolve_tool_id(frame, name or '')
            kind = 'tool'
    if item is None:raise RuntimeError('menu/tool not found')
    if sys.platform == 'win32':
        import ctypes
        post = ctypes.windll.user32.PostMessageW
        post.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t]
        if not post(int(frame.GetHandle()), 0x111, item & 0xffff, 0):
            raise RuntimeError('native menu activation failed')
    else:
        event = wx.CommandEvent(wx.wxEVT_COMMAND_TOOL_CLICKED if kind == 'tool' else wx.wxEVT_COMMAND_MENU_SELECTED, item)
        event.SetEventObject(frame)
        wx.CallAfter(frame.GetEventHandler().ProcessEvent, event)
    return {'id': item, 'kind': kind, 'triggered': True, 'async': True}


if os.environ.get('KICAD_GUI_DRIVER_ENABLE') == '1' and os.environ.get('YOLOPCB_GUI_DIRECTORY'):
    try:
        from . import listener
        directory = Path(os.environ['YOLOPCB_GUI_DIRECTORY'])
        directory.mkdir(parents=True, exist_ok=True)
        pid = os.getpid()
        # Generic menu handlers may open modal dialogs. Queue activations so
        # the request returns and subsequent queries can inspect the dialog.
        if not getattr(listener, '_yolopcb_async_click', False):
            _dispatch = listener._dispatch
            def dispatch(request, executor):
                if request.get('cmd') in ('route_selected_pad', 'cancel_pad_route'):
                    return executor(lambda: route_selected_pad(request))
                def run():
                    from . import driver
                    driver.click = activate
                    if request['cmd'] == 'run_plugin':
                        return driver.run_plugin(request['name'], frame_match=request.get('frame'))
                    if request['cmd'] == 'tree':
                        frame = driver.find_frame(request.get('frame'))
                        if frame is not None and not hasattr(frame, 'GetMenuBar'):
                            return {'frame': {'name': frame.GetName(), 'title': frame.GetTitle()},
                                    'menus': [], 'toolbars': [], 'dialog': driver.scrape(frame.GetTitle())}
                        return driver.full_tree(request.get('frame'))
                    return activate(item_id=request.get('id'), name=request.get('name'),
                                    kind=request.get('kind', 'menu'), frame_match=request.get('frame'))
                if request.get('cmd') in ('click', 'run_plugin', 'tree'):
                    return executor(run)
                return _dispatch(request, executor)
            listener._dispatch = dispatch
            listener._yolopcb_async_click = True
        port = listener.start(port=0, token_file=directory / f'{pid}.token')
        if port is None:
            raise RuntimeError('could not bind project GUI listener')
        target = directory / f'{pid}.json'
        temporary = target.with_suffix('.tmp')
        temporary.write_text(json.dumps({'port': port, 'pid': pid,
                             'project': os.environ['YOLOPCB_GUI_PROJECT']}), encoding='utf-8')
        temporary.replace(target)
    except Exception as error:
        print(f'YOLOPCB GUI helper: {error}', file=sys.stderr)
