"""Live IPC operations, bound to a project-specific process and document."""
import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
from kipy import KiCad
from kipy.geometry import Vector2
from kicad_profile import prepare_profile
from kicad_transactions import begin_commit, end_commit


class UncertainEditError(RuntimeError):
    """A submitted edit cannot safely be repeated without checking the live document."""


def row(item):
    field = getattr(item, 'reference_field', None)
    return {'ref': field.text.value if field else '', 'id': str(item.id),
            'x': item.position.x / 1e6, 'y': item.position.y / 1e6,
            'locked': bool(getattr(item, 'locked', False))}


def revision(components):
    return hashlib.sha256(json.dumps(sorted(components,key=lambda x:x['id']),sort_keys=True).encode()).hexdigest()


def skipped_types():
    try:
        from kipy.board_types import SKIPPED_TYPES
        return SKIPPED_TYPES
    except Exception:
        return set()


class Editor:
    def __init__(self, root, project):
        self.root, self.project = Path(root), project
        self.runtime = self.root / 'runtime/kicad'
        self.work = self.root / 'workspace/editors' / project['id']
        self.temp = self.work / 'tmp'
        self.config = self.work / 'config'
        self.temp.mkdir(parents=True,exist_ok=True)
        self.config.mkdir(parents=True,exist_ok=True)
        self.process = None
        self.api = None
        self.attachment = None
        self.last_change = None

    def environment(self):
        prepare_profile(self.config,self.runtime)
        from gui_driver import helper_environment
        env=os.environ.copy()
        env.update(helper_environment(self.root, self.work, Path(self.project['board']).parent))
        env.update({'KICAD_CONFIG_HOME':str(self.config),'KICAD_DOCUMENTS_HOME':str(self.work/'documents'),
                    'TEMP':str(self.temp),'TMP':str(self.temp),'KICAD10_FOOTPRINT_DIR':str(self.runtime/'share/kicad/footprints'),
                    'KICAD10_SYMBOL_DIR':str(self.runtime/'share/kicad/symbols'),'KICAD10_3DMODEL_DIR':str(self.runtime/'share/kicad/3dmodels')})
        return env

    def launch(self):
        if self.process and self.process.poll() is None:
            return
        env=self.environment()
        self.log=open(self.work/'editor.log','a',encoding='utf-8')
        self.process=subprocess.Popen([str(self.runtime/'bin/pcbnew.exe'),self.project['board']],env=env,stdout=self.log,stderr=self.log)

    def connect(self):
        if not self.process or self.process.poll() is not None:
            raise RuntimeError('编辑器已关闭，请重新打开工程。')
        if self.api is None:
            paths = [self.temp/'kicad/api.sock',self.temp/f'kicad/api-{self.process.pid}.sock']
            last=None
            for socket in paths:
                try:
                    candidate=KiCad(socket_path='ipc://'+str(socket),client_name='YOLOPCB-'+self.project['id'],timeout_ms=1800)
                    candidate.get_version()
                    self.api=candidate
                    break
                except Exception as exc:
                    last=exc
            if self.api is None: raise RuntimeError('KiCad IPC 尚未就绪；请关闭右侧的模态对话框后重试。') from last
        board=self.api.get_board()
        doc=board.document
        document_path = Path(doc.board_filename)
        if not document_path.is_absolute():
            document_path=Path(doc.project.path)/document_path
        if document_path.resolve() != Path(self.project['board']).resolve():
            raise RuntimeError('当前编辑器文档与会话工程不一致，已拒绝操作。')
        return board

    def context(self):
        board=self.connect()
        components=[row(x) for x in board.get_footprints()]
        selection=[row(x) for x in board.get_selection() if hasattr(x,'reference_field')]
        digest=hashlib.sha256(board.get_as_string().encode('utf-8')).hexdigest()
        context={'projectId':self.project['id'],'components':components,
                 'selection':selection,'revision':digest}
        # 客户端类型表与运行库版本不一致时，会跳过一些新对象（如 10.0.7 的
        # ReferencePoint）。照实报出来，省得下次遇到"为什么少了东西"再猜。
        skipped=skipped_types()
        if skipped:
            context['skippedItemTypes']=sorted(skipped)
        return context

    def move(self, plan, expected_revision, cancelled=None):
        board=self.connect()
        footprints=board.get_footprints()
        before=[row(x) for x in footprints]
        if self.context()['revision']!=expected_revision:
            raise RuntimeError('计算期间画布发生了变化。已取消本次移动，请重新发送指令。')
        refs=set(plan['refs'])
        selected=[x for x in footprints if row(x)['ref'] in refs]
        if len(selected)!=len(refs): raise ValueError('元件位号不唯一或已不存在。')
        if any(x.locked for x in selected): raise ValueError('目标中有已锁定封装，请先在 KiCad 中解锁。')
        old={row(x)['ref']: (x.position.x,x.position.y) for x in selected}
        if cancelled and cancelled.is_set(): raise RuntimeError('任务已停止，未提交移动。')
        commit=begin_commit(self.api,board.document)
        pushing=False
        try:
            for item in selected:
                item.position=Vector2.from_xy(item.position.x+round(plan['dx']*1e6),item.position.y+round(plan['dy']*1e6))
            board.update_items(selected)
            if cancelled and cancelled.is_set(): raise RuntimeError('任务已停止，未提交移动。')
            pushing=True
            end_commit(self.api,board.document,commit,'YOLOPCB: 移动 '+', '.join(plan['refs']))
        except Exception as exc:
            try: end_commit(self.api,board.document,commit,drop=True)
            except Exception: raise UncertainEditError('移动结果未知；请检查画布，勿重复执行。') from exc
            if pushing: raise UncertainEditError('提交移动时连接中断；请检查画布，勿重复执行。') from exc
            raise
        try: after=self.context()
        except Exception as exc: raise UncertainEditError('移动已提交，但无法回读确认；请检查画布，勿重复执行。') from exc
        for item in after['components']:
            if item['ref'] in old:
                x,y=old[item['ref']]
                if abs(item['x']-(x/1e6+plan['dx']))>1e-6 or abs(item['y']-(y/1e6+plan['dy']))>1e-6:
                    raise UncertainEditError('移动后的回读不一致；请检查画布，勿重复执行。')
        self.last_change={'before':expected_revision,'after':after['revision']}
        return after

    def undo(self, expected_revision=None, cancelled=None):
        if not self.last_change:
            raise RuntimeError('本次运行没有可由对话撤销的 Agent 移动。手动操作请在右侧使用 Ctrl+Z。')
        context=self.context()
        if expected_revision and context['revision']!=expected_revision:
            raise RuntimeError('电路板已变化，请重新读取。')
        if context['revision']!=self.last_change['after']:
            raise RuntimeError('移动后画布已发生其他编辑，请在 KiCad 中按原生历史顺序撤销。')
        if cancelled and cancelled.is_set(): raise RuntimeError('任务已停止，未执行撤销。')
        try:
            self.api.run_action('common.Interactive.undo')
            result=self.context()
        except Exception as exc: raise UncertainEditError('撤销结果未确认，请检查画布；不会自动重试。') from exc
        if result['revision']!=self.last_change['before']:
            raise UncertainEditError('未确认原生撤销成功，请检查画布；不会自动重试。')
        self.last_change=None
        return result

    def save(self, expected_revision=None, cancelled=None):
        board=self.connect()
        if expected_revision and self.context()['revision']!=expected_revision:
            raise RuntimeError('电路板已变化，请重新读取后再保存。')
        if cancelled and cancelled.is_set(): raise RuntimeError('任务已停止，未执行保存。')
        try:
            board.save()
            if not Path(self.project['board']).exists(): raise RuntimeError('保存后未找到工程文件。')
            return self.context()
        except Exception as exc: raise UncertainEditError('保存结果未确认，请检查工程文件。') from exc
