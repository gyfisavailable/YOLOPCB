"""Host-side authority: validate every tool call, bind project, journal before writes."""
import json
import math
import os
from pathlib import Path

from editor import UncertainEditError
from kicad_cli import KiCadCli, CLI_LABELS

LABELS = {'read_board': '读取电路板', 'read_selection': '读取选区', 'move_components': '移动封装',
          'workflow_check': '核对阶段交接',
          'undo_last_move': '撤销移动', 'save_board': '保存电路板',
          'optimize_layout': '引擎重排布局', 'autoroute_board': '引擎自动布线',
          'build_schematic': '网表生成原理图',
          **CLI_LABELS}

ENGINE_TOOLS = {'build_schematic': 'schematic', 'optimize_layout': 'layout',
                'autoroute_board': 'route'}


class PcbTools:
    def __init__(self, editor, store, run_id, on_change=lambda: None):
        self.editor, self.store, self.run_id = editor, store, run_id
        self.project = editor.project['id']
        self.observed_revision = None
        self.context = None
        self.on_change = on_change

    def dispatch(self, event, cancelled):
        name, args = event['name'], event['args']
        if name not in LABELS or not isinstance(args, dict):
            raise ValueError('不支持的 PCB 工具。')
        if cancelled.is_set():
            raise RuntimeError('任务已停止，未执行这项工具。')
        key = self.store.start_tool(self.run_id, self.project, event['toolCallId'], name, args)
        self.on_change()
        try:
            if name == 'workflow_check':
                from workflow_checks import check_stage
                sync = self.editor.sync
                with sync.guard:
                    if sync.batch:
                        raise RuntimeError('当前批次尚未同步，无法交接。')
                    sync.prepare()
                    if self.context is not None:
                        sync.native.save_all()
                cli = KiCadCli(self.editor.runtime, self.editor.project, self.editor.environment())
                result = check_stage(cli, args, cancelled)
                self.store.finish_tool(key, 'completed', result)
                return result
            if name in CLI_LABELS:
                result=KiCadCli(self.editor.runtime,self.editor.project,self.editor.environment()).run(name,args,cancelled)
                self.store.finish_tool(key,'completed',result)
                return result
            if name == 'build_schematic':
                after, engine = self.run_engine(name, args, None, cancelled)
                result = {'engine': engine}
                if after:
                    self.observed_revision = after['revision']
                    self.context = after
                    result['context'] = after
                self.store.finish_tool(key, 'completed', result)
                return result
            before = self.editor.context()
            if before['projectId'] != self.project:
                raise RuntimeError('实时文档与会话工程不一致。')
            if name not in ('read_board', 'read_selection'):
                expected = args.get('expectedRevision')
                if not expected or expected != self.observed_revision or expected != before['revision']:
                    raise ValueError('电路板版本已变化或尚未读取。请重新读取实时电路板，核对目标后再操作。')
            if cancelled.is_set():
                raise RuntimeError('任务已停止，未执行这项工具。')
            if name in ENGINE_TOOLS:
                after, engine = self.run_engine(name, args, before, cancelled)
                self.observed_revision = after['revision']
                self.context = after
                result = {'context': after, 'engine': engine}
                self.store.finish_tool(key, 'completed', result)
                return result
            if name == 'move_components':
                refs = args.get('refs')
                if not isinstance(refs, list) or not 1 <= len(refs) <= 100 or not all(isinstance(r, str) and r for r in refs):
                    raise ValueError('移动目标无效。')
                if len(set(refs)) != len(refs):
                    raise ValueError('移动目标不能重复。')
                for axis in ('dx', 'dy'):
                    value = args.get(axis)
                    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or abs(value) > 100:
                        raise ValueError('每个方向的单次位移必须是 ±100 mm 以内的有限数值。')
                after = self.editor.move(args, before['revision'], cancelled)
            elif name == 'undo_last_move':
                after = self.editor.undo(before['revision'], cancelled)
            elif name == 'save_board':
                after = self.editor.save(before['revision'], cancelled)
            else:
                after = before
            self.observed_revision = after['revision']
            self.context = after
            result = {'context': after, 'saved': name == 'save_board'}
            if name == 'move_components':
                result['before'] = [x for x in before['components'] if x['ref'] in args['refs']]
                result['after'] = [x for x in after['components'] if x['ref'] in args['refs']]
            self.store.finish_tool(key, 'completed', result)
            return result
        except UncertainEditError as exc:
            cancelled.set()
            self.store.finish_tool(key, 'unknown', {'error': str(exc)})
            raise
        except Exception as exc:
            self.store.finish_tool(key, 'failed', {'error': str(exc)})
            raise
        finally:
            self.on_change()

    def run_engine(self, name, args, before, cancelled):
        """Run one layout/routing stage as a design-sync batch.

        The engine rewrites the .kicad_pcb itself, so the host opens a batch
        (native save + checkpoint), lets the child process work, then reloads
        the native editors and verifies the produced file. A failed stage is
        rolled back to the checkpoint before the model sees the error.
        """
        import pcb_engine
        action = ENGINE_TOOLS[name]
        project_dir = Path(self.editor.project['board']).parent
        root = Path(self.editor.root)
        netlist = None
        if action == 'schematic':
            netlist = args.get('netlist') or 'board.net'
            candidate = (project_dir / netlist).resolve()
            if project_dir not in candidate.parents:
                raise ValueError('网表必须位于工程目录内。')
            if not candidate.is_file():
                raise RuntimeError('网表不存在：%s' % candidate)
            netlist = candidate
        keep = args.get('keep') or []
        if isinstance(keep, str):
            keep = [x for x in keep.split(',') if x]
        if not all(isinstance(r, str) for r in keep):
            raise ValueError('keep 必须是位号字符串列表。')
        if action == 'layout':
            engine = args.get('engine') or 'v04'
            if engine not in ('v04', 'v05'):
                raise ValueError('布局引擎只能是 v04 或 v05。')
            mp = 30
        else:
            engine, mp = 'v04', int(args.get('mp') or 30)
            if not 1 <= mp <= 200:
                raise ValueError('布线轮次必须在 1 到 200 之间。')

        sync = self.editor.sync
        lease = sync.begin({'pid': os.getpid(), 'command': name})
        try:
            report = pcb_engine.run(root, action, project_dir, engine=engine, mp=mp,
                                    keep=','.join(keep), cancelled=cancelled.is_set,
                                    netlist=netlist)
            if cancelled.is_set():
                raise RuntimeError('任务已停止。')
        except Exception as exc:
            try:
                sync.finish({'batch': lease['batch'], 'success': False, 'error': str(exc)})
            except Exception:
                pass
            raise
        synced = sync.finish({'batch': lease['batch'], 'success': True})
        post_check, post_warning = None, None
        if action == 'schematic':
            # 画布回读时 KiCad 会把文件按自己的方言重写；再从最终文件导一次网表，
            # 确认这次归一化没有动到连接。批次已提交，所以这里只报告不抛错。
            post_check = pcb_engine.run(root, 'schcheck', project_dir,
                                        extra=['--netlist', str(netlist),
                                               '--sch', str(project_dir / 'board.kicad_sch')])
            if not post_check.get('ok'):
                post_warning = '回读后网表与网表源不一致：%s' % json.dumps(
                    post_check.get('nets') or post_check, ensure_ascii=False)[:600]
        try:
            after = self.editor.context()
        except Exception:
            after = None
        summary = {'action': action, 'sync': synced,
                   'report': {k: v for k, v in report.items()
                              if k in ('stage', 'counts', 'outline', 'holes', 'notes', 'legalize',
                                       'drc', 'projectRules', 'board', 'log', 'powerFlags',
                                       'verify', 'warnings')}}
        if post_check is not None:
            summary['verifyAfterReload'] = post_check.get('ok')
            if post_warning:
                summary['warning'] = post_warning
        return after, summary
