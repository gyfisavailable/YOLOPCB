"""YOLOPCB Windows integration prototype: WebView conversation + live KiCad."""
import ctypes
import json
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# KiCad's Windows interpreter ignores PYTHONPATH and adds the user's KiCad packages.
sys.path[:0] = [str(ROOT/'runtime/python-deps'), str(ROOT/'runtime/kicad-mcp-deps')]
(ROOT/'evidence').mkdir(exist_ok=True)
logging.basicConfig(filename=ROOT/'evidence/workbench.log', level=logging.INFO,format='%(asctime)s %(levelname)s %(message)s',encoding='utf-8')
sys.excepthook=lambda kind,value,tb: logging.error('Unhandled error',exc_info=(kind,value,tb))
try:
    ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
except Exception:
    pass

import wx
import wx.html2
from store import Store
from kicad_workspace import KiCadWorkspace
from agent_runtime import AgentRuntime
from pcb_tools import PcbTools, LABELS
from win32_host import activate_workbench, menu_command, is_window, user32
from native_sync import open_project_editor
from project_processes import stop_project_tools, stop_tree
import psutil
from ui_server import create_ui_server


class Workbench(wx.Frame):
    def __init__(self):
        super().__init__(None,title='YOLOPCB',size=(1540,960))
        self.SetSize(self.FromDIP(wx.Size(1600,920)))
        self.SetMinSize(self.FromDIP(wx.Size(1100,650)))
        self.SetBackgroundColour('#ffffff')
        self.store=Store(ROOT/'workspace')
        self.store.recover_runs()
        self.agent=AgentRuntime(ROOT)
        self.agent_running=False
        self.agent_model=False
        self.agent_info=None
        self.model_catalog=None
        self.pool=ThreadPoolExecutor(max_workers=1,thread_name_prefix='kicad-operations')
        self.active=self.store.get('active')
        self.editors={}
        self.busy=False
        self.deleting=None
        self.connected=False
        self.status='正在初始化'
        self.selection=[]
        self.ready=False
        self.closing=False
        self.close_queue=None
        self.close_started=None
        self.menu_commands={}
        self.view_ids=[]
        self.pending_open=None
        self.launch_at=0
        self.last_probe=0
        self.probing=False
        self.server=create_ui_server(ROOT/'dist')
        threading.Thread(target=self.server.serve_forever,daemon=True).start()
        self.ui_url=f'http://127.0.0.1:{self.server.server_port}/'
        logging.info('UI server started: %s',self.ui_url)
        self.splitter=wx.SplitterWindow(self,style=wx.SP_LIVE_UPDATE|wx.SP_3D)
        self.splitter.SetMinimumPaneSize(340)
        self.web=wx.html2.WebView.New(self.splitter,backend=wx.html2.WebViewBackendEdge)
        self.web.EnableContextMenu(False)
        self.web.AddScriptMessageHandler('workbench')
        self.web.Bind(wx.html2.EVT_WEBVIEW_SCRIPT_MESSAGE_RECEIVED,self.on_message)
        self.web.Bind(wx.html2.EVT_WEBVIEW_LOADED,self.on_loaded)
        self.web.Bind(wx.html2.EVT_WEBVIEW_ERROR,self.on_web_error)
        self.web.Bind(wx.html2.EVT_WEBVIEW_NEWWINDOW,lambda event:event.Veto())
        self.web.Bind(wx.html2.EVT_WEBVIEW_NAVIGATING,self.on_navigation)
        right=wx.Panel(self.splitter)
        right.SetBackgroundColour('#ffffff')
        layout=wx.BoxSizer(wx.VERTICAL)
        toolbar=wx.Panel(right)
        toolbar.SetBackgroundColour('#f7f8f5')
        bar=wx.BoxSizer(wx.HORIZONTAL)
        self.title=wx.StaticText(toolbar,label='KiCad 工程')
        self.title.SetFont(wx.Font(10,wx.FONTFAMILY_SWISS,wx.FONTSTYLE_NORMAL,wx.FONTWEIGHT_BOLD))
        bar.Add(self.title,1,wx.ALIGN_CENTER_VERTICAL|wx.LEFT,16)
        self.view_picker=wx.Choice(toolbar,choices=['正在启动 KiCad…'])
        self.view_picker.SetMinSize(self.FromDIP(wx.Size(155,-1)))
        self.view_picker.Bind(wx.EVT_CHOICE,self.on_view)
        bar.Add(self.view_picker,0,wx.ALIGN_CENTER_VERTICAL|wx.LEFT|wx.RIGHT,10)
        self.connection=wx.StaticText(toolbar,label='未连接')
        self.sync_recovery=wx.Button(toolbar,label='恢复同步')
        self.sync_recovery.Hide()
        self.sync_recovery.Bind(wx.EVT_BUTTON,self.on_sync_recovery)
        bar.Add(self.sync_recovery,0,wx.ALIGN_CENTER_VERTICAL|wx.RIGHT,8)
        self.connection.SetForegroundColour('#60675f')
        bar.Add(self.connection,0,wx.ALIGN_CENTER_VERTICAL|wx.RIGHT,16)
        toolbar.SetSizer(bar)
        layout.Add(toolbar,0,wx.EXPAND|wx.TOP|wx.BOTTOM,12)
        self.native=wx.Panel(right)
        self.native.SetBackgroundColour(wx.SystemSettings.GetColour(wx.SYS_COLOUR_WINDOW))
        self.empty=wx.StaticText(self.native,label='正在打开工程…',pos=(35,40))
        self.empty.SetForegroundColour(wx.SystemSettings.GetColour(wx.SYS_COLOUR_WINDOWTEXT))
        layout.Add(self.native,1,wx.EXPAND)
        right.SetSizer(layout)
        self.splitter.SplitVertically(self.web,right,self.FromDIP(570))
        self.splitter.SetSashGravity(0)
        outer=wx.BoxSizer(wx.VERTICAL);outer.Add(self.splitter,1,wx.EXPAND);self.SetSizer(outer)
        self.native.Bind(wx.EVT_SIZE,self.on_native_size)
        self.Bind(wx.EVT_CLOSE,self.on_close)
        self.Bind(wx.EVT_MENU,self.on_native_menu)
        self.Bind(wx.EVT_MENU_OPEN,self.on_native_menu_open)
        self.timer=wx.Timer(self)
        self.Bind(wx.EVT_TIMER,self.tick,self.timer)
        self.timer.Start(400)
        self.web.LoadURL(self.ui_url)
        self.Centre()

    def on_navigation(self,event):
        url=event.GetURL()
        if not url.startswith(self.ui_url) and url!='about:blank':
            event.Veto()
            if url.startswith(('https://','http://')):wx.LaunchDefaultBrowser(url)

    def state(self):
        return {'projects':self.store.projects(),'active':self.active,'messages':self.store.messages(self.active) if self.active else [],
                'busy':self.busy or self.deleting is not None or self.close_queue is not None,'status':self.status,'connected':self.connected,'settings':self.store.model_settings(),'selection':self.selection,
                'agentRunning':self.agent_running,'canSteer':self.agent_running and self.agent_model and not self.agent.cancelled.is_set(),
                'tools':self.store.tool_history(self.active) if self.active else [],'agentInfo':self.agent_info,'modelCatalog':self.model_catalog}

    def emit(self,message):
        if self.ready and not self.closing:
            # WebView2 cannot run synchronous JS from its message callbacks.
            self.web.RunScriptAsync('window.__receive && window.__receive('+json.dumps(message,ensure_ascii=False)+')')

    def publish(self):
        self.emit({'type':'state','state':self.state()})

    def on_loaded(self,event):
        logging.info('UI loaded: %s',event.GetURL())
        self.ready=True
        self.publish()

    def on_web_error(self,event):
        logging.error('UI load failed: %s (%s)',event.GetURL(),event.GetString())

    def on_message(self,event):
        try:
            request=json.loads(event.GetString())
            request_id=request['id']; action=request['action']; payload=request.get('payload') or {}
            if self.close_queue is not None and action not in ('bootstrap','delete_project'):
                raise RuntimeError('正在等待 KiCad 关闭，请先处理原生对话框。')
            if self.deleting and action not in ('bootstrap','stop','steer'):
                raise RuntimeError('正在删除工程。')
            if action=='bootstrap':
                self.emit({'id':request_id,'result':self.state()})
                if not self.editors and not self.busy and not self.deleting: self.initialize()
            elif action=='folder':
                if self.active: os.startfile(str(Path(self.store.project(self.active)['board']).parent))
                self.emit({'id':request_id,'result':True})
            elif action=='artifacts':
                folder=Path(self.store.project(self.active)['board']).parent/'artifacts'
                folder.mkdir(exist_ok=True)
                os.startfile(str(folder));self.emit({'id':request_id,'result':True})
            elif action=='settings':
                if self.busy: raise RuntimeError('请等待当前任务完成后修改设置。')
                result=self.store.set_model(payload['settings']);self.model_catalog=None;self.publish();self.emit({'id':request_id,'result':result})
            elif action=='model_catalog':
                if self.busy: raise RuntimeError('请等待当前任务完成后加载模型。')
                self.submit(request_id,'正在加载模型列表',self.describe_models,self.on_model_catalog)
            elif action=='agent_info':
                if self.busy: raise RuntimeError('请等待当前任务完成后刷新能力列表。')
                if not self.active:raise RuntimeError('请先新建工程，再查看工程扩展。')
                self.submit(request_id,'正在加载扩展',lambda:self.describe_agent(bool(payload.get('reload'))),self.on_agent_info)
            elif action in ('agent_folder','skills_folder'):
                folder=self.store.root/'pi' if action=='agent_folder' else Path(self.store.project(self.active)['board']).parent/'.pi/skills'
                folder.mkdir(parents=True,exist_ok=True)
                os.startfile(str(folder))
                self.emit({'id':request_id,'result':True})
            elif action=='open':
                if self.busy: raise RuntimeError('请等待当前任务完成后切换工程。')
                self.open_project(payload['projectId']);self.emit({'id':request_id,'result':True})
            elif action=='create':
                if self.busy: raise RuntimeError('正在处理其他任务。')
                self.submit(request_id,'正在创建工程',lambda:self.create_project(payload.get('name','新工程')),lambda project:self.open_project(project['id']))
            elif action=='delete_project':
                self.close_queue=self.close_started=None
                self.delete_project(request_id,payload['projectId'])
            elif action=='stop':
                if not self.agent_running: raise RuntimeError('当前没有正在执行的 Agent 任务。')
                self.agent.abort();self.status='正在停止；已提交的修改会保留';self.publish()
                self.emit({'id':request_id,'result':True})
            elif action=='steer':
                if not self.agent_running or not self.agent_model: raise RuntimeError('当前没有可追加要求的模型任务。')
                if payload.get('projectId')!=self.active: raise RuntimeError('工程已切换。')
                text=str(payload.get('text','')).strip()
                if not text or len(text)>12000: raise ValueError('请输入 1–12000 字的需求。')
                self.agent.steer(text,bool(payload.get('queued')))
                self.emit({'id':request_id,'result':True})
            elif action in ('message','selection'):
                if self.busy: raise RuntimeError('正在处理上一条指令。')
                project_id=payload.get('projectId') or self.active
                if project_id!=self.active: raise RuntimeError('会话已切换，请重新发送指令。')
                if not self.connected and (action=='selection' or not self.store.model_settings()['enabled']):
                    raise RuntimeError('请等待编辑器连接。')
                editor=self.editors[project_id]
                if action=='selection':
                    self.submit(request_id,'正在读取选区',editor.context,self.on_selection)
                else:
                    text=str(payload.get('text','')).strip()
                    if not text or len(text)>12000: raise ValueError('请输入 1–12000 字的需求。')
                    self.store.add_message(project_id,'user',text)
                    settings=self.store.model_settings(secrets=True)
                    self.agent.reset_cancellation();self.agent_running=True;self.agent_model=bool(settings.get('enabled'))
                    self.submit(None,'正在启动 Agent',lambda:self.run_request(editor,text,settings),self.on_result)
                    self.emit({'id':request_id,'result':True})
            else: raise ValueError('未知工作台操作。')
        except Exception as exc:
            logging.exception('Bridge request failed')
            self.emit({'id':request.get('id') if isinstance(locals().get('request'),dict) else 0,'error':str(exc)})

    def submit(self,request_id,status,work,done=None):
        self.busy=True;self.status=status;self.publish()
        future=self.pool.submit(work)
        def finish(f):
            def update():
                was_agent=self.agent_running
                self.busy=False
                if self.agent_running:
                    self.agent_running=False
                    self.emit({'type':'agent_event','event':{'type':'idle'}})
                try:
                    result=f.result()
                    self.status='KiCad 已连接' if self.connected else '等待编辑器'
                    if done: done(result)
                    if request_id:self.emit({'id':request_id,'result':True})
                except Exception as exc:
                    logging.exception('Operation failed')
                    self.status='操作未完成：'+str(exc)
                    if request_id:self.emit({'id':request_id,'error':str(exc)})
                    elif self.active and not was_agent:self.store.add_message(self.active,'assistant',str(exc))
                self.publish()
            wx.CallAfter(update)
        future.add_done_callback(finish)

    def create_project(self,name):
        project=self.store.new_project(name)
        env=os.environ.copy()
        result=subprocess.run([str(ROOT/'runtime/kicad/bin/python.exe'),str(ROOT/'scripts/create_project.py'),project['board']],env=env,capture_output=True,text=True,encoding='utf-8',timeout=45,creationflags=subprocess.CREATE_NO_WINDOW)
        if result.returncode:
            logging.error('Board generation failed: %s',result.stderr)
            raise RuntimeError('创建 KiCad 工程失败，详细信息已保存到 workbench.log。')
        self.store.add_project(project)
        return project

    def initialize(self):
        def prepare():
            if not self.store.projects() and self.store.get('active','first_launch')=='first_launch':
                self.create_project('未命名工程')
            return self.store.projects()
        def ready(projects):
            ids=[x['id'] for x in projects]
            if ids:self.open_project(self.active if self.active in ids else ids[0])
            else:self.show_empty_workspace()
        self.submit(None,'正在准备 KiCad 工程',prepare,ready)

    def show_empty_workspace(self):
        self.active=None
        self.pending_open=None
        self.connected=False
        self.selection=[]
        self.agent_info=None
        self.model_catalog=None
        self.title.SetLabel('KiCad 工程')
        self.connection.SetLabel('')
        self.status='请新建工程'
        self.empty.SetLabel(self.status)
        self.empty.Show()
        self.update_views()

    def delete_project(self, request_id, project_id):
        project=self.store.project_for_deletion(project_id)
        editor=self.editors.get(project_id)
        self.deleting=project_id
        self.status='正在删除工程'
        if editor:editor.sync.discarding=True
        interrupt=self.active==project_id and (self.agent_running or (self.busy and bool(self.agent.run_id)))
        if interrupt:self.agent.cancelled.set()
        self.publish()

        def finished(error=None, warning=None):
            self.deleting=None
            remaining=self.store.projects()
            exists=any(p['id']==project_id for p in remaining)
            if self.active==project_id and project_id not in self.editors:
                if exists:self.open_project(project_id)
                elif remaining:self.open_project(remaining[0]['id'])
                else:self.show_empty_workspace()
            if error:
                if editor:editor.sync.discarding=False
                self.status='删除未完成：'+str(error)
                self.emit({'id':request_id,'error':self.status})
            else:
                if self.active!=project_id and self.status=='正在删除工程':
                    self.status='工程已删除'
                if warning:self.status=warning
                self.emit({'id':request_id,'result':True})
            self.publish()

        def remove():
            try:
                stop_project_tools(ROOT,project['board'])
                try:self.agent.forget_project(project_id)
                except (RuntimeError, OSError):
                    if self.busy:raise
                    self.agent.close()
                if editor:editor.sync.executor.shutdown(wait=True, cancel_futures=True)
                warning=self.store.delete_project(project_id)
            except Exception as exc:
                logging.exception('Project deletion failed')
                wx.CallAfter(finished,exc)
            else:wx.CallAfter(finished,None,warning)

        def drain():
            nonlocal editor
            # Let earlier UI callbacks and database writes for this project finish.
            # A run on another project can continue on the operation thread.
            if self.busy and (self.active==project_id or not self.agent_running):
                wx.CallLater(100,drain)
                return
            editor=self.editors.pop(project_id,None)
            if editor:
                editor.sync.discarding=True
                editor.detach()
                if hasattr(editor,'log'):editor.log.close()
            threading.Thread(target=remove,daemon=True).start()

        def interrupt_run(process):
            try:
                if process and process.poll() is None:
                    stop_tree(psutil.Process(process.pid))
                stop_project_tools(ROOT,project['board'])
            except psutil.NoSuchProcess:
                pass
            except Exception as exc:
                wx.CallAfter(finished,exc)
                return
            wx.CallAfter(drain)

        if interrupt:
            threading.Thread(target=interrupt_run,args=(self.agent.process,),daemon=True).start()
        else:drain()

    def open_project(self,project_id):
        project=self.store.project(project_id)
        if self.active in self.editors:
            if self.editors[self.active].sync.locked:
                raise RuntimeError('当前工程正在同步，请完成或恢复同步后再切换工程。')
            if self.editors[self.active].modal_open():
                raise RuntimeError('请先完成当前 KiCad 对话框，再切换工程。')
            self.editors[self.active].show(False)
        self.active=project_id;self.store.put('active',project_id);self.selection=[];self.connected=False
        self.agent_info=None
        self.model_catalog=None
        self.title.SetLabel(project['name'])
        editor=self.editors.get(project_id)
        if not editor or (editor.process and editor.process.poll() is not None):
            editor=KiCadWorkspace(ROOT,project);self.editors[project_id]=editor
            editor.sync.on_state=lambda: wx.CallAfter(self.on_design_sync, editor)
        editor.visible=True
        if editor.attachment:
            editor.show(True);self.empty.Hide()
        else:
            self.empty.Show();self.empty.SetLabel('正在打开工程…');editor.launch()
        self.pending_open=project_id;self.launch_at=time.monotonic();self.last_probe=0
        self.status='正在打开 KiCad 工程';self.update_views();self.publish()

    def update_views(self):
        workspace=self.editors.get(self.active)
        entries=workspace.labels() if workspace else []
        self.view_ids=[hwnd for hwnd,_ in entries]
        self.view_picker.Set([label for _,label in entries])
        if workspace and workspace.selected in self.view_ids:
            self.view_picker.SetSelection(self.view_ids.index(workspace.selected))
        self.install_native_menu()

    def on_view(self,event):
        workspace=self.editors.get(self.active)
        if not workspace or workspace.modal_open() or workspace.sync.locked:return
        index=self.view_picker.GetSelection()
        if 0<=index<len(self.view_ids):
            workspace.select(self.view_ids[index]);self.install_native_menu()

    def show_editor(self, editor, role, cancelled):
        label = {'schematic': '原理图编辑器', 'pcb': 'PCB 编辑器'}[role]
        run = editor.sync.run
        shown = Future()
        deadline = time.monotonic() + 60
        requested = False

        def present():
            nonlocal requested
            if shown.done():return
            try:
                if cancelled.is_set() or not run or editor.sync.run != run:
                    raise RuntimeError('任务已停止。')
                if self.closing or self.close_queue is not None or self.editors.get(self.active) is not editor:
                    raise RuntimeError('当前工程已切换或正在关闭。')
                if editor.process.poll() is not None:
                    raise RuntimeError('KiCad 已关闭，请重新打开工程。')
                if time.monotonic() >= deadline:
                    raise RuntimeError(f'{label}尚未就绪，请检查 KiCad 启动窗口或对话框后继续。')
                views = editor.sync.native.views()
                if not editor.modal_open():
                    if role in views:
                        hwnd = views[role]['hwnd']
                        if editor.selected != hwnd or not user32.IsWindowVisible(hwnd):
                            editor.select(hwnd)
                            self.update_views()
                        if user32.IsWindowVisible(hwnd):
                            editor.sync.native.lock()
                            self.empty.Hide()
                            shown.set_result({'role': role})
                            return
                    elif 'manager' in views and not requested:
                        open_project_editor(views['manager'], role)
                        requested = True
                wx.CallLater(100, present)
            except Exception as exc:
                shown.set_exception(exc)

        wx.CallAfter(present)
        try:
            return shown.result(timeout=70)
        except TimeoutError:
            raise RuntimeError(f'工作台未能显示{label}，请检查右栏后继续。') from None

    def install_native_menu(self):
        workspace=self.editors.get(self.active)
        self.menu_commands={}
        bar=wx.MenuBar()
        def populate(menu,entries):
            for entry in entries:
                if entry['separator']:menu.AppendSeparator();continue
                if entry['children'] is not None:
                    sub=wx.Menu();populate(sub,entry['children']);menu.AppendSubMenu(sub,entry['text']);continue
                item_id=wx.NewIdRef()
                item=menu.Append(item_id,entry['text'] or '—',kind=wx.ITEM_CHECK if entry['checked'] else wx.ITEM_NORMAL)
                item.Enable(entry['enabled'])
                if entry['checked']:item.Check(True)
                self.menu_commands[int(item_id)]=(workspace.selected,entry['id'],item)
        if workspace and workspace.selected:
            for entry in workspace.menu_entries():
                if entry['children'] is not None:
                    menu=wx.Menu();populate(menu,entry['children']);bar.Append(menu,entry['text'])
        old=self.GetMenuBar()
        self.SetMenuBar(bar)
        if old:old.Destroy()

    def on_native_menu(self,event):
        workspace=self.editors.get(self.active)
        if workspace and workspace.sync.locked:return
        command=self.menu_commands.get(event.GetId())
        if command:menu_command(command[0],command[1])
        else:event.Skip()

    def on_native_menu_open(self,event):
        workspace=self.editors.get(self.active)
        if workspace and workspace.sync.locked:return
        if workspace and workspace.selected:
            def flatten(entries):
                for entry in entries:
                    yield entry
                    if entry['children']:yield from flatten(entry['children'])
            states={entry['id']:entry for entry in flatten(workspace.menu_entries(refresh=True))}
            for _,native_id,item in self.menu_commands.values():
                state=states.get(native_id)
                if state:
                    item.Enable(state['enabled'])
                    if item.IsCheckable():item.Check(state['checked'])
        event.Skip()

    def tick(self,event):
        for key,workspace in list(self.editors.items()):
            if key!=self.deleting:workspace.sync.pump()
        if self.closing or not self.active or self.active==self.deleting:return
        editor=self.editors.get(self.active)
        if not editor:return
        if self.close_queue is not None:
            self.tick_close();return
        if editor.process and editor.process.poll() is not None:
            if editor.views:
                editor.detach();editor.views.clear();editor.selected=None;editor.attachment=None
                self.connected=False;self.status='KiCad 已关闭，点击工程重新打开';self.update_views();self.publish()
            return
        try:
            if editor.discover(self.native.GetHandle()):
                logging.info('KiCad views project=%s views=%s selected=%s',self.active,editor.labels(),editor.selected)
                self.update_views()
                if editor.views:
                    self.empty.Hide();self.status='KiCad 工程已打开'
                self.publish()
            self.view_picker.Enable(not editor.modal_open() and not editor.sync.locked)
        except Exception as exc:
            logging.exception('KiCad window attachment failed')
            self.status='窗口接入失败：'+str(exc);self.publish();return
        if not editor.has_pcb():
            if self.connected:self.connected=False;editor.api=None;self.publish()
            self.connection.SetLabel('工程已打开')
            return
        if not self.connected and not self.probing and not self.busy and not editor.modal_open() and time.monotonic()-self.last_probe>3:
            self.probing=True;self.last_probe=time.monotonic();project_id=self.active
            future=self.pool.submit(editor.context)
            def callback(f):
                def update():
                    self.probing=False
                    if self.active!=project_id:return
                    try:
                        context=f.result();self.connected=True;self.status='KiCad 已连接';self.pending_open=None
                        self.connection.SetLabel('已连接')
                        logging.info('Connected project=%s components=%s',project_id,len(context['components']))
                    except Exception as exc:
                        if time.monotonic()-self.launch_at>15:
                            self.status='请先完成 KiCad 启动对话框';logging.info('IPC pending: %s',exc)
                    self.publish()
                wx.CallAfter(update)
            future.add_done_callback(callback)

    def on_native_size(self,event):
        if self.active in self.editors and self.editors[self.active].attachment:
            self.editors[self.active].attachment.resize()
        event.Skip()

    def on_selection(self,context):
        self.selection=[x['ref'] for x in context['selection']]
        text='已读取选区：'+('、'.join(self.selection) if self.selection else '当前没有选中的封装。请先在右侧点击一个封装。')
        self.store.add_message(self.active,'assistant',text)

    def run_request(self,editor,text,settings):
        project=editor.project['id']
        run_id=self.store.start_run(project)
        tools=PcbTools(editor,self.store,run_id,lambda:wx.CallAfter(self.publish))
        def redact(value):
            serialized=json.dumps(value,ensure_ascii=False)
            for key in set([settings.get('apiKey',''),settings.get('tavilyKey',''),*settings.get('keys',{}).values()]):
                if key: serialized=serialized.replace(key,'[已隐藏密钥]')
            return json.loads(serialized)
        def on_event(event):
            event=redact(event)
            if event['type']=='assistant_message':
                self.store.add_message(project,'assistant',event['text'])
                wx.CallAfter(self.publish)
            elif event['type']=='control_ack':
                self.store.add_message(project,'user',event['text'])
                wx.CallAfter(self.publish)
            elif event['type']=='notification':
                self.store.add_message(project,'assistant',event['text'])
                wx.CallAfter(self.publish)
            elif event['type']=='tool_execution_start' and event['toolName'] not in LABELS:
                self.store.start_tool(run_id,project,event['toolCallId'],event['toolName'],event['args'])
                wx.CallAfter(self.publish)
            elif event['type']=='tool_execution_end' and event['toolName'] not in LABELS:
                self.store.finish_tool(run_id+':'+event['toolCallId'],'failed' if event.get('isError') else 'completed',event['result'])
                wx.CallAfter(self.publish)
            def update():
                if event['type']=='turn_start': self.status='正在处理…'
                elif event['type']=='tool_execution_start': self.status=LABELS.get(event['toolName'],'正在执行工具')
                self.emit({'type':'agent_event','event':event})
            wx.CallAfter(update)
        def dispatch(event,cancelled):
            if event['name']=='ui_dialog':return self.sdk_dialog(event['args'],cancelled)
            return tools.dispatch(redact(event),cancelled)
        sync_started=False
        try:
            editor.sync.start_run(run_id,self.agent.cancelled)
            sync_started=True
            if settings.get('enabled'):
                result=self.agent.run(run_id,project,text,settings,self.store.transcript(project),dispatch,on_event,
                    cwd=Path(editor.project['board']).parent,workspace=self.store.root,
                    show_editor=(lambda role, cancel: self.show_editor(editor, role, cancel)) if editor.process else None)
                result=redact(result)
                notice=result.get('notice')
                if result.get('pending'): notice=(notice or '')+'\n尚未执行的补充要求：'+'；'.join(str(x) for x in result['pending'])
                editor.sync.finish_run();sync_started=False
                if notice:self.store.add_message(project,'assistant',notice)
                self.store.finish_run(run_id,result['status'],notice)
            else:
                if editor.process:self.show_editor(editor, 'pcb', self.agent.cancelled)
                self.run_local(text,tools)
                editor.sync.finish_run();sync_started=False
                self.store.finish_run(run_id,'completed')
            return {'projectId':project,'context':tools.context}
        except Exception as exc:
            notice=redact(str(exc))
            if sync_started:
                try:editor.sync.finish_run()
                except Exception as error:notice+='\n'+str(error)
            self.store.finish_run(run_id,'stopped' if self.agent.user_stopped and not self.agent.stop_reason else 'failed',notice)
            self.store.add_message(project,'assistant',notice)
            raise RuntimeError(notice) from None

    def on_design_sync(self,editor):
        if self.editors.get(editor.project['id']) is not editor or editor.sync.discarding:return
        editor.publish_mcp_context()
        if self.active!=editor.project['id']:return
        if editor.sync.locked:
            self.web.SetFocus()
            self.connection.SetLabel('Agent 操作中' if not editor.sync.fault else '同步未确认')
        else:
            self.connection.SetLabel('已连接' if self.connected else '工程已打开')
        if editor.sync.fault and editor.sync.cancelled and editor.sync.cancelled.is_set() and self.agent_running:
            self.agent.abort(reason=editor.sync.fault)
        self.view_picker.Enable(not editor.sync.locked)
        self.sync_recovery.Show(bool(editor.sync.fault))
        self.sync_recovery.GetParent().Layout()
        self.publish()

    def on_sync_recovery(self,event):
        editor=self.editors.get(self.active)
        if not editor or not editor.sync.fault or self.busy:return
        def recover():
            self.agent.close()
            deadline=time.monotonic()+10
            while editor.sync.batch and time.monotonic()<deadline:
                import psutil
                if not psutil.pid_exists(editor.sync.batch.get('pid',0)):break
                time.sleep(.1)
            editor.sync.recover()
        self.submit(None,'正在恢复同步',recover)

    def describe_agent(self,reload=False):
        project=self.store.project(self.active)
        notices=[]
        self.agent.reset_cancellation()
        result=self.agent.run(uuid.uuid4().hex,project['id'],'',self.store.model_settings(secrets=True),
            self.store.transcript(project['id']),lambda event,cancelled:self.sdk_dialog(event['args'],cancelled),
            lambda event:notices.append(event.get('text','')) if event['type']=='notification' else None,
            cwd=Path(project['board']).parent,workspace=self.store.root,inspect=True,reload=reload)
        if result['status']!='completed':raise RuntimeError(result.get('notice','助手启动失败。'))
        info=result['info'];info['notifications']=notices
        return info

    def on_agent_info(self,info):
        self.agent_info=info
        self.model_catalog=info

    def describe_models(self):
        directory=Path(self.store.project(self.active)['board']).parent if self.active else self.store.root
        self.agent.reset_cancellation()
        result=self.agent.run(uuid.uuid4().hex,self.active or 'catalog','',self.store.model_settings(secrets=True),[],
            lambda *_:None,lambda _:None,cwd=directory,workspace=self.store.root,catalog=True)
        if result['status']!='completed':raise RuntimeError(result.get('notice','模型列表加载失败。'))
        return result['info']

    def on_model_catalog(self,info):
        self.model_catalog=info

    def sdk_dialog(self,args,cancelled):
        done=threading.Event();response={};dialog_ref=[]
        def show():
            if cancelled.is_set():done.set();return
            kind=args.get('kind');title=str(args.get('title','YOLOPCB'))
            if kind=='select':dialog=wx.SingleChoiceDialog(self,'请选择',title,[str(x) for x in args.get('options',[])])
            elif kind=='confirm':dialog=wx.MessageDialog(self,str(args.get('message','')),title,wx.YES_NO|wx.NO_DEFAULT)
            elif kind=='input':dialog=wx.TextEntryDialog(self,str(args.get('placeholder','')),title)
            else:response['error']='暂不支持此对话框。';done.set();return
            dialog_ref.append(dialog)
            try:
                code=dialog.ShowModal()
                response['value']=code==wx.ID_YES if kind=='confirm' else (dialog.GetStringSelection() if kind=='select' else dialog.GetValue()) if code==wx.ID_OK else None
            finally:dialog.Destroy();done.set()
        wx.CallAfter(show)
        while not done.wait(.2):
            if cancelled.is_set() and dialog_ref:wx.CallAfter(lambda:dialog_ref[0].EndModal(wx.ID_CANCEL) if not done.is_set() else None)
        if response.get('error'):raise RuntimeError(response['error'])
        return response.get('value')

    def run_local(self,text,tools):
        def call(name,args,call_id):
            return tools.dispatch({'name':name,'args':args,'toolCallId':call_id},self.agent.cancelled)
        context=call('read_board',{},'local-read')['context']
        process=subprocess.run([shutil.which('node') or 'node',str(ROOT/'agent/local-worker.mjs')],
            input=json.dumps({'text':text,'context':context},ensure_ascii=False),capture_output=True,text=True,encoding='utf-8',timeout=10,creationflags=subprocess.CREATE_NO_WINDOW)
        result=json.loads(process.stdout)
        if result.get('error'):raise RuntimeError(result['error'])
        plan=result['plan'];action=plan['action']
        if action in ('move','undo','save'):
            name={'move':'move_components','undo':'undo_last_move','save':'save_board'}[action]
            args={k:v for k,v in plan.items() if k!='action'}
            args['expectedRevision']=context['revision']
            context=call(name,args,'local-edit')['context']
            reply={'move':'已移动指定封装，并从 KiCad 回读确认。尚未保存。','undo':'已撤销最近一次 Agent 移动并回读确认。','save':'已保存当前电路板。'}[action]
        elif action=='selection':reply='当前选中：'+('、'.join(x['ref'] for x in context['selection']) or '没有选中的封装。')
        elif action=='inspect':reply=f"当前工程有 {len(context['components'])} 个封装：\n\n"+'\n'.join(f"{x['ref']}   ({x['x']:.2f}, {x['y']:.2f}) mm"+(' · 已锁定' if x['locked'] else '') for x in context['components'])
        else:reply=plan.get('text','')
        self.store.add_message(tools.project,'assistant',reply)

    def on_result(self,result):
        if result['projectId']==self.active and result['context']:self.selection=[x['ref'] for x in result['context']['selection']]

    def on_close(self,event):
        if self.closing:event.Skip();return
        event.Veto()
        if self.close_queue is not None or self.deleting:return
        if any(editor.sync.fault for editor in self.editors.values()):
            self.status='请先恢复同步，再关闭工作台';self.publish();return
        if self.busy:
            self.status='任务执行中，请完成后再关闭';self.publish();return
        self.close_queue=list(self.editors)
        self.close_started=None
        self.status='正在关闭 KiCad；请处理原生保存提示';self.publish()
        self.tick_close()

    def tick_close(self):
        while self.close_queue:
            project_id=self.close_queue[0]
            workspace=self.editors[project_id]
            if not workspace.process or workspace.process.poll() is not None:
                self.close_queue.pop(0);self.close_started=None;continue
            if self.close_started is None:
                if self.active!=project_id:
                    if self.active in self.editors:self.editors[self.active].show(False)
                    self.active=project_id
                workspace.show(True);self.update_views()
                if workspace.modal_open():
                    self.close_queue=None;self.status='请先完成 KiCad 对话框，再关闭工作台';self.publish();return
                if not workspace.manager():
                    self.close_queue=None;self.status='KiCad 尚在启动，请稍后关闭';self.publish();return
                workspace.close();self.close_started=time.monotonic()
            elif time.monotonic()-self.close_started>3 and not workspace.modal_open() and workspace.manager() and is_window(workspace.manager()['hwnd']):
                self.close_queue=None;self.status='KiCad 仍在运行，关闭已取消';self.publish()
            return
        self.closing=True;self.timer.Stop();self.agent.close()
        for workspace in self.editors.values():
            workspace.detach()
            if hasattr(workspace,'log'):workspace.log.close()
        self.server.shutdown();self.server.server_close();self.pool.shutdown(wait=False);self.Destroy()


if __name__=='__main__':
    app=wx.App(False)
    app.SetAppName('YOLOPCB Workbench')
    instance_name='YOLOPCB-'+str(ROOT).replace(':','').replace('\\','_')
    single=wx.SingleInstanceChecker(instance_name)
    if single.IsAnotherRunning():
        activate_workbench(instance_name)
    else:
        frame=Workbench()
        user32.SetPropW(frame.GetHandle(),instance_name,1)
        frame.Show()
        frame.Raise()
        app.MainLoop()
