"""Use the bundled native engine with the pinned MCP's DSN/SES workflow."""
import json
import subprocess
import uuid
from pathlib import Path
from types import SimpleNamespace

class RoutingCancelled(RuntimeError):
    pass


def run_native(command, cancelled, **kwargs):
    """Wait without a deadline; reap the actual native child on manual stop."""
    kwargs.pop('timeout', None)
    if kwargs.pop('capture_output', False):
        kwargs.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    kwargs.update(encoding='utf-8', errors='replace', creationflags=subprocess.CREATE_NO_WINDOW)
    if cancelled():raise RoutingCancelled('自动布线已停止。')
    with subprocess.Popen(command, **kwargs) as process:
        try:
            while True:
                if cancelled():raise RoutingCancelled('自动布线已停止。')
                try:
                    stdout, stderr = process.communicate(timeout=.25)
                    if cancelled():raise RoutingCancelled('自动布线已停止。')
                    return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
                except subprocess.TimeoutExpired:
                    continue  # polling interval, not a routing deadline
        finally:
            if process.poll() is None:process.kill()
            process.communicate()


def routing_parameters(params):
    params = dict(params)
    attempts = params.get('attempts', 1)
    if isinstance(attempts, bool) or not isinstance(attempts, int) or not 1 <= attempts <= 5:
        raise ValueError('attempts 必须是 1 到 5 的整数。')
    # Also ignore stale timeout arguments in existing conversation history.
    params.update(attempts=attempts, timeout=None)
    return params


def install_native_freerouting(root, project):
    from commands import freerouting as upstream
    root, project = Path(root), Path(project)
    executable = root / 'runtime/freerouting/freerouting-cli.exe'
    manifest = root / 'runtime/freerouting/manifest.json'
    state = project / '.yolopcb/mcp/freerouting'
    original_autoroute = upstream.FreeroutingCommands.autoroute
    cancel_file = None

    def check(self, params):
        ready = executable.is_file() and manifest.is_file()
        metadata = json.loads(manifest.read_text(encoding='utf-8'))['freerouting'] if ready else {}
        return {'success': True, 'ready': ready, 'execution_mode': 'native',
                'message': '原生自动布线已就绪。' if ready else '请运行 scripts/setup-freerouting.ps1 安装项目内原生布线器。',
                'freerouting': {'executable': str(executable), 'version': metadata.get('version'),
                                'build': metadata.get('build')}, 'requiresJava': False,
                'routingTimeLimitSeconds': None, 'supportsCancellation': True}

    def autoroute(self, params):
        nonlocal cancel_file
        available = check(self, {})
        if not available['ready']:return {**available, 'success': False, 'modified': False}
        try:params = routing_parameters(params)
        except ValueError as error:return {'success': False, 'message': str(error), 'modified': False}
        job = params.pop('_yolopcbRoutingId', None)
        cancel_file = state / 'jobs' / (uuid.UUID(job).hex + '.cancel') if job else None
        # Upstream uses this parameter for its file existence check. The launcher
        # below always invokes our executable; external JAR overrides are ignored.
        params['freeroutingJar'] = str(executable)
        try:
            result = original_autoroute(self, params)
            if cancel_file and cancel_file.exists() and not result.get('success'):
                result.update(cancelled=True, message='自动布线已停止。')
        finally:
            cancel_file = None
        result['mode'] = 'native'
        result['runtimeVersion'] = available['freerouting']['version']
        return result

    def command(jar_path, dsn_path, ses_path, passes, use_docker, single_thread=False, rules_path=None):
        state.mkdir(parents=True, exist_ok=True)
        args = [str(executable), '-de', dsn_path, '-do', ses_path, '--gui.enabled=false', '-da',
                '--router.autorouter.max_passes=' + str(passes), '-mt', '1',
                '--user_data_path=' + str(state)]
        if rules_path:args += ['-dr', rules_path]
        return args

    def run(*args, **kwargs):
        # This proxy belongs only to commands.freerouting; don't patch Python's
        # shared subprocess module or any other KiCad tools.
        return run_native(*args, cancelled=lambda: bool(cancel_file and cancel_file.exists()), **kwargs)

    upstream._build_freerouting_cmd = command
    upstream.subprocess = SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired)
    upstream.FreeroutingCommands._resolve_execution_mode = lambda self, path: {'mode': 'native', 'use_docker': False}
    upstream.FreeroutingCommands.check_freerouting = check
    upstream.FreeroutingCommands.autoroute = autoroute
