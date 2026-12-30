"""Windows-only experimental native-window adapter. Never touches unowned PIDs."""
import ctypes
import re
from pathlib import Path
from ctypes import wintypes as W

user32 = ctypes.WinDLL('user32', use_last_error=True)
WNDENUM = ctypes.WINFUNCTYPE(W.BOOL, W.HWND, W.LPARAM)
user32.EnumWindows.argtypes = [WNDENUM, W.LPARAM]
user32.GetWindowThreadProcessId.argtypes = [W.HWND, ctypes.POINTER(W.DWORD)]
user32.GetWindowLongPtrW.argtypes = [W.HWND, ctypes.c_int]
user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
user32.SetWindowLongPtrW.argtypes = [W.HWND, ctypes.c_int, ctypes.c_ssize_t]
user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
user32.SetParent.argtypes = [W.HWND, W.HWND]
user32.SetParent.restype = W.HWND
user32.SetWindowPos.argtypes = [W.HWND, W.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, W.UINT]
user32.ShowWindow.argtypes = [W.HWND, ctypes.c_int]
user32.GetClientRect.argtypes = [W.HWND, ctypes.POINTER(W.RECT)]
user32.PostMessageW.argtypes = [W.HWND, W.UINT, W.WPARAM, W.LPARAM]
user32.IsWindow.argtypes = [W.HWND]
user32.GetWindowTextW.argtypes = [W.HWND, W.LPWSTR, ctypes.c_int]
user32.IsWindowVisible.argtypes = [W.HWND]
user32.IsWindowEnabled.argtypes = [W.HWND]
user32.GetMenu.argtypes = [W.HWND]
user32.GetMenu.restype = W.HMENU
user32.GetMenuItemCount.argtypes = [W.HMENU]
user32.GetSubMenu.argtypes = [W.HMENU, ctypes.c_int]
user32.GetSubMenu.restype = W.HMENU
user32.GetMenuStringW.argtypes = [W.HMENU, W.UINT, W.LPWSTR, ctypes.c_int, W.UINT]
user32.SetPropW.argtypes = [W.HWND, W.LPCWSTR, W.HANDLE]
user32.GetPropW.argtypes = [W.HWND, W.LPCWSTR]
user32.GetPropW.restype = W.HANDLE
user32.IsIconic.argtypes = [W.HWND]
user32.ShowWindowAsync.argtypes = [W.HWND, ctypes.c_int]
user32.GetLastActivePopup.argtypes = [W.HWND]
user32.GetLastActivePopup.restype = W.HWND
user32.SetForegroundWindow.argtypes = [W.HWND]
user32.GetMenuItemID.argtypes = [W.HMENU, ctypes.c_int]
user32.GetMenuItemID.restype = W.UINT
user32.GetMenuState.argtypes = [W.HMENU, W.UINT, W.UINT]
user32.GetMenuState.restype = W.UINT
user32.SendMessageTimeoutW.argtypes = [W.HWND, W.UINT, W.WPARAM, W.LPARAM, W.UINT, W.UINT, ctypes.POINTER(ctypes.c_size_t)]


def activate_workbench(marker):
    @WNDENUM
    def visit(hwnd, _):
        if not user32.GetPropW(hwnd, marker):
            return True
        user32.ShowWindowAsync(hwnd, 9 if user32.IsIconic(hwnd) else 5)
        popup = user32.GetLastActivePopup(hwnd)
        user32.SetForegroundWindow(popup if popup and user32.IsWindowVisible(popup) else hwnd)
        return False
    user32.EnumWindows(visit, 0)


def is_window(hwnd):
    return bool(hwnd and user32.IsWindow(hwnd))


def is_enabled(hwnd):
    return bool(user32.IsWindowEnabled(hwnd))


def window_title(hwnd):
    title = ctypes.create_unicode_buffer(1024)
    user32.GetWindowTextW(hwnd, title, len(title))
    return title.value


def classify_window(title):
    for role, label, terms in [
        ('schematic', '原理图', ('Schematic Editor', '原理图编辑器')),
        ('pcb', 'PCB', ('PCB Editor', 'PCB 编辑器', 'PCB编辑器')),
        ('symbol', '符号编辑器', ('Symbol Editor', '符号编辑器', '符号库编辑器')),
        ('footprint', '封装编辑器', ('Footprint Editor', '封装编辑器')),
        ('3d', '3D 查看器', ('3D Viewer', '3D 查看器', '3D查看器')),
        ('gerber', 'Gerber 查看器', ('Gerber Viewer', 'GerbView', 'Gerber 查看器', 'Gerber查看器', 'Gerber浏览器')),
        ('calculator', '计算工具', ('Calculator Tools', 'PCB Calculator', '计算工具')),
        ('drawing', '图纸编辑器', ('Drawing Sheet Editor', '图纸编辑器', '图框编辑器')),
        ('bitmap', '图片转换器', ('Image Converter', 'Bitmap Converter', '图片转换器', '图像转换器', '位图转换器')),
    ]:
        if any(term.casefold() in title.casefold() for term in terms):
            return role, label
    if re.search(r'(?:^|[—–-]\s*)KiCad(?:\s+\d[\w.]*)?\s*$', title):
        return 'manager', 'KiCad 工程'
    return None  # Keep wizards, file pickers, save prompts and other modal dialogs native.


class PROCESSENTRY32(ctypes.Structure):
    _fields_ = [('dwSize', W.DWORD), ('cntUsage', W.DWORD), ('th32ProcessID', W.DWORD),
                ('th32DefaultHeapID', ctypes.c_size_t), ('th32ModuleID', W.DWORD), ('cntThreads', W.DWORD),
                ('th32ParentProcessID', W.DWORD), ('pcPriClassBase', W.LONG), ('dwFlags', W.DWORD),
                ('szExeFile', W.WCHAR * 260)]


def owned_processes(root_pid, runtime_bin):
    """Include KiCad utilities spawned by this manager, never unrelated desktop processes."""
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateToolhelp32Snapshot.argtypes = [W.DWORD, W.DWORD]
    kernel.CreateToolhelp32Snapshot.restype = W.HANDLE
    kernel.Process32FirstW.argtypes = kernel.Process32NextW.argtypes = [W.HANDLE, ctypes.POINTER(PROCESSENTRY32)]
    kernel.OpenProcess.argtypes = [W.DWORD, W.BOOL, W.DWORD]
    kernel.OpenProcess.restype = W.HANDLE
    kernel.QueryFullProcessImageNameW.argtypes = [W.HANDLE, W.DWORD, W.LPWSTR, ctypes.POINTER(W.DWORD)]
    kernel.CloseHandle.argtypes = [W.HANDLE]
    snapshot = kernel.CreateToolhelp32Snapshot(2, 0)
    parents = {}
    try:
        entry = PROCESSENTRY32(); entry.dwSize = ctypes.sizeof(entry)
        valid = kernel.Process32FirstW(snapshot, ctypes.byref(entry))
        while valid:
            parents[entry.th32ProcessID] = entry.th32ParentProcessID
            valid = kernel.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel.CloseHandle(snapshot)
    owned = {root_pid}
    changed = True
    while changed:
        changed = False
        for pid, parent in parents.items():
            if parent not in owned or pid in owned:
                continue
            process = kernel.OpenProcess(0x1000, False, pid)
            if not process:
                continue
            try:
                buffer = ctypes.create_unicode_buffer(32768); size = W.DWORD(len(buffer))
                if kernel.QueryFullProcessImageNameW(process, 0, buffer, ctypes.byref(size)) and Path(buffer.value).parent.resolve() == Path(runtime_bin).resolve():
                    owned.add(pid); changed = True
            finally:
                kernel.CloseHandle(process)
    return owned


def find_kicad_windows(root_pid, runtime_bin):
    pids = owned_processes(root_pid, runtime_bin)
    matches = []
    @WNDENUM
    def visit(hwnd, _):
        pid = W.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value in pids and user32.IsWindowVisible(hwnd):
            title = window_title(hwnd)
            kind = classify_window(title)
            if kind:
                matches.append({'hwnd': hwnd, 'pid': pid.value, 'role': kind[0], 'label': kind[1], 'title': title})
        return True
    user32.EnumWindows(visit, 0)
    return sorted(matches, key=lambda row: row['role'] != 'manager')


def read_menu(hwnd, menu=None, refresh=False):
    """Mirror KiCad's menu contents; command handling stays in the original native frame."""
    menu = menu or user32.GetMenu(hwnd)
    def entries(handle):
        result = []
        for position in range(user32.GetMenuItemCount(handle)):
            text = ctypes.create_unicode_buffer(512)
            user32.GetMenuStringW(handle, position, text, len(text), 0x400)
            sub = user32.GetSubMenu(handle, position)
            if sub and refresh:
                result_code = ctypes.c_size_t()
                user32.SendMessageTimeoutW(hwnd, 0x0117, sub, position, 2, 250, ctypes.byref(result_code))
            state = user32.GetMenuState(handle, position, 0x400)
            result.append({'text': text.value, 'id': user32.GetMenuItemID(handle, position),
                           'enabled': not bool(state & 3), 'checked': bool(state & 8),
                           'separator': bool(state & 0x800), 'children': entries(sub) if sub else None})
        return result
    return entries(menu) if menu else []


def menu_command(hwnd, command):
    user32.PostMessageW(hwnd, 0x0111, command, 0)


def find_editor(pid):
    matches = []
    @WNDENUM
    def visit(hwnd, _):
        owner = W.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid:
            title = ctypes.create_unicode_buffer(512)
            user32.GetWindowTextW(hwnd, title, 512)
            if 'PCB Editor' in title.value or 'PCB 编辑器' in title.value or 'PCB编辑器' in title.value:
                matches.append((hwnd, title.value))
        return True
    user32.EnumWindows(visit, 0)
    return matches[0] if matches else None


class AttachedEditor:
    def __init__(self, hwnd, parent):
        self.hwnd, self.parent = hwnd, parent
        # GetMenu is not defined for child windows; retain the native HMENU
        # before SetParent converts KiCad's top-level frame into a child.
        self.menu = user32.GetMenu(hwnd)
        self.original_style = user32.GetWindowLongPtrW(hwnd, -16)
        style = (self.original_style & ~(0x80000000 | 0x00C00000 | 0x00040000 | 0x00080000 | 0x00020000 | 0x00010000)) | 0x40000000
        user32.SetWindowLongPtrW(hwnd, -16, style)
        ctypes.set_last_error(0)
        previous = user32.SetParent(hwnd, parent)
        self.previous_parent = previous
        error = ctypes.get_last_error()
        if not previous and error:
            user32.SetWindowLongPtrW(hwnd, -16, self.original_style)
            raise ctypes.WinError(error)
        self.resize()

    def resize(self):
        rect = W.RECT()
        user32.GetClientRect(self.parent, ctypes.byref(rect))
        user32.SetWindowPos(self.hwnd, None, 0, 0, max(1,rect.right), max(1,rect.bottom), 0x0004 | 0x0010 | 0x0020)

    def show(self, visible=True):
        user32.ShowWindow(self.hwnd, 5 if visible else 0)
        if visible:
            self.resize()

    def close(self):
        if user32.IsWindow(self.hwnd):
            user32.PostMessageW(self.hwnd, 0x0010, 0, 0)

    def detach(self):
        if is_window(self.hwnd):
            user32.SetParent(self.hwnd, self.previous_parent)
            user32.SetWindowLongPtrW(self.hwnd, -16, self.original_style)
            user32.SetWindowPos(self.hwnd, None, 0, 0, 1000, 760, 0x0004 | 0x0020 | 0x0040)
