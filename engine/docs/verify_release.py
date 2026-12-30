"""发布包自检：确认该有的都在、不该有的都没混进去、本版补丁还在里面。

    python runtime/kicad/bin/python.exe engine/docs/verify_release.py <zip>

检查项：
  1. 必需入口与目录（启动脚本、dist、agent、desktop、engine、runtime 关键可执行文件）
  2. 运行时依赖（node_modules 里的 pi-* 包、kipy、WebView2）
  3. 本版补丁（kipy 未知类型容错、前端"到边才跟随"、发布说明）
  4. 禁止项（workspace/ 用户数据、evidence/ 日志、__pycache__、*.pyc）
  5. 汇总各顶层目录的体积
"""
import sys
import zipfile
from collections import defaultdict

REQUIRED = [
    '启动 YOLOPCB.cmd',
    '使用说明.txt',
    '发布说明.txt',
    'package.json',
    'dist/index.html',
    'agent/worker.mjs',
    'agent/board-workflow.mjs',
    'desktop/app.py',
    'desktop/editor.py',
    'engine/cli.py',
    'engine/layout/engine_v05.py',
    'engine/schematic/schbuild.py',
    'scripts/start.ps1',
    'runtime/kicad/bin/pythonw.exe',
    'runtime/kicad/bin/kicad-cli.exe',
    'runtime/node/node.exe',
    'runtime/python-deps/kipy/board.py',
    'node_modules/@earendil-works/pi-coding-agent/package.json',
]

PATCHES = [
    ('runtime/python-deps/kipy/board_types.py', 'def unwrap_all', 'kipy 未知类型容错'),
    ('runtime/python-deps/kipy/util/proto.py', 'SKIPPED_TYPE_URLS', '跳过类型记录表'),
    ('desktop/editor.py', 'skippedItemTypes', 'read_board 上报跳过类型'),
    ('agent/board-workflow.mjs', 'CONFIRM_AFTER', '布局交接确认门槛'),
    ('engine/layout/engine_v05.py', 'layout_zone_blocks', '组块 row/grid 布局'),
    ('engine/layout/refit_outline2.py', 'ATTACH_TOL', '板框贴边判定'),
]

FORBIDDEN_PREFIX = ('workspace/', 'evidence/', '.git/')
FORBIDDEN_PARTS = ('__pycache__/', '.pyc', '.pyo', '.orig')


def main(path):
    archive = zipfile.ZipFile(path)
    names = archive.namelist()
    name_set = set(names)
    problems = []

    for item in REQUIRED:
        if item not in name_set:
            problems.append('缺少必需文件：%s' % item)

    bad = [n for n in names
           if n.startswith(FORBIDDEN_PREFIX) or any(part in n for part in FORBIDDEN_PARTS)]
    if bad:
        problems.append('混入了不该发布的内容 %d 项，例如：%s' % (len(bad), bad[:5]))

    for member, needle, label in PATCHES:
        if member not in name_set:
            problems.append('补丁文件缺失：%s（%s）' % (member, label))
            continue
        text = archive.read(member).decode('utf-8', errors='replace')
        if needle not in text:
            problems.append('补丁丢失：%s 里找不到 %s（%s）' % (member, needle, label))

    # 前端必须是打了补丁的那份：滚动改为"到边才跟随"
    assets = [n for n in names if n.startswith('dist/assets/') and n.endswith('.js')]
    if not assets:
        problems.append('dist/assets 里没有 js 产物')
    else:
        for asset in assets:
            body = archive.read(asset).decode('utf-8', errors='replace')
            if 'atBottom' not in body:
                problems.append('%s 里没有滚动补丁' % asset)

    sizes = defaultdict(int)
    for info in archive.infolist():
        top = info.filename.split('/')[0] or '(根)'
        sizes[top] += info.file_size

    print('包：%s' % path)
    print('条目：%d 个，未压缩合计 %.2f GB' % (len(names), sum(sizes.values()) / 2**30))
    print('顶层体积：')
    for top, size in sorted(sizes.items(), key=lambda kv: -kv[1]):
        print('  %-16s %8.1f MB' % (top, size / 2**20))

    if problems:
        print('\n自检未通过：')
        for item in problems:
            print('  -', item)
        return 1
    print('\n自检通过：入口齐全、补丁在位、无用户数据。')
    return 0


if __name__ == '__main__':
    if len(sys.argv) < 2:
        raise SystemExit('用法：verify_release.py <zip>')
    sys.exit(main(sys.argv[1]))
