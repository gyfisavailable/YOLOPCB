"""Project and conversation persistence; no editor state is inferred from chat."""
import ctypes
import json
import sqlite3
import shutil
import re
import stat
import threading
import time
import uuid
from pathlib import Path
from contextlib import contextmanager


class Blob(ctypes.Structure):
    _fields_ = [('size', ctypes.c_ulong), ('data', ctypes.POINTER(ctypes.c_ubyte))]


def protect(value, decrypt=False):
    import base64
    raw = base64.b64decode(value) if decrypt else value.encode('utf-8')
    buffer = ctypes.create_string_buffer(raw)
    source = Blob(len(raw), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    target = Blob()
    api = ctypes.windll.crypt32.CryptUnprotectData if decrypt else ctypes.windll.crypt32.CryptProtectData
    if not api(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(target)):
        raise RuntimeError('无法读取 Windows 用户加密的密钥。请重新配置。')
    try:
        result = ctypes.string_at(target.data, target.size)
        return result.decode('utf-8') if decrypt else base64.b64encode(result).decode('ascii')
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.cast(target.data, ctypes.c_void_p))


class Store:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.db = self.root / 'workbench.sqlite3'
        with self.connect() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS projects(id TEXT PRIMARY KEY, name TEXT NOT NULL, board TEXT NOT NULL, created REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS pending_deletions(project TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS messages(id TEXT PRIMARY KEY, project TEXT NOT NULL, role TEXT NOT NULL, text TEXT NOT NULL, created REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS agent_sessions(project TEXT PRIMARY KEY, transcript TEXT NOT NULL, updated REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS agent_runs(id TEXT PRIMARY KEY, project TEXT NOT NULL, status TEXT NOT NULL, started REAL NOT NULL, ended REAL, notice TEXT);
                CREATE TABLE IF NOT EXISTS tool_calls(id TEXT PRIMARY KEY, run TEXT NOT NULL, project TEXT NOT NULL, name TEXT NOT NULL, args TEXT NOT NULL, status TEXT NOT NULL, result TEXT, created REAL NOT NULL, ended REAL);
            ''')
            # A process exit before commit leaves the SQLite project intact.
            # Return any already-staged directories to that project on startup.
            db.execute('BEGIN IMMEDIATE')
            for staged in self.root.glob('.delete-*'):
                project_id = staged.name.removeprefix('.delete-')
                if not (re.fullmatch('[0-9a-f]{32}', project_id) and staged.is_dir() and staged.resolve() == staged):
                    continue
                if db.execute('SELECT 1 FROM projects WHERE id=?',(project_id,)).fetchone():
                    for p in self._project_paths(project_id):
                        source = staged / p.parent.name
                        if source.is_dir() and source.resolve() == source and not p.exists():
                            source.rename(p)
                    if not any(staged.iterdir()):staged.rmdir()
                else:
                    db.execute('INSERT OR IGNORE INTO pending_deletions VALUES(?)',(project_id,))
            pending = db.execute('SELECT project FROM pending_deletions').fetchall()
        for row in pending:
            self._finish_deletion(row['project'])

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.db, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def _read_project(self, row):
        project = dict(row)
        project['board'] = str(self.root / project['board'])
        return project

    def projects(self):
        with self.connect() as db:
            return [self._read_project(x) for x in db.execute('SELECT * FROM projects ORDER BY created')]

    def project(self, project_id):
        with self.connect() as db:
            value = db.execute('SELECT * FROM projects WHERE id=?', (project_id,)).fetchone()
        if not value:
            raise ValueError('工程不存在。')
        return self._read_project(value)

    def new_project(self, name):
        project_id = uuid.uuid4().hex
        folder = self.root / 'projects' / project_id
        folder.mkdir(parents=True)
        return {'id': project_id, 'name': str(name).strip()[:80] or '未命名工程', 'board': str(folder / 'board.kicad_pcb'), 'created': time.time()}

    def add_project(self, project):
        board = Path(project['board']).relative_to(self.root).as_posix()
        with self.connect() as db:
            db.execute('INSERT INTO projects VALUES(:id,:name,:board,:created)', {**project, 'board': board})

    def _project_paths(self, project_id):
        if not isinstance(project_id, str) or not re.fullmatch('[0-9a-f]{32}', project_id):
            raise ValueError('工程 ID 无效。')
        folder = self.root / 'projects' / project_id
        paths = (folder, self.root / 'editors' / project_id, self.root / 'pi/sessions' / project_id)
        if any(p.resolve() != p for p in paths):
            raise ValueError('工程目录超出工作区，已取消删除。')
        return paths

    def project_for_deletion(self, project_id):
        project = self.project(project_id)
        board = Path(project['board'])
        if board.resolve() != board or board.parent != self._project_paths(project_id)[0]:
            raise ValueError('工程文件不在预期目录内。')
        return project

    def _finish_deletion(self, project_id, delay=5):
        paths = self._project_paths(project_id)
        staged = self.root / ('.delete-' + project_id)
        if staged.resolve() != staged:
            raise ValueError('工程清理目录超出工作区。')

        def writable(func, name, error):
            path = Path(name)
            if not path.resolve().is_relative_to(directory) or not isinstance(error[1], PermissionError):
                raise error[1]
            if getattr(path.stat(), 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_READONLY:
                path.chmod(stat.S_IWRITE)
                func(name)
            else:raise error[1]

        pending = False
        for directory in (*paths, staged):
            try:
                directory.lstat()
                shutil.rmtree(directory, onerror=writable)
            except FileNotFoundError:
                if directory.exists():pending = True
            except OSError:
                pending = True
        if pending:
            # Windows can hold a file open outside the workbench. Keep the
            # deletion durable across restarts and retry without user action.
            def retry():
                if not self.db.is_file():return
                with self.connect() as db:
                    queued = db.execute('SELECT 1 FROM pending_deletions WHERE project=?',(project_id,)).fetchone()
                if queued:self._finish_deletion(project_id, min(delay*2,60))
            timer = threading.Timer(delay, retry)
            timer.daemon = True
            timer.start()
            return '工程已移出列表，剩余文件被占用，工作台会自动重试清理。'
        with self.connect() as db:
            db.execute('DELETE FROM pending_deletions WHERE project=?',(project_id,))

    def delete_project(self, project_id):
        self.project_for_deletion(project_id)
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if not db.execute('DELETE FROM projects WHERE id=?', (project_id,)).rowcount:
                raise ValueError('工程不存在。')
            db.execute('INSERT INTO pending_deletions VALUES(?)',(project_id,))
            for table in ('messages', 'agent_sessions', 'tool_calls', 'agent_runs'):
                db.execute(f'DELETE FROM {table} WHERE project=?', (project_id,))
            db.execute("UPDATE settings SET value='null' WHERE key='active' AND value=?", (json.dumps(project_id),))
        return self._finish_deletion(project_id)

    def add_message(self, project, role, text):
        message = {'id': uuid.uuid4().hex, 'project': project, 'role': role, 'text': str(text), 'created': time.time()}
        with self.connect() as db:
            db.execute('INSERT INTO messages VALUES(:id,:project,:role,:text,:created)', message)
        return message

    def messages(self, project):
        with self.connect() as db:
            return [dict(x) for x in db.execute('SELECT * FROM messages WHERE project=? ORDER BY created', (project,))]

    def transcript(self, project):
        with self.connect() as db:
            row = db.execute('SELECT transcript FROM agent_sessions WHERE project=?', (project,)).fetchone()
        return json.loads(row[0]) if row else []

    def start_run(self, project):
        run_id = uuid.uuid4().hex
        with self.connect() as db:
            db.execute('INSERT INTO agent_runs VALUES(?,?,?,?,NULL,NULL)', (run_id, project, 'running', time.time()))
        return run_id

    def finish_run(self, run_id, status, notice=None):
        with self.connect() as db:
            db.execute('UPDATE agent_runs SET status=?, ended=?, notice=? WHERE id=?', (status, time.time(), notice, run_id))

    def start_tool(self, run_id, project, call_id, name, args):
        key = run_id + ':' + call_id
        with self.connect() as db:
            # A repeated transport request never executes the same call twice.
            db.execute('INSERT INTO tool_calls VALUES(?,?,?,?,?,?,NULL,?,NULL)',
                       (key, run_id, project, name, json.dumps(args, ensure_ascii=False), 'running', time.time()))
        return key

    def finish_tool(self, key, status, result):
        with self.connect() as db:
            db.execute('UPDATE tool_calls SET status=?, result=?, ended=? WHERE id=?',
                       (status, json.dumps(result, ensure_ascii=False), time.time(), key))

    def tool_history(self, project):
        with self.connect() as db:
            rows = db.execute('SELECT * FROM tool_calls WHERE project=? ORDER BY created DESC LIMIT 30', (project,)).fetchall()
        return [{**dict(r), 'args': json.loads(r['args']), 'result': json.loads(r['result']) if r['result'] else None} for r in reversed(rows)]

    def recover_runs(self):
        with self.connect() as db:
            runs = db.execute("SELECT * FROM agent_runs WHERE status='running'").fetchall()
            db.execute("UPDATE agent_runs SET status='interrupted', ended=?, notice='工作台在任务结束前退出' WHERE status='running'", (time.time(),))
            db.execute("UPDATE tool_calls SET status='unknown', ended=? WHERE status='running'", (time.time(),))
            for run in runs:
                db.execute('INSERT INTO messages VALUES(?,?,?,?,?)', (uuid.uuid4().hex, run['project'], 'assistant',
                    '上次任务意外中断，未自动继续。部分工具结果可能尚未确认；请检查操作记录和当前画布后再发起需求。', time.time()))

    def get(self, key, default=None):
        with self.connect() as db:
            row = db.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def put(self, key, value):
        with self.connect() as db:
            db.execute('INSERT OR REPLACE INTO settings VALUES(?,?)', (key, json.dumps(value, ensure_ascii=False)))

    def model_settings(self, secrets=False):
        config = self.get('model', {'enabled': False, 'baseUrl': 'https://api.openai.com/v1', 'model': ''})
        config.setdefault('provider', 'workbench-custom')
        config.setdefault('thinkingLevel', 'auto')
        config.setdefault('customReasoning', False)
        config.setdefault('customModel', config.get('model', '') if config['provider']=='workbench-custom' else '')
        keys = self.get('provider_keys', {})
        legacy = config.pop('protectedKey', None)
        if legacy and 'workbench-custom' not in keys: keys['workbench-custom'] = legacy
        config['hasKey'] = bool(keys.get(config['provider']))
        config['configuredProviders'] = list(keys)
        search_key = self.get('tavily_key')
        config['hasTavilyKey'] = bool(search_key)
        if secrets:
            if search_key: config['tavilyKey'] = protect(search_key, decrypt=True)
            config['keys'] = {provider: protect(value, decrypt=True) for provider, value in keys.items()}
            config['apiKey'] = config['keys'].get(config['provider'], '')
        return config

    def set_model(self, payload):
        previous = self.get('model', {})
        settings = {key: payload.get(key) for key in ['enabled', 'baseUrl', 'model', 'provider']}
        settings['provider'] = str(settings['provider'] or 'workbench-custom').strip()
        settings['enabled'] = bool(settings['enabled'])
        settings['baseUrl'] = str(settings['baseUrl'] or '').strip()
        settings['model'] = str(settings['model'] or '').strip()
        settings['thinkingLevel'] = str(payload.get('thinkingLevel', previous.get('thinkingLevel', 'auto')))
        if settings['thinkingLevel'] not in ('auto','off','minimal','low','medium','high','xhigh','max'):
            raise ValueError('不支持的推理深度。')
        settings['customReasoning'] = bool(payload.get('customReasoning', previous.get('customReasoning', False)))
        settings['customModel'] = settings['model'] if settings['provider']=='workbench-custom' else previous.get('customModel', previous.get('model','') if previous.get('provider','workbench-custom')=='workbench-custom' else '')
        if settings['enabled'] and not settings['model']:
            raise ValueError('请填写或选择模型。')
        if settings['enabled'] and settings['provider'] == 'workbench-custom' and not settings['baseUrl']:
            raise ValueError('请填写自定义模型地址。')
        keys = self.get('provider_keys', {})
        if previous.get('protectedKey') and 'workbench-custom' not in keys:
            keys['workbench-custom'] = previous['protectedKey']
        if settings['provider'] == 'workbench-custom' and previous.get('baseUrl') != settings['baseUrl']:
            keys.pop('workbench-custom', None)
        if payload.get('clearKey'):
            keys.pop(settings['provider'], None)
        if payload.get('apiKey'):
            keys[settings['provider']] = protect(payload['apiKey'])
        self.put('provider_keys', keys)
        if payload.get('clearTavilyKey'): self.put('tavily_key', None)
        elif payload.get('tavilyKey'): self.put('tavily_key', protect(payload['tavilyKey'].strip()))
        self.put('model', settings)
        return self.model_settings()
