"""Per-project handoff between file authoring and the native editor models.

The MCP worker uses a private mailbox, not GUI keystrokes or a public listener.
The host alone saves, checkpoints, reloads and releases the input lock.
"""
import json
import logging
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from native_sync import NativeDocumentIO, signature
import psutil

DESIGN_SUFFIXES = {'.kicad_pcb', '.kicad_sch', '.kicad_pro', '.kicad_dru', '.kicad_sym', '.kicad_mod'}


def atomic_json(path, value):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')
    temporary.replace(path)


class DesignSync:
    def __init__(self, editor):
        self.editor = editor
        self.project = Path(editor.project['board']).resolve().parent
        self.mailbox = editor.work / 'sync'
        self.mailbox.mkdir(exist_ok=True)
        self.native = NativeDocumentIO(editor)
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='design-sync')
        self.guard = threading.RLock()
        self.pending = set()
        self.mailbox_guard = threading.Lock()
        self.run = None
        self.cancelled = None
        self.locked = False
        self.fault = None
        self.batch = None
        self.checkpoint = None
        self.sequence = 0
        self.prepared = False
        self.gui_pending = False
        self.gui_active = None
        self.on_state = lambda: None
        self.discarding = False

    def context(self):
        return {'directory': str(self.mailbox), 'run': self.run, 'locked': self.locked, 'fault': self.fault}

    def announce(self):
        if self.discarding:return
        self.editor.publish_mcp_context()
        self.on_state()

    def start_run(self, run_id, cancelled):
        if self.discarding:raise RuntimeError('正在删除工程。')
        if self.fault:
            raise RuntimeError('上次同步未完成，请先恢复同步。')
        if self.run:
            raise RuntimeError('本工程已有设计操作。')
        self.run = run_id + '-' + uuid.uuid4().hex
        self.cancelled = cancelled
        if self.editor.modal_open():
            self.run = None
            raise RuntimeError('请先完成 KiCad 对话框，再运行 Agent。')
        try:
            self.native.lock()
            self.locked = True
            self.prepared = False
            self.gui_pending = False
            self.gui_active = None
        except Exception:
            self.native.unlock();self.run = None
            raise
        self.announce()

    def pump(self):
        # Called by the host UI timer, including while the Agent is thinking.
        if self.locked:self.native.lock()
        for request in self.mailbox.glob('*.request.json'):
            # A directory iterator can still yield an entry the worker has
            # just completed. Claim and retire requests under the same lock,
            # otherwise a duplicate handler can overwrite its success reply.
            with self.mailbox_guard:
                if request.name in self.pending or not request.is_file():continue
                self.pending.add(request.name)
            self.executor.submit(self.handle, request)

    def handle(self, request):
        response = request.with_name(request.name.replace('.request.json', '.response.json'))
        try:
            data = json.loads(request.read_text(encoding='utf-8'))
            with self.guard:
                if not self.run or data.get('run') != self.run:
                    raise RuntimeError('设计任务已结束，未授权本次文件编辑。')
                if data['action'] == 'prepare':
                    result = self.prepare()
                elif data['action'] == 'begin':
                    result = self.begin(data)
                elif data['action'] == 'finish':
                    result = self.finish(data)
                elif data['action'] == 'gui_begin':
                    result = self.begin_gui(data)
                elif data['action'] == 'gui_finish':
                    result = self.finish_gui()
                elif data['action'] == 'route_native_pads':
                    result = self.route_native_pads(data)
                else:
                    raise ValueError('未知同步请求。')
            atomic_json(response, {'ok': True, **result})
        except Exception as error:
            atomic_json(response, {'ok': False, 'error': str(error)})
        finally:
            with self.mailbox_guard:
                request.unlink(missing_ok=True)
                self.pending.discard(request.name)
            self.announce()

    def snapshot(self):
        result = {}
        for source in self.project.rglob('*'):
            relative = source.relative_to(self.project)
            if any(p.startswith('.') or p == 'artifacts' or p.endswith('-backups') for p in relative.parts):continue
            if source.is_file() and source.suffix in DESIGN_SUFFIXES:
                if not source.resolve().is_relative_to(self.project):
                    raise RuntimeError('工程包含指向外部的设计文件，无法建立同步检查点。')
                result[relative] = source.read_bytes()
        return result

    def retain(self, snapshot, label):
        directory = self.project / '.yolopcb/sync' / self.run / f'{self.sequence:04d}-{label}'
        directory.mkdir(parents=True, exist_ok=True)
        for relative, content in snapshot.items():
            target = directory / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        return str(directory)

    def begin(self, data):
        if self.fault:raise RuntimeError(self.fault)
        if self.cancelled and self.cancelled.is_set():raise RuntimeError('任务已停止，未开始下一批修改。')
        if self.batch:raise RuntimeError('上一批修改尚未确认，不能开始下一批。')
        self.flush_gui()
        from native_rules import RULE_COMMANDS, ensure_pcb
        if data.get('command') in RULE_COMMANDS:ensure_pcb(self.native)
        self.prepare()
        self.native.save_all()
        self.checkpoint = self.snapshot()
        self.native.rules_touched = False
        self.sequence += 1
        backup = self.retain(self.checkpoint, 'before')
        self.batch = {'token': uuid.uuid4().hex, 'pid': data.get('pid'), 'command': data.get('command')}
        return {'batch': self.batch['token'], 'checkpoint': backup, 'saved': True}

    def prepare(self):
        if self.fault:raise RuntimeError(self.fault)
        if self.cancelled and self.cancelled.is_set():raise RuntimeError('任务已停止。')
        self.flush_gui()
        if not self.prepared:
            self.native.save_all()
            self.prepared = True
        return {'saved': True, 'locked': self.locked}

    def begin_gui(self, data):
        if self.fault:raise RuntimeError(self.fault)
        if self.cancelled and self.cancelled.is_set():raise RuntimeError('任务已停止。')
        if self.batch or self.gui_active:raise RuntimeError('上一项工具操作尚未结束。')
        if not self.gui_pending:
            self.native.save_all()
            self.prepared = True
            self.checkpoint = self.snapshot()
            self.sequence += 1
            self.retain(self.checkpoint, 'before-gui')
        self.gui_active = {'pid': data.get('pid')}
        self.gui_pending = True
        return {'locked': self.locked}

    def flush_gui(self):
        if self.gui_active:raise RuntimeError('界面操作仍在执行。')
        if not self.gui_pending:return
        if self.editor.modal_open():
            raise RuntimeError('KiCad 对话框尚未关闭；请完成界面操作后再使用文件设计工具。')
        # GUI actions change the native model. Save it; NEVER revert it from
        # the old disk checkpoint as the file-edit path would do.
        self.native.save_gui(self.checkpoint)
        self.checkpoint = self.snapshot()
        self.retain(self.checkpoint, 'verified-gui')
        self.gui_pending = False

    def finish_gui(self):
        self.gui_active = None
        try:
            self.flush_gui()
            return {'synchronized': True, 'source': 'gui'}
        except Exception as error:
            # Modal/plugin work can span several GUI calls. Keep native edits
            # intact and prohibit file writes until a subsequent flush succeeds.
            return {'synchronized': False, 'pendingGui': True, 'message': str(error)}

    def route_native_pads(self, data):
        from native_routing import route_pads
        if 'pcb' not in self.native.views():
            raise RuntimeError('请先在工作台右侧打开 PCB 编辑器。')
        lease = self.begin({**data, 'command': 'route_native_pads'})
        try:
            result = route_pads(self.editor, data['args'], self.cancelled)
            self.native.save_gui(self.checkpoint)
            if self.cancelled.is_set():raise RuntimeError('已停止布线。')
        except Exception as error:
            self.finish({'batch': lease['batch'], 'success': False, 'error': str(error)})
            raise
        synced = self.finish({'batch': lease['batch'], 'success': True}, native_verified=True)
        return {**result, 'success': True, 'connected': True, 'workbenchSync': synced}

    def finish(self, data, native_verified=False):
        if not self.batch or data.get('batch') != self.batch['token']:
            raise RuntimeError('同步批次不匹配。')
        candidate = self.snapshot()
        self.retain(candidate, 'candidate')
        changed = {self.project / p for p in candidate.keys() | self.checkpoint.keys()
                   if candidate.get(p) != self.checkpoint.get(p)}
        try:
            if not data.get('success', False):
                raise RuntimeError('设计工具未成功完成本批操作：'+str(data.get('error') or '请检查工具返回信息。'))
            for source in changed:
                if source.suffix in ('.kicad_pcb', '.kicad_sch'):
                    signature(source.read_text(encoding='utf-8'))
            if not native_verified:self.native.reload_and_verify(changed, previous=self.checkpoint)
            self.native.lock()
            self.checkpoint = self.snapshot()
            self.retain(self.checkpoint, 'verified')
            self.batch = None
            return {'synchronized': True, 'files': [str(p) for p in sorted(changed)], 'batchNumber': self.sequence}
        except Exception as error:
            try:
                self.restore()
                self.native.lock()
                self.batch = None
            except Exception as recovery:
                self.fault = f'同步未确认：{error}；恢复失败：{recovery}'
            # A verified rollback is an ordinary tool error. Let the model read
            # it and correct its next call; aborting here discards the MCP reply.
            if self.fault:
                if self.cancelled:self.cancelled.set()
                logging.error('Design sync run=%s batch=%s: %s', self.run, self.sequence, self.fault)
                raise RuntimeError(self.fault) from error
            message = f'{error} 本批候选结果和检查点已保留。已恢复并核对上一检查点，可以修正操作后继续。'
            logging.warning('Design batch rolled back run=%s batch=%s: %s', self.run, self.sequence, error)
            raise RuntimeError(message) from error

    def restore(self):
        if self.checkpoint is None:return
        current = self.snapshot()
        changed = {self.project / p for p in current.keys() | self.checkpoint.keys()
                   if current.get(p) != self.checkpoint.get(p)}
        for relative in current.keys() - self.checkpoint.keys():
            (self.project / relative).unlink()
        for relative, content in self.checkpoint.items():
            target = self.project / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            temporary = target.with_suffix(target.suffix + '.sync-tmp')
            temporary.write_bytes(content);temporary.replace(target)
        # Reload even if a failed verification saved the previous model back
        # to disk: equal file bytes alone say nothing about the GUI model.
        changed.update(self.project / p for p in self.checkpoint if p.suffix in ('.kicad_sch', '.kicad_pcb'))
        if self.native.rules_touched:
            changed.update(Path(self.editor.project['board']).with_suffix(ext) for ext in ('.kicad_pro', '.kicad_dru'))
        self.native.reload_and_verify(changed, previous=current, restoring=True)
        self.native.rules_touched = False

    def finish_run(self):
        with self.guard:
            if not self.run and not self.locked:return
        # A cancelled model request may leave an MCP tool running. Its Python
        # finally block must finish the handoff before native input is released.
        deadline = time.monotonic() + 330
        gui_error = None
        while time.monotonic() < deadline:
            if self.discarding:return
            with self.guard:
                if self.fault:break
                if self.gui_active and self.gui_active.get('pid') and not psutil.pid_exists(self.gui_active['pid']):
                    self.gui_active = None
                if not self.batch and not self.pending and not self.gui_active:
                    # Close admission while holding the same lock as begin.
                    # A request found by the next UI tick will be rejected.
                    try:self.flush_gui()
                    except Exception as error:gui_error = str(error)
                    self.run = None
                    break
                if self.batch and self.batch.get('pid') and not psutil.pid_exists(self.batch['pid']):
                    try:self.restore();self.batch = None
                    except Exception as error:self.fault = '工具中断后恢复失败：' + str(error)
            time.sleep(.1)
        with self.guard:
            if (self.batch or self.pending or self.gui_active) and not self.fault:
                self.fault = '工具仍未确认结束，编辑器保持锁定；请停止工具进程后恢复同步。'
            self.run = None
            if not self.fault:
                self.native.unlock();self.locked = False
            self.announce()
            if self.fault:raise RuntimeError(self.fault)
            if gui_error:
                raise RuntimeError('界面操作尚未确认保存，已恢复手动输入；画布修改保持原样，请在 KiCad 中完成并保存。' + gui_error)

    def recover(self):
        """Called only after the desktop stops its owning Agent worker."""
        with self.guard:
            if self.batch and self.batch.get('pid') and psutil.pid_exists(self.batch['pid']):
                raise RuntimeError('工具进程仍在运行，尚不能解除写入保护。')
            self.restore()
            self.batch = None;self.run = None;self.fault = None
            self.native.unlock();self.locked = False
            self.announce()

    def close(self):
        self.executor.shutdown(wait=False, cancel_futures=True)
