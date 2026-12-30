"""Project-local deployment and transport for the upstream KiCad GUI helper."""
import json
import socket
from pathlib import Path

GUI_READ_COMMANDS = {'kicad_gui_tree', 'kicad_gui_wait_for', 'kicad_gui_screenshot'}
GUI_WRITE_COMMANDS = {'kicad_gui_click', 'kicad_run_action_plugin', 'kicad_pcb_snapshot',
                      'kicad_reload_and_open_plugin', 'kicad_run_drc'}
GUI_COMMANDS = GUI_READ_COMMANDS | GUI_WRITE_COMMANDS


def install_helper(root, work):
    """Copy the pinned helper into the settings path pcbnew actually scans.

    Compare bytes, not just HELPER_VERSION: repair partial or locally edited
    installs too. No writes to the user's system KiCad profile.
    """
    source = Path(root) / 'runtime/kicad-mcp-server/gui_driver_plugin/plugins'
    target = Path(work) / 'config/10.0/scripting/plugins/yolopcb_gui_driver'
    target.mkdir(parents=True, exist_ok=True)
    changed = False
    for name in ('listener.py', 'driver.py', '__init__.py'):
        origin = (Path(root) / 'integrations/kicad-mcp/gui_helper_init.py'
                  if name == '__init__.py' else source / name)
        content = origin.read_bytes()
        destination = target / name
        if not destination.exists() or destination.read_bytes() != content:
            temporary = destination.with_suffix('.tmp')
            temporary.write_bytes(content)
            temporary.replace(destination)
            changed = True
    return {'installed': [str(target)] if changed else [], 'current': [] if changed else [str(target)]}


def helper_environment(root, work, project):
    install_helper(root, work)
    directory = Path(work) / 'gui'
    directory.mkdir(exist_ok=True)
    return {'KICAD_GUI_DRIVER_ENABLE': '1', 'KICAD_GUI_DRIVER_AUTOINSTALL': '0', 'KICAD_GUI_DRIVER_PORT': '0',
            'YOLOPCB_GUI_DIRECTORY': str(directory.resolve()),
            'YOLOPCB_GUI_PROJECT': str(Path(project).resolve())}


def send_owned(context_file, project, request, timeout=30):
    """Authenticate and verify the live PID on the SAME connection as the action."""
    context_file, project = Path(context_file), Path(project).resolve()
    context = json.loads(context_file.read_text(encoding='utf-8'))
    if Path(context['project']).resolve() != project:
        raise RuntimeError('GUI 编辑器不属于当前工程。')
    views = context.get('views', [])
    match = (request.get('frame') or '').casefold()
    role = 'schematic' if 'schematic' in match or '原理图' in match else 'manager' if 'manager' in match else 'pcb'
    owners = {v['pid'] for v in views if v['role'] == role}
    if len(owners) != 1:
        raise RuntimeError('请先在右侧打开本工程的 PCB 编辑器以加载界面工具。')
    pid = owners.pop()
    directory = context_file.parent / 'gui'
    try:
        endpoint = json.loads((directory / f'{pid}.json').read_text(encoding='utf-8'))
        token = (directory / f'{pid}.token').read_text(encoding='utf-8').strip()
    except FileNotFoundError as error:
        raise RuntimeError('界面工具尚未加载；请保存工程并重启 YOLOPCB，然后打开右侧 PCB 编辑器。') from error
    if endpoint['pid'] != pid or Path(endpoint['project']).resolve() != project or not token:
        raise RuntimeError('GUI 连接与当前工程不匹配。')
    with socket.create_connection(('127.0.0.1', int(endpoint['port'])), timeout=timeout) as connection:
        reader = connection.makefile('r', encoding='utf-8')
        def exchange(payload):
            connection.sendall((json.dumps({**payload, 'token': token}) + '\n').encode('utf-8'))
            line = reader.readline(16 * 1024 * 1024)
            if not line or not line.endswith('\n'):
                raise RuntimeError('GUI 连接中断或响应过大。')
            return json.loads(line)
        pong = exchange({'cmd': 'ping'})
        if not pong.get('ok') or pong.get('result', {}).get('pid') != pid:
            raise RuntimeError('GUI 进程校验失败，未发送操作。')
        response = exchange(request)
        if response.get('ok') and request.get('cmd') in ('click', 'run_plugin', 'click_button'):
            # A UI-thread round trip observes the posted activation, including
            # entry into a modal event loop, before the host tries to save.
            barrier = exchange({'cmd': 'frames'})
            if not barrier.get('ok'):return barrier
        return response


def configure_client(root, project, context_file):
    from commands.gui_driver import GuiDriverCommands
    context_file = Path(context_file)
    def send(self, request, timeout=30):
        try:
            return send_owned(context_file, project, request, timeout)
        except (OSError, ValueError, KeyError, RuntimeError) as error:
            return {'ok': False, 'error': str(error)}
    def install(self, params):
        deployed = install_helper(root, context_file.parent)
        try:
            response = send_owned(context_file, project, {'cmd': 'ping'}, 2)
            ready = bool(response.get('ok'))
        except (OSError, ValueError, KeyError, RuntimeError):
            ready = False
        return {'success': True, **deployed, 'ready': ready,
                'next': '界面工具已连接当前工程。' if ready else '保存工程并重启 YOLOPCB，再打开右侧 PCB 编辑器；无需修改系统环境变量。'}
    GuiDriverCommands._send = send
    GuiDriverCommands.install_gui_driver = install
