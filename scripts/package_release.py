"""打发布包：整个便携目录压成 ZIP，排除用户数据与缓存，文件名带 UTF-8 标记。

Info-ZIP 在 Windows 上按本地代码页写文件名（不带 UTF-8 标记），换到非中文系统解压会乱码；
Python 的 zipfile 会对非 ASCII 名字自动置 UTF-8 位，跨语言环境都能正确解出。

    python scripts/package_release.py <输出.zip> [版本标签]

排除：workspace/（工程、会话、设置、缓存）、evidence/（日志）、__pycache__、*.pyc、
      *.pyo、*.orig、node_modules/.cache。
"""
import os
import sys
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXCLUDE_DIRS = {'workspace', 'evidence', '.git', '__pycache__', '.cache', 'release'}
EXCLUDE_SUFFIX = {'.pyc', '.pyo', '.orig', '.tmp'}
SKIP_IF_EMPTY = True


def wanted(path: Path, name: str) -> bool:
    if path.suffix.lower() in EXCLUDE_SUFFIX:
        return False
    return name not in EXCLUDE_DIRS


def collect():
    entries = []
    for folder, dirs, files in os.walk(ROOT):
        dirs[:] = sorted(d for d in dirs if d not in EXCLUDE_DIRS)
        for name in sorted(files):
            if not wanted(Path(name), name):
                continue
            full = Path(folder) / name
            if not full.is_file():
                continue
            entries.append((full, full.relative_to(ROOT).as_posix()))
    return entries


def main(out_path, label=''):
    entries = collect()
    total = sum(path.stat().st_size for path, _ in entries)
    print('待打包 %d 个文件，%.2f GB -> %s' % (len(entries), total / 2**30, out_path))
    started = time.time()
    written = 0
    with zipfile.ZipFile(out_path, 'w', zipfile.ZIP_DEFLATED, compresslevel=1,
                         allowZip64=True) as archive:
        for index, (path, arcname) in enumerate(entries, 1):
            info = zipfile.ZipInfo.from_file(path, arcname)
            info.compress_type = zipfile.ZIP_DEFLATED
            # 保留时间戳；压缩级别由 ZipFile 的 compresslevel 决定
            with open(path, 'rb') as source, archive.open(info, 'w') as target:
                while True:
                    chunk = source.read(1 << 20)
                    if not chunk:
                        break
                    target.write(chunk)
            written += path.stat().st_size
            if index % 5000 == 0 or index == len(entries):
                print('  %6d/%d  已读 %.2f GB  用时 %.1fs'
                      % (index, len(entries), written / 2**30, time.time() - started), flush=True)
    size = Path(out_path).stat().st_size
    print('完成：%s，%.2f GB，压缩率 %.0f%%，用时 %.0fs'
          % (Path(out_path).name, size / 2**30, 100.0 * size / max(total, 1), time.time() - started))
    if label:
        print('标签：%s' % label)


if __name__ == '__main__':
    if len(sys.argv) < 2:
        raise SystemExit('用法：package_release.py <输出.zip> [标签]')
    main(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else '')
