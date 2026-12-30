"""One real KiCad project manager and its native tools per conversation."""
import subprocess
import json
import threading
from pathlib import Path
from editor import Editor
from project_files import ensure_project_files
from win32_host import AttachedEditor, find_kicad_windows, is_enabled, is_window, window_title, read_menu, user32


class KiCadWorkspace(Editor):
    def __init__(self, root, project):
        super().__init__(root, project)
        self.views = {}
        self.selected = None
        self.visible = False
        self.context_lock = threading.RLock()
        from design_sync import DesignSync
        self.sync = DesignSync(self)

    def launch(self):
        if self.process and self.process.poll() is None:
            return
        project_file = ensure_project_files(self.project['board'])
        self.log = open(self.work / 'editor.log', 'a', encoding='utf-8')
        self.process = subprocess.Popen([str(self.runtime / 'bin/kicad.exe'), str(project_file)],
                                        env=self.environment(), stdout=self.log, stderr=self.log)

    def discover(self, parent):
        changed = False
        for hwnd in list(self.views):
            if not is_window(hwnd):
                del self.views[hwnd]
                changed = True
            elif self.visible and hwnd != self.selected and user32.IsWindowVisible(hwnd):
                self.select(hwnd)
                changed = True
        for found in find_kicad_windows(self.process.pid, self.runtime / 'bin'):
            if found['hwnd'] in self.views:
                continue
            if found['role'] in ('manager', 'schematic', 'pcb') and not user32.GetMenu(found['hwnd']):
                # KiCad exposes the HWND before building its menu. GetMenu is
                # undefined after SetParent, so wait until the frame is ready.
                continue
            if found['role'] in ('manager', 'schematic', 'pcb') and Path(self.project['board']).stem not in window_title(found['hwnd']):
                # Wait for the document load, which can rebuild the initial
                # wx menu. Attaching the initial untitled frame caches a dead HMENU.
                continue
            commands = {}
            if found['role'] == 'schematic':
                from native_sync import leaves
                import re
                entries = list(leaves(read_menu(found['hwnd'])))
                for action in ('save', 'revert'):
                    matches = [e for e in entries if (re.search(r'\tCtrl\+S$', e['text'], re.I) if action == 'save'
                               else e['text'].replace('&', '').split('\t')[0] in ('放弃变更', 'Revert'))]
                    if len(matches) == 1:commands[action] = matches[0]['id']
                if len(commands) != 2:continue
            attachment = AttachedEditor(found['hwnd'], parent)
            for action, command in commands.items():self.sync.native.commands[(found['hwnd'], action)] = command
            self.views[found['hwnd']] = {**found, 'attachment': attachment}
            # A new native tool opened by KiCad becomes the foreground workspace.
            self.select(found['hwnd'])
            changed = True
        if self.selected not in self.views:
            self.selected = next(iter(self.views), None)
            if self.selected:
                self.select(self.selected)
            else:
                self.attachment = None
        if changed:
            self.publish_mcp_context()
        return changed

    def publish_mcp_context(self):
        with self.context_lock:
            target = self.work / 'mcp-context.json'
            temporary = target.with_suffix('.tmp')
            temporary.write_text(json.dumps({
                'project': str(Path(self.project['board']).resolve().parent),
                'views': [{key: view[key] for key in ('hwnd', 'pid', 'role')} for view in list(self.views.values())],
                'sync': self.sync.context(),
            }), encoding='utf-8')
            temporary.replace(target)

    def select(self, hwnd):
        if hwnd not in self.views:
            return
        self.selected = hwnd
        for key, view in self.views.items():
            view['attachment'].show(self.visible and key == hwnd)
        self.attachment = self.views[hwnd]['attachment']

    def show(self, visible):
        self.visible = visible
        if self.selected:
            self.select(self.selected)

    def labels(self):
        return [(hwnd, view['label']) for hwnd, view in self.views.items()]

    def has_pcb(self):
        return any(view['role'] == 'pcb' for view in self.views.values())

    def modal_open(self):
        return any(not is_enabled(hwnd) for hwnd in self.views if is_window(hwnd))

    def manager(self):
        return next((view for view in self.views.values() if view['role'] == 'manager'), None)

    def close(self):
        manager = self.manager()
        if manager:
            # KiCad itself handles unsaved schematic/PCB/library prompts and cancellation.
            manager['attachment'].close()

    def detach(self):
        self.sync.close()
        for view in self.views.values():
            view['attachment'].detach()

    def active_title(self):
        return window_title(self.selected) if self.selected else ''

    def menu_entries(self, refresh=False):
        return read_menu(self.selected, self.attachment.menu, refresh) if self.attachment else []
