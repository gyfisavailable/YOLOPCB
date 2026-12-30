"""Persistent Node transport. Only the operation thread dispatches KiCad writes."""
import json
import logging
import queue
import shutil
import subprocess
import threading
import time
import uuid


class AgentRuntime:
    def __init__(self, root):
        self.root = root
        self.process = None
        self.lock = threading.Lock()
        self.events = queue.Queue()
        self.run_id = None
        self.cancelled = threading.Event()
        self.stop_reason = None
        self.user_stopped = False
        self.controls = {}
        self.log = None

    def start(self):
        if self.process and self.process.poll() is None:
            return
        self.events = queue.Queue()
        # 子进程的栈以前直接丢掉，启动失败只剩一句“请重启软件”。留一份可查的日志。
        log_path = self.root / 'evidence' / 'agent.log'
        log_path.parent.mkdir(parents=True, exist_ok=True)
        self.log = open(log_path, 'a', encoding='utf-8', errors='replace')
        self.log.write('\n=== %s start ===\n' % time.strftime('%Y-%m-%d %H:%M:%S'))
        self.log.flush()
        self.process = subprocess.Popen([shutil.which('node') or 'node', str(self.root / 'agent/worker.mjs')],
            cwd=self.root, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.log,
            text=True, encoding='utf-8', bufsize=1, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        process, events = self.process, self.events

        def read():
            try:
                for line in process.stdout:
                    message = json.loads(line)
                    control = self.controls.get(message.get('controlId'))
                    if control:
                        control.put(message)
                    if message.get('type') == 'project_forgotten': continue
                    if message.get('type') != 'control_error': events.put(message)
            except Exception:
                pass
            finally:
                events.put({'type': 'process_exit'})
        threading.Thread(target=read, daemon=True, name='pi-events').start()
        try:
            ready = events.get(timeout=15)
            if ready.get('type') != 'ready' or ready.get('protocol') != 2:
                raise RuntimeError('助手启动失败，请重启软件。')
        except Exception as error:
            detail = self.error_tail()
            if detail:
                logging.error('助手启动失败：%s', detail)
            self.close()
            raise RuntimeError('%s（详情：evidence/agent.log）' % (error if str(error).strip() else '助手启动失败，请重启软件。')) from None

    def send(self, message):
        with self.lock:
            if not self.process or self.process.poll() is not None:
                raise RuntimeError('助手已断开，请核对操作记录后重新发送。')
            self.process.stdin.write(json.dumps(message, ensure_ascii=False) + '\n')
            self.process.stdin.flush()

    def reset_cancellation(self):
        self.cancelled.clear()
        self.stop_reason = None
        self.user_stopped = False

    def forget_project(self, project):
        process = self.process
        if not process or process.poll() is not None:
            return
        control_id = uuid.uuid4().hex
        reply = self.controls[control_id] = queue.Queue()
        try:
            self.send({'type': 'forget_project', 'projectId': project, 'controlId': control_id})
            result = reply.get(timeout=15)
            if result['type'] != 'project_forgotten':
                raise RuntimeError(result['notice'])
        except queue.Empty:
            if process.poll() is None:
                raise RuntimeError('工程工具尚未退出，请重试删除。') from None
        finally:
            self.controls.pop(control_id, None)

    def abort(self, reason=None):
        if reason and not self.stop_reason:self.stop_reason = reason
        if not reason and not self.stop_reason:self.user_stopped = True
        self.cancelled.set()
        if self.run_id:
            self.send({'type': 'abort', 'runId': self.run_id, 'reason': self.stop_reason})

    def steer(self, text, queued=False):
        if not self.run_id or self.cancelled.is_set():
            raise RuntimeError('任务尚未开始或正在停止，请稍后重新发送。')
        control_id = uuid.uuid4().hex
        reply = queue.Queue()
        self.controls[control_id] = reply
        try:
            self.send({'type': 'steer', 'runId': self.run_id, 'text': text, 'queued': queued, 'controlId': control_id})
            response = reply.get(timeout=3)
            if response['type'] == 'control_error': raise RuntimeError(response['notice'])
        except queue.Empty:
            raise RuntimeError('未确认补充要求是否送达，请查看对话记录后再操作。') from None
        finally:
            self.controls.pop(control_id, None)

    def run(self, run_id, project, text, settings, transcript, dispatch, on_event, *, cwd=None, workspace=None, inspect=False, reload=False, catalog=False, show_editor=None):
        self.start()
        self.run_id = run_id
        # Bound inactivity, not the duration of a progressing multi-step design.
        deadline = time.monotonic() + 660
        try:
            if self.cancelled.is_set():
                return {'status': 'failed' if self.stop_reason else 'stopped',
                        'notice': self.stop_reason or '任务已停止，未启动模型。'}
            self.send({'type': 'catalog' if catalog else 'inspect' if inspect else 'run', 'runId': run_id, 'projectId': project, 'text': text,
                       'settings': settings, 'transcript': transcript, 'reload': reload, 'presentEditors': show_editor is not None,
                       'cwd': str(cwd or self.root / 'workspace/projects' / project), 'workspace': str(workspace or self.root / 'workspace')})
            while time.monotonic() < deadline:
                try:
                    event = self.events.get(timeout=1)
                except queue.Empty:
                    continue
                if event['type'] == 'process_exit':
                    raise RuntimeError('任务意外中断，请核对画布和操作记录。已提交的修改不会自动重试。')
                if event.get('runId') not in (None, run_id):
                    continue
                if event['type'] == 'tool_request':
                    reply = {'type': 'tool_result', 'requestId': event['requestId']}
                    try:
                        if event['name'] == 'show_editor' and show_editor:
                            reply['result'] = show_editor(event['args']['role'], self.cancelled)
                        else:
                            reply['result'] = dispatch(event, self.cancelled)
                    except Exception as exc:
                        reply['error'] = str(exc)
                        if self.cancelled.is_set() and not self.user_stopped and not self.stop_reason:
                            self.stop_reason = str(exc)
                    self.send(reply)
                    if self.cancelled.is_set():
                        self.send({'type': 'abort', 'runId': run_id, 'reason': self.stop_reason})
                elif event['type'] == 'run_end':
                    if self.stop_reason:
                        event = {**event, 'status': 'failed', 'notice': self.stop_reason}
                    return event
                else:
                    on_event(event)
                deadline = time.monotonic() + 660
            self.abort('Agent 长时间没有响应，请检查记录后再继续。')
            raise RuntimeError(self.stop_reason)
        except Exception:
            self.close()
            raise
        finally:
            self.run_id = None

    def error_tail(self, lines=12):
        try:
            path = self.root / 'evidence' / 'agent.log'
            text = path.read_text(encoding='utf-8', errors='replace').strip().splitlines()
            return '\n'.join(text[-lines:])
        except Exception:
            return ''

    def close(self):
        process = self.process
        if process:
            try:
                process.stdin.close()
                process.wait(timeout=3)
            except Exception:
                process.kill()
                process.wait(timeout=3)
            finally:
                process.stdout.close()
            self.process = None
        if self.log:
            try:
                self.log.close()
            finally:
                self.log = None
